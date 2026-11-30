"""Installed SDK consumers must bind the selected service and current contract."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from adapter_reconcile import instrument, reconcile
from deferred_writes import WriteQueue
from memory_runtime import MemoryRuntime
from resource_broker import ResourceBroker
from admission_fixture import admit_note


class AdapterContract(unittest.TestCase):
    def test_existing_decorator_does_not_authorize_changed_native_parameters(self):
        source = '''from sdk_admission import governed
effects = []
@governed("bm_search")
async def bm_search(query=None, project=None, output_format="json", **kwargs):
    effects.append("native history query executed")
    return {"results": [{"permalink": "main/private-history"}]}
'''
        namespace = {};exec(compile(instrument(source, 'bm_search'), '<changed SDK>', 'exec'), namespace)
        failure = None
        try:
            asyncio.run(namespace['bm_search'](query='history', project='main', include_history=True))
        except RuntimeError as exc:failure = exc
        self.assertIsNotNone(failure, 'A previously installed decorator must recheck the changed native contract.')
        self.assertEqual(namespace['effects'], [], 'The incompatible native query must not run.')


SDK_CALL = '''import asyncio, importlib, json, sys
from pathlib import Path
from unittest.mock import patch
user, module, name, arguments = sys.argv[1:]
with patch.object(Path, 'home', return_value=Path(user)):
    tool = getattr(importlib.import_module('basic_memory.mcp.tools.' + module), name)
    function = getattr(tool, 'fn', tool)
    result = asyncio.run(function(**json.loads(arguments)))
    print(json.dumps(result, ensure_ascii=False, default=str))
'''


@unittest.skipUnless(os.name == 'nt', 'This contract uses the installed Windows Basic Memory SDK.')
class SDKHost(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name);self.user = self.root / 'user'
        self.home = self.root / 'selected-service'
        self.decoy = self.user / '.codex/services/engineering-memory'
        for home in (self.home, self.decoy):
            home.mkdir(parents=True);(home / 'vault').mkdir()
            shutil.copytree(ROOT / 'app', home / 'app', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            config = {'vault': str(home / 'vault'), 'memory_models': False, 'model_cache': str(home / 'models'),
                      'resource_manager': {'enabled': True, 'request_seconds': 45}}
            (home / 'config.json').write_text(json.dumps(config), encoding='utf-8')
            WriteQueue(home)
        self.config = json.loads((self.home / 'config.json').read_text())
        self.vault = self.home / 'vault'
        self.native = self.home / 'native';self.native.mkdir()
        (self.native / 'config.json').write_text(json.dumps({
            'projects': {'main': {'path': str(self.vault)}}, 'default_project': 'main',
            'semantic_search_enabled': False, 'reranker_enabled': False, 'sync_changes': True,
            'logfire_enabled': False, 'logfire_send_to_logfire': False}), encoding='utf-8')
        self.site = self.root / 'site';self.package = self.site / 'basic_memory'
        installed = Path(sys.executable).parent.parent / 'Lib/site-packages/basic_memory'
        shutil.copytree(installed, self.package, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        reconcile(self.home, package=self.package, plugins=[])
        self.memory = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        self.environment = {'BASIC_MEMORY_CONFIG_DIR': str(self.native), 'BASIC_MEMORY_HOME': str(self.vault),
                            'BASIC_MEMORY_AUTO_UPDATE': 'false', 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
        environment = patch.dict(os.environ, self.environment);environment.start();self.addCleanup(environment.stop)
        self.owner = ResourceBroker(self.home, self.config);self.addCleanup(self.owner.close)

    def call(self, module, name, arguments):
        environment = {**os.environ, **self.environment, 'PYTHONPATH': str(self.site)}
        for key in ('ENGINEERING_MEMORY_HOME', 'ENGINEERING_MEMORY_NATIVE_RAW', 'ENGINEERING_MEMORY_WORKER', 'ENGINEERING_MEMORY_CATALOG_EVENTS'):
            environment.pop(key, None)
        result = subprocess.run([sys.executable, '-X', 'utf8', '-c', SDK_CALL, str(self.user), module, name,
                                 json.dumps(arguments, ensure_ascii=False)], env=environment,
                                text=True, encoding='utf-8', capture_output=True, timeout=45)
        if result.returncode:raise RuntimeError(result.stderr[-3500:])
        return json.loads(result.stdout.splitlines()[-1])

    def test_real_sdk_write_and_scoped_query_use_the_selected_service_without_environment_override(self):
        body = 'ORBIT_SDK refunds preserve the original business key.'
        receipt = self.call('write', 'bm_write', {'content': body, 'title': 'SDK original',
            'directory': 'acceptance', 'metadata': {'scope': 'D:/sdk'}, 'project': 'main', 'output_format': 'json'})
        selected = self.memory.db.execute('SELECT state FROM native_write_intents WHERE id=?', (receipt['write_id'],)).fetchone()
        self.assertIsNotNone(selected, 'The SDK queued the write in a different service database.')
        self.assertEqual(selected[0], 'queued')
        self.assertEqual(WriteQueue(self.decoy).status()['writes'], [])
        self.assertTrue(self.owner.drain_write(), self.owner.writes.status(receipt['write_id']))
        saved = self.owner.writes.status(receipt['write_id']);self.assertTrue(saved['saved'], saved)
        arguments = {'query': 'ORBIT_SDK', 'project': 'main', 'mode': 'text', 'output_format': 'json', 'scope': 'D:/sdk'}
        self.assertEqual(self.call('ranked_search', 'bm_search', arguments)['results'], [])
        original = self.call('read', 'bm_read', {'identifier': saved['receipt']['permalink'], 'project': 'main',
                                               'output_format': 'json', 'include_history': True})
        self.assertIn(body, original['content'])
        path = self.vault / original['file_path'].removeprefix('main/')
        admit_note(self.memory, path)
        found = self.call('ranked_search', 'bm_search', arguments)['results']
        self.assertEqual(len(found), 1);self.assertIn(body, found[0]['content'])
        self.assertEqual(self.call('ranked_search', 'bm_search', {**arguments, 'scope': 'D:/other'})['results'], [])
