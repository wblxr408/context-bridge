"""Cited write/read/retrieval through the candidate proxy and installed native MCP."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime
from admission_fixture import admit_note
from test_mcp_e2e import StdioClient, value


class GovernedStdio(unittest.TestCase):
    def test_native_writes_shared_recall_and_original_read_remain_scope_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            # The installed SDK now imports the explicitly selected service app.
            # Keep the actual native SDK inside this isolated candidate deployment.
            shutil.copytree(ROOT / 'app', home / 'app', ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
            vault = home / 'vault';vault.mkdir()
            native = home / 'native';native.mkdir()
            (home / 'config.json').write_text(json.dumps({'vault': str(vault), 'memory_models': False,
                'model_cache': str(home / 'models')}), encoding='utf-8')
            (native / 'config.json').write_text(json.dumps({'projects': {'main': {'path': str(vault)}},
                'default_project': 'main', 'semantic_search_enabled': False, 'reranker_enabled': False,
                'sync_changes': True, 'logfire_enabled': False, 'logfire_send_to_logfire': False}), encoding='utf-8')
            environment = os.environ.copy()
            environment.update(ENGINEERING_MEMORY_HOME=str(home), BASIC_MEMORY_CONFIG_DIR=str(native),
                BASIC_MEMORY_HOME=str(vault), BASIC_MEMORY_AUTO_UPDATE='false', PYTHONUTF8='1',
                PYTHONIOENCODING='utf-8', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
            # A native read requires a trusted binding at startup. A scope in
            # tool arguments cannot select or widen the caller's workspace.
            clients = {}
            memory = MemoryRuntime(vault, home / 'state.sqlite', use_models=False)
            def call(method, params, *, workspace='D:/refund'):
                client = clients[workspace]
                response = client.receive(client.send(method, params), timeout=45)
                self.assertNotIn('error', response, response)
                return response['result']
            def tool(name, arguments, *, workspace='D:/refund'):
                return value(call('tools/call', {'name': name, 'arguments': arguments}, workspace=workspace))
            try:
                for workspace, label in [('D:/refund', 'refund'), ('D:/other', 'other')]:
                    clients[workspace] = StdioClient(
                        [sys.executable, '-X', 'utf8', str(ROOT / 'app/mcp_proxy.py'),
                         '--session-scope', workspace, '--session-id', 'governed-' + label],
                        environment, home / (label + '.log'))
                    call('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                         'clientInfo': {'name': 'governed-memory-consumer', 'version': '1'}}, workspace=workspace)
                    clients[workspace].send('notifications/initialized', notification=True)
                written = []
                for title, scope, approved in [('Local refund', 'D:/refund', True),
                                                ('Foreign refund', 'D:/other', True),
                                                ('Unreviewed refund', 'D:/refund', False)]:
                    body = 'ORBIT ' + title + ' has one business effect.'
                    saved = tool('bm_write', {'title': title, 'directory': 'acceptance', 'content': body,
                        'metadata': {'scope': scope}, 'project': 'main', 'output_format': 'json'}, workspace=scope)
                    self.assertEqual(saved.get('action'), 'created', saved)
                    original = tool('bm_read', {'identifier': saved['permalink'], 'project': 'main', 'output_format': 'json'},
                                    workspace=scope)
                    self.assertIn(body, original['content'])
                    if approved:
                        admit_note(memory, vault / original['file_path'].removeprefix('main/'))
                        reviewed = tool('bm_read', {'identifier': saved['permalink'], 'project': 'main', 'output_format': 'json'},
                                        workspace=scope)
                        self.assertTrue(reviewed['governance']['usable_as_current'], reviewed)
                    written.append((saved['permalink'], body))
                for workspace, index in [('D:/refund', 1), ('D:/other', 0), ('D:/other', 2)]:
                    denied = call('tools/call', {'name': 'bm_read', 'arguments': {
                        'identifier': written[index][0], 'project': 'main', 'output_format': 'json'}},
                        workspace=workspace)
                    self.assertTrue(denied['isError'], denied)
                    self.assertEqual(json.loads(denied['content'][0]['text'])['error_code'], 'out_of_scope')
                    self.assertNotIn(written[index][1], json.dumps(denied))
                recall = value(call('engineering/runtime', {'name': 'recall', 'args': ['ORBIT'],
                    'kwargs': {'scope': 'D:/refund', 'mode': 'text'}}))
                self.assertEqual([r['permalink'] for r in recall['results']], [written[0][0]])
                from jsonschema import validate
                tools = call('tools/list', {})['tools']
                arguments = {'query': 'ORBIT', 'scope': 'D:/refund', 'mode': 'adaptive', 'allow_semantic': False}
                validate(arguments, next(t['inputSchema'] for t in tools if t['name'] == 'memory_recall'))
                adaptive = tool('memory_recall', arguments)
                self.assertEqual([r['permalink'] for r in adaptive['results']], [written[0][0]])
                self.assertFalse(adaptive['routing']['model_attempted'])
                self.assertIn(written[0][1], adaptive['results'][0]['excerpt'])
                native_result = tool('bm_search', {'query': 'ORBIT', 'project': 'main', 'mode': 'text',
                                     'scope': 'D:/refund', 'page_size': 1, 'output_format': 'json'})
                self.assertEqual([r['permalink'] for r in native_result['results']], [written[0][0]])
                self.assertIn(written[0][1], native_result['results'][0]['content'])
                rejected = call('engineering/runtime', {'name': 'close', 'args': [], 'kwargs': {}})
                self.assertTrue(rejected['isError'])
                original = tool('bm_read', {'identifier': written[2][0], 'project': 'main', 'output_format': 'json'})
                self.assertIn(written[2][1], original['content'])
                self.assertFalse(original['governance']['usable_as_current'])
            except BaseException as exc:
                for client in clients.values():
                    client.log.flush()
                    exc.add_note(Path(client.log.name).read_text(encoding='utf-8', errors='replace')[-2500:])
                raise
            finally:
                memory.close()
                for client in clients.values():
                    client.close()
