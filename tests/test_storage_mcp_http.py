"""Runtime MCP protocol contracts for revision-bound multi-page reads."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'app'))
from memory_runtime import MemoryRuntime, markdown
from otari_mcp import create_mcp_app


class PublishedReads(unittest.TestCase):
    def setUp(self):
        from starlette.testclient import TestClient
        # Expected denied reads are protocol outcomes. Avoid MCP's verbose error trace.
        import logging
        self.addCleanup(logging.disable,logging.root.manager.disable)
        logging.disable(logging.CRITICAL)
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.enterContext(patch.dict(os.environ, HOME=str(root), USERPROFILE=str(root),
                                     BASIC_MEMORY_CONFIG_DIR=str(root), LOCAL_MCP_TEST_TOKEN='published-fixture'))
        self.vault=root/'vault'
        self.vault.mkdir()
        self.memory=MemoryRuntime(self.vault,root/'state.sqlite',use_models=False)
        self.addCleanup(self.memory.close)
        self.original='资料'*30000+'符合条件方可继续。'
        self.note('guide',self.original)
        self.note('guide-private','Internal fixture')
        self.note('guide-other','Other scope',scope='unrelated')
        cfg={'remote_mcp':dict(scope='global',permalinks=['main/guide','main/guide-other'],
                               token_env='LOCAL_MCP_TEST_TOKEN', allowed_hosts=['localhost'])}
        self.cfg=cfg
        self.client=self.enterContext(TestClient(create_mcp_app(self.memory,cfg),base_url='http://localhost'))
        self.headers={'Authorization':'Bearer published-fixture','Accept':'application/json, text/event-stream',
                      'MCP-Protocol-Version':'2025-11-25'}
        self.counter=0
        self.rpc('initialize',dict(protocolVersion='2025-11-25',capabilities={},
                                   clientInfo=dict(name='reader',version='1')))

    def note(self,slug,body,scope='global'):
        target=self.vault/(slug+'.md')
        target.write_text(markdown(dict(title=slug,scope=scope,permalink='main/'+slug),body),encoding='utf-8')
        if hasattr(self.memory,'catalog_changed'):self.memory.catalog_changed(target)
        return target

    def rpc(self,method,params):
        self.counter+=1
        response=self.client.post('/mcp',headers=self.headers,
            json=dict(jsonrpc='2.0',id=self.counter,method=method,params=params))
        response.raise_for_status()
        return response.json()['result']

    def call(self,name,**args):
        return self.rpc('tools/call',dict(name=name,arguments=args))

    def structured(self,reply):
        self.assertFalse(reply.get('isError'),reply.get('content',[])[:1] if reply.get('isError') else None)
        value=reply.get('structuredContent') or json.loads(reply['content'][0]['text'])
        return value.get('result',value)

    def test_r11_mcp_page_boundary_revision_and_publication_scope(self):
        citation='main/guide'
        first=self.structured(self.call('read_source',citation=citation))
        self.assertEqual(first['next_offset'],60000)
        self.assertEqual(first['retained_bytes'],180000)
        self.assertEqual(first['source_bytes'],len(self.original.encode()))
        follow=dict(citation=citation,revision=first['revision'],start=first['next_offset'])
        second=self.structured(self.call('read_source',**follow))
        self.assertEqual(second['text'],self.original[60000:])
        self.assertEqual(second['start'],60000)
        self.assertIsNone(second['next_offset'])
        self.assertTrue(second['truncated'])
        self.assertTrue(self.call('read_source',citation=citation,start=60000)['isError'])
        self.assertTrue(self.call('read_source',citation='main/guide-private')['isError'])
        self.assertTrue(self.call('read_source',citation='main/guide-other')['isError'])
        private=self.client.post('/mcp',json=dict(jsonrpc='2.0',id=90,method='tools/call',
                params=dict(name='read_source',arguments=follow)))
        self.assertEqual(private.status_code,401)
        self.note('guide',self.original[:60000]+'现行条件有更新。')
        self.assertTrue(self.call('read_source',**follow)['isError'])
        fresh=self.structured(self.call('source_revision',citation=citation))
        self.assertNotEqual(fresh['revision'],first['revision'])
        revised=self.structured(self.call('read_source',**fresh,start=60000))
        self.assertEqual(revised['text'],'现行条件有更新。')

    def test_r11_mcp_same_timestamp_edit_cannot_mix_two_revisions(self):
        first=self.structured(self.call('read_source',citation='main/guide'))
        target=self.vault/'guide.md'
        stamp=target.stat()
        replacement=self.original[:60000]+'新'*len(self.original[60000:])
        target.write_text(markdown(dict(title='guide',scope='global',permalink='main/guide'),replacement),encoding='utf-8')
        os.utime(target,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        second=self.call('read_source',citation='main/guide',revision=first['revision'],start=60000)
        self.assertTrue(second.get('isError'))
        refreshed=self.structured(self.call('source_revision',citation='main/guide'))
        self.assertNotEqual(refreshed['revision'],first['revision'])
        current=self.structured(self.call('read_source',**refreshed,start=60000))
        self.assertEqual(current['text'],replacement[60000:])

    def test_r11_mcp_legacy_reader_without_a_catalog(self):
        from types import SimpleNamespace
        from starlette.testclient import TestClient
        from memory_runtime import parse_note
        def read_notes():
            return [parse_note(path,self.vault) for path in self.vault.glob('*.md')]
        legacy=SimpleNamespace(db=self.memory.db,lock=self.memory.lock,vault=self.vault,notes=read_notes)
        self.client=self.enterContext(TestClient(create_mcp_app(legacy,self.cfg),base_url='http://localhost'))
        first=self.structured(self.call('read_source',citation='main/guide'))
        continuation=dict(citation='main/guide',revision=first['revision'],start=first['next_offset'])
        tail=self.structured(self.call('read_source',**continuation))
        self.assertEqual(tail['text'],self.original[60000:])
        self.note('guide',self.original[:60000]+'修订后的附加条件。')
        self.assertTrue(self.call('read_source',**continuation).get('isError'))
