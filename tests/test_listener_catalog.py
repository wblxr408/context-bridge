"""Actual watcher notifications must keep warm governed readers current."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
import listener
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note


class ListenerCatalog(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name);self.vault = self.home / 'vault';self.vault.mkdir()
        self.transcripts = self.home / 'transcripts';self.transcripts.mkdir()
        self.config = {'vault': str(self.vault), 'memory_models': False, 'model': 'isolated-fixture',
                       'sources': [{'kind': 'codex', 'path': str(self.transcripts)}],
                       'reconcile_seconds': 86400, 'max_calls_per_hour': 1, 'max_calls_per_day': 1,
                       'max_tokens_per_day': 100000, 'reserve_tokens_per_call': 12000}
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        self.reader = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(self.reader.close)
        # This is the host integration boundary: a temporary vault must never
        # authorize instrumenting the user's installed package or plugin hooks.
        adapter = patch('adapter_reconcile.reconcile', return_value={'changed': [], 'blocked': []})
        adapter.start();self.addCleanup(adapter.stop)
        self.service = None;self.thread = None;self.errors = []
        self.addCleanup(self.stop)

    def start(self):
        ready = threading.Event()
        def run():
            service = listener.Service(self.home, self.config);self.service = service
            process = service.process_one
            def completed_pass():
                process();ready.set()
            service.process_one = completed_pass
            try:service.run()
            except BaseException as exc:self.errors.append(exc);ready.set()
            finally:service.store.db.close()
        self.thread = threading.Thread(target=run, daemon=True);self.thread.start()
        if not ready.wait(15):self.fail('Listener did not process the isolated business queue in time')
        if self.errors:raise self.errors[0]
        self.reader.recall('ORBIT', scope='D:/catalog', mode='text')

    def stop(self):
        if self.thread:
            (self.home / 'stop').touch()
            if self.service:self.service.wake.set()
            self.thread.join(15)
            if self.thread.is_alive():self.fail('Isolated listener failed to release the business owner')
            self.thread = None
        if self.errors:raise self.errors[0]

    def note(self, relative, text):
        path = self.vault / relative;path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown({'scope': 'D:/catalog', 'title': relative, 'permalink': 'main/' + relative.removesuffix('.md')}, text), encoding='utf-8')
        admit_note(self.reader, path)
        return path

    def expect(self, query, citations, *, timeout=5):
        last = None;deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            last = self.reader.recall(query, scope='D:/catalog', mode='text', limit=30)['results']
            if {r['permalink'] for r in last} == set(citations):return last
            if self.errors:raise self.errors[0]
            time.sleep(.04)
        self.assertEqual({r['permalink'] for r in last}, set(citations), last)

    def test_real_note_notifications_create_replace_move_and_delete_reviewed_sources(self):
        self.start()
        source = self.note('refund.md', 'ORBIT refunds use a stable business key.')
        self.assertIn('stable business key', self.expect('ORBIT', ['main/refund'])[0]['excerpt'])
        self.note('refund.md', 'ORBIT refunds use a corrected reconciliation key.')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.expect('ORBIT', ['main/refund'])
            if 'corrected reconciliation key' in result[0]['excerpt']:break
            time.sleep(.04)
        self.assertIn('corrected reconciliation key', result[0]['excerpt'])
        renamed = self.vault / 'renamed.md';source.rename(renamed);admit_note(self.reader, renamed)
        self.expect('ORBIT', ['main/refund'])
        self.assertEqual([n['path'] for n in self.reader.notes()], ['renamed.md'])
        renamed.unlink()
        self.expect('ORBIT', [])
        # A fresh query must not resurrect an old citation after removal.
        self.assertEqual(self.reader.recall('reconciliation', scope='D:/catalog', mode='text')['results'], [])

    def test_moving_a_directory_into_and_out_of_the_vault_updates_all_sources(self):
        self.start()
        outside = self.home / 'incoming';outside.mkdir()
        for name in ('refund', 'shipping'):
            (outside / (name + '.md')).write_text(markdown({'scope': 'D:/catalog', 'permalink': 'main/' + name},
                                                         'ORBIT ' + name + ' keeps its reviewed original.'), encoding='utf-8')
        inside = self.vault / 'received';outside.rename(inside)
        for path in inside.iterdir():admit_note(self.reader, path)
        self.expect('ORBIT', ['main/refund', 'main/shipping'])
        inside.rename(self.home / 'removed')
        self.expect('ORBIT', [])

    def test_source_created_while_listener_offline_is_found_on_resume(self):
        self.start();self.stop()
        self.note('offline.md', 'ORBIT captures the approved offline change.')
        self.assertEqual(self.reader.recall('ORBIT', scope='D:/catalog', mode='text')['results'], [])
        (self.home / 'stop').unlink()
        self.start()
        self.assertIn('approved offline change', self.expect('ORBIT', ['main/offline'])[0]['excerpt'])

    def test_notifications_reach_warm_reader_while_listener_is_busy_and_buffer_overflows(self):
        self.config['catalog_notification_limit'] = 2
        self.start()
        entered = threading.Event();release = threading.Event()
        def occupied():
            entered.set();release.wait(10)
        with patch.object(self.service, 'process_one', side_effect=occupied):
            self.service.wake.set()
            if not entered.wait(5):self.fail('Business-owner interruption did not occur')
            try:
                for i in range(7):self.note('buffer-' + str(i) + '.md', 'ORBIT preserves source number ' + str(i) + '.')
                self.expect('ORBIT', ['main/buffer-' + str(i) for i in range(7)])
            finally:release.set()

    def test_periodic_reconciliation_recovers_a_notification_gap(self):
        self.config['reconcile_seconds'] = .1
        self.start()
        with patch.object(self.service, 'changed', return_value=None):
            self.note('gap.md', 'ORBIT original survives an event delivery gap.')
            self.assertIn('event delivery gap', self.expect('ORBIT', ['main/gap'])[0]['excerpt'])
