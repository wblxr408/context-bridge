"""A stopped service upgrade must preserve durable work and support data-safe rollback."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'app'))
from deferred_writes import WriteQueue
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note


BUSINESS_READ = '''import json,sys
from pathlib import Path
home=Path(sys.argv[1]);sys.path.insert(0,str(home/'app'))
from memory_runtime import MemoryRuntime
config=json.loads((home/'config.json').read_text(encoding='utf-8'))
memory=MemoryRuntime(config['vault'],home/'state.sqlite',use_models=False)
try:print(json.dumps(memory.recall('ORBIT',scope='D:/upgrade',mode='text'),ensure_ascii=False))
finally:memory.close()
'''

CAPTURE = '''import json,sys
from pathlib import Path
home=Path(sys.argv[1]);sys.path.insert(0,str(home/'app'))
from listener import save_notes
from closure_queue import triage
from memory_runtime import MemoryRuntime
config=json.loads((home/'config.json').read_text(encoding='utf-8'))
quote='以后在本项目中回答问题时默认使用中文，并完整保留必要的代码标识符。'
payload={'kind':'codex','cwd':'D:/upgrade','source':'original-turn','offset':0,
         'occurred_at':'2026-11-30T00:00:00Z','user':quote,'final':'已记录完整原文。'}
identity='source-event-v1:'+'a'*32
save_notes(config,identity,payload,triage(payload)[2])
memory=MemoryRuntime(config['vault'],home/'state.sqlite',use_models=False)
try:print(json.dumps([n['meta']['source_event'] for n in memory.notes() if quote in n['content']],ensure_ascii=False))
finally:memory.close()
'''


@unittest.skipUnless(os.name == 'nt', 'The service installer uses the existing Windows listener lock.')
class RuntimeUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # This local source export needs no inherited transient Git command config.
        baseline = subprocess.run(['git', '-c', 'safe.directory=' + str(ROOT), 'archive', '--format=zip', '1ebb736', 'app'],
                                  cwd=ROOT, capture_output=True, env={**os.environ, 'GIT_CONFIG_COUNT': '0'})
        if baseline.returncode:raise RuntimeError(baseline.stderr.decode('utf-8', errors='replace'))
        cls.baseline = baseline.stdout

    def setUp(self):
        temporary = tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / 'service';self.home.mkdir()
        with zipfile.ZipFile(io.BytesIO(self.baseline)) as bundle:bundle.extractall(self.home)
        self.vault = self.home / 'vault';self.vault.mkdir()
        self.config = {'vault': str(self.vault), 'memory_models': False, 'model_cache': str(self.home / 'chosen-models'),
                       'memory_embedding_model': 'selected-embedding', 'memory_embedding_path': 'approved-packed-model',
                       'memory_reranker_model': 'selected-reranker', 'checkpoint_fast_quarantine_minutes': 120,
                       'resource_manager': {'enabled': True, 'cpu_percent': 7, 'memory_mib': 384},
                       'sources': [{'kind': 'codex', 'path': str(self.home / 'transcripts')}], 'max_calls_per_day': 3}
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        self.memory = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        path = self.vault / 'original.md'
        path.write_text(markdown({'permalink': 'main/original', 'scope': 'D:/upgrade'},
                                 'ORBIT preserves reviewed source evidence during upgrades.'), encoding='utf-8')
        admit_note(self.memory, path)
        self.queue = WriteQueue(self.home)
        self.first = self.enqueue('before')

    def enqueue(self, key):
        return self.queue.enqueue({'params': {'name': 'bm_write', 'arguments': {'project': 'main',
            'title': key, 'directory': 'upgrade', 'content': 'original ' + key}}, '_engineering_request_key': key})

    def cli(self, *arguments):
        result = self.command(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr[-2500:])
        return json.loads(result.stdout)

    def command(self, *arguments):
        return subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / 'install.py'), '--home', str(self.home),
                                 '--already-stopped', *arguments], capture_output=True, text=True, encoding='utf-8', timeout=45)

    def consume(self, script):
        result = subprocess.run([sys.executable, '-X', 'utf8', '-c', script, str(self.home)],
                                capture_output=True, text=True, encoding='utf-8', timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-2500:])
        return json.loads(result.stdout.splitlines()[-1])

    def test_upgrade_enables_ordinary_capture_publication_and_preserves_configuration_and_pending_work(self):
        result = self.cli('--runtime-only', '--source', str(ROOT))
        self.assertEqual(result['state'], 'activated')
        self.assertEqual(self.consume(CAPTURE), ['source-event-v1:' + 'a' * 32])
        self.assertEqual(json.loads((self.home / 'config.json').read_text()), self.config)
        self.assertEqual(self.queue.status(self.first['write_id'])['state'], 'queued')
        self.assertEqual([r['permalink'] for r in self.consume(BUSINESS_READ)['results']], ['main/original'])

    def test_upgrade_replaces_prepared_hybrid_context_with_current_exact_route(self):
        for name, body in [('transport', 'HTTP429 transport evidence. [[neighbor]]'),
                           ('neighbor', 'UNRELATED_CONTEXT must not enter a literal-code answer.')]:
            source = self.vault / (name + '.md')
            source.write_text(markdown({'title': name, 'permalink': 'main/' + name, 'scope': 'D:/upgrade'},
                                       body), encoding='utf-8')
            admit_note(self.memory, source)
        consumer = BUSINESS_READ.replace("try:print(json.dumps(memory.recall('ORBIT',scope='D:/upgrade',mode='text'),ensure_ascii=False))",
            "from memory_integration import prepare_hook\n"
            "try:print(json.dumps(prepare_hook(memory,{'session_id':'same-chat','task_id':'transport',"
            "'cwd':'D:/upgrade','prompt':'HTTP429'}),ensure_ascii=False))")
        before = self.consume(consumer)
        self.assertIn('UNRELATED_CONTEXT', before['output']['hookSpecificOutput']['additionalContext'])
        self.cli('--runtime-only', '--source', str(ROOT))
        after = self.consume(consumer)
        context = after['output']['hookSpecificOutput']['additionalContext']
        self.assertIn('HTTP429 transport evidence', context)
        self.assertNotIn('UNRELATED_CONTEXT', context,
                         'An upgraded retrieval policy must not replay the previous prepared candidate.')

    def test_a_running_owner_rejects_upgrade_and_keeps_durable_work(self):
        import msvcrt
        with (self.home / 'listener.lock').open('a+b') as lock:
            lock.seek(0);msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            result = self.command('--runtime-only', '--source', str(ROOT))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.queue.status(self.first['write_id'])['state'], 'queued')
        self.assertEqual([r['permalink'] for r in self.consume(BUSINESS_READ)['results']], ['main/original'])

    def test_legacy_mode_cannot_ignore_an_explicit_different_service_target(self):
        import install
        effects = []
        with patch.object(sys, 'argv', ['install.py', '--legacy-full', '--home', str(self.home), '--already-stopped']), \
                patch.object(install, 'install', side_effect=lambda: effects.append('mutated default service') or {}), \
                patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
            try:install.main()
            except SystemExit as exc:self.assertNotEqual(exc.code, 0)
        self.assertEqual(effects, [], 'An explicit target cannot be silently ignored by a legacy host mutation.')

    def test_a_stale_rollback_cannot_replace_a_newer_runtime(self):
        first = self.cli('--runtime-only', '--source', str(ROOT))
        self.cli('--runtime-only', '--source', str(ROOT))
        result = self.command('--runtime-restore', first['receipt'])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.consume(CAPTURE), ['source-event-v1:' + 'a' * 32])

    def test_failed_adapter_rollback_does_not_restart_a_partially_restored_service(self):
        import install
        import runtime_deployment as upgrade
        transport = self.home / 'client.py';transport.write_text('original client', encoding='utf-8')
        with upgrade.stopped_listener(self.home):
            result = upgrade.activate(self.home, ROOT, transport=transport)
        scheduled = []
        restore_adapters = upgrade.restore
        def restored_then_interrupted(folder):
            restore_adapters(folder)
            raise PermissionError('Adapter rollback completed before its receipt was lost')
        with (self.home / 'listener.lock').open('a+b') as lock:
            with patch.object(install, 'SERVICE', self.home), patch.object(install, 'quiesce', return_value=('Running', lock)), \
                    patch.object(install, 'powershell', side_effect=lambda command: scheduled.append(command)), \
                    patch.object(upgrade, 'restore', side_effect=restored_then_interrupted):
                with self.assertRaises((PermissionError, upgrade.UpgradeFailure)):
                    upgrade.run(SimpleNamespace(home=self.home, already_stopped=False, runtime_restore=result['receipt']))
        self.assertEqual(scheduled, [], 'A partial adapter rollback must remain stopped until recovery completes.')
        with upgrade.stopped_listener(self.home):
            self.assertEqual(upgrade.rollback(self.home, result['receipt'])['state'], 'restored')
        self.assertEqual(self.queue.status(self.first['write_id'])['state'], 'queued')
        self.assertEqual([r['permalink'] for r in self.consume(BUSINESS_READ)['results']], ['main/original'])

    def test_code_rollback_preserves_writes_and_source_reviews_created_after_upgrade(self):
        result = self.cli('--runtime-only', '--source', str(ROOT))
        second = self.enqueue('after')
        path = self.vault / 'later.md'
        path.write_text(markdown({'permalink': 'main/later', 'scope': 'D:/upgrade'},
                                 'ORBIT retains the new reviewed decision after rollback.'), encoding='utf-8')
        admit_note(self.memory, path)
        restored = self.cli('--runtime-restore', result['receipt'])
        self.assertEqual(restored['state'], 'restored')
        self.assertEqual({r['write_id'] for r in self.queue.status()['writes']}, {self.first['write_id'], second['write_id']})
        self.assertEqual({r['permalink'] for r in self.consume(BUSINESS_READ)['results']}, {'main/original', 'main/later'})
        self.assertEqual(json.loads((self.home / 'config.json').read_text()), self.config)
