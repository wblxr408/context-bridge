"""Stop requests take effect at the next business boundary, without losing accepted work."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import capture_batches
import listener
import test_listener_batches as fixture


class StopDuringBusiness(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home=Path(directory.name)
        self.enterContext(patch.dict(os.environ,HOME=str(self.home),USERPROFILE=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        logs=self.home/'logs'
        vault=self.home/'vault'
        logs.mkdir()
        vault.mkdir()
        cfg=dict(vault=str(vault),model='offline',memory_models=False,reconcile_seconds=60,
                 max_calls_per_hour=10,max_calls_per_day=100,max_tokens_per_day=1000000,
                 sources=[dict(kind='codex',path=str(logs))])
        self.service=listener.Service(self.home,cfg)
        self.db=self.service.store.db
        self.addCleanup(self.db.close)
        self.addCleanup(self.service.memory.close)
        turn=[dict(type='session_meta',payload=dict(id='session',cwd=str(self.home))),
              dict(type='turn_context',payload=dict(turn_id='q1',cwd=str(self.home))),
              dict(type='response_item',payload=dict(type='message',role='user',
                         content='Confirm the regression was fixed and explain why the prior repair failed.')),
              dict(type='event_msg',payload=dict(type='task_complete',turn_id='q1',
                         last_agent_message='The regression was fixed by waiting for commit before delivery.'))]
        source=logs/'source.jsonl'
        source.write_text(''.join(json.dumps(r)+'\n' for r in turn),encoding='utf-8')
        self.service.store.ingest(source,'codex')
        with self.db:
            self.db.execute("UPDATE jobs SET available=0 WHERE state='queued'")
        job=self.db.execute('SELECT id,payload FROM jobs').fetchone()
        payload=json.loads(job['payload'])
        capture_batches.freeze(self.service,[dict(id=job['id'],event=payload,_payload=payload,existing_notes=[])],30000)
        self.service.store.submit_deliveries([dict(id='later',workspace=str(self.home),kind='document',
                 source='operations.md',event_key='r1',content='The release date is next Thursday.')])
        observer=Mock(emitters=[])
        self.enterContext(patch.dict(sys.modules,{
             'watchdog.observers':SimpleNamespace(Observer=lambda:observer),
             'watchdog.events':SimpleNamespace(FileSystemEventHandler=object)}))
        self.enterContext(patch('adapter_reconcile.reconcile',return_value={}))
        self.enterContext(patch('closure_reconcile.reconcile',return_value={}))
        self.sent=[]

    def run_until(self,when):
        wake_count=0
        def request_stop():
            (self.home/'stop').touch()
        def wait(timeout):
            nonlocal wake_count
            wake_count+=1
            if when=='wait' or wake_count>1:request_stop()
        def judge(*args,**kwargs):
            self.sent.append(args[2]['_gateway_operation_id'])
            if when=='in_flight':request_stop()
            events=[dict(id=row['id'],reason='no_durable_evidence',notes=[]) for row in args[2]['batch']]
            return dict(events=events),dict(input_tokens=25,output_tokens=5)
        discover=self.service.discover
        def scan(*args,**kwargs):
            count=discover(*args,**kwargs)
            if when=='discovery' and wake_count:request_stop()
            return count
        def review(*args,**kwargs):
            if when=='review':request_stop()
        def governance(*args,**kwargs):
            if when=='maintenance':request_stop()
            return {}
        with patch.object(self.service.wake,'wait',wait),patch.object(self.service,'discover',scan), \
             patch.object(self.service.memory,'governance',governance),patch('listener.judge',judge), \
             patch('review_work.tick',review):
            self.service.run()
        return self.db.execute("SELECT state FROM delivery_inbox WHERE id='later'").fetchone()[0]

    def assert_unspent(self):
        self.assertEqual(self.sent,[])
        self.assertEqual(self.db.execute("SELECT count(*) FROM calls").fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT state FROM memory_capture_batches').fetchone()[0],'prepared')

    def test_stop_during_idle_wait_leaves_accepted_delivery_for_next_owner(self):
        self.assertEqual(self.run_until('wait'),'queued')
        self.assert_unspent()

    def test_stop_at_end_of_scan_keeps_delivery_and_leaves_next_batch_pending(self):
        self.assertEqual(self.run_until('discovery'),'delivered')
        self.assert_unspent()

    def test_stop_during_maintenance_blocks_next_batch(self):
        self.assertEqual(self.run_until('maintenance'),'delivered')
        self.assert_unspent()

    def test_stop_during_review_does_not_dispatch_classification(self):
        self.assertEqual(self.run_until('review'),'delivered')
        self.assert_unspent()

    def test_inflight_judgment_commits_once_before_exit(self):
        self.assertEqual(self.run_until('in_flight'),'delivered')
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.db.execute('SELECT state FROM memory_capture_batches').fetchone()[0],'completed')
        self.assertEqual(self.db.execute('SELECT tokens FROM calls').fetchone()[0],30)

    def test_stop_during_member_reconciliation_keeps_batch_unpaid(self):
        reconcile=capture_batches.cancel_members
        def stop_after_review(db,entries):
            active=reconcile(db,entries)
            (self.home/'stop').touch()
            return active
        with patch.object(capture_batches,'cancel_members',stop_after_review):
            self.assertEqual(self.run_until('member_review'),'delivered')
        self.assert_unspent()


class StopDuringRetrieval(unittest.TestCase):
    setUp=fixture.ListenerBatches.setUp
    turn=fixture.ListenerBatches.turn
    enqueue=fixture.ListenerBatches.enqueue

    def test_stop_after_existing_notes_preserves_the_request_for_one_later_dispatch(self):
        self.enqueue('offer')
        self.now+=31
        lookup=listener.existing_notes
        def read(*args,**kwargs):
            notes=lookup(*args,**kwargs)
            self.service.stop.set()
            return notes
        with patch.object(listener,'existing_notes',read):
            self.service.process_one()
        db=self.service.store.db
        self.assertEqual(len(self.calls),0)
        self.assertEqual(db.execute("SELECT count(*) FROM calls").fetchone()[0],0)
        batch=db.execute("SELECT id,state FROM memory_capture_batches").fetchone()
        self.assertEqual(batch['state'],'prepared')
        self.service.stop.clear()
        self.service.process_one()
        self.assertEqual([r['_gateway_operation_id'] for r in self.calls],[batch['id']])
        self.assertEqual(db.execute('SELECT tokens FROM calls').fetchone()[0],15)
