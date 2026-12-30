"""A long transcript must not delay the Hook's compaction boundary decision."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from listener import Store
from native_event_stream import hook_generation, save_hook_windows, window_record


class HookGenerationCost(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cwd = str(self.home)
        self.source = self.home / 'chat.jsonl'
        self.session = 'long-chat'
        self.store = Store(self.home)
        self.db = self.store.db
        self.addCleanup(self.db.close)
        meta = dict(type='session_meta', payload=dict(id=self.session, cwd=self.cwd))
        self.source.write_text(json.dumps(meta) + '\n', encoding='utf8')
        self.store.ingest(self.source, 'codex')
        self.workspace = self.store.event_workspace(self.cwd)

    def events(self, name, *, client='codex', source=None, occurred=None, count=1):
        kind = 'context.compacted' if occurred is not None else 'tool.result'
        metadata = json.dumps(dict(source=dict(path=str(source or self.source)), observed_at=occurred))
        with self.db:
            self.db.executemany("""INSERT INTO normalized_events
                (event_id,workspace,client,native_session,role,event_type,metadata)
                VALUES(?,?,?,?,'lifecycle',?,?)""",
                ((name + str(i), self.workspace, client, self.session, kind, metadata) for i in range(count)))

    def start(self, client='codex'):
        record = window_record(client, dict(cwd=self.cwd, session_id=self.session,
                                            source='startup', transcript_path=str(self.source)))
        with self.db:
            save_hook_windows(self.db, [record])
        return ['native_window', record[4]]

    def generation(self, client='codex'):
        return hook_generation(self.db, client, self.cwd, self.session, str(self.source))

    def bounded_generation(self, expected):
        # Count SQLite VM work instead of imposing a device-dependent time limit.
        steps = 0
        def count():
            nonlocal steps
            steps += 100
            return 0
        self.db.set_progress_handler(count, 100)
        try:
            self.assertEqual(self.generation(), expected)
        finally:
            self.db.set_progress_handler(None, 0)
        self.assertLess(steps, 5000, 'Hook scanned ordinary events in the transcript')

    def test_live_window_ignores_old_and_unrelated_compactions(self):
        original = self.start()
        self.events('before', occurred=time.time()-60)
        self.events('other-client', client='claude', occurred=time.time()+1)
        self.events('other-log', source=self.home / 'different.jsonl', occurred=time.time()+1)
        self.events('tools', count=4096)
        self.bounded_generation(original)
        self.events('renewed', occurred=time.time()+1)
        self.assertEqual(self.generation(), 'renewed0')

    def test_caught_up_stream_uses_only_its_last_compaction(self):
        self.assertEqual(self.generation(), 0)
        self.events('compact', occurred=time.time())
        self.events('other-client', client='claude', occurred=time.time()+1)
        self.events('tools', count=4096)
        self.bounded_generation('compact0')
        with self.source.open('a', encoding='utf8') as stream:
            stream.write('pending')
        self.assertIsNone(self.generation())

    def test_legacy_database_and_other_clients_keep_their_own_generations(self):
        with self.db:
            self.db.execute('DROP INDEX normalized_codex_compactions')
        self.events('compact', occurred=time.time())
        self.assertEqual(self.generation(), 'compact0')
        codex = self.start()
        self.start('claude')
        self.events('renewed', client='claude', occurred=time.time()+1)
        self.assertEqual(self.generation('claude'), 'renewed0')
        self.assertEqual(self.generation(), codex)
