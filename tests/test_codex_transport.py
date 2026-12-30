"""End-to-end stdio against a framed loopback owner, with no external service."""
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'app')]
import deployment
from hook_mcp import handler
from resource_client import send, receive, MAX_RESPONSE, MAX_REQUEST


class SharedTransport(unittest.TestCase):
    def launch(self, binding, fallback):
        return [sys.executable, '-u', str(ROOT/'basic-memory-mcp-bridge.py'),
                '--bind-project-cwd','--codex-hook-binding', binding, '--', *fallback]

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.seen, self.confirmed = [], []
        self.confirm = threading.Event()
        self.slow = threading.Event()
        self.busy = threading.Event()
        self.drop = False
        self.refuse = False
        self.connections = []
        self.drop_probe = False
        owner = self

        class Request(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(5)
                req = receive(self.request, MAX_REQUEST)
                while self.answer(req):
                    send(self.request,{'reusable':True},128)
                    if owner.drop_probe:
                        return
                    try:
                        probe=receive(self.request,4096)
                    except ConnectionError:
                        return
                    if probe!={'token':'fixture','probe':1}:
                        return
                    send(self.request,{'ready':True},128)
                    req=receive(self.request,MAX_REQUEST)

            def answer(self,req):
                if req['token'] != 'fixture':
                    return
                owner.seen.append(req)
                msg = req['message']
                if msg['method'] == 'engineering/native_hook' and 'session' not in req:
                    owner.connections.append(self.client_address)
                    if owner.drop:
                        return
                    if owner.refuse:
                        send(self.request, {'fallback': True}, MAX_RESPONSE)
                        return
                    send(self.request, {'output': {'systemMessage':'已接收'}, 'ack': True}, MAX_RESPONSE)
                    owner.confirmed.append(receive(self.request, MAX_REQUEST))
                    owner.confirm.set()
                    send(self.request, {'acknowledged':True}, MAX_RESPONSE)
                    return req.get('native_channel')==1
                if msg.get('params', {}).get('name') == 'slow':
                    owner.busy.set()
                    owner.slow.wait(5)
                result = {'tools':[{'name':'read_note'}]} if msg['method']=='tools/list' else {'public': True}
                send(self.request, dict(jsonrpc='2.0', id=msg['id'], result=result), MAX_RESPONSE)

        server = self.enterContext(socketserver.ThreadingTCPServer(('127.0.0.1',0), Request))
        threading.Thread(target=server.serve_forever,args=(.03,),daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(self.slow.set)
        (self.home/'resource-endpoint.json').write_text(json.dumps(dict(
            token='fixture',port=server.server_address[1],native_hook_version=1)))
        self.proc = self.enterContext(subprocess.Popen(
            self.launch('rail-'+'a'*32, [sys.executable,'-c','print(\'{"fallback":true}\')']),
            cwd=self.home,env=dict(os.environ,ENGINEERING_MEMORY_HOME=str(self.home),PYTHONPATH=str(ROOT/'app'),
                                   BRIDGE_SESSION_SCOPE='',BRIDGE_BIND_PWD='0'),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,stderr=subprocess.PIPE))
        timer = threading.Timer(14,self.proc.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(self.proc.stdin.close)
        if self._testMethodName == 'test_offline_hook_is_available_before_public_owner':
            (self.home/'resource-endpoint.json').unlink()
        self.write(1,'initialize',protocolVersion='2025-06-18')
        self.read(1)
        if self._testMethodName == 'test_offline_hook_is_available_before_public_owner':
            return
        self.write(2,'tools/list')
        self.assertEqual(self.read(2)['result']['tools'],[{'name':'read_note'}])

    def write(self, n, method, **params):
        self.proc.stdin.write((json.dumps(dict(jsonrpc='2.0',id=n,method=method,params=params))+'\n').encode())
        self.proc.stdin.flush()

    def hook(self, n, thread='root', **args):
        payload=dict(hook_event_name='UserPromptSubmit', session_id='root', cwd=str(self.home), prompt='prompt')
        self.write(n,'tools/call', name='rail_event', arguments={**payload,**args}, _meta=dict(threadId=thread))

    def read(self, n):
        row = self.proc.stdout.readline()
        self.assertTrue(row)
        reply=json.loads(row)
        self.assertEqual(reply['id'],n)
        return reply

    def test_one_private_dispatch_flush_then_ack(self):
        self.hook(3)
        self.assertEqual(json.loads(self.read(3)['result']['content'][0]['text']),{'systemMessage':'已接收'})
        self.assertTrue(self.confirm.wait(2))
        self.assertEqual(self.confirmed,[{'flushed':True}])
        self.assertEqual(self.seen[-1]['message']['params']['binding'],'rail-'+'a'*32)
        self.assertNotIn('session',self.seen[-1])
        self.write(4,'tools/call',name='read_note',arguments={})
        self.assertTrue(self.read(4)['result']['public'])
        self.assertEqual(self.seen[0]['session'],self.seen[-1]['session'])
        from session_scope import canonicalize_scope
        self.assertEqual(self.seen[-1]['session']['scope'],canonicalize_scope(str(self.home)))

    def test_offline_hook_is_available_before_public_owner(self):
        self.hook(3)
        self.assertEqual(json.loads(self.read(3)['result']['content'][0]['text']),{'fallback':True})
        self.assertEqual(self.seen,[])

    def test_short_burst_reuses_one_connection_and_revocation_is_immediate(self):
        path = self.home/'resource-endpoint.json'
        endpoint = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(endpoint,native_channel_version=1)))
        for i in (3,4,5):
            self.hook(i)
            self.assertIn('content',self.read(i)['result'])
        self.assertEqual(len(set(self.connections)),1)
        path.write_text(json.dumps(endpoint))
        self.hook(6)
        self.assertIn('content',self.read(6)['result'])
        self.assertEqual(len(set(self.connections)),2)
        self.assertNotIn('native_channel',self.seen[-1])

    def test_lost_probe_only_reconnects_before_business_send(self):
        path = self.home/'resource-endpoint.json'
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()),native_channel_version=1)))
        self.drop_probe=True
        for i in (3,4):
            self.hook(i)
            self.assertIn('content',self.read(i)['result'])
        self.assertEqual(len(self.connections),2)
        self.assertTrue(all(r.get('native_channel')==1 for r in self.seen[2:]))

    def test_unknown_discovery_and_rebinding_never_start_a_business_call(self):
        self.write(3,'server/discover')
        self.assertEqual(self.read(3)['error']['code'],-32601)
        self.write(4,'initialize',rootPath=str(self.home.parent))
        self.assertIn('error',self.read(4))
        self.write(5,'tools/call',name='rail_event',arguments=dict(
            session_id='root',cwd=str(self.home),hook_event_name='UserPromptSubmit'),
            _meta=dict(threadId='root',callId='model-call'))
        self.assertIn('error',self.read(5))
        self.assertEqual(len(self.seen),2)

    def test_cancelled_queued_write_is_not_dispatched(self):
        self.write(3,'tools/call',name='slow',arguments={})
        self.assertTrue(self.busy.wait(2))
        self.write(4,'tools/call',name='write_note',arguments={})
        self.proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":4}}\n')
        self.hook(5)
        self.read(5)
        self.slow.set()
        self.read(3)
        self.write(6,'tools/list')
        self.read(6)
        self.assertNotIn('write_note',[req['message'].get('params',{}).get('name') for req in self.seen])

    def test_public_read_cannot_stall_a_hook(self):
        self.write(3,'tools/call',name='slow',arguments={})
        self.assertTrue(self.busy.wait(2))
        self.hook(4)
        self.assertIn('content',self.read(4)['result'])
        self.slow.set()
        self.read(3)

    def test_refuse_forged_route_cross_scope_and_internal_calls(self):
        for fields in (dict(binding='other'),dict(agent_id='fake'),dict(cwd=str(self.home.parent)),dict(thread='')):
            self.hook(3,**fields)
            self.assertIn('error',self.read(3))
        self.write(4,'engineering/native_hook',client='codex')
        self.assertIn('error',self.read(4))
        self.hook(5,thread='child')
        self.assertEqual(json.loads(self.read(5)['result']['content'][0]['text']),{})
        self.assertEqual(len(self.seen),2)

    def test_refused_before_dispatch_can_fallback_but_disconnect_cannot(self):
        self.refuse=True
        self.hook(3)
        self.assertEqual(json.loads(self.read(3)['result']['content'][0]['text']),{'fallback':True})
        self.drop=True
        self.hook(4)
        self.assertIn('error',self.read(4))
        self.assertEqual(len(self.seen),4)


class Upgrade(unittest.TestCase):
    def test_same_role_at_two_servers_is_never_duplicated(self):
        submit=handler('codex','UserPromptSubmit','rail',30,10000)
        shared={**submit,'server':'basic-memory'}
        for hooks in ([shared],[shared,submit]):
            config={'hooks':{'UserPromptSubmit':[{'hooks':hooks}]}}
            if len(hooks)==1:
                self.assertEqual(deployment.native_hooks(config,Path(sys.executable),Path.cwd(),'codex')['hooks']['UserPromptSubmit'],
                                 config['hooks']['UserPromptSubmit'])
            else:
                with self.assertRaises(ValueError):
                    deployment.native_hooks(config,Path(sys.executable),Path.cwd(),'codex')
