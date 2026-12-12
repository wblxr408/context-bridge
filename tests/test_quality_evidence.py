"""Quality contract for generation, research handoff and reusable knowledge pages."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from memory_integration import dispatch
import test_mcp_governance_convergence as fixture
from admission import review
from memory_runtime import parse_note

GENERAL = 'ATLAS refunds normally go to the original payment account.'
EXCEPTION = 'For gift orders the refund goes to the gift recipient as store credit.'
DETAILS = 'Record the order reference and confirm delivery with the dispatch team. ' * 37
POLICY = GENERAL+'\n\n'+DETAILS+'\n\n'+EXCEPTION
SCOPE = 'D:/refund'


class EvidenceQuality(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixture.McpGovernanceConvergence()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.memory = f.memory
        self.path = f.source('local',POLICY+'\n\nDraft: a cash bonus applies to gift orders.')
        f.source('foreign','ATLAS refunds are paid in cash.',scope='D:/another')
        review(self.memory.db,parse_note(self.path,f.vault),'accepted',SCOPE,'Active clauses only',
               {'current_spans':[GENERAL,DETAILS,EXCEPTION],
                'effective_metadata':{'status':'accepted','type':'preference'}})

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

    def test_knowledge_page_can_publish_and_reuse_the_correct_exception(self):
        self.memory.page('gift-orders','ATLAS refunds',SCOPE,True,self.decide)
        saved=self.memory.page('gift-orders','ATLAS refunds',SCOPE)
        self.assertEqual(saved['content'],EXCEPTION)
        self.assertEqual(saved['citations'],['main/local'])

    def test_all_cited_rules_are_available_on_a_page_without_a_generator(self):
        rules={f'zone{i}':f'ZONAL clearance in sector {i} requires agent {chr(65+i)}.' for i in range(5)}
        for name,policy in rules.items():
            self.fixture.source(name,policy,scope=SCOPE)
        saved=self.memory.page('routing','ZONAL',SCOPE,True)
        self.assertCountEqual(saved['citations'],['main/'+name for name in rules])
        self.assertCountEqual(saved['content'].split('\n\n'),list(rules.values()))

    def test_repeated_copies_of_one_source_cannot_create_a_new_quote(self):
        def invented(evidence):
            return dict(answer=EXCEPTION,citations=['main/local'],
                        support=[dict(citation='main/local',quote=EXCEPTION+'\n\n'+GENERAL)])
        with self.assertRaises(ValueError):
            self.memory.reflect('ATLAS refunds',SCOPE,invented)
