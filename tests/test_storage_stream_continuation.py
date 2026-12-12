"""Pending cursors resume without another append, even after a listener handoff."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch,Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import listener
import stream_cursor


class ContinueCapture(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home=Path(folder.name)
        self.enterContext(patch.dict(os.environ,HOME=str(self.home),USERPROFILE=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        self.logs=self.home/'logs'
        self.logs.mkdir()
        vault=self.home/'vault'
        vault.mkdir()
        self.store=listener.Store(self.home)
        self.addCleanup(self.store.db.close)
        self.config=dict(vault=str(vault),memory_models=False,reconcile_seconds=300,
                         sources=[dict(kind='claude',path=str(self.logs))])
        self.clock=SimpleNamespace(now=0.0,time=time.time)
        self.clock.monotonic=lambda:self.clock.now
        self.enterContext(patch.object(stream_cursor,'time',self.clock))

    def row(self,session,n):
        return json.dumps(dict(sessionId=session,cwd=str(self.home),type='assistant',
                    uuid=session+str(n),message=dict(id=session+str(n),stop_reason='end_turn',
                    content=[dict(type='text',text='Decision for case '+str(n)+'.')]))).encode()+b'\n'

    def test_sixteen_mib_at_end_of_file_is_not_backlog(self):
        path=self.logs/'p.jsonl'
        row=b' '*(8*1024*1024-3)+b'{}\n'
        path.write_bytes(row+row)
        self.store.ingest(path,'claude')
        self.assertEqual(self.store.stream_status()['entries'][0]['state'],'caught_up')

    def test_old_pending_entry_at_eof_recovers_without_republishing_the_turn(self):
        path=self.logs/'p.jsonl'
        path.write_bytes(self.row('now',0))
        self.assertEqual(self.store.ingest(path,'claude'),1)
        with self.store.db as db:
            db.execute("""UPDATE cursors SET context=json_set(context,'$._file.state','batch_budget_pending')""")
            db.execute("""UPDATE cursor_generations SET state='batch_budget_pending',
                context=json_set(context,'$._file.state','batch_budget_pending')""")
        self.assertEqual(self.store.ingest(path,'claude'),0)
        self.assertEqual(self.store.stream_status()['entries'][0]['state'],'caught_up')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0],1)

    def test_static_sources_and_rotated_tail_resume_without_new_events_or_waiting_for_full_scan(self):
        self.drive_quiet_streams()

    def test_discovery_does_not_publish_jsonl_rotations_twice_or_hide_the_replacement(self):
        original=self.logs/'active.jsonl'
        archived=self.logs/'prior.jsonl'
        self.config['sources'][0]['kind']='codex'
        service=listener.Service(self.home,self.config)
        self.addCleanup(service.store.db.close)
        self.addCleanup(service.memory.close)
        def usage(n):
            return json.dumps(dict(type='event_msg',payload=dict(type='token_count',
                    info=dict(total_token_usage=dict(input_tokens=n))))).encode()+b'\n'
        original.write_bytes(usage(1))
        service.discover()
        original.rename(archived)
        service.store.ingest_rotated(original,archived,'codex')
        original.write_bytes(usage(2))
        with archived.open('ab') as f:f.write(usage(3))
        service.discover()
        service.discover()
        def events():
            return self.store.db.execute("SELECT count(*) FROM normalized_events WHERE event_type='usage.reported'").fetchone()[0]
        self.assertEqual(events(),3)
        fresh=self.logs/'fresh'
        fresh.write_bytes(usage(4))
        os.replace(fresh,archived)
        service.discover()
        self.assertEqual(events(),4)
        self.assertEqual(self.store.stream_status()['incidents'],[])

    def test_temporary_writer_contention_does_not_drop_a_quiet_source_until_full_scan(self):
        self.drive_quiet_streams(contend=True)

    def drive_quiet_streams(self,contend=False):
        original=self.logs/'old.jsonl'
        archive=self.logs/'old.1'
        original.write_bytes(self.row('old',0))
        self.store.ingest(original,'claude')
        original.rename(archive)
        self.store.ingest_rotated(original,archive,'claude')
        with archive.open('ab') as f:
            for n in range(1,10):f.write(self.row('old',n))
        for name in ('left','right'):
            path=self.logs/(name+'.jsonl')
            path.write_bytes(b''.join(self.row(name,n) for n in range(10)))
        with self.store.db as db:
            db.execute("INSERT INTO meta VALUES('initialized','1')")
        # Persist partial progress with a separate owner before resuming.
        ingest=self.store._ingest_record
        def slow_previous(*args):
            self.clock.now+=.35
            return ingest(*args)
        with patch.object(self.store,'_ingest_record',slow_previous):
            self.store.ingest(self.logs/'left.jsonl','claude')
            self.store.ingest_rotated(original,archive,'claude')
        service=listener.Service(self.home,self.config)
        self.addCleanup(service.store.db.close)
        self.addCleanup(service.memory.close)
        work=[]
        waits=[]
        def wait(timeout):
            waits.append(timeout)
            if len(waits)>26:service.stop.set()
        ingest_next=service.store._ingest_record
        def slow(*args):
            self.clock.now+=.35
            return ingest_next(*args)
        def record_work():
            work.append(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0])
        live=service.store.ingest
        blocked=[]
        def dispatch(path,*args,**kwargs):
            if contend and work and not blocked:
                blocked.append(path)
                with self.store.db:
                    self.store.db.execute('BEGIN IMMEDIATE')
                    return live(path,*args,**kwargs)
            return live(path,*args,**kwargs)
        service.store.db.execute('PRAGMA busy_timeout=50')
        with patch.dict(sys.modules,{'watchdog.observers':SimpleNamespace(Observer=lambda:Mock(emitters=[])),
                'watchdog.events':SimpleNamespace(FileSystemEventHandler=object)}), \
             patch('adapter_reconcile.reconcile',return_value={}),patch('closure_reconcile.reconcile',return_value={}), \
             patch.object(service.memory,'governance',return_value={}),patch.object(service,'status',return_value={}), \
             patch.object(service,'process_one',record_work),patch.object(service.wake,'wait',wait), \
             patch.object(service.store,'_ingest_record',slow),patch.object(service.store,'ingest',dispatch):
            service.run()
        if contend:self.assertEqual(len(blocked),1)
        self.assertEqual(work[-1],30)
        self.assertLess(work[0],30)
        self.assertGreater(len(set(work)),2)
        self.assertLess(sum(waits),300)
        self.assertEqual(self.store.stream_status()['incidents'],[])
        counts=dict(self.store.db.execute('SELECT source,count(*) FROM jobs GROUP BY source'))
        self.assertEqual(sorted(counts.values()),[10,10,10])
        self.assertEqual(counts[str(original)],10)
