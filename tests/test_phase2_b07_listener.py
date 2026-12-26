"""Listener reliability at the SQLite, watcher, native readback and CLI boundaries."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_listener_convergence as source
import listener
from memory_integration import mcp_result
from memory_runtime import MemoryRuntime, markdown
import note_catalog
import stream_cursor


class ListenerReliability(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vault = self.home / 'vault'
        self.vault.mkdir()
        self.enterContext(patch.dict(os.environ, ENGINEERING_MEMORY_HOME=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home), BASIC_MEMORY_HOME=str(self.vault)))
        self.config = dict(vault=str(self.vault), sources=[], memory_models=False, reconcile_seconds=3600,
                           model='offline', max_calls_per_day=10, max_calls_per_hour=10,
                           max_tokens_per_day=100000, reserve_tokens_per_call=12000)
        self.service = listener.Service(self.home, self.config)
        self.db = self.service.store.db
        self.addCleanup(self.db.close)
        self.addCleanup(self.service.memory.close)

    def populate(self, size):
        for i in range(size):
            meta = dict(title=f'Note {i}', permalink=f'main/note-{i}',
                        type='checkpoint' if i % 2 == 0 else 'decision')
            (self.vault / f'note-{i}.md').write_text(markdown(meta, f'Original text {i}'), encoding='utf-8')
        self.service.memory.catalog_reconcile()

    def summary(self):
        row = self.db.execute("SELECT value FROM meta WHERE key='idle_precompute_summary'").fetchone()
        return json.loads(row[0]) if row else None

    def test_writer_cannot_consume_idle_budget_or_replace_summary(self):
        self.populate(2)
        with self.db:
            self.db.execute("""INSERT INTO meta VALUES('idle_precompute_summary','{"previous":true}')""")
        locked = threading.Event()

        def writer():
            with closing(sqlite3.connect(self.home / 'state.sqlite')) as db, db:
                db.execute('BEGIN IMMEDIATE')
                locked.set()
                time.sleep(.350)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(locked.wait(2))
            start = time.monotonic()
            result = self.service.run_idle_precompute(max_seconds=.05)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, .120, result)
            self.assertLess(result['elapsed_ms'], 50, result)
            self.assertFalse(result['ran'])
            self.assertIn(result['skipped_reason'], ('budget_exceeded', 'db_contended'))
            self.assertEqual(self.service.run_idle_precompute()['skipped_reason'], 'backoff')
            second = self.service.run_idle_precompute(max_seconds=.05, force=True)
            self.assertFalse(second['ran'])
            self.assertGreater(second['retry_after_seconds'], result['retry_after_seconds'])
            self.assertEqual(self.summary(), {'previous': True})
        finally:
            thread.join()
        self.assertTrue(self.service.run_idle_precompute(force=True)['ran'])
        self.assertTrue(self.service.run_idle_precompute()['ran'])

    def test_full_idle_pass_publishes_all_pages_and_updates_search(self):
        self.populate(135)
        result = self.service.run_idle_precompute(max_seconds=5)
        self.assertTrue(result['ran'], result)
        self.assertTrue(result['fts_optimized'])
        self.assertEqual((result['notes'], result['warmed_checkpoints']), (135, 68))
        summary = self.summary()
        self.assertEqual((summary['notes'], summary['checkpoints']), (135, 68))
        self.assertEqual(summary['catalog_revision'], self.service.memory.catalog.revision())
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_catalog_index_pending').fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM memory_catalog_fts WHERE original MATCH 'original'").fetchone()[0], 135)

    def test_budget_expiring_while_tokenizing_stops_before_next_page(self):
        self.populate(135)
        catalog = self.service.memory.catalog
        tokenizer = catalog.tokenizer
        clock = SimpleNamespace(now=10., time=time.time)
        clock.monotonic = lambda: clock.now
        calls = []

        def expensive(text):
            calls.append(text)
            clock.now += .1
            return tokenizer(text)

        with patch.object(listener, 'time', clock), patch.object(catalog, 'tokenizer', expensive):
            result = self.service.run_idle_precompute(max_seconds=.05)
        self.assertFalse(result['ran'], result)
        self.assertEqual(result['skipped_reason'], 'budget_exceeded')
        self.assertLess(len(calls), 135)
        self.assertIsNone(self.summary())
        self.assertTrue(self.service.run_idle_precompute(force=True, max_seconds=5)['ran'])
        self.assertEqual(self.summary()['notes'], 135)

    def test_expiry_during_summary_keeps_last_complete_revision(self):
        self.populate(80)
        self.assertTrue(self.service.run_idle_precompute(max_seconds=5)['ran'])
        previous = self.summary()
        clock = SimpleNamespace(now=time.monotonic(), time=time.time)
        clock.monotonic = lambda: clock.now
        seen = []

        def decode(raw):
            value = json.loads(raw)
            seen.append(value['path'])
            if len(seen) == 33:
                clock.now += .1
            return value

        with patch.object(listener, 'time', clock), patch.object(note_catalog, 'json', SimpleNamespace(loads=decode)):
            result = self.service.run_idle_precompute(max_seconds=.05)
        self.assertEqual(result['skipped_reason'], 'budget_exceeded')
        self.assertFalse(result['ran'])
        self.assertLess(len(seen), 80)
        self.assertEqual(self.summary(), previous)

    def test_foreground_index_failure_rolls_back_all_pages(self):
        self.populate(135)
        catalog = self.service.memory.catalog
        tokenizer = catalog.tokenizer
        calls = 0
        def interrupted(text):
            nonlocal calls
            calls += 1
            if calls == 130:
                raise RuntimeError('tokenization failed')
            return tokenizer(text)

        with patch.object(catalog, 'tokenizer', interrupted), self.assertRaises(RuntimeError):
            catalog._index_pending()
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_catalog_index_pending').fetchone()[0], 135)
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_catalog_fts').fetchone()[0], 0)
        catalog._index_pending()
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_catalog_fts').fetchone()[0], 135)

    def test_delivery_inbox_preempts_idle_work(self):
        self.submit('first')
        self.assertEqual(self.service.run_idle_precompute()['skipped_reason'], 'queue_not_idle')
        self.assertIsNone(self.summary())

    def submit(self, identity):
        self.service.store.submit_deliveries([dict(id=identity, kind='native_hook', workspace=str(self.home),
            client='codex', native_session=identity, hook_event='Stop', source_event=identity)])

    def test_stalled_governance_cannot_delay_first_pass_or_next_delivery(self):
        self.enterContext(patch.dict(sys.modules, {
            'watchdog.observers': SimpleNamespace(Observer=lambda: Mock(emitters=[])),
            'watchdog.events': SimpleNamespace(FileSystemEventHandler=object)}))
        self.enterContext(patch('adapter_reconcile.reconcile', return_value={}))
        self.config['governance_timeout_seconds'] = .05
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        order = []
        audit = self.home / 'knowledge-governance.json'
        audit.write_text('{"previous":true}', encoding='utf-8')

        def stalled(runtime, *, refresh):
            if refresh:
                order.append('audit')
                started.set()
                release.wait(1)
                finished.set()
            return {'late': True}

        process = self.service.process_one

        def complete_pass():
            process()
            order.append('queue')
            if order.count('queue') == 1:
                self.submit('second')
            else:
                self.service.stop.set()

        def wait(timeout):
            if 'queue' in order:
                started.wait(.3)
                # Allow the audit deadline to elapse while the queue is awake.
                time.sleep(.075)

        self.submit('first')
        try:
            with patch.object(MemoryRuntime, 'governance', stalled), patch.object(self.service, 'process_one', complete_pass), \
                    patch.object(self.service.wake, 'wait', wait):
                start = time.monotonic()
                self.service.run()
                elapsed = time.monotonic() - start
            self.assertLess(elapsed, .75, order)
            self.assertEqual(order, ['queue', 'audit', 'queue'])
            self.assertEqual(dict(self.db.execute('SELECT id,state FROM delivery_inbox')),
                             {'first': 'delivered', 'second': 'delivered'})
        finally:
            release.set()
            finished.wait(1)
        self.assertEqual(json.loads(audit.read_text(encoding='utf-8')), {'previous': True})

    def test_governance_publishes_a_complete_audit_from_the_reconciled_catalog(self):
        self.populate(2)
        self.service.catalog = self.service.memory
        self.service.catalog._catalog_events = True
        self.service._schedule_governance()
        self.service._governance_worker.join(3)
        audit = json.loads((self.home / 'knowledge-governance.json').read_text(encoding='utf-8'))
        self.assertEqual({r['path'] for r in audit['records']}, {'note-0.md', 'note-1.md'})

    def test_expired_governance_cannot_publish_after_the_deadline_while_running(self):
        self.service.catalog = self.service.memory
        self.config['governance_timeout_seconds'] = .05
        audit = self.home / 'knowledge-governance.json'
        audit.write_text('{"previous":true}', encoding='utf-8')
        with patch.object(MemoryRuntime, 'governance', side_effect=lambda **kw: time.sleep(.1) or {'late': True}):
            self.service._schedule_governance()
            self.service._governance_worker.join(1)
        self.assertEqual(json.loads(audit.read_text(encoding='utf-8')), {'previous': True})

    def test_append_during_last_record_at_deadline_drains_without_another_event(self):
        path = self.home / 'turns.jsonl'
        def record(n):
            return (json.dumps(dict(type='event_msg', payload=dict(type='token_count',
                    info=dict(total_token_usage=dict(input_tokens=n))))) + '\n').encode()
        path.write_bytes(record(1))
        clock = SimpleNamespace(now=1., time=time.time)
        clock.monotonic = lambda: clock.now
        ingest = self.service.store._ingest_record
        def append(*args):
            value = ingest(*args)
            with path.open('ab') as stream:
                stream.write(record(2))
            clock.now += .3
            return value
        with patch.object(stream_cursor, 'time', clock), patch.object(self.service.store, '_ingest_record', append):
            self.service.store.ingest(path, 'codex')
        self.assertEqual(self.service.store.stream_status()['entries'][0]['state'], 'batch_budget_pending')
        self.service._continue_stream()
        self.service._continue_stream()
        entry = self.service.store.stream_status()['entries'][0]
        self.assertEqual((entry['offset'], entry['state']), (path.stat().st_size, 'caught_up'))
        self.assertEqual(self.db.execute("SELECT count(*) FROM normalized_events WHERE event_type='usage.reported'").fetchone()[0], 2)
        self.assertFalse(self.service._pending_streams)

    def test_rejected_reconciliation_propagates_through_direct_and_forwarded_cli(self):
        script = source.ROOT / 'app' / 'listener.py'
        launcher = self.home / 'old launcher.py'
        shutil.copyfile(script, launcher)
        receipt = dict(batch_id='missing', operation_id='wrong', result={}, usage={}, evidence='unknown')
        for program in (script, launcher):
            with self.subTest(program=program):
                result = subprocess.run([sys.executable, '-X', 'utf8', str(program), 'batch-reconcile',
                                         '--home', str(self.home)], input=json.dumps(receipt),
                    capture_output=True, text=True, encoding='utf-8', timeout=20,
                    env=dict(os.environ, ENGINEERING_MEMORY_HOME=str(source.ROOT)))
                self.assertEqual(json.loads(result.stdout), {'error': 'capture_operation_rejected'}, result.stderr)
                self.assertEqual(result.returncode, 1, result.stderr)


class NativeReadback(unittest.TestCase):
    turn = source.ListenerConvergence.turn

    def setUp(self):
        source.ListenerConvergence.setUp(self)
        self.enterContext(patch.dict(os.environ, BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        path = self.turn('language', '以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。',
                         '已记录完整声明中的适用范围。')
        self.assertEqual(self.service.store.ingest(path, 'codex'), 1)
        self.now += 31
        self.published_at = self.now
        self.service.process_one()
        self.assertEqual(self.job()['state'], 'awaiting_index')
        self.now += 11

    def job(self):
        return dict(self.service.store.db.execute('SELECT * FROM jobs').fetchone())

    def test_visibility_delay_retries_read_only_then_confirms_the_saved_capture(self):
        job = self.job()
        file, = json.loads(job['files'])
        response = {'result': mcp_result(dict(permalink=file['permalink'], content=file['expected_body'],
                                              frontmatter={'source_event': job['id']}))}
        missing = {'result': {'isError': True, 'content': [{'type': 'text', 'text': 'NOT_FOUND: not indexed'}]}}
        with patch('resource_client.rpc', side_effect=[missing, missing, response]) as rpc:
            start = time.monotonic()
            self.service.process_one()
            elapsed = time.monotonic() - start
        self.assertEqual(self.job()['state'], 'saved', self.job()['error'])
        self.assertLess(job['available'] - self.published_at, 1)
        self.assertLess(elapsed, 1)
        self.assertGreaterEqual(elapsed, .1)
        self.assertEqual([c.args[1]['params']['name'] for c in rpc.call_args_list], ['bm_read'] * 3)
        self.assertFalse(self.service.store.queue_status()['shared_backpressure']['index']['active'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.job()['files'], job['files'])

    def test_persistent_miss_has_a_finite_burst_then_job_local_exponential_backoff(self):
        with patch('resource_client.rpc', return_value={'error': {'code': 'NOT_FOUND'}}) as rpc:
            self.service.process_one()
            self.assertEqual(rpc.call_count, 4)
            job = self.job()
            self.assertEqual((job['state'], job['attempts']), ('awaiting_index', 1))
            self.assertFalse(self.service.store.queue_status()['shared_backpressure']['index']['active'])
            initial_delay = job['available'] - self.now
            self.assertGreaterEqual(initial_delay, 60)
            for multiple in (2, 4):
                self.now = self.job()['available'] + 1
                self.service.process_one()
                self.assertAlmostEqual(self.job()['available'] - self.now, multiple * initial_delay, delta=1)
            self.assertEqual(rpc.call_count, 6)

    def test_content_mismatch_never_uses_visibility_retries(self):
        file, = json.loads(self.job()['files'])
        wrong = {'result': mcp_result(dict(permalink=file['permalink'], content='some other body'))}
        with patch('resource_client.rpc', return_value=wrong) as rpc:
            self.service.process_one()
        self.assertEqual(rpc.call_count, 1)
        self.assertNotEqual(self.job()['state'], 'saved')
        self.assertIn('does not match', self.job()['error'])
        self.assertFalse(self.service.store.queue_status()['shared_backpressure']['index']['active'])

    def test_cold_native_watcher_gets_another_queue_turn_after_its_debounce(self):
        self.service.observer = Mock()
        job = self.job()
        file, = json.loads(job['files'])
        visible = {'result': mcp_result(dict(permalink=file['permalink'], content=file['expected_body'],
                                             frontmatter={'source_event': job['id']}))}
        missing = {'error': {'message': 'NOT_FOUND'}}
        with patch('resource_client.rpc', side_effect=[missing] * 4 + [visible]) as rpc:
            self.service.process_one()
            self.assertEqual(self.job()['state'], 'awaiting_index')
            self.assertEqual(self.job()['available'] - self.now, 1)
            self.assertFalse(self.service.store.queue_status()['shared_backpressure']['index']['active'])
            self.now += 1
            self.service.process_one()
        self.assertEqual(self.job()['state'], 'saved')
        self.assertEqual(rpc.call_count, 5)
        self.assertEqual(self.calls, [])

    def test_cold_watcher_visibility_delays_do_not_inflate_the_long_retry_window(self):
        self.service.observer = Mock()
        with patch('resource_client.rpc', return_value={'error': {'code': 'NOT_FOUND'}}) as rpc:
            for delay in (1, 2, 4, 300, 600):
                self.service.process_one()
                job = self.job()
                self.assertEqual(job['state'], 'awaiting_index')
                self.assertEqual(job['available'] - self.now, delay)
                self.now = job['available']
        self.assertEqual(rpc.call_count, 8)
        self.assertFalse(self.service.store.queue_status()['shared_backpressure']['index']['active'])
