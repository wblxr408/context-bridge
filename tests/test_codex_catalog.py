"""Cold and changing owner at the official Python stdio boundary."""
import hashlib
import json
import os
import socket
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_codex_transport as old
from resource_client import send, receive, MAX_RESPONSE, MAX_REQUEST

NAMES = """bm_context bm_delete bm_edit bm_find bm_list bm_man bm_move bm_project bm_read
bm_schema bm_search bm_write memory_governance memory_knowledge_page memory_recall
memory_reflect memory_write_status""".split()


class OfflineCases:
    """Shared consumer contract for both Codex transports."""
    def publish_after(self, seconds):
        ready = self.endpoint.with_suffix('.next')
        ready.write_bytes(self.live)
        timer = threading.Timer(seconds, ready.replace, args=(self.endpoint,))
        timer.start()
        self.addCleanup(timer.join)
        self.addCleanup(timer.cancel)
        return timer

    def offline(self, *, marker=None, stale=False):
        self.online()
        self.live = self.endpoint.read_bytes()
        self.endpoint.unlink()
        self.start_offline()
        self.discover()
        if stale:
            port = self.enterContext(socket.socket())
            port.bind(('127.0.0.1', 0))
            self.endpoint.write_text(json.dumps(dict(token='old', port=port.getsockname()[1])))
        self.marker = self.home/'listener-starting.json'
        if marker is not None:
            self.marker.write_text(json.dumps(marker))

    def assert_offline(self, method, **params):
        t = time.monotonic()
        response = self.request(7, method, **params)
        self.assertLess(time.monotonic()-t, .4)
        self.assertEqual(response.get('error',{}).get('code'), -32000)
        self.assertIn('request not sent', response['error']['message'])
        self.assertFalse(self.writes())

    def test_missing_listener_read_and_same_chat_recovery(self):
        self.offline()
        self.assert_offline('tools/call', name='bm_read', arguments={})
        self.assert_offline('ping')
        self.endpoint.write_bytes(self.live)
        self.assertIn('result', self.request(8,'tools/call',name='bm_read',arguments={}))
        self.assertEqual(len(self.writes()), 1)

    def test_expired_marker_and_stale_port_fail_fast(self):
        self.offline(marker=dict(pid=os.getpid(), started=time.time()-30), stale=True)
        self.assert_offline('tools/call', name='bm_write', arguments={})
        self.assert_offline('ping')

    def test_live_startup_replaces_stale_port_and_dispatches_once(self):
        self.offline(marker=dict(pid=os.getpid(), started=time.time()), stale=True)
        self.publish_after(.58)
        self.assertIn('result', self.request(8,'tools/call',name='bm_write', arguments={}))
        self.assertEqual(len(self.writes()), 1)

    def test_abandoned_startup_stops_waiting(self):
        self.offline(marker=dict(pid=os.getpid(), started=time.time()))
        timer = threading.Timer(.34, self.marker.unlink)
        timer.start()
        self.addCleanup(timer.join)
        self.addCleanup(timer.cancel)
        t = time.monotonic()
        response = self.request(9, 'tools/call', name='bm_read', arguments={})
        elapsed = time.monotonic()-t
        self.assertGreaterEqual(elapsed, .30)
        self.assertLess(elapsed, .72)
        self.assertEqual(response['error']['code'], -32000)
        self.assertFalse(self.writes())

    def test_dead_pid_does_not_extend_wait(self):
        child = subprocess.Popen([sys.executable, '-B', '-c', 'pass'])
        self.addCleanup(child.__exit__, None, None, None)
        child.wait(timeout=3)
        self.offline(marker=dict(pid=child.pid, started=time.time()))
        self.assert_offline('tools/call', name='bm_read', arguments={})

    def test_short_replacement_without_marker_still_recovers(self):
        self.offline()
        self.publish_after(.09)
        self.assertIn('result', self.request(8,'tools/call',name='bm_write', arguments={}))
        self.assertEqual(len(self.writes()), 1)


class PublicCatalog(OfflineCases, unittest.TestCase):
    write, read = old.SharedTransport.write, old.SharedTransport.read

    def start_offline(self):
        self.launch()

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.catalog = self.home / 'codex-tools.json'
        self.endpoint = self.home / 'resource-endpoint.json'
        self.seen = []
        self.pause = self.deny = self.drop = False
        self.pending = self.wrong_id = False
        self.token = 'fixture'
        self.init = dict(protocolVersion='2024-11-05', capabilities={'tools': {'listChanged': True}},
                         serverInfo=dict(name='notes', version='1'), instructions='真实工具')
        self.page = dict(tools=[dict(name=n, description='public '+n, inputSchema={'type':'object'})
                                for n in NAMES])
        owner = self

        class Request(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                try:
                    packet = receive(self.request, MAX_REQUEST)
                except ConnectionError:
                    return
                if packet.get('token') != owner.token:
                    return
                owner.seen.append(packet)
                message = packet['message']
                reply = dict(jsonrpc='2.0', id='bad-id' if owner.wrong_id else message['id'])
                if owner.pause:
                    time.sleep(1.05)
                    return
                if getattr(owner, 'disconnect', False):
                    return
                if owner.pending and message.get('_engineering_discovery_if_ready'):
                    reply['error'] = dict(code=-32049, message='Native discovery pending')
                elif owner.deny or message.get('params', {}).get('cursor'):
                    reply['error'] = dict(code=-32602, message='rejected')
                elif message['method'] == 'initialize':
                    reply['result'] = owner.init
                elif message['method'] == 'tools/list':
                    reply['result'] = owner.page
                elif owner.drop:
                    return
                else:
                    reply['result'] = dict(content=[dict(type='text', text='owner-only')])
                send(self.request, reply, MAX_RESPONSE)

        server = self.enterContext(socketserver.ThreadingTCPServer(('127.0.0.1', 0), Request))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def online(self):
        self.endpoint.write_text(json.dumps(dict(token=self.token, port=self.port)))

    def launch(self, **changes):
        bundle = dict(format=1, home=self.home.as_posix(), python=Path(sys.executable).as_posix(),
                      initialize=self.init, list=self.page)
        bundle.update(changes)
        data = json.dumps(bundle).encode()
        self.catalog.write_bytes(data)
        self.start(hashlib.sha256(data).hexdigest())

    def start(self, digest):
        env = dict(os.environ, ENGINEERING_MEMORY_HOME=str(self.home), PYTHONPATH=str(old.ROOT/'app'),
                   BRIDGE_SESSION_SCOPE='', BRIDGE_BIND_PWD='0', ENGINEERING_CODEX_CATALOG=str(self.catalog),
                   ENGINEERING_CODEX_CATALOG_SHA256=digest)
        cmd = old.SharedTransport.launch(self, 'rail-'+'a'*32, [sys.executable,'-c','pass'])
        self.proc = self.enterContext(subprocess.Popen(cmd, cwd=self.home, env=env, stdin=subprocess.PIPE,
                                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        timer = threading.Timer(9, self.proc.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(self.proc.stdin.close)

    def request(self, number, method, **params):
        self.write(number, method, **params)
        return self.read(number)

    def discover(self):
        start = time.monotonic()
        init = self.request('初', 'initialize', protocolVersion='2025-06-18')
        page = self.request('页', 'tools/list')
        self.assertEqual(page.get('result'), self.page)
        self.assertEqual(init.get('result'), self.init)
        self.assertLess(time.monotonic()-start, .95)

    def call(self):
        return self.request(3, 'tools/call', name='bm_write', arguments={'operation_id':'once'})

    def writes(self):
        return [r for r in self.seen if r['message']['method']=='tools/call']

    def test_offline_then_recover_one_real_write(self):
        self.launch()
        self.discover()
        self.online()
        self.assertEqual(self.call()['result']['content'][0]['text'], 'owner-only')
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0]['message']['params']['arguments'], {'operation_id':'once'})
        self.assertTrue(all(r['session']==self.writes()[0]['session'] for r in self.seen))

    def test_cancelled_write_during_preconnect_never_dispatched(self):
        self.online()
        self.launch()
        self.discover()
        self.live = self.endpoint.read_bytes()
        self.endpoint.unlink()
        (self.home/'listener-starting.json').write_text(json.dumps(dict(pid=os.getpid(), started=time.time())))
        self.publish_after(.52)
        self.write(3,'tools/call',name='bm_write',arguments={'operation_id':'cancelled'})
        time.sleep(.09)
        self.proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":3}}\n')
        self.assertIn('result', self.request(5, 'ping'))
        self.assertFalse(self.writes())

    def test_disconnect_while_probing_cold_owner(self):
        self.online()
        self.disconnect = True
        self.launch()
        self.discover()
        self.disconnect = False
        self.assertIn('result', self.call())
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0]['message']['params']['arguments'], {'operation_id':'once'})
        self.assertTrue(all(r['session']==self.writes()[0]['session'] for r in self.seen))

    def test_slow_owner_then_schema_drift_and_live_refresh(self):
        self.online()
        self.pause = True
        self.launch()
        self.discover()
        self.pause = False
        self.page['tools'][0]['description'] = 'changed'
        self.assertIn('error', self.call())
        self.assertIn('error', self.call())
        self.assertFalse(self.writes())
        self.assertEqual(self.request(4, 'tools/list')['result'], self.page)
        self.assertIn('result', self.call())
        self.assertEqual(len(self.writes()), 1)

    def test_explicit_error_and_cursor_do_not_use_pinned_page(self):
        self.online()
        self.launch()
        self.request(1,'initialize',protocolVersion='2024-11-05')
        self.assertEqual(self.request(2,'tools/list',cursor='next')['error']['code'], -32602)
        self.deny = True
        self.assertEqual(self.request(3,'tools/list')['error']['code'], -32602)

    def test_fast_probe_only_for_first_page_and_never_business(self):
        self.online()
        self.pending = True
        self.launch()
        self.discover()
        self.assertEqual(len(self.seen), 2)
        self.assertTrue(all(r['message'].get('_engineering_discovery_if_ready') for r in self.seen))
        self.proc.stdin.write(b'{"jsonrpc":"2.0","id":3,"method":"tools/call",'
                              b'"params":{"name":"bm_read","arguments":{}},'
                              b'"_engineering_discovery_if_ready":true}' + b'\n')
        self.proc.stdin.flush()
        self.assertEqual(self.read(3)['result']['content'][0]['text'], 'owner-only')
        self.assertEqual([r['message']['method'] for r in self.seen[2:]], ['initialize','tools/list','tools/call'])
        self.assertFalse(any('_engineering_discovery_if_ready' in r['message'] for r in self.seen[2:]))

    def test_disconnect_after_dispatch_never_replays(self):
        self.launch()
        self.discover()
        self.online()
        self.drop = True
        self.assertIn('error', self.call())
        self.assertEqual(len(self.writes()), 1)

    def test_changed_owner_revalidates_before_dispatch(self):
        self.launch()
        self.discover()
        self.online()
        self.assertIn('result', self.call())
        self.token = 'new-owner'
        self.online()
        self.page['tools'].pop()
        self.assertIn('error', self.call())
        self.assertEqual(len(self.writes()), 1)

    def test_malformed_probe_reply_never_published(self):
        self.online()
        self.launch()
        self.request(1,'initialize',protocolVersion='2024-11-05')
        self.wrong_id = True
        self.assertIn('error', self.request(2, 'tools/list'))

    def test_provisional_page_requires_matching_server_and_new_session(self):
        self.online()
        self.launch()
        self.assertEqual(self.request(1, 'initialize', protocolVersion='2024-11-05')['result'], self.init)
        self.pending = True
        self.assertEqual(self.request(2, 'tools/list')['result'], self.page)
        self.pending = False
        self.init['serverInfo']['version'] = '2'
        self.assertIn('error', self.call())
        self.init['serverInfo']['version'] = '1'
        self.assertIn('error', self.call())
        self.assertFalse(self.writes())
        self.assertEqual(self.request(4, 'tools/list')['result'], self.page)
        self.assertIn('error', self.call())
        self.assertFalse(self.writes())

    def test_cold_initialize_then_live_page_cannot_mask_server_change(self):
        self.launch()
        self.assertEqual(self.request(1, 'initialize', protocolVersion='2024-11-05')['result'], self.init)
        self.online()
        self.init['serverInfo']['version'] = '2'
        self.assertEqual(self.request(2, 'tools/list')['result'], self.page)
        self.assertIn('error', self.call())
        self.assertFalse(self.writes())

    def test_connect_timeout_for_explicit_probe_only(self):
        from codex_catalog import Catalog
        from resource_client import rpc
        self.online()
        request = dict(jsonrpc='2.0', id=1, method='initialize', params={})
        with patch('resource_client.socket.create_connection', side_effect=TimeoutError):
            with self.assertRaises(RuntimeError):
                rpc(self.home, request)
            try:
                reply = Catalog(self.init, self.page).discover(self.home, request, {})
            except RuntimeError:
                reply = {}
            self.assertEqual(reply.get('result'), self.init)

    def test_changed_owner_while_connecting_does_not_receive_write(self):
        import socket
        from codex_catalog import Catalog
        from resource_client import rpc
        catalog = Catalog(self.init, self.page)
        session = dict(session_id='one', scope=None)
        request = dict(jsonrpc='2.0', id=1, method='tools/list', params={})
        self.assertEqual(catalog.discover(self.home, request, session)['result'], self.page)
        self.online()
        confirmed = catalog.confirm(self.home, session)
        self.assertIsNotNone(confirmed)
        connect = socket.create_connection
        def rotate(*args, **kwargs):
            sock = connect(*args, **kwargs)
            self.endpoint.write_text(json.dumps(dict(token='next', port=self.port)))
            return sock
        request = dict(jsonrpc='2.0', id=2, method='tools/call', params=dict(name='bm_write'))
        with patch('resource_client.socket.create_connection', side_effect=rotate):
            with self.assertRaises(RuntimeError):
                rpc(self.home, request, session=session, expected_owner=confirmed)
        self.assertFalse(self.writes())

    def test_malformed_public_server_is_not_exportable(self):
        from codex_catalog import export
        self.online()
        self.init['serverInfo'] = {}
        with self.assertRaises(ValueError):
            export(self.home, sys.executable, self.catalog)

    def test_invalid_home_does_not_authorize_discovery(self):
        self.launch(home=self.home.parent.as_posix())
        self.request(1,'initialize',protocolVersion='2024-11-05')
        self.assertEqual(self.request(2,'tools/list')['result']['tools'], [])

    def test_export_public_contract_only_and_reject_drift(self):
        from codex_catalog import export
        self.online()
        digest = export(self.home, sys.executable, self.catalog)
        self.assertEqual(json.loads(self.catalog.read_bytes()),
                         dict(format=1, home=self.home.as_posix(), python=Path(sys.executable).as_posix(),
                              initialize=self.init, list=self.page))
        self.endpoint.unlink()
        self.start(digest)
        self.discover()
        self.online()
        self.page['tools'][0]['name'] = 'rail_event'
        with self.assertRaises(ValueError):
            export(self.home, sys.executable, self.home/'denied.json')
