"""Writer contention and resumable slow JSONL capture through Store."""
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
from listener import Store
import stream_cursor


class StreamScheduling(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home=Path(directory.name)
        self.enterContext(patch.dict(os.environ,HOME=str(self.home),USERPROFILE=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        self.store=Store(self.home)
        self.other=Store(self.home)
        self.addCleanup(self.store.db.close)
        self.addCleanup(self.other.db.close)
        self.store.db.execute('PRAGMA busy_timeout=50')
        self.path=self.home/'transcript.jsonl'

    def record(self,n):
        return json.dumps(dict(sessionId='conversation',cwd=str(self.home),type='assistant',
                    uuid='msg'+str(n),message=dict(id='m'+str(n),stop_reason='end_turn',
                    content=[dict(type='text',text='Decision for task '+str(n)+'.')]))).encode()+b'\n'

    def jobs(self):
        return self.other.db.execute('SELECT count(*) FROM jobs').fetchone()[0]

    def test_unchanged_source_does_not_wait_behind_an_independent_writer(self):
        self.path.write_bytes(self.record(0))
        self.assertEqual(self.store.ingest(self.path,'claude'),1)
        with self.other.db:
            self.other.db.execute('BEGIN IMMEDIATE')
            try:
                new=self.store.ingest(self.path,'claude')
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode!=sqlite3.SQLITE_BUSY:raise
                new=None
        self.assertEqual(new,0)
        self.assertEqual(self.jobs(),1)

    def test_equal_length_rewrite_and_physical_replacement_keep_independent_turns(self):
        self.path.write_bytes(self.record(1))
        self.assertEqual(self.store.ingest(self.path,'claude'),1)
        stamp=self.path.stat().st_mtime_ns+2000000000
        self.path.write_bytes(self.record(2))
        os.utime(self.path,ns=(stamp,stamp))
        self.assertEqual(self.store.ingest(self.path,'claude'),1)
        replacement=self.home/'new.jsonl'
        replacement.write_bytes(self.record(3))
        os.utime(replacement,ns=(stamp,stamp))
        os.replace(replacement,self.path)
        self.assertEqual(self.store.ingest(self.path,'claude'),1)
        self.assertEqual(self.jobs(),3)

    def delayed(self):
        clock=SimpleNamespace(now=0.0,time=time.time)
        clock.monotonic=lambda:clock.now
        self.enterContext(patch.object(stream_cursor,'time',clock))
        ingest=self.store._ingest_record
        def slow(*args,**kwargs):
            result=ingest(*args,**kwargs)
            clock.now+=0.35
            return result
        self.enterContext(patch.object(self.store,'_ingest_record',slow))

    def test_slow_turns_yield_at_a_record_boundary_and_resume_after_append(self):
        self.delayed()
        records=[self.record(i) for i in range(7)]
        self.path.write_bytes(b''.join(records[:5])+records[5][:30])
        added=self.store.ingest(self.path,'claude')
        self.assertGreater(added,0)
        self.assertLess(added,5)
        self.assertEqual(self.jobs(),added)
        with self.other.db:
            self.other.db.execute('BEGIN IMMEDIATE')
            self.other.db.execute("INSERT INTO meta VALUES('handoff','accepted')")
        for _ in range(6):
            added+=self.store.ingest(self.path,'claude')
        self.assertEqual(added,5)
        with self.path.open('ab') as target:
            target.write(records[5][30:]+records[6])
        for _ in range(3):
            added+=self.store.ingest(self.path,'claude')
        self.assertEqual((added,self.jobs()),(7,7))
        self.assertEqual(self.store.stream_status()['incidents'],[])

    def test_slow_history_preserves_live_baseline_and_separate_backfill_progress(self):
        self.delayed()
        self.path.write_bytes(b''.join(self.record(i) for i in range(5)))
        self.assertEqual(self.store.ingest(self.path,'claude',baseline=True),0)
        stats={}
        first=self.store.backfill(self.path,'claude',stats=stats)
        self.assertGreater(first,0)
        self.assertLess(first,5)
        with self.path.open('ab') as target:
            target.write(self.record(5))
        self.assertEqual(self.store.ingest(self.path,'claude'),1)
        added=first
        for _ in range(6):
            added+=self.store.backfill(self.path,'claude',stats=stats)
        self.assertEqual((added,self.jobs()),(5,6))
        self.assertEqual(self.store.ingest(self.path,'claude'),0)
        self.assertEqual(self.store.backfill(self.path,'claude'),0)
