"""Foreground requests during listener maintenance retain their revision and write slot."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import listener
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note


class ListenerMaintenance(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vault = self.home / 'vault'
        self.vault.mkdir()
        self.service = listener.Service(self.home, dict(vault=str(self.vault), sources=[], memory_models=False))
        self.memory = self.service.memory
        self.addCleanup(self.memory.close)
        self.addCleanup(self.service.store.db.close)

    def test_review_can_publish_during_temporal_scan_and_earlier_expiry_is_not_lost(self):
        start = datetime.now(timezone.utc)
        other = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(other.close)
        other.db.execute('PRAGMA busy_timeout=1')

        def publish(name, lifetime):
            path = self.vault / (name + '.md')
            path.write_text(markdown(dict(title=name, permalink='main/' + name, scope='D:/catalog-project',
                                          valid_until=(start + timedelta(seconds=lifetime)).isoformat()),
                                     'ORBIT verified action ' + name), encoding='utf-8')
            admit_note(other, path)
            other.catalog_changed(path)

        publish('older', 300)
        self.memory.catalog_reconcile()
        scan = self.memory.catalog._next_change
        publications = []

        def while_scanning(*args, **kwargs):
            boundary = scan(*args, **kwargs)
            if not publications:
                try:
                    publish('newer', 5)
                except sqlite3.OperationalError:
                    publications.append(False)
                else:
                    publications.append(True)
            return boundary

        with patch('note_catalog.utcnow', return_value=start), patch.object(
                self.memory.catalog, '_next_change', while_scanning):
            result = self.memory.query_revision()
        self.assertEqual(publications, [True], "A read-only temporal scan occupied the WAL writer")
        self.assertEqual(result, other.query_revision())
        with patch('note_catalog.utcnow', return_value=start + timedelta(seconds=6)):
            self.assertNotEqual(self.memory.query_revision(), result)

    def test_active_hook_interrupts_inflight_sql_and_idle_work_can_resume(self):
        self.memory.catalog_reconcile()
        self.memory.catalog.revision()
        db = self.service.store.db
        idle = self.service.store.context_idle = threading.Event()
        idle.set()
        calls = []

        def hook_arrives(i):
            calls.append(i)
            idle.clear()
            return i

        # A trigger holds the same writer as the idle publication. Let a
        # foreground callback become runnable after the statement has started.
        db.executescript("""
            CREATE TRIGGER busy_maintenance BEFORE INSERT ON meta
            WHEN new.key='idle_precompute_summary' BEGIN
              SELECT sum(hook_arrives(i)) FROM (
                WITH RECURSIVE work(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM work WHERE i<5000)
                SELECT i FROM work);
            END;
        """)
        connect = sqlite3.connect

        def instrument(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.create_function('hook_arrives', 1, hook_arrives)
            return conn

        with patch('listener.sqlite3.connect', instrument):
            outcome = self.service.run_idle_precompute()
        self.assertEqual(outcome['skipped_reason'], 'busy_foreground')
        self.assertLess(len(calls), 5000, 'The writer ran the entire statement while a hook waited')
        self.assertFalse(db.execute("SELECT 1 FROM meta WHERE key='idle_precompute_summary'").fetchone())
        db.execute('DROP TRIGGER busy_maintenance')
        idle.set()
        self.assertTrue(self.service.run_idle_precompute()['ran'])

    def test_topic_maintenance_rolls_back_the_active_page_then_indexes_every_note(self):
        service = self.service
        service.config.update(memory_models=True, reconcile_seconds=3600, model='offline',
                              max_calls_per_hour=1, max_calls_per_day=1, max_tokens_per_day=100000,
                              reserve_tokens_per_call=12000)
        idle = service.store.context_idle = threading.Event()
        idle.set()
        clock = 0
        pending = []
        original = self.memory.catalog.tokenizer

        def tokenize(text):
            if not pending:
                idle.clear()
            return original(text)

        def wait(_timeout):
            nonlocal clock
            clock += 1
            if clock == 2:
                for i in range(3):
                    path = self.vault / f'changed-{i}.md'
                    path.write_text(f'Transactional evidence {i}', encoding='utf8')
                    self.memory.catalog_changed(path)
            if clock in (3, 5):
                pending.append(service.store.db.execute('SELECT count(*) FROM memory_catalog_index_pending').fetchone()[0])
                idle.set()
            if clock >= 5:
                service.stop.set()

        self.enterContext(patch('watchdog.observers.Observer', return_value=Mock(emitters=[])))
        self.enterContext(patch('adapter_reconcile.reconcile', return_value={}))
        self.enterContext(patch('listener.time', SimpleNamespace(monotonic=lambda: clock, time=listener.time.time)))
        self.enterContext(patch.object(service.wake, 'wait', wait))
        self.enterContext(patch.object(self.memory.catalog, 'tokenizer', tokenize))
        service.run()
        self.assertEqual(pending, [3, 0])
        self.assertEqual(service.store.db.execute(
            "SELECT count(*) FROM memory_catalog_fts WHERE original MATCH 'transactional'").fetchone()[0], 3)
