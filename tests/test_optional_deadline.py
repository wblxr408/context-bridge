"""Foreground optional delivery stays bounded across the owner and receipt database."""
import concurrent.futures
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from admission_fixture import admit_note
from memory_runtime import MemoryRuntime, markdown


class SlowModel:
    embedding_name = 'deadline-example'
    reranker_name = 'deadline-example'

    def embed(self, texts):
        if texts == ['missed transaction']:
            with closing(sqlite3.connect(Path(os.environ['ENGINEERING_MEMORY_HOME']) / 'model.sqlite')) as db, db:
                db.execute("INSERT INTO calls VALUES ('entered')")
            time.sleep(3)
            with closing(sqlite3.connect(Path(os.environ['ENGINEERING_MEMORY_HOME']) / 'model.sqlite')) as db, db:
                db.execute("INSERT INTO calls VALUES ('completed')")
        return [[1., 0.] for text in texts]

    def rerank(self, query, texts):
        return [1.] * len(texts)


def serve():
    from mcp_proxy import Adapter
    from resource_limits import join_worker_budget
    sys.stdin.buffer.readline()
    join_worker_budget()
    home = Path(os.environ['ENGINEERING_MEMORY_HOME'])
    config = json.loads((home / 'config.json').read_text(encoding='utf-8'))
    # A detached hook no longer needs the native MCP handshake. Model actual
    # worker cold-start delay independently from a stalled discovery call.
    time.sleep(config.get('cold_delay', 0))
    memory = MemoryRuntime(config['vault'], home / 'state.sqlite', model_backend=SlowModel())
    adapter = Adapter(memory, config, home)
    for line in sys.stdin.buffer:
        msg = json.loads(line)
        if 'id' not in msg:
            continue
        if msg['method'] == 'initialize':
            time.sleep(config.get('discovery_delay', 0))
            result = {'id': msg['id'], 'result': {'capabilities': {}}}
        else:
            result = adapter.request(msg)
        print(json.dumps(result), flush=True)
        if msg.get('method')=='engineering/runtime' and config.get('pause_after_ordinary_read'):
            time.sleep(4.8)


class OptionalDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        vault = self.home / 'vault'
        vault.mkdir()
        self.memory = MemoryRuntime(vault, self.home / 'state.sqlite', model_backend=SlowModel())
        self.addCleanup(self.memory.close)
        self.path = vault / 'refund.md'
        self.path.write_text(markdown({'title': 'Ledger', 'scope': 'D:/refund', 'permalink': 'main/refund'},
                                      'ORBIT refund requires one credit.'), encoding='utf-8')
        admit_note(self.memory, self.path)
        self.config = {'vault': str(vault), 'memory_models': False,
                       'resource_manager': {'enabled': True, 'queue_seconds': 6}}
        self.payload = {'session_id': 'chat', 'cwd': 'D:/refund', 'prompt': 'ORBIT'}
        with closing(sqlite3.connect(self.home / 'model.sqlite')) as db, db:
            db.execute('CREATE TABLE calls(stage TEXT)')

    def broker(self, **config):
        from resource_broker import ResourceBroker
        self.config.update(config)
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        owner = ResourceBroker(self.home, self.config,
                               worker_command=[sys.executable, '-u', str(Path(__file__)), 'worker'])
        owner.start()
        self.addCleanup(owner.close)
        return owner

    def hook(self, prompt):
        then = time.monotonic()
        completed = subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / 'app/memory_cli.py'),
                                    'hook', '--home', str(self.home)],
                                   input=json.dumps(dict(self.payload, prompt=prompt)),
                                   capture_output=True, text=True, encoding='utf-8', timeout=8)
        elapsed = time.monotonic() - then
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout), elapsed

    def test_empty_write_poll_cannot_hold_a_hook_behind_the_native_registry(self):
        from resource_client import RemoteRuntime
        native = self.home / 'native'
        native.mkdir()
        with patch.dict(os.environ, {'BASIC_MEMORY_CONFIG_DIR': str(native)}):
            owner = self.broker()
            remote = RemoteRuntime(self.home)
            self.addCleanup(remote.close)
            self.assertIn('one credit', str(remote.recall('ORBIT', scope='D:/refund', mode='text')))

            poll_started = threading.Event()
            due = owner.writes.due
            def begin_poll():
                poll_started.set()
                return due()

            # Hold only the native registry. This reviewed source already belongs to Bridge.
            with closing(sqlite3.connect(native / 'memory.db')) as registry:
                registry.execute('BEGIN EXCLUSIVE')
                with patch.object(owner.writes, 'due', begin_poll):
                    self.assertTrue(poll_started.wait(5), 'The background write poll did not start.')
                    output, elapsed = self.hook('ORBIT')
                self.assertIn('one credit', str(output))
                self.assertLessEqual(elapsed, 2)

    def test_expired_inference_is_cancelled_and_same_prompt_can_recover(self):
        from listener import Store
        source=Store(self.home)
        self.addCleanup(source.db.close)
        transcript=self.home/'chat.jsonl'
        transcript.write_text(json.dumps({'type':'session_meta','payload':{
            'id':self.payload['session_id'],'cwd':self.payload['cwd']}})+'\n',encoding='utf-8')
        source.ingest(transcript,'codex')
        owner = self.broker()
        from resource_client import RemoteRuntime
        remote = RemoteRuntime(self.home)
        self.addCleanup(remote.close)
        self.assertIn('main/refund', str(remote.recall('ORBIT', scope='D:/refund', mode='text')))
        output, elapsed = self.hook('missed transaction')
        self.assertLessEqual(elapsed, 2, 'A running model held the foreground Hook.')
        self.assertEqual(output, {})
        self.assertIn('one credit', str(self.hook('ORBIT')[0]))
        time.sleep(1.35)
        with closing(sqlite3.connect(self.home / 'model.sqlite')) as db, db:
            self.assertEqual(db.execute('SELECT stage FROM calls').fetchall(), [('entered',)])
        self.path.write_text(markdown({'title': 'Ledger', 'scope': 'D:/refund', 'permalink': 'main/refund'},
                                      'A missed transaction requires one credit.'), encoding='utf-8')
        admit_note(self.memory, self.path)
        self.assertIn('one credit', str(self.hook('missed transaction')[0]))
        self.assertEqual(self.hook('missed transaction')[0], {})

    def test_unread_worker_pipe_releases_the_job_before_the_next_hook(self):
        self.broker(pause_after_ordinary_read=True)
        from resource_client import RemoteRuntime
        remote = RemoteRuntime(self.home)
        self.addCleanup(remote.close)
        self.assertIn('one credit', str(remote.recall('ORBIT', scope='D:/refund', mode='text')))
        output, elapsed = self.hook('unanswered question ' * 12000)
        self.assertLessEqual(elapsed, 2)
        self.assertEqual(output, {})
        self.assertIn('one credit', str(self.hook('ORBIT')[0]),
                      'An expired Hook writing a full worker pipe still owns the next caller slot.')

    def test_cold_initialization_uses_foreground_budget(self):
        self.broker(cold_delay=3)
        output, elapsed = self.hook('ORBIT')
        self.assertLessEqual(elapsed, 2, 'Cold initialization was excluded from the Hook budget.')
        self.assertEqual(output, {})

    def test_detached_hook_delivers_even_when_discovery_would_block(self):
        self.broker(discovery_delay=3)
        output, elapsed = self.hook('ORBIT')
        self.assertLessEqual(elapsed, 2)
        self.assertIn('one credit', str(output))

    def test_waiting_hook_expires_without_cancelling_earlier_read(self):
        self.broker()
        from resource_client import RemoteRuntime
        remote = RemoteRuntime(self.home)
        self.addCleanup(remote.close)
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            normal = pool.submit(remote.recall, 'missed transaction', scope='D:/refund', mode='adaptive')
            with closing(sqlite3.connect(self.home / 'model.sqlite')) as db, db:
                until = time.monotonic() + 6
                while not db.execute('SELECT stage FROM calls').fetchall() and time.monotonic() < until:
                    time.sleep(.02)
            output, elapsed = self.hook('ORBIT')
            self.assertLessEqual(elapsed, 2, 'The queue held the Hook beyond its own deadline.')
            self.assertEqual(output, {})
            self.assertIn('one credit', str(normal.result(4)))
        self.assertIn('one credit', str(self.hook('ORBIT')[0]))

    def test_locked_receipt_database_uses_same_budget_without_resource_manager(self):
        self.config['resource_manager']['enabled'] = False
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        db = sqlite3.connect(self.home / 'state.sqlite', check_same_thread=False)
        db.execute('BEGIN IMMEDIATE')
        release = threading.Timer(3, db.commit)
        release.start()
        try:
            output, elapsed = self.hook('ORBIT')
            self.assertLessEqual(elapsed, 2, 'The SQLite lock outlived the Hook deadline.')
            self.assertEqual(output, {})
        finally:
            release.join()
            db.close()
        self.assertIn('one credit', str(self.hook('ORBIT')[0]))

    def test_literal_read_can_complete_while_semantic_read_is_running(self):
        entered, release = threading.Event(), threading.Event()
        def embed(texts):
            entered.set()
            release.wait(5)
            return [[1., 0.] for text in texts]
        self.memory.models.embed = embed
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            model = pool.submit(self.memory.recall, 'missed transaction', scope='D:/refund', mode='adaptive')
            try:
                self.assertTrue(entered.wait(2), 'Semantic retrieval did not reach the model.')
                read = pool.submit(self.memory.recall, 'ORBIT', scope='D:/refund', mode='text')
                self.assertIn('one credit', str(read.result(timeout=.5)))
                self.path.write_text(markdown({'scope': 'D:/refund', 'permalink': 'main/refund'},
                                              'Unreviewed replacement.'), encoding='utf-8')
            finally:
                release.set()
            self.assertEqual(model.result(2)['results'], [])


if __name__ == '__main__' and sys.argv[1:] == ['worker']:
    serve()
