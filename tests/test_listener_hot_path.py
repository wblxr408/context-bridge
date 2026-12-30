"""Read the same public state and redacted output under sustained source writes."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import listener
import closure_progress
from capture_sanitizer import sanitize_capture
import test_listener_catalog as fixture


class HotPath(unittest.TestCase):
    setUp = fixture.ListenerCatalog.setUp
    stop = fixture.ListenerCatalog.stop

    def test_foreground_closure_tracking_skips_completed_history(self):
        store = listener.Store(self.home)
        self.addCleanup(store.db.close)
        db = store.db
        with db:
            db.executemany("INSERT INTO jobs(id,payload,state) VALUES(?, '{}','saved')",
                           ((str(i),) for i in range(4000)))
            db.execute("""INSERT INTO jobs(id,payload,state) VALUES
                         ('live','{"kind":"knowledge_review"}','queued')""")
        db.set_progress_handler(lambda: 1, 8000)
        try:
            closure_progress.track(store)
        except sqlite3.OperationalError as exc:
            self.fail(f'foreground tracking exceeded its query budget: {exc}')
        finally:
            db.set_progress_handler(None, 0)
        with db:
            db.execute("UPDATE jobs SET payload='{}',state='reviewed_reference' WHERE id='live'")
        progress = closure_progress.report(store, self.config, dict(next_minimum_capacity_at=0))
        self.assertEqual(progress['review']['completed'], 1)
        self.assertEqual(progress['capture']['completed'], 4000)

    def test_bursts_publish_latest_committed_cursor_without_rewriting_every_record(self):
        source = self.transcripts / 'active.jsonl'
        source.write_bytes(b'')
        service = listener.Service(self.home, self.config)
        self.addCleanup(service.store.db.close)
        published = []
        clock = 1000.
        steps = 0
        original = listener.atomic_json

        def save(path, value):
            original(path, value)
            if path.name == 'status.json':
                published.append(json.loads(path.read_text(encoding='utf-8')))

        def next_record(timeout):
            nonlocal clock, steps
            steps += 1
            if steps <= 7:
                clock += .04
                with source.open('ab') as f:
                    f.write(json.dumps(dict(type='event_msg', payload=dict(type='token_count',
                            info=dict(total=steps)))).encode()+b'\n')
                service.changed(source)
            elif steps == 8:
                clock += 2
            else:
                service.stop.set()

        with patch.object(listener, 'atomic_json', save), patch.object(service.wake, 'wait', next_record), \
             patch.object(listener, 'time', wraps=listener.time) as timer:
            timer.monotonic.side_effect = lambda: clock
            service.run()
        entries = published[-1]['source_streams']['entries']
        self.assertEqual(next(e['offset'] for e in entries if e['read_path']==str(source)), source.stat().st_size)
        self.assertLessEqual(len(published), 3)

    def test_visibility_echo_and_hidden_key_across_nested_capture(self):
        for hide in ('', '\u00ad', '\u200b', '\ufe00', '\U0001bca0', '\U000e0fff', '\x1b[31m'):
            with self.subTest(hide=repr(hide)):
                value = {'history': ['示例 演示 试验', 'echo sharedvalue', 'sk-'+hide+'a'*20],
                         'pass'+hide+'word': 'sharedvalue',
                         'log': 'abc\u2066def\0\n日本語'}
                result = sanitize_capture(value, 'memory').value
                self.assertEqual(result['history'], ['示例 演示 试验', 'echo [REDACTED]', '[REDACTED:api_key]'])
                self.assertEqual(result['log'], 'abcdef\n日本語')
                self.assertNotIn('sharedvalue', json.dumps(result))

    def test_unchanged_question_does_not_dominate_each_append_or_hide_later_secrets(self):
        import statistics
        import time
        store = listener.Store(self.home)
        self.addCleanup(store.db.close)

        def measure(n):
            path = self.transcripts / f'{n}.jsonl'
            message = 'Please explain the result. ' * n + 'echo SAMPLESECRET'
            def append(row):
                with path.open('a',encoding='utf8') as stream:
                    stream.write(json.dumps(row)+'\n')
                before = time.perf_counter()
                store.ingest(path,'codex')
                return time.perf_counter()-before

            append(dict(type='session_meta',payload=dict(id=f'task-{n}',cwd=str(self.home))))
            append(dict(type='response_item',payload=dict(type='message',role='user',content=message)))
            times = [append(dict(type='event_msg',payload=dict(type='token_count',info=dict(total=i))))
                     for i in range(8)]
            def persisted():
                return json.loads(store.db.execute('SELECT context FROM cursors WHERE path=?',(str(path),)).fetchone()[0])
            self.assertEqual(persisted()['user'],message)
            # Inject a sensitive value and its previously innocuous echo into
            # the same capture. Already scrubbed unrelated event bodies cannot
            # supply the original value to the cursor's separate scrubber.
            append(dict(type='event_msg',payload=dict(type='token_count',task_id='password=SAMPLESECRET')))
            context = persisted()
            self.assertNotIn('SAMPLESECRET', json.dumps(context))
            self.assertIn('echo [REDACTED]',context['user'])
            self.assertEqual(context['_file']['state'],'caught_up')
            return statistics.median(times[1:])

        short = measure(3)
        long = measure(1800)
        self.assertLess(long, max(.020,3*short), (short,long))
