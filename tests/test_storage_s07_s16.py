"""Audit S07–S16. Scope, source recovery, queue boundaries and application I/O."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import closure_progress
import closure_queue
from deferred_writes import WriteQueue
from history_import import enqueue
from listener import Store
from memory_runtime import MemoryRuntime, ConflictError
from model_synthesis import reserve_call, settle_call
from native_event_stream import list_events, read_event_range


class Received:
    """SQLite -> application text and blob traffic. No statement or schema expectations."""
    def __init__(self):
        self.bytes = 0

    def __call__(self, cursor, values):
        self.bytes += sum(len(v.encode()) if isinstance(v, str) else len(v)
                          for v in values if isinstance(v, (str, bytes)))
        return sqlite3.Row(cursor, values)


class ReceiptQueue(WriteQueue):
    @contextmanager
    def connect(self):
        with super().connect() as db:
            if getattr(self, 'received', None):
                db.row_factory = self.received
            yield db


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, USERPROFILE=str(self.root), HOME=str(self.root),
                                     BASIC_MEMORY_CONFIG_DIR=str(self.root)))
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        (self.root / 'config.json').write_text(json.dumps(dict(vault=str(self.vault))), encoding='utf-8')
        self.store = Store(self.root)
        self.db = self.store.db
        self.addCleanup(self.db.close)
        self.limits = dict(max_tokens_per_day=1000000, max_calls_per_day=200, max_calls_per_hour=100)

    def item(self, revision, kind='document'):
        return dict(id='transport-' + revision, kind=kind, source=str(self.root / 'decision.md'),
                    workspace=str(self.root), event_key=revision, content='After a planned outage several '
                    'workers failed. The root cause was duplicate scheduling. We fixed the queue and verified '
                    'that offline replay now preserves the original record.')

    def deliver(self, revision):
        self.store.submit_deliveries([self.item(revision)])
        self.store.drain_deliveries()
        return self.db.execute('SELECT id FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()[0]

    def progress(self, after=0):
        return closure_progress.report(self.store, self.limits, dict(next_minimum_capacity_at=time.time()+after))

    def test_recent_stream_page_and_empty_queue_skip_completed_history(self):
        with self.db:
            self.db.executemany('INSERT INTO cursor_generations VALUES(?,?,?,?,?,?,?)',
                                ((str(i),'generation',i,'{}','origin','done',i) for i in range(4000)))
            self.db.executemany("INSERT INTO jobs(id,payload,state,created) VALUES(?, '{}','saved',?)",
                                ((str(i),i) for i in range(4000)))
        closure_queue.sweep(self.store)
        self.db.execute("INSERT OR REPLACE INTO meta VALUES('closure_ready_turn','3')")
        for operation in ('streams','ready'):
            with self.subTest(operation=operation):
                # Simulate a foreground caller cancelling long-running scans.
                self.db.set_progress_handler(lambda: 1, 8000)
                try:
                    if operation == 'streams':
                        page = self.store.stream_status(limit=3)
                        self.assertEqual([r['offset'] for r in page['entries']], [3999,3998,3997])
                        self.assertEqual(page['total_generations'], 4000)
                    else:
                        self.assertIsNone(closure_queue.choose(self.store,False,False))
                except sqlite3.OperationalError as error:
                    self.fail(f'{operation} exceeded the foreground budget: {error}')
                finally:
                    self.db.set_progress_handler(None, 0)

    def test_idle_progress_is_bounded_by_job_count_not_historical_transcript_bytes(self):
        # Report each job once, including previously finished jobs that were
        # never captured in a closure cycle. Reclassify edits by another writer.
        import statistics
        def sample():
            times = []
            for _ in range(4):
                start = time.process_time()
                result = self.progress()
                queue = self.store.queue_status()['jobs']
                times.append(time.process_time() - start)
                self.assertEqual(queue['pending'], 0)
                self.assertEqual(queue['entries'][0]['id'], '0')
                self.assertEqual(result['capture']['completed'], 1500)
                self.assertEqual(result['review']['completed'], 500)
            return statistics.median(times)
        def data(size):
            for i in range(2000):
                kind = 'knowledge_review' if i%4 == 0 else 'user'
                yield str(i), json.dumps(dict(kind=kind, body=str(i)+'x'*size)), 'reviewed_reference', i
        with self.db:
            self.db.executemany('INSERT INTO jobs(id,payload,state,created) VALUES(?,?,?,?)', data(16))
        small = sample()
        with sqlite3.connect(self.root/'state.sqlite') as writer:
            writer.executemany('UPDATE jobs SET payload=? WHERE id=?', ((p,i) for i,p,_,_ in data(16384)))
        writer.close()
        large = sample()
        self.assertLess(large, max(.03125, 4*small))
        with self.db:
            self.db.execute("UPDATE jobs SET payload='{}',state='queued' WHERE id='0'")
        self.assertEqual(self.progress()['capture']['pending'], 1)
        self.assertEqual(self.progress()['review']['completed'], 499)
        with self.db:
            self.db.execute("UPDATE jobs SET payload=?,state='saved' WHERE id='0'",
                            (json.dumps(dict(kind='knowledge_review')),))
        self.assertEqual(self.progress()['capture']['completed'], 1501)

    def test_s07_imports_allow_revision_bound_independent_review(self):
        docs = [self.item('revision-one'), self.item('revision-two', 'git')]
        self.store.submit_deliveries(docs)
        self.store.drain_deliveries()
        closure_queue.sweep(self.store)
        self.assertEqual(self.store.queue_status()['jobs']['states'], {'import_review_required': 2})
        current = self.store.import_sources(str(self.root))['entries']
        self.assertEqual({(r['revision'], r['content']) for r in current},
                         {(d['event_key'], d['content']) for d in docs})
        self.assertEqual(self.store.import_sources(str(self.vault))['entries'], [])
        ids = [r['id'] for r in current]
        with self.assertRaises(ValueError):
            self.store.review_imports(str(self.vault), ids, 'reference', 'independent review')
        self.store.review_imports(str(self.root), ids[:1], 'reference', 'verified by original owner')
        self.store.review_imports(str(self.root), ids[1:], 'rejected', 'later revision supersedes')
        self.assertEqual({r['state'] for r in self.store.import_sources(str(self.root))['entries']},
                         {'reviewed_reference', 'review_rejected'})
        self.assertTrue(self.progress()['all_backlog_complete'])

    def test_s08_forget_preserves_human_replacement_and_removes_owned_sources(self):
        runtime = MemoryRuntime(self.vault, self.root/'state.sqlite', use_models=False)
        self.addCleanup(runtime.close)
        claim = dict(subject='Customer', predicate='Mode', value='B', quote='B', source='user')
        result = runtime.retain('held', [claim], {'user': 'B'})
        runtime.retain('owned', [claim], {'user': 'B'})
        path = Path(result['source'])
        path.write_text('---\ntitle: Manual\ntype: note\n---\nNew work', encoding='utf-8')
        runtime.catalog_changed(path)
        with self.assertRaises(ConflictError):
            runtime.forget_event('held')
        runtime.forget_event('owned')
        runtime.forget_event('owned')
        self.assertEqual([n['title'] for n in runtime.notes()], ['Manual'])

    def test_s09_revision_conflict_waits_for_resolution_instead_of_retries(self):
        self.deliver('a')
        incoming = dict(self.item('a'), id='conflict', content='different incoming evidence')
        self.store.submit_deliveries([incoming])
        first = self.store.drain_deliveries()
        self.assertEqual(first['entries'][0]['outcome'], 'needs_review')
        self.assertEqual(self.store.drain_deliveries(now=time.time()+7200)['entries'], [])
        self.assertEqual(self.store.drain_deliveries(ids=['conflict'])['entries'][0]['outcome'], 'needs_review')
        self.assertFalse(self.progress()['all_backlog_complete'])
        self.store.resolve_deliveries(['conflict'], 'source owner withdrew changed revision')
        self.assertEqual(self.store.queue_status()['deliveries']['states'], {'cancelled': 1, 'delivered': 1})
        self.assertEqual(self.store.queue_status()['jobs']['total'], 1)

    def test_s10_closure_accounts_for_inbox_delayed_writes_and_historical_failures(self):
        self.store.submit_deliveries([self.item('queued')])
        self.assertFalse(self.progress()['all_backlog_complete'])
        self.store.drain_deliveries()
        with self.db:self.db.execute("UPDATE jobs SET state='verification_failed'")
        self.assertEqual(self.progress()['capture']['attention'], 1)
        self.store.cancel_jobs([self.store.queue_status()['jobs']['entries'][0]['id']], 'resolved')
        queue = WriteQueue(self.root)
        receipt = queue.enqueue(dict(params=dict(name='bm_write', arguments=dict(title='A', content='v'))))
        self.assertFalse(self.progress()['all_backlog_complete'])
        queue.update(receipt['write_id'], state='saved')
        self.assertTrue(self.progress()['all_backlog_complete'])

    def test_s11_budget_evidence_belongs_to_one_period_and_the_blocked_jobs(self):
        a = self.deliver('a')
        with self.db:self.db.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(dict(kind='codex')), a))
        reserve_call(self.db, self.limits, owner='unrelated')
        self.progress(600)
        b = self.deliver('b')
        closure_progress.track(self.store)
        def complete(jid):
            call = reserve_call(self.db, self.limits, owner=json.dumps([jid]))
            settle_call(self.db, call, usage=dict(input_tokens=400, output_tokens=70))
            with self.db:self.db.execute("UPDATE jobs SET state='saved' WHERE id=?", (jid,))
        complete(b)
        self.assertFalse(self.progress()['budget_recovery']['actual_recovery_observed'])
        complete(a)
        self.assertTrue(self.progress()['budget_recovery']['actual_recovery_observed'])
        c = self.deliver('c')
        with self.db:self.db.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(dict(kind='codex')), c))
        self.assertFalse(self.progress(300)['budget_recovery']['actual_recovery_observed'])

    def test_s12_large_import_reads_bound_rows_once_and_detects_shorter_replay(self):
        text = ('Application decision and subsequent trial. ' * 200)[:7000] * 16
        received = Received()
        self.db.row_factory = received
        def submit(body):
            return enqueue(self.store, str(self.root/'decision.md'), str(self.root), 'revision', body, None, 'document')
        self.assertEqual(submit(text), 16)
        self.assertLess(received.bytes, len(text) * 3)
        self.assertEqual(submit(text), 0)
        with self.assertRaises(ValueError):submit(text[:7000])
        self.assertEqual(self.store.queue_status()['jobs']['total'], 16)

    def test_s13_all_future_writes_do_not_consult_the_project_registry(self):
        q = WriteQueue(self.root)
        def write(title):
            return q.enqueue(dict(params=dict(name='bm_write', arguments=dict(title=title, content='record'))))
        deferred = write('A')
        q.update(deferred['write_id'], available=time.time()+600)
        with patch('project_identity.target_aliases', return_value={}) as targets:
            self.assertIsNone(q.due())
            targets.assert_not_called()
        write('A')
        available = write('B')
        self.assertEqual(q.due()['id'], available['write_id'])

    def test_s14_small_ranges_scale_with_requested_bytes_and_obey_the_session(self):
        data = 'x' * 8192 + '文' * 18000
        stream = self.root/'events.jsonl'
        rows = [dict(type='session_meta', payload=dict(id='s1', cwd=str(self.root))),
                dict(type='response_item', payload=dict(type='function_call_output', call_id='call', output=data))]
        stream.write_text(''.join(json.dumps(r)+'\n' for r in rows), encoding='utf-8')
        self.store.ingest(stream, 'codex')
        args = (self.db, str(self.root), 'codex', 's1')
        event = list_events(*args, role='tool')['entries'][0]['id']
        whole = read_event_range(*args, event, limit_bytes=100000)
        expected = whole['content'].encode()
        received = Received()
        self.db.row_factory = received
        import base64
        for start in (0, 2048, 9999, len(expected)-1024):
            page = read_event_range(*args, event, start=start, end=start+1024)
            body = page['content'].encode() if page['encoding']=='utf-8' else base64.b64decode(page['content'])
            self.assertEqual(body, expected[start:start+1024])
        self.assertLess(received.bytes, len(expected))
        with self.assertRaises(ValueError):
            read_event_range(self.db, str(self.root), 'codex', 's2', event, start=0, end=10)

    def test_s13_alias_ordering_skips_large_deferred_bodies(self):
        registry=sqlite3.connect(self.root/'memory.db')
        self.addCleanup(registry.close)
        with registry:
            registry.executescript('CREATE TABLE project(id,path,name,external_id,is_active);'
                                   'CREATE TABLE entity(project_id,title,file_path,permalink,external_id);')
            registry.execute("INSERT INTO project VALUES(1,?,'one','alias',1)",(str(self.vault),))
            registry.execute("INSERT INTO entity VALUES(1,'Invoice','work/refund.md','main/work/refund','item1')")
        queue=ReceiptQueue(self.root)
        def edit(identifier,text):
            return queue.enqueue(dict(params=dict(name='bm_edit',
                arguments=dict(identifier=identifier,project='one',command='append',content=text))))
        pending=edit('Invoice','x'*65536)
        queue.update(pending['write_id'],available=time.time()+600)
        edit('main/work/refund','y'*65536)
        available=edit('Other','b')
        queue.received=Received()
        self.assertEqual(queue.due()['id'],available['write_id'])
        self.assertLess(queue.received.bytes,8192)

    def test_s15_selected_drain_respects_limit_and_returns_continuation(self):
        items = [self.item(i) for i in ('a','b','c')]
        ids = [item['id'] for item in items]
        self.store.submit_deliveries(items)
        first = self.store.drain_deliveries(ids=[ids[0], *ids], limit=1)
        self.assertEqual(first['remaining'], 2)
        self.assertEqual(first['remaining_ids'], ids[1:])
        self.assertEqual(self.store.drain_deliveries(ids=first['remaining_ids'])['remaining'], 0)
        self.assertEqual(self.store.queue_status()['jobs']['total'], 3)

    def test_s16_receipt_io_is_independent_of_original_size(self):
        q = ReceiptQueue(self.root)
        for i, state in enumerate(('queued','failed','saved')):
            item = q.enqueue(dict(params=dict(name='bm_write', arguments=dict(title=str(i), content='x'*65536))))
            q.update(item['write_id'], state=state, result=json.dumps(dict(seq=i)))
        q.compact(older_than=time.time()+1)
        q.received = Received()
        recent = q.status()['writes']
        self.assertEqual({r['receipt']['seq'] for r in recent}, {0,1,2})
        for row in recent:
            self.assertEqual(q.status(row['write_id']), row)
        self.assertLess(q.received.bytes, 16384)
