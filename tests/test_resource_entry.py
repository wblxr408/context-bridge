"""The public MCP entry sends real retrieval to the existing owner endpoint."""
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown
from mcp_proxy import Adapter
from resource_client import receive, send, MAX_REQUEST, MAX_RESPONSE
from admission_fixture import admit_note
from test_mcp_e2e import StdioClient, value


class ExistingOwnerEntry(unittest.TestCase):
    def test_public_entry_returns_cited_recall_from_the_existing_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary);vault = home / 'vault';vault.mkdir()
            config = {'vault': str(vault), 'memory_models': False, 'model_cache': str(home / 'models'),
                      'resource_manager': {'enabled': True}}
            (home / 'config.json').write_text(json.dumps(config), encoding='utf-8')
            memory = MemoryRuntime(vault, home / 'state.sqlite', use_models=False)
            source = vault / 'refund.md'
            source.write_text(markdown({'scope': 'D:/refund', 'permalink': 'main/refund'},
                                       'ORBIT requires one business effect.'), encoding='utf-8')
            admit_note(memory, source)
            adapter = Adapter(memory, config, home)
            class Handler(socketserver.BaseRequestHandler):
                def handle(self):
                    request = receive(self.request, MAX_REQUEST)
                    if request['token'] != 'isolated-owner':return
                    send(self.request, adapter.request(request['message']), MAX_RESPONSE)
            server = socketserver.TCPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
            (home / 'resource-endpoint.json').write_text(json.dumps({
                'port': server.server_address[1], 'token': 'isolated-owner'}), encoding='utf-8')
            environment = {**os.environ, 'ENGINEERING_MEMORY_HOME': str(home),
                           'PYTHONPATH': str(ROOT / 'app'), 'PYTHONUTF8': '1'}
            client = StdioClient([sys.executable, str(ROOT / 'basic-memory-mcp-bridge.py')], environment, home / 'stderr.log')
            try:
                try:
                    response = client.receive(client.send('tools/call', {'name': 'memory_recall',
                        'arguments': {'query': 'ORBIT', 'scope': 'D:/refund', 'mode': 'text'}}), timeout=10)
                except (EOFError, BrokenPipeError) as exc:
                    client.log.flush()
                    self.fail('Public entry did not deliver the requested retrieval: ' +
                              (home / 'stderr.log').read_text(encoding='utf-8', errors='replace')[-2000:])
                self.assertNotIn('error', response, response)
                data = value(response['result'])
                self.assertEqual([r['permalink'] for r in data['results']], ['main/refund'])
                self.assertIn('one business effect', data['results'][0]['excerpt'])
            finally:
                client.close();server.shutdown();server.server_close();thread.join(2);memory.close()
