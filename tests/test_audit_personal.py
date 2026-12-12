"""Consumer boundaries for the personal memory audit. All sources and state are temporary."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'app'), str(ROOT / 'tests')]
import test_mcp_governance_convergence as fixtures
from admission import review
from memory_integration import prepare_hook, acknowledge_hook, dispatch
from memory_runtime import MemoryRuntime, parse_note


def cite(quote):
    return {'answer':quote, 'citations':['main/local'],
            'support':[{'citation':'main/local','quote':quote}]}


def result(reply):
    return reply['result']['structuredContent']['result']


def context_bytes(reply):
    return len(reply['output'].get('hookSpecificOutput', {}).get('additionalContext', '').encode())


class PersonalAudit(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.McpGovernanceConvergence()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.m = f.memory
        self.scope = 'D:/refund'
        self.prompt = {'session_id':'one','task_id':'refund','context_generation':'first',
                       'cwd':self.scope,'prompt':'ORBIT'}

    def test_p01_reflection_only_accepts_reviewed_projection(self):
        active, draft = 'ORBIT apply one credit.', 'ORBIT trial permits two credits.'
        src = self.f.source('local',active+'\n\n'+draft)
        review(self.m.db,parse_note(src,self.f.vault),'accepted',self.scope,'Reviewed one rule',
               {'current_spans':[active],'effective_metadata':{'status':'accepted','type':'preference'}})
        with self.assertRaises(ValueError):
            self.m.reflect('ORBIT',self.scope,lambda _:cite(draft))
        self.assertEqual(self.m.page('Credit','ORBIT',self.scope,True,lambda _:cite(draft))['status'],'refresh_rejected')
        self.assertEqual(self.m.reflect('ORBIT',self.scope,lambda _:cite(active))['status'],'synthesized')

    def test_p02_changed_source_during_reflection_is_rejected(self):
        old = 'ORBIT local refund'
        self.f.source('local',old)
        def replace(_):
            self.f.source('local','ORBIT pending replacement',approved=False)
            return cite(old)
        with self.assertRaises(ValueError):
            self.m.reflect('ORBIT',self.scope,replace)

    def test_p03_losing_refresh_cannot_expire_new_version(self):
        old = 'ORBIT local refund'
        self.f.source('local',old)
        with contextlib.closing(MemoryRuntime(self.f.vault,self.f.root/'state.sqlite',use_models=False,
                                              catalog_events=True)) as second:
            winner = {}
            def publish(_):
                winner.update(second.page('Credit','ORBIT',self.scope,True))
                return cite(old)
            conflict = self.m.page('Credit','ORBIT',self.scope,True,publish)
            self.assertEqual(conflict['status'],'refresh_rejected')
            current = second.page('Credit','ORBIT',self.scope)
            self.assertEqual((current['status'], current['version']), ('current', winner['version']))

    def test_p04_stale_first_native_page_is_replaced(self):
        f = self.f
        f.source('local','ORBIT old decision')
        f.source('other','ORBIT still applicable')
        f.request(query='ORBIT',scope=self.scope,page_size=1)
        f.response(results=[{'permalink':'main/local'}],has_more=True)
        f.source('local','ORBIT revised rule',approved=False)
        value = result(f.response(results=[{'permalink':'main/other'}],has_more=False))
        self.assertEqual(([r['permalink'] for r in value['results']],value['total']),(['main/other'],1))

    def test_p04_unannounced_edit_does_not_hide_a_valid_next_page(self):
        f = self.f
        changed = f.source('local','ORBIT old decision')
        f.source('other','ORBIT still applicable')
        f.request(query='ORBIT',scope=self.scope,page_size=1)
        f.response(results=[{'permalink':'main/local'}],has_more=True)
        changed.write_text('Replaced before the catalog notification',encoding='utf-8')
        data = result(f.response(results=[{'permalink':'main/other'}],has_more=False))
        self.assertEqual([r['permalink'] for r in data['results']],['main/other'])

    def test_p05_scoped_history_keeps_local_expired_sources_only(self):
        f = self.f
        f.source('past','ORBIT past',valid_until='2001-01-01')
        f.source('foreign','ORBIT foreign',scope='D:/other')
        rows = [{'permalink':'main/'+name,'file_path':name+'.md','type':'entity'} for name in ('past','foreign')]
        for name in ('bm_context','bm_search'):
            with self.subTest(name=name):
                graph = name=='bm_context'
                options = {'identifier':'*.md'} if graph else {'query':'ORBIT'}
                f.request(name,scope=self.scope,include_history=True,output_format='json',**options)
                found = result(f.response(results=[{'primary_result':row,'related_results':[]} for row in rows]
                                          if graph else rows,has_more=False))['results']
                self.assertEqual([r.get('primary_result',r)['permalink'] for r in found],['main/past'])

    def test_p06_one_note_is_never_converted_to_a_ranked_query(self):
        f = self.f
        f.source('local','ORBIT apply one credit.')
        for key in ('identifier','file_path'):
            with self.subTest(key=key):
                request = f.request(query='ORBIT',scope=self.scope,**{key:'local.md'})
                options = request['params']['arguments']
                # Native single-note searches reject any non-default pagination.
                self.assertEqual((options.get('page',1),options.get('page_size',10)),(1,10))
                value = result(f.response(results=[{'permalink':'main/local','file_path':'local.md',
                         'windows':[],'match_count':1}]))
                self.assertEqual(value['results'][0]['content'],'ORBIT apply one credit.')

    def test_p07_scan_limit_does_not_promise_an_unreachable_page(self):
        f = self.f
        f.source('expired','ORBIT old',valid_until='2000-01-01')
        f.request(query='ORBIT',scope=self.scope,page_size=1)
        for i in range(10):
            reply = f.response(results=[{'file_path':'expired.md','observation_id':i*100+j,'type':'observation'}
                                         for j in range(100)],has_more=True)
        data = result(reply)
        self.assertEqual((data['partial'],data['has_more'],data['total_is_exact']),(True,False,False))
        self.assertEqual(data['next_action'],'narrow_query')

    def test_p08_page_of_one_does_not_reread_every_note_per_candidate(self):
        f = self.f
        for i in range(50):
            f.source('src%d'%i,'ORBIT synthetic note %d.'%i)
        self.m.query_revision()
        def workload(count):
            calls = 0
            def trace(_):
                nonlocal calls
                calls += 1
            self.m.db.set_trace_callback(trace)
            try:
                f.request(query='ORBIT',scope=self.scope,page_size=1)
                data = result(f.response(results=[{'permalink':'main/src%d'%i} for i in range(count)],has_more=False))
                self.assertEqual((len(data['results']),data['total']),(1,count))
                return calls
            finally:self.m.db.set_trace_callback(None)
        small,large = workload(10),workload(50)
        self.assertLess(large,small*3)

    def test_p09_compact_and_recall_never_embed_whole_reviewed_body(self):
        f = self.f
        f.source('local','ORBIT '+('v'*120000))
        recall = dispatch(self.m,'memory_recall',dict(query='ORBIT',mode='text',scope=self.scope,limit=1,compact=True))
        f.request(query='ORBIT',scope=self.scope,compact=True)
        row = {'permalink':'main/local','type':'entity','file_path':'local.md'}
        search = f.response(results=[row],has_more=False)['result']
        f.request(name='bm_context',identifier='local',scope=self.scope,compact=True)
        graph = f.response(results=[{'primary_result':row,'related_results':[]}],metadata={})['result']
        for data in (recall, search, graph):
            with self.subTest(size=len(json.dumps(data))):
                item = data['structuredContent']['result']['results'][0]
                self.assertTrue(item.get('primary_result',item)['governance']['usable_as_current'])
                self.assertLess(len(json.dumps(data,ensure_ascii=False).encode()),12000)
        self.assertIsNone(graph['structuredContent']['result']['results'][0]['primary_result'].get('content'))

    def test_p10_claude_rearms_only_on_its_real_compaction(self):
        from listener import Store
        import memory_cli
        from resource_client import RemoteRuntime
        f = self.f
        f.source('local','ORBIT local receipt')
        (f.root/'config.json').write_text(json.dumps({'vault':str(f.vault),'memory_models':False}),encoding='utf-8')
        store = Store(f.root)
        self.addCleanup(store.db.close)
        transcript = f.root/'events.jsonl'
        def record(**fields):
            with transcript.open('a',encoding='utf8') as file:
                file.write(json.dumps({'sessionId':'one','cwd':self.scope,**fields})+'\n')
            store.ingest(transcript,'claude')
        def submit():
            out = io.StringIO()
            argv = ['memory_cli','hook','--kind','claude','--home',str(f.root),
                    '--prepare-until',str(time.monotonic()+1.5)]
            supplied = dict(self.prompt,transcript_path=str(transcript))
            with patch.object(sys,'argv',argv), patch.object(sys,'stdin',io.StringIO(json.dumps(supplied))), \
                    contextlib.redirect_stdout(out):
                memory_cli.main()
            value = json.loads(out.getvalue())
            if value['receipt']:RemoteRuntime(f.root).acknowledge_optional_hook(value['receipt'])
            return context_bytes(value)>0
        record(type='user',message={'role':'user','content':'ORBIT'},uuid='u1')
        before = [submit(),submit()]
        record(type='system',subtype='compact_boundary',uuid='c1')
        self.assertEqual((before,[submit(),submit()]),([True,False],[True,False]))

    def test_p11_utf8_budget_reaches_deep_anchor_before_suppression(self):
        self.f.source('local','\u4e2d'*1100+' HTTP429')
        prompt = dict(self.prompt,prompt='HTTP429')
        sent = prepare_hook(self.m,prompt)
        self.assertLessEqual(context_bytes(sent),3072)
        acknowledge_hook(self.m,sent['receipt'])
        spans = self.m.db.execute('SELECT start,length(body) FROM memory_hook_spans WHERE receipt=?',
                                  (sent['receipt'],)).fetchall()
        self.assertTrue(any(start<=1101 and start+length>=1108 for start,length in spans))
        self.assertEqual(context_bytes(prepare_hook(self.m,prompt)),0)

    def test_p12_long_prompts_do_not_accumulate_as_receipt_keys(self):
        self.f.source('local','ORBIT refund')
        delivered = []
        for i in range(5):
            v = prepare_hook(self.m,dict(self.prompt,prompt='ORBIT '+'N'*30000+str(i)))
            acknowledge_hook(self.m,v['receipt'])
            delivered.append(bool(context_bytes(v)))
        self.assertEqual(sum(delivered),1)
        total = self.m.db.execute('SELECT sum(length(cast(identity AS blob))) FROM memory_hook_deliveries').fetchone()[0]
        self.assertLess(total,1024)

    def test_p12_stale_generations_retire_with_spans_but_new_receipt_retries(self):
        self.f.source('local','ORBIT refund')
        first = prepare_hook(self.m,self.prompt)
        acknowledge_hook(self.m,first['receipt'])
        new = dict(self.prompt,context_generation='second')
        with patch('hook_delivery.time.time',return_value=time.time()+45*86400):
            sent = prepare_hook(self.m,new)
            self.assertGreater(context_bytes(sent),0)
            self.assertEqual(prepare_hook(self.m,new)['receipt'],sent['receipt'])
            acknowledge_hook(self.m,sent['receipt'])
            self.assertEqual(context_bytes(prepare_hook(self.m,new)),0)
        self.assertEqual(self.m.db.execute('SELECT count(*) FROM memory_hook_spans').fetchone()[0],1)

    def test_p12_empty_receipts_do_not_displace_live_proofs(self):
        self.f.source('local','ORBIT refund')
        for n in range(80):
            v = prepare_hook(self.m,dict(self.prompt,prompt=f'ORBIT reason {n}'))
            acknowledge_hook(self.m,v['receipt'])
        saved = self.m.db.execute("SELECT count(*) FROM memory_hook_deliveries").fetchone()[0]
        self.assertLess(saved,80)
        self.assertEqual(context_bytes(prepare_hook(self.m,dict(self.prompt,prompt='ORBIT reason 0'))),0)

    def test_p13_contention_does_not_block_optional_request(self):
        self.f.source('local','ORBIT refund')
        self.m.recall('ORBIT',mode='text')
        db = self.m.db
        original = db.execute('PRAGMA busy_timeout').fetchone()[0]
        with contextlib.closing(sqlite3.connect(self.f.root/'state.sqlite',check_same_thread=False)) as other:
            other.execute('BEGIN IMMEDIATE')
            release = threading.Timer(.35,other.rollback)
            release.start()
            try:
                start = time.monotonic()
                v = result(self.f.adapter.request({'id':'locked','method':'engineering/prepare_hook',
                             'params':{'deadline':start+.02,'payload':self.prompt,'max_chars':6000,'mode':'text'}}))
                duration = time.monotonic()-start
            finally:release.join()
        self.assertLess(duration,.20)
        self.assertFalse(v['output'])
        self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0],original)
        self.assertGreater(context_bytes(prepare_hook(self.m,self.prompt)),0)

    def test_p14_vector_phrase_uses_explicit_lexical_constraints(self):
        from test_adaptive_recall import RecordedModels
        self.f.source('local','ORBIT refund')
        self.m.models = RecordedModels()
        packet = self.m.recall('"ORBIT refund"',scope=self.scope,mode='vector')
        self.assertEqual([r['permalink'] for r in packet['results']],['main/local'])
        self.assertEqual(packet['mode'],'text')
        self.assertFalse(self.m.models.calls)

    def test_d04_retried_append_survives_a_lost_ack_across_clients(self):
        import os
        import subprocess
        from resource_broker import ResourceBroker
        from memory_integration import mcp_result
        f = self.f
        broker = ResourceBroker(f.root,{})
        # A separate SDK client queues the append. Discard its transport response.
        env = dict(os.environ,ENGINEERING_MEMORY_HOME=str(f.root),USERPROFILE=str(f.root),
                   HOME=str(f.root),BASIC_MEMORY_CONFIG_DIR=str(f.root/'bm'),PYTHONPATH=str(ROOT/'app'))
        env.pop('ENGINEERING_MEMORY_NATIVE_RAW',None)
        producer = """
import asyncio
from sdk_admission import governed
@governed('bm_edit')
async def edit(identifier,command,content,project=None,output_format='json',context=None):
    raise AssertionError('The SDK should enqueue through the listener')
asyncio.run(edit(identifier='ledger',command='append',content='credit',project='main',operation_id='op-7'))
"""
        pending = subprocess.run([sys.executable,'-B','-c',producer],env=env,cwd=f.root,capture_output=True,timeout=20)
        self.assertEqual(pending.returncode,0,pending.stderr[-400:])
        saved_id = broker.writes.status()['writes'][0]['write_id']
        def append(**changes):
            args = {'identifier':'ledger','command':'append','content':'credit','project':'main',
                    'operation_id':'op-7',**changes}
            return result(broker.execute({'id':2,'method':'tools/call',
                          'params':{'name':'bm_edit','arguments':args}}))
        ledger = []
        def write(request,deadline):
            args = request['params']['arguments']
            if 'operation_id' in args:raise ValueError('not a native write argument')
            ledger.append(args['content'])
            return {'result':mcp_result({'applied':len(ledger)})}
        broker._start_worker = lambda *args,**kwargs:None
        broker._read_write_target = lambda *args:{'content':'\n'.join(ledger)}
        broker._exchange = write
        self.assertEqual(append()['write_id'],saved_id)
        self.assertTrue(broker.drain_write())
        self.assertTrue(append()['saved'])
        self.assertFalse(broker.drain_write())
        self.assertEqual(len(ledger),1)
        with self.assertRaises(ValueError):append(content='different')
        self.assertNotEqual(append(operation_id='op-8')['write_id'],saved_id)
        self.assertTrue(broker.drain_write())
        self.assertEqual(len(ledger),2)
        self.assertNotEqual(append(project='other')['write_id'],saved_id)
        with patch.object(Path,'home',return_value=f.root/'different-account'):
            self.assertNotEqual(append()['write_id'],saved_id)

    def test_d04_broker_deduplicates_only_explicit_operation_ids(self):
        from resource_broker import ResourceBroker
        broker = ResourceBroker(self.f.root,{})
        def put(**options):
            return result(broker.execute({'method':'tools/call','params':{'name':'bm_write',
                   'arguments':dict(title='memo',content='business-event',**options)}}))['write_id']
        self.assertNotEqual(put(),put())
        self.assertEqual(put(operation_id='submit'),put(operation_id='submit',project='main'))
        with self.assertRaises(ValueError):put(operation_id='  ')

    def test_d06_legacy_command_rewrites_the_complete_invocation(self):
        import deployment
        raw = '[mcp_servers.basic-memory]\ncommand="basic-memory"\nargs=["mcp"]\nkeep=3\n'
        expected = str(Path.home()/'.codex/bin/basic-memory-mcp-bridge.py')
        first = deployment.patch_toml(raw,'selected-python')
        server = tomllib.loads(first)['mcp_servers']['basic-memory']
        self.assertEqual((server['command'],server['args'],server['keep']),('selected-python',[expected],3))
        self.assertEqual(tomllib.loads(deployment.patch_toml(first,'selected-python')),tomllib.loads(first))
        with self.assertRaises(ValueError):
            deployment.patch_toml(raw.replace('["mcp"]','["mcp","--project","work"]'),'selected-python')
