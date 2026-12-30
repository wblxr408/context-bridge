"""Observe the MCP stream and the original authenticated broker on real pipes."""
import json
import sys
import subprocess
import unittest
from test_process import Launcher, receive, send, EVENT

class Relay(unittest.TestCase):
    setUpClass = classmethod(Launcher.setUpClass.__func__)
    setUp = Launcher.setUp
    start = Launcher.start
    command = Launcher.command

    def relay(self, client='codex', *fallback):
        self.child = self.start('--binding','test-route','--mcp',*fallback,client=client)
        self.write('initialize',{'protocolVersion':'2025-06-18'})
        intro=self.read()
        self.assertEqual(intro['result']['protocolVersion'],'2025-06-18')
        self.write('tools/list',{})
        self.assertEqual(self.read()['result']['tools'],[])

    def write(self,method,params,num=1):
        self.child.stdin.write((json.dumps(dict(jsonrpc='2.0',id=num,method=method,params=params))+'\n').encode())
        self.child.stdin.flush()

    def read(self):
        data=self.child.stdout.readline()
        self.assertTrue(data,'Host did not receive MCP reply on the same pipe')
        return json.loads(data)

    def call(self, name='rail_event', client='codex', num=1, **changes):
        event=dict(EVENT, cwd=str(self.home))
        event.update(changes)
        self.write('tools/call', dict(name=name,arguments=event,
            _meta={'threadId':EVENT['session_id']} if client=='codex' else {}),num)

    def test_reuse_both_routes_and_ack_only_after_delivery(self):
        self.relay()
        for i,name in enumerate(['rail_event','memory_event']*4):
            self.call(name,num=i)
            with self.listener.accept()[0] as peer:
                peer.settimeout(3)
                request=receive(peer)
                self.assertEqual(request['token'],'protected-local-token')
                params=request['message']['params']
                self.assertEqual(params['binding'],'test-route' if name=='rail_event' else '')
                self.assertEqual(params['payload']['tool_input'],EVENT['tool_input'])
                self.assertEqual(params['payload']['agent_id'],EVENT['session_id'])
                value={'hookSpecificOutput':{'hookEventName':'PreToolUse','additionalContext':'资料'+str(i)}}
                send(peer,dict(output=value,ack=True))
                result=self.read()
                self.assertEqual(result['id'],i)
                self.assertEqual(json.loads(result['result']['content'][0]['text']),value)
                self.assertEqual(receive(peer),{'flushed':True})
                send(peer,dict(acknowledged=True))
        self.child.stdin.close()
        self.assertEqual(self.child.wait(4),0)

    def test_no_model_tools_control_fields_or_unbound_codex(self):
        self.relay()
        for name,extra in [('tools',{}),('rail_event',{'agent_id':'other'}),
                           ('rail_event',{'_context_hint':['secret']}),('rail_event',{'binding':'other'}),
                           ('memory_event',{'hook_event_name':'SessionStart'})]:
            self.call(name,**extra)
            self.assertIn('error',self.read())
        self.write('tools/call',dict(name='rail_event',arguments=dict(EVENT,cwd=str(self.home))))
        self.assertIn('error',self.read())
        self.call(session_id='parent')
        self.assertEqual(json.loads(self.read()['result']['content'][0]['text']),{})
        self.listener.settimeout(.1)
        with self.assertRaises(TimeoutError):self.listener.accept()

    def test_claude_decode_input_and_suppress_child(self):
        self.relay('claude')
        self.call(client='claude',agent_id='child')
        self.assertEqual(json.loads(self.read()['result']['content'][0]['text']),{})
        self.call(client='claude',agent_id='',tool_input=json.dumps(EVENT['tool_input']))
        with self.listener.accept()[0] as peer:
            peer.settimeout(3)
            body=receive(peer)['message']['params']['payload']
            self.assertNotIn('agent_id',body)
            self.assertEqual(body['tool_input'],EVENT['tool_input'])
            send(peer,dict(output={},ack=False))
            self.assertIn('result',self.read())

    def test_fallback_only_before_dispatch(self):
        self.relay('codex','--',sys.executable,'-c','print(\'{"systemMessage":"fallback"}\')')
        self.call()
        with self.listener.accept()[0] as peer:
            peer.settimeout(3)
            receive(peer)
        self.assertIn('error',self.read())
        self.call()
        with self.listener.accept()[0] as peer:
            peer.settimeout(3)
            receive(peer)
            send(peer,dict(fallback=True))
        value=self.read()
        self.assertEqual(json.loads(value['result']['content'][0]['text']),{'systemMessage':'fallback'})

if __name__=='__main__':
    unittest.main()
