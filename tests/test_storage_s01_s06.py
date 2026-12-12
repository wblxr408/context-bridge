"""Audit S01–S06. Native input, cancellation and publication in one temporary store."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import capture_batches
import closure_queue
import listener
from memory_runtime import MemoryRuntime
from task_experience import closed_cases


class Capture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.enterContext(patch.dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.home)))
        self.root = self.home / 'logs'
        self.root.mkdir()
        vault = self.home / 'vault'
        vault.mkdir()
        self.file = self.root / 'session.jsonl'
        self.svc = object.__new__(listener.Service)
        self.svc.home = self.home
        self.svc.events, self.svc.moves = set(), []
        self.svc.lock, self.svc.wake = threading.Lock(), threading.Event()
        self.svc.catalog, self.svc.catalog_gap = None, False
        self.svc.config = dict(vault=str(vault), model='offline', max_calls_per_hour=100,
            max_calls_per_day=500, max_tokens_per_day=1000000,
            sources=[dict(kind='codex', path=str(self.root))])
        self.store = self.svc.store = listener.Store(self.home)
        self.other = listener.Store(self.home)
        self.db = self.store.db
        self.addCleanup(self.other.db.close)
        self.addCleanup(self.db.close)
        self.svc.memory = MemoryRuntime(vault, self.home / 'state.sqlite', use_models=False)
        self.addCleanup(self.svc.memory.close)
        self.user = 'From now on please respond in Chinese for all our project updates.'
        self.session = dict(type='session_meta', payload=dict(id='session', cwd=str(self.home)))
        self.prompt = dict(type='response_item', payload=dict(type='message', role='user', content=self.user))
        self.enterContext(patch.object(listener, 'verify_files', side_effect=AssertionError('offline')))
        self.judge = self.enterContext(patch.object(listener, 'judge', side_effect=AssertionError('offline')))

    def append(self, *records):
        with self.file.open('a', encoding='utf-8') as f:
            for record in records:
                f.write(json.dumps(record) + '\n')

    def turn(self, key):
        return dict(type='turn_context', payload=dict(turn_id=key, cwd=str(self.home)))

    def end(self, key):
        return dict(type='event_msg', payload=dict(type='task_complete', turn_id=key,
                                                    last_agent_message='Acknowledged.'))

    def entries(self):
        return self.store.queue_status()['jobs']['entries']

    def test_s01_cancel_before_save_prevents_publication(self):
        self.append(self.session, self.turn('a'), self.prompt, self.end('a'))
        self.store.ingest(self.file, 'codex')
        closure_queue.sweep(self.store)
        job = self.entries()[0]
        replies = []
        validate = listener.validate_notes
        def after_validation(*args):
            value = validate(*args)
            replies.append(self.other.cancel_jobs([job['id']], 'withdrawn')['entries'][0]['status'])
            return value
        with patch.object(listener, 'validate_notes', after_validation):
            self.svc.process_one()
        self.assertEqual(replies, ['cancelled'])
        self.assertEqual(self.entries()[0]['state'], 'cancelled')
        self.assertEqual(self.svc.memory.notes(), [])

    def test_s01_late_index_failure_does_not_revive_a_cancelled_job(self):
        self.append(self.session, self.turn('a'), self.prompt, self.end('a'))
        self.store.ingest(self.file, 'codex')
        self.svc.process_one()
        job = self.entries()[0]
        self.assertEqual(job['state'], 'awaiting_index')
        with self.db:
            self.db.execute('UPDATE jobs SET available=0')
        def cancelled(*args):
            self.other.cancel_jobs([job['id']], 'withdrawn')
            raise TimeoutError()
        with patch.object(listener, 'verify_files', cancelled):
            self.svc.process_one()
        self.assertEqual(self.entries()[0]['state'], 'cancelled')
        self.assertFalse(self.store.queue_status()['shared_backpressure']['index']['active'])

    def test_s02_prune_cancelled_before_dispatch_and_reservation(self):
        self.append(self.session, self.turn('a'), self.prompt, self.end('a'),
                    self.turn('b'), self.prompt, self.end('b'))
        self.store.ingest(self.file, 'codex')
        members = []
        for row in self.db.execute('SELECT * FROM jobs ORDER BY created'):
            payload = json.loads(row['payload'])
            members.append(dict(id=row['id'], event=payload, _payload=payload, existing_notes=[]))
        batch = capture_batches.freeze(self.svc, members, 30000)
        self.other.cancel_jobs([members[0]['id']], 'withdrawn')
        requests = []
        def receive(config, home, request, *args, **kwargs):
            requests.append([e['id'] for e in request['batch']])
            return dict(events=[]), dict(input_tokens=20, output_tokens=5)
        self.judge.side_effect = receive
        capture_batches.execute(self.svc, batch)
        self.assertEqual(requests, [[members[1]['id']]])
        owners = [json.loads(r[0]) for r in self.db.execute('SELECT owner FROM memory_call_ledger')]
        self.assertEqual(owners, requests)
        self.assertEqual(self.entries()[0]['state'], 'cancelled')

    def test_s03_an_autonomous_turn_cannot_repeat_a_user_declaration(self):
        self.append(self.session, self.turn('a'), self.prompt, self.end('a'),
                    self.turn('b'), self.end('b'), self.turn('c'), self.prompt, self.end('c'))
        self.store.ingest(self.file, 'codex')
        result = closure_queue.sweep(self.store)
        self.assertEqual(result['outcomes'].get('ready_to_save'), 2)
        payloads = {p['marker']: p for p in (json.loads(r[0]) for r in self.db.execute('SELECT payload FROM jobs'))}
        self.assertFalse(payloads['b'].get('user'))
        self.assertFalse(payloads['b'].get('_raw_user_event'))
        self.assertTrue(payloads['b']['final'])

    def test_s04_late_claude_result_completes_the_single_turn_once(self):
        common = dict(sessionId='claude1', task_id='a', cwd=str(self.home))
        self.append(dict(common, type='user', uuid='u', message=dict(content=self.user)),
                    dict(common, type='assistant', uuid='reply', message=dict(id='m1',
                         content=[dict(type='text', text='Acknowledged.')], stop_reason='end_turn')))
        self.store.ingest(self.file, 'claude')
        self.svc.process_one()
        self.append(dict(common, type='result', uuid='r', result='Acknowledged.', subtype='success'))
        self.store.ingest(self.file, 'claude')
        self.store.backfill(self.file, 'claude')
        self.svc.process_one()
        cases = list(closed_cases(self.db))
        self.assertEqual([(c['outcome'], len(c['turns'])) for c in cases], [('success', 2)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM memory_events').fetchone()[0], 1)
        self.assertEqual(len(self.entries()), 1)

    def test_s05_two_rotations_preserve_the_tail_and_the_successor(self):
        self.append(self.session, self.turn('a'), self.prompt)
        original = self.file
        self.store.ingest(original, 'codex')
        for suffix in ('.1', '.2'):
            target = self.root / (original.name + suffix)
            self.file.rename(target)
            self.svc.moved(str(self.file), str(target))
            self.svc.flush_events()
            self.file = target
        self.append(self.end('a'))
        self.svc.changed(str(self.file))
        self.svc.flush_events()
        self.file = original
        self.append(self.session, self.turn('b'), self.prompt, self.end('b'))
        self.svc.discover()
        self.svc.discover()
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.store.stream_status()['incidents'], [])

    def test_s06_final_answer_is_available_to_both_consumers(self):
        self.append(self.session, self.turn('a'), self.prompt,
                    dict(type='response_item', payload=dict(type='message', role='assistant',
                         id='m1', phase='final_answer', content='Acknowledged.')),
                    dict(type='event_msg', payload=dict(type='task_complete', turn_id='a')))
        self.store.ingest(self.file, 'codex')
        self.store.backfill(self.file, 'codex')
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(closure_queue.sweep(self.store)['outcomes']['ready_to_save'], 1)

    def test_s05_multiple_moves_in_the_same_notification_batch(self):
        self.append(self.session, self.turn('a'), self.prompt)
        self.store.ingest(self.file, 'codex')
        for name in ('session.1','session.2'):
            target=self.root / name
            self.file.rename(target)
            self.svc.moved(str(self.file),str(target))
            self.file=target
        self.append(self.end('a'))
        self.svc.flush_events()
        self.assertEqual(len(self.entries()), 1)

    def test_s04_missing_workspace_still_binds_the_result_to_its_message(self):
        shared=dict(sessionId='claude2', task_id='task-b')
        self.append(dict(shared, type='user', uuid='u', message=dict(content=self.user)),
                    dict(shared, type='assistant', uuid='reply', message=dict(id='m1',
                         content='Hello', stop_reason='end_turn')),
                    dict(shared, type='result', uuid='r', result='Details at completion', subtype='success'))
        self.store.ingest(self.file,'claude')
        self.assertEqual(len(self.entries()),1)
        self.assertEqual(self.db.execute("SELECT json_extract(payload,'$.task_case.outcome') FROM jobs").fetchone()[0], 'success')

    def test_s03_upgrade_from_cursor_before_terminal_clearing(self):
        self.append(self.session, self.turn('a'), self.prompt, self.end('a'))
        self.store.ingest(self.file, 'codex')
        row=self.db.execute('SELECT context FROM cursors').fetchone()
        prior=json.loads(row[0])
        prior.update(user=self.user,turn_id='a',_raw_user_event='stale')
        with self.db:self.db.execute('UPDATE cursors SET context=?',(json.dumps(prior),))
        self.append(self.end('b'))
        self.store.ingest(self.file, 'codex')
        self.assertEqual(closure_queue.sweep(self.store)['outcomes']['ready_to_save'],1)
