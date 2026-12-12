"""Read and continue research while another connection publishes or recovers a version."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import otari_journal
from memory_runtime import MemoryRuntime, atomic_text
from otari_gateway import GatewayReply
from otari_workflow import ResearchWorkflow


class LegacyResearch(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home=Path(directory.name)
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        self.vault=self.home/'vault'
        self.vault.mkdir()
        self.config={'max_tokens_per_day':500000,'max_calls_per_day':5,'max_calls_per_hour':1,
                     'otari':{'models':{'research':'offline'}},
                     'research':{'mcp_server_ids':['server']}}
        self.sent=[]

    def runtime(self):
        memory=MemoryRuntime(self.vault,self.home/'state.sqlite',use_models=False)
        self.addCleanup(memory.close)
        memory.db.execute('PRAGMA busy_timeout=150')
        return memory

    def flow(self,memory):
        def complete(messages,role,operation_id,**kwargs):
            self.sent.append(operation_id)
            return GatewayReply('no match',None,dict(input_tokens=21,output_tokens=8,
                                otari=dict(operation_id=operation_id,cost_usd='0.00003')),())
        return ResearchWorkflow(memory,self.config,
                    gateway_factory=lambda config:SimpleNamespace(complete=complete),
                    source_loader=lambda url:dict(url=url,text='The offer ends in May.'))

    def test_r07_detail_is_consistent_when_a_worker_finishes_during_the_read(self):
        left,right=self.runtime(),self.runtime()
        reader,worker=self.flow(left),self.flow(right)
        task=reader.create('offer?',source_policy='remote_only',mcp=True)
        progress=otari_journal.progress
        def finish(db,task_id):
            if db is left.db:
                worker.run(task_id)
            return progress(db,task_id)
        with patch.object(otari_journal,'progress',finish):
            detail=reader.get(task['id'])
        final=reader.get(task['id'])
        self.assertEqual(final['status'],'completed')
        self.assertEqual(len(final['billing_attempts']),1)
        # A page caching by version must never cache an older body under the new tag.
        self.assertIn(detail,[task,final])

    def test_r02_source_recovery_allows_submission_on_an_independent_connection(self):
        left,right=self.runtime(),self.runtime()
        reader,writer=self.flow(left),self.flow(right)
        with patch('otari_workflow.atomic_text',side_effect=OSError('interrupted')), self.assertRaises(OSError):
            reader._source('https://docs.example.org/rules',['docs.example.org'])
        submitted=[]
        def slow_publication(path,body):
            try:
                submitted.append(writer.create('Which terms apply?')['id'])
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode!=sqlite3.SQLITE_BUSY:raise
            atomic_text(path,body)
        with patch('otari_workflow.atomic_text',slow_publication):
            recovered=self.flow(left)
        self.assertEqual(len(submitted),1)
        self.assertEqual(recovered.get(submitted[0])['status'],'pending')

    def test_r06_already_indexed_history_is_readable_during_an_unrelated_write(self):
        left,right=self.runtime(),self.runtime()
        reader,writer=self.flow(left),self.flow(right)
        pending=reader.create('show earlier decisions')
        with right.db:
            right.db.execute('BEGIN IMMEDIATE')
            try:
                page=self.flow(left).page(status='pending')
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode!=sqlite3.SQLITE_BUSY:raise
                page={'items':[]}
        self.assertEqual([t['id'] for t in page['items']],[pending['id']])
        self.assertEqual(writer.get(pending['id'])['status'],'pending')

    def old_pause(self,reason,*,cost=None):
        # The standalone Otari schema prior to per-attempt ledgers.
        memory=self.runtime()
        key='bridge-legacy-mcp'
        recorded=dict(operation_id=key,role='research',requested_model='offline',
                      input_tokens=None,output_tokens=None,error_kind=reason,cost_usd=cost)
        task=dict(id='legacy',query='offer?',scope=None,status='paused',created_at='2026-12-01',
                  updated_at='2026-12-02',web=False,analyze=False,mcp=True,mcp_server_ids=['server'],
                  gateway=self.config['otari'],source_policy='remote_only',sources=[],source_warnings=[],
                  steps=[dict(name='mcp',state='prepared',messages=[dict(role='user',content='offer?')],
                              arguments=dict(role='research',operation_id=key,mcp_server_ids=['server']))],
                  answer=None,error=dict(kind=reason))
        with memory.db as db:
            db.executescript('''
                CREATE TABLE otari_tasks(id TEXT PRIMARY KEY, body TEXT NOT NULL,lease TEXT,lease_until REAL DEFAULT 0);
                CREATE TABLE calls(id INTEGER PRIMARY KEY,started REAL,tokens INTEGER DEFAULT 0);
                CREATE TABLE memory_model_operations(operation_id TEXT PRIMARY KEY,call_id INTEGER NOT NULL);
                CREATE TABLE memory_gateway_calls(call_id INTEGER PRIMARY KEY,state TEXT NOT NULL,metadata TEXT NOT NULL);
            ''')
            db.execute('INSERT INTO otari_tasks(id,body) VALUES(?,?)',(task['id'],json.dumps(task)))
            db.execute('INSERT INTO calls VALUES(1,?,0)',(time.time(),))
            db.execute('INSERT INTO memory_model_operations VALUES(?,1)',(key,))
            db.execute("INSERT INTO memory_gateway_calls VALUES(1,'failed',?)",(json.dumps(recorded),))
        return self.flow(memory)

    def test_r09_legacy_confirmed_rate_refusal_has_a_distinct_paid_retry(self):
        flow=self.old_pause('rate_limited')
        result=flow.run('legacy')
        self.assertEqual(result['status'],'completed',result.get('error'))
        self.assertEqual(self.sent,['bridge-legacy-mcp'])
        bills=flow.memory.db.execute('SELECT call_id,state FROM memory_gateway_calls ORDER BY call_id')
        self.assertEqual([tuple(r) for r in bills],[(1,'failed'),(2,'succeeded')])
        self.assertEqual([r['call_id'] for r in result['billing_attempts']],[2])
        self.assertEqual(flow.memory.db.execute('SELECT tokens FROM calls WHERE id=2').fetchone()[0],29)

    def test_r09_legacy_ambiguous_zero_without_a_dispatch_receipt_cannot_resubmit(self):
        flow=self.old_pause('budget_exceeded')
        result=flow.run('legacy')
        self.assertEqual(self.sent,[])
        self.assertEqual(result['resume_reason'],'reconciliation_required')
        self.assertFalse(flow.get('legacy')['can_resume'])
        self.assertEqual([(r['call_id'],r['state']) for r in result['billing_attempts']],[(1,'failed')])

    def test_r09_legacy_failure_with_fee_keeps_original_billing(self):
        flow=self.old_pause('rate_limited',cost='0.001')
        result=flow.run('legacy')
        self.assertEqual(self.sent,[])
        self.assertEqual(result['billing_attempts'][0]['usage']['otari']['cost_usd'],'0.001')
