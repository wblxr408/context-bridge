"""Quality contract for generation, research handoff and reusable knowledge pages."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from memory_integration import dispatch
import test_memory_features as fixture

GENERAL = 'ATLAS refunds normally go to the original payment account.'
EXCEPTION = 'For gift orders the refund goes to the gift recipient as store credit.'
DETAILS = 'Record the order reference and confirm delivery with the dispatch team. ' * 37
POLICY = GENERAL+'\n\n'+DETAILS+'\n\n'+EXCEPTION
SCOPE = 'D:/refund'


class EvidenceQuality(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixture.MemoryFeatures()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.memory = f.memory
        f.note('local',POLICY,scope=SCOPE)
        f.note('foreign','ATLAS refunds are paid in cash.',scope='D:/another')

    def decide(self, evidence):
        # A consumer can only cite rules actually present in its source material.
        visible = {item['permalink']:item['excerpt'] for item in evidence['sources']}
        self.assertEqual(visible,{'main/local':POLICY})
        return dict(answer=EXCEPTION,citations=['main/local'],
                    support=[dict(citation='main/local',quote=EXCEPTION)])

    def test_default_recall_exposes_the_applicable_rule_while_compact_is_explicit(self):
        def recall(**options):
            answer = dispatch(self.memory,'memory_recall',dict(query='ATLAS refunds',scope=SCOPE,
                                                               mode='text',**options))
            return answer['structuredContent']['result']['results'][0]
        self.assertEqual(recall()['excerpt'], POLICY)
        small=recall(compact=True)
        self.assertFalse(small['excerpt_complete'])
        self.assertLess(len(small['excerpt']),len(POLICY))
        self.assertEqual(small['permalink'],'main/local')

    def test_research_receives_the_same_evidence_as_direct_generation(self):
        result = self.memory.reflect('ATLAS refunds',SCOPE)
        self.decide(result['evidence'])
        self.assertEqual(self.memory.reflect('ATLAS refunds',SCOPE,self.decide)['answer'],EXCEPTION)

    def test_vector_match_near_the_end_cannot_claim_a_missing_prefix(self):
        class LateMatch:
            def embed(self, texts):
                return [[0,1]]*(len(texts)-1)+[[1,0]]
            def rerank(self, query, texts):
                return [1]*len(texts)
        body=EXCEPTION+'\n\n'+DETAILS[:720]+GENERAL
        self.fixture.note('short',body,scope='D:/short')
        self.memory.models=LateMatch()
        result=self.memory.recall('ATLAS',scope='D:/short',compact=True)['results'][0]
        self.assertLess(len(result['excerpt']),len(body))
        self.assertFalse(result['excerpt_complete'])

    def test_knowledge_page_can_publish_and_reuse_the_correct_exception(self):
        self.memory.page('gift-orders','ATLAS refunds',SCOPE,True,self.decide)
        saved=self.memory.page('gift-orders','ATLAS refunds',SCOPE)
        self.assertEqual(saved['content'],EXCEPTION)
        self.assertEqual(saved['citations'],['main/local'])

    def test_all_cited_rules_are_available_on_a_page_without_a_generator(self):
        rules={f'zone{i}':f'ZONAL clearance in sector {i} requires agent {chr(65+i)}.' for i in range(5)}
        for name,policy in rules.items():
            self.fixture.note(name,policy,scope=SCOPE)
        saved=self.memory.page('routing','ZONAL',SCOPE,True)
        self.assertCountEqual(saved['citations'],['main/'+name for name in rules])
        self.assertCountEqual(saved['content'].split('\n\n'),list(rules.values()))
