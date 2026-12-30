"""First request, owner turnover and write safety at the stdio boundary."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'app'), str(ROOT/'tests')]
from test_codex_catalog import OfflineCases
from deployment import build_native_hook
from resource_broker import ResourceBroker
from resource_client import MAX_REQUEST, MAX_RESPONSE, receive, rpc, send

NAMES = """bm_context bm_delete bm_edit bm_find bm_list bm_man bm_move bm_project bm_read
bm_schema bm_search bm_write memory_governance memory_knowledge_page memory_recall
memory_reflect memory_write_status""".split()
PENDING = dict(code=-32049, message='Native discovery pending')


class Admission(unittest.TestCase):
    def test_cold_probe_does_not_queue_behind_model_work(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            broker = ResourceBroker(home, {'vault':d, 'resource_manager':{'enabled':True, 'request_seconds':.25}})
            try:
                broker.warm_on_start = False
                broker.start()
                with broker.execution:
                    for n in range(18):
                        response = rpc(home, dict(jsonrpc='2.0', id=n, method='tools/list',
                                                  _engineering_discovery_if_ready=True),
                                       session=dict(session_id='client', scope=home.as_posix()))
                        self.assertEqual(response, dict(jsonrpc='2.0', id=n, error=PENDING))
                    with self.assertRaisesRegex(RuntimeError, 'Invalid MCP connection'):
                        rpc(home, dict(id=19,method='initialize',_engineering_discovery_if_ready=True),
                            session=dict(session_id=''))
                self.assertEqual(rpc(home,dict(method='ping',id=20))['result'],{})
            finally:
                broker.close()


@unittest.skipUnless(shutil.which('go'), 'Go compiler required')
class ColdStdio(OfflineCases, unittest.TestCase):
    def start_offline(self):
        self.start()

    def online(self):
        self.owner()

    def request(self, number, method, **params):
        return self.ask(method, **params)

    def writes(self):
        return self.calls

    @classmethod
    def setUpClass(cls):
        box = tempfile.TemporaryDirectory()
        cls.addClassCleanup(box.cleanup)
        cls.exe = Path(build_native_hook(ROOT,Path(box.name)))

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.exe.with_name('codex-tools.json')
        self.init = dict(protocolVersion='2024-11-05',serverInfo=dict(name='fixture',version='2'),
                         capabilities={'tools':{'listChanged':True}},instructions='原始说明')
        self.page = dict(tools=[dict(name=n,inputSchema={'type':'object'},description=n+'说明') for n in NAMES])
        self.manifest = dict(format=1,home=self.home.as_posix(),python=Path(sys.executable).as_posix(),
                             initialize=self.init,list=self.page)
        self.calls = []
        self.connections = 0
        self.mode = 'warm'
        self.endpoint = self.home/'resource-endpoint.json'

    def start(self, corrupt=False):
        raw = json.dumps(self.manifest, ensure_ascii=False).encode()
        self.file.write_bytes(raw + (b' ' if corrupt else b''))
        args = [self.exe, '--codex-stdio', ROOT/'basic-memory-mcp-bridge.py',
                '--home',self.home,'--client','codex','--memory-python',sys.executable,
                '--binding','rail-'+'a'*32,'--codex-catalog',hashlib.sha256(raw).hexdigest(),
                '--',sys.executable,'-c','print("{}")']
        self.proc = self.enterContext(subprocess.Popen(
            args, cwd=self.home,env=dict(os.environ,BRIDGE_SESSION_SCOPE=''),
            stdin=subprocess.PIPE,stdout=subprocess.PIPE))
        timer = threading.Timer(8,self.proc.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(self.proc.stdin.close)

    def owner(self):
        case = self
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                case.connections += 1
                try:
                    envelope = receive(self.request, MAX_REQUEST)
                except ConnectionError:
                    return
                msg = envelope['message']
                method = msg['method']
                reply = dict(jsonrpc='2.0',id=msg['id'])
                if method == 'tools/call':
                    case.calls.append(envelope)
                    if case.mode == 'drop':
                        return
                    reply['result'] = {'actual': msg['params']['arguments']}
                elif case.mode == 'denied':
                    reply['error'] = dict(code=-32001,message='Denied')
                elif case.mode == 'disconnect':
                    return
                elif case.mode == 'bad':
                    reply.update(jsonrpc='1.0',error=PENDING)
                elif case.mode == 'pending' and msg.get('_engineering_discovery_if_ready'):
                    reply['error'] = PENDING
                elif case.mode == 'slow':
                    time.sleep(1.2)
                    return
                elif method == 'initialize':
                    reply['result'] = case.init
                elif msg.get('params',{}).get('cursor'):
                    reply['error'] = dict(code=-32602,message='Invalid cursor')
                else:
                    reply['result'] = case.page
                send(self.request,reply,MAX_RESPONSE)
        server = self.enterContext(socketserver.ThreadingTCPServer(('127.0.0.1',0), Handler))
        threading.Thread(target=server.serve_forever,args=(.02,),daemon=True).start()
        self.addCleanup(server.shutdown)
        self.endpoint.write_text(json.dumps(dict(token='fixture',port=server.server_address[1])))

    def ask(self, method, **params):
        msg = dict(jsonrpc='2.0',id='初次<1>',method=method,params=params)
        self.proc.stdin.write((json.dumps(msg)+'\n').encode())
        self.proc.stdin.flush()
        row = self.proc.stdout.readline()
        self.assertTrue(row, 'Codex received no MCP reply')
        result = json.loads(row)
        self.assertEqual(result['id'], msg['id'])
        return result

    def discover(self):
        t = time.monotonic()
        self.assertEqual(self.ask('initialize',protocolVersion='2025-06-18')['result'],self.init)
        self.assertEqual(self.ask('tools/list')['result'], self.page)
        self.assertLess(time.monotonic()-t, .95)

    def write(self):
        return self.ask('tools/call',name='bm_write',arguments=dict(content='真实写入'))

    def test_absent_owner_then_recovery_same_session(self):
        self.start()
        self.discover()
        self.owner()
        self.assertEqual(self.write()['result']['actual'],{'content':'真实写入'})
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0]['session']['scope'],self.home.as_posix().lower())

    @unittest.skipUnless(os.name == 'nt', 'Windows compatibility startup')
    def test_first_launch_with_explicit_root_during_restart(self):
        # An unused installation path includes Windows first-execution costs.
        self.exe = Path(shutil.copyfile(self.exe, self.home/self.exe.name))
        self.file = self.exe.with_name('codex-tools.json')
        from unittest.mock import patch
        with patch.dict(os.environ, PYTHONPATH=str(ROOT/'app')):
            t = time.monotonic()
            self.start()
        self.assertEqual(self.ask('initialize',protocolVersion='2025-06-18',
                                  rootPath=str(self.home))['result'],self.init)
        self.assertEqual(self.ask('tools/list')['result'], self.page)
        self.assertLess(time.monotonic()-t,1.0)
        self.owner()
        self.assertIn('result',self.write())
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0]['session']['scope'],self.home.as_posix().lower())

    def test_existing_slow_owner_and_invalid_cursor(self):
        self.owner()
        self.mode = 'slow'
        self.start()
        self.discover()
        self.mode = 'warm'
        self.assertEqual(self.ask('tools/list',cursor='invalid')['error']['code'],-32602)
        self.assertIn('result',self.write())

    def test_changed_schema_blocks_stale_write_then_live_list_recovers(self):
        self.owner()
        self.mode = 'pending'
        self.start()
        self.discover()
        self.mode = 'warm'
        self.page['tools'][NAMES.index('bm_write')]['inputSchema']['required'] = ['content']
        self.assertIn('error', self.write())
        self.assertFalse(self.calls)
        self.assertEqual(self.ask('tools/list')['result'], self.page)
        self.assertIn('result', self.write())
        self.assertEqual(len(self.calls),1)

    def test_post_send_disconnect_never_replays(self):
        self.start()
        self.discover()
        self.mode = 'drop'
        self.owner()
        self.assertIn('error',self.write())
        self.assertEqual(len(self.calls),1)

    def test_owner_changes_between_initialize_and_list(self):
        self.start()
        self.assertEqual(self.ask('initialize',protocolVersion='2025-06-18')['result'],self.init)
        self.owner()
        self.init['serverInfo']['version']='changed'
        self.assertEqual(self.ask('tools/list')['result'],self.page)
        self.assertIn('error',self.write())
        self.ask('tools/list')
        self.assertIn('error',self.write())
        self.assertFalse(self.calls)

    def test_replacement_after_success_cannot_reuse_old_admission(self):
        self.start()
        self.discover()
        self.owner()
        self.assertIn('result',self.write())
        self.owner()
        self.page['tools'].pop()
        self.assertIn('error',self.write())
        self.assertEqual(len(self.calls),1)

    def test_changed_server_identity_requires_new_session(self):
        self.owner()
        self.start()
        self.assertEqual(self.ask('initialize',protocolVersion='2025-06-18')['result'],self.init)
        self.mode='pending'
        self.assertEqual(self.ask('tools/list')['result'], self.page)
        self.mode='warm'
        self.init['serverInfo']['version']='changed'
        self.assertIn('error',self.write())
        self.ask('tools/list')
        count = self.connections
        self.assertIn('error',self.write())
        time.sleep(.04)
        self.assertEqual(self.connections, count)
        self.assertFalse(self.calls)

    def test_refusal_after_success_prevents_cached_fallback(self):
        self.start()
        self.discover()
        self.owner()
        self.assertIn('result',self.write())
        self.mode='denied'
        self.assertEqual(self.ask('tools/list')['error']['code'],-32001)
        self.assertIn('error',self.write())
        self.assertEqual(len(self.calls),1)

    def test_explicit_refusal_is_not_replaced(self):
        self.owner()
        self.mode = 'denied'
        self.start()
        self.assertEqual(self.ask('initialize',protocolVersion='2025-06-18')['error']['code'],-32001)

    def test_shutdown_during_discovery_does_not_empty_first_turn(self):
        self.owner()
        self.mode='disconnect'
        self.start()
        self.discover()
        self.mode='warm'
        self.assertIn('result',self.write())
        self.assertEqual(len(self.calls),1)

    def test_invalid_pending_frame_is_not_a_fallback(self):
        self.owner()
        self.mode='bad'
        self.start()
        self.assertIn('error',self.ask('initialize',protocolVersion='2025-06-18'))

    def test_corrupted_file_falls_back_to_live_only(self):
        self.start(corrupt=True)
        self.ask('initialize',protocolVersion='2025-06-18')
        self.assertEqual(self.ask('tools/list')['result']['tools'],[])
        self.owner()
        self.assertEqual(self.ask('tools/list')['result'],self.page)

    def test_internal_name_never_published_even_if_pinned(self):
        self.page['tools'][0]['name'] = 'rail_event'
        self.start()
        self.ask('initialize',protocolVersion='2025-06-18')
        self.assertEqual(self.ask('tools/list')['result']['tools'],[])
