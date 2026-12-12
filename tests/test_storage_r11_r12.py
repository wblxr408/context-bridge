"""R11–R12 evidence continuity and actual, offline serialized gateway requests."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from memory_runtime import MemoryRuntime, markdown
from otari_gateway import GatewayClient, GatewayError, GatewayReply
from otari_sources import fetch_public_source
from otari_workflow import ResearchWorkflow


class ResearchLimits(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.enterContext(patch.dict(os.environ, USERPROFILE=str(self.root), HOME=str(self.root),
                                     OTARI_OFFLINE_TEST_KEY='offline-unit-fixture'))
        vault=self.root/'vault'
        vault.mkdir()
        self.memory=MemoryRuntime(vault,self.root/'state.sqlite',use_models=False)
        self.addCleanup(self.memory.close)
        self.records=[]
        self.outbound=[]
        self.config={'max_calls_per_day':30,'max_calls_per_hour':30,'max_tokens_per_day':5000000,
                     'otari':{'api_key_env':'OTARI_OFFLINE_TEST_KEY',
                              'models':{'reflect':'answer','research':'research'},
                              'response_modes':{'reflect':'json_object'}},
                     'research':{'official_domains':['docs.example.org'],'mcp_server_ids':['published']}}
        self.usage={'prompt_tokens':100,'completion_tokens':9,'cost_usd':0.002}

    def response(self, value):
        raw=BytesIO(json.dumps(value).encode())
        raw.headers={}
        return raw

    def send(self,request,**kwargs):
        self.outbound.append(request.data)
        body=json.loads(request.data)
        if body['model']=='review':
            model_result=dict(approved=True, issues=[])
        else:
            model_result=dict(status='insufficient_evidence',answer='pending',citations=[],support=[])
        return self.response(dict(choices=[dict(message=dict(content=json.dumps(model_result)))],usage=self.usage))

    def gateway(self,config):
        client=GatewayClient(config)
        client.opener.open=self.send
        def dispatch(messages,**args):
            if args['role']=='research':
                return GatewayReply('records',None,dict(input_tokens=1,output_tokens=4),tuple(self.records))
            return request(messages,**args)
        request=client.complete
        client.complete=dispatch
        return client

    def test_r08_usage_survives_a_malformed_choice(self):
        gateway=GatewayClient(self.config)
        gateway.opener.open=lambda *a,**k:self.response(dict(usage=self.usage,choices=[]))
        with self.assertRaises(GatewayError) as caught:
            gateway.complete([dict(role='user',content='question')])
        self.assertEqual((caught.exception.usage or {}).get('output_tokens'),9)
        self.assertEqual(caught.exception.metadata['cost_usd'],'0.002')

    def test_r11_web_response_exposes_the_unread_suffix(self):
        body='A'*60000+'尾'*5001
        class Reply:
            status=200
            def getheader(self,key,default=None):
                return {'Content-Type':'text/plain','ETag':'"source-v2"'}.get(key,default)
            def read(self,limit):return body.encode()[:limit]
        with patch('otari_sources.socket.getaddrinfo',return_value=[(None,None,None,None,('1.1.1.1',443))]), \
             patch('otari_sources.http.client.HTTPSConnection.request'), \
             patch('otari_sources.http.client.HTTPSConnection.getresponse',return_value=Reply()):
            page=fetch_public_source('https://docs.example.org/one')
        self.assertTrue(page.get('truncated'))
        self.assertEqual(page['source_bytes'],len(body.encode()))
        self.assertEqual(page['next_offset'],60000)
        self.assertEqual(page['revision'],'"source-v2"')

    def test_r11_mcp_reads_unseen_suffix_only_at_the_pinned_revision(self):
        from otari_mcp import PublishedSources
        body='x'*60000+'末尾条件'
        path=self.memory.vault/'guide.md'
        path.write_text(markdown({'title':'Guide','scope':'global','permalink':'main/guide'},body),encoding='utf-8')
        catalog=PublishedSources(self.memory,dict(scope='global',permalinks=['main/guide']))
        first=catalog.read('main/guide')
        self.assertTrue(first.get('truncated'))
        second=catalog.read('main/guide',revision=first['revision'],start=first['next_offset'])
        self.assertEqual(first['text']+second['text'],body)
        with self.assertRaises(ValueError):
            catalog.read('main/guide',revision='previous',start=first['next_offset'])

    def test_r11_truncated_mcp_read_blocks_publication_and_keeps_coordinates(self):
        partial=dict(citation='main/guide',title='Guide',revision='v2',text='visible fragment',
                     source_bytes=64000,retained_bytes=16,truncated=True,next_offset=16)
        self.records=[dict(type='mcp',name='read_source',status='completed',server='published',
                           output=json.dumps(dict(structuredContent=partial)))]
        flow=ResearchWorkflow(self.memory,self.config,gateway_factory=self.gateway)
        result=flow.run(flow.create('question',mcp=True,source_policy='remote_only')['id'])
        self.assertEqual(result['sources'],[])
        self.assertEqual(result['answer']['status'],'insufficient_evidence')
        self.assertEqual(result['incomplete_sources'][0]['revision'],'v2')
        self.assertEqual(self.outbound,[])

    def web(self,count):
        self.records=[dict(type='web_search',status='completed',
                           sources=[dict(url='https://docs.example.org/'+str(i)) for i in range(count)])]
        flow=ResearchWorkflow(self.memory,self.config,gateway_factory=self.gateway,
                              source_loader=lambda url:dict(url=url,title=url,text='证'*59999+url[-1]))
        return flow.run(flow.create('question',web=True)['id'])

    def test_r12_answer_and_review_fit_real_gateway_bytes_and_keep_all_sources(self):
        self.config['otari']['models']['review']='review'
        self.config['otari']['max_request_bytes']=600000
        result=self.web(3)
        self.assertEqual(result['status'],'completed',result.get('error'))
        self.assertEqual(len(self.outbound),2)
        self.assertEqual(len(result['sources']),3)
        for raw in self.outbound:
            self.assertLessEqual(len(raw),600000)
            data=json.loads(json.loads(raw)['messages'][-1]['content'])
            self.assertEqual({s['permalink'] for s in data['sources']},
                             {s['permalink'] for s in result['sources']})
            self.assertEqual([s['excerpt'] for s in data['sources']],[s['excerpt'] for s in result['sources']])
        self.assertTrue(all(len(s['excerpt'])==60000 for s in result['sources']))

    def test_r12_even_repetitive_evidence_must_not_lose_the_middle(self):
        self.config['otari']['models']['review']='review'
        result=self.web(3)
        self.assertEqual(result['answer']['status'],'insufficient_evidence')
        self.assertEqual(len(self.outbound),0)
        self.assertTrue(result['evidence_budget']['recoverable'])
        self.assertTrue(all(len(s['excerpt'])==60000 for s in result['sources']))

    def test_r12_single_oversize_source_is_recoverable_before_an_answer_call(self):
        self.config['otari']['max_request_bytes']=16384
        result=self.web(1)
        self.assertEqual(result['status'],'completed',result.get('error'))
        self.assertEqual(result['answer']['status'],'insufficient_evidence')
        self.assertTrue(result['evidence_budget']['recoverable'])
        self.assertEqual(len(result['sources'][0]['excerpt']),60000)
        self.assertEqual(self.outbound,[])

    def test_r12_conflict_evidence_is_never_pruned_to_meet_the_budget(self):
        self.config['otari']['max_request_bytes']=16384
        sources=[dict(permalink='main/'+str(i),title='evidence',excerpt='项'*3200,excerpt_complete=True) for i in range(2)]
        observations=[dict(status='disputed',current_evidence=[],
                           conflicting_evidence=[dict(source=s['permalink'],quote='项') for s in sources])]
        recall=dict(evidence=dict(sources=sources,observations=observations))
        flow=ResearchWorkflow(self.memory,self.config,gateway_factory=self.gateway)
        with patch.object(self.memory,'reflect',return_value=recall):
            result=flow.run(flow.create('question')['id'])
        self.assertEqual(result['status'],'completed',result.get('error'))
        self.assertTrue(result['evidence_budget']['recoverable'])
        self.assertEqual(result['observations'],observations)
        self.assertEqual(self.outbound,[])
