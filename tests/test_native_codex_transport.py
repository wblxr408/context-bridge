"""The native Codex entry must preserve the actual existing stdio contract."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_codex_transport as old


@unittest.skipUnless(shutil.which('go'), 'native client requires the Go compiler')
class NativeShared(old.SharedTransport):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.exe=old.deployment.build_native_hook(old.ROOT, Path(cls.build.name))

    def launch(self, binding, fallback):
        return [self.exe, '--codex-stdio', str(old.ROOT/'basic-memory-mcp-bridge.py'),
                '--client','codex','--home',str(self.home),
                '--memory-python',sys.executable,'--binding',binding,'--',*fallback]

    def write(self, n, method, **params):
        if n == 1 and self._testMethodName == 'test_explicit_root_narrows_the_session':
            self.child = self.home/'child'
            self.child.mkdir()
            params['rootPath'] = str(self.child)
        super().write(n, method, **params)

    def test_explicit_root_narrows_the_session(self):
        from session_scope import canonicalize_scope
        self.write(3,'tools/call',name='read_note',arguments={})
        self.assertTrue(self.read(3)['result']['public'])
        self.assertEqual(self.seen[-1]['session']['scope'], canonicalize_scope(str(self.child)))

    def test_string_id_survives_different_json_escapes(self):
        self.write('查阅<1>', 'tools/list')
        self.assertEqual(self.read('查阅<1>')['result']['tools'],[{'name':'read_note'}])

    def test_cancelled_request_id_matches_across_json_escapes(self):
        self.write(3,'tools/call',name='slow',arguments={})
        self.assertTrue(self.busy.wait(2))
        self.write('笔记','tools/call',name='write_note',arguments={})
        self.proc.stdin.write(('{"jsonrpc":"2.0","method":"notifications/cancelled",'
                               '"params":{"requestId":"笔记"}}\n').encode())
        self.hook(5)
        self.read(5)
        self.slow.set()
        self.read(3)
        self.write(6,'tools/list')
        self.read(6)
        self.assertNotIn('write_note',[req['message'].get('params',{}).get('name') for req in self.seen])

    def test_public_requests_keep_client_identity_and_new_write_key(self):
        messages=[]
        for n in (3,4):
            msg=dict(jsonrpc='2.0',id=n,method='tools/call',
                     params=dict(name='read_note',arguments=dict(identifier='备忘')),
                     _engineering_session={'scope':'other'},_engineering_request_key='fake')
            self.proc.stdin.write((json.dumps(msg)+'\n').encode())
            self.proc.stdin.flush()
            self.assertTrue(self.read(n)['result']['public'])
            req=self.seen[-1]
            self.assertEqual(req['session'],self.seen[0]['session'])
            self.assertNotIn('_engineering_session',req['message'])
            self.assertEqual(req['message']['params']['arguments'],msg['params']['arguments'])
            messages.append(req['message']['_engineering_request_key'])
        self.assertNotIn('fake',messages)
        self.assertNotEqual(*messages)

    def test_unexpected_parameters_cannot_dispatch_as_a_hook(self):
        for key in ['source','tool_name','tool_input','trigger','_engineering_session','_context_hint']:
            self.hook(4,**{key:'foreign'})
            self.assertIn('error',self.read(4))
        self.assertEqual(len(self.seen),2)

    def test_rebind_does_not_grant_access_to_another_root(self):
        self.write(5,'initialize',protocolVersion='2025-06-18',rootPath=str(self.home.parent))
        self.assertIn('error',self.read(5))
        self.hook(6,cwd=str(self.home.parent))
        self.assertIn('error',self.read(6))
        self.assertEqual(len(self.seen),2)
