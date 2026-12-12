"""Single-request cost and evidence boundaries of reflection and page generation."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import derived_pages
import memory_runtime
from admission import review
from admission_fixture import admit_note
from memory_runtime import parse_note
import test_mcp_governance_convergence as fixture


SCOPE='D:/refund'
QUERY='ATLAS refunds'
EXCEPTION='Gift orders use store credit.'
OTHER='ATLAS refunds use cash for approved returns.'
PREFIX='ATLAS refunds\n\n'+'Confirm the delivery reference. '*55+'\n\n'
APPROVED=PREFIX+'\x1b[32m'+EXCEPTION+'\x1b[0m'
PROCESSED=PREFIX+EXCEPTION
SOURCE='main/local'


class ReflectionCost(unittest.TestCase):
    def setUp(self):
        f=self.f=fixture.McpGovernanceConvergence()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.memory=f.memory
        self.path=f.source('local',APPROVED+'\n\n'+OTHER,approved=False)
        self.authorize(APPROVED,'initial')
        f.source('unreviewed',OTHER,approved=False)
        f.source('elsewhere',OTHER,scope='D:/other')

    def authorize(self,span,reason,*,scope=SCOPE,decision='accepted'):
        review(self.memory.db,parse_note(self.path,self.f.vault),decision,scope,reason,
               {'current_spans':[span],'effective_metadata':{'status':'accepted','type':'preference'}})

    def answer(self,evidence):
        self.assertEqual([(r['permalink'],r['excerpt'],r['excerpt_complete']) for r in evidence['sources']],
                         [(SOURCE,PROCESSED,True)])
        self.assertEqual(evidence['allowed_citations'],[SOURCE])
        self.assertEqual(evidence['residue']['loss']['total_source_bytes'],len(PROCESSED.encode()))
        return dict(answer=EXCEPTION,citations=[SOURCE],support=[dict(citation=SOURCE,quote=EXCEPTION)])

    def test_one_pass_per_request_for_reflection_and_page_preserves_approved_tail(self):
        for operation in ('reflection','page','local'):
            with self.subTest(operation=operation),patch.object(memory_runtime,'sanitize_capture',
                    wraps=memory_runtime.sanitize_capture) as capture:
                if operation=='page':
                    page=self.memory.page('returns',QUERY,SCOPE,True,self.answer)
                    self.assertEqual((page['status'],page['content'],page['citations']),('current',EXCEPTION,[SOURCE]))
                elif operation=='local':
                    result=self.memory.reflect(QUERY,SCOPE)
                    self.assertEqual(result['answer'],PROCESSED)
                    self.answer(result['evidence'])
                else:
                    result=self.memory.reflect(QUERY,SCOPE,self.answer)
                    self.assertEqual(result['answer'],EXCEPTION)
                    self.assertTrue(result['validation']['accepted'])
                processed=sum(len(c.args[0]) for c in capture.call_args_list if c.args[0] in (APPROVED,PROCESSED))
                self.assertEqual(processed,len(APPROVED),'full selected text processed more than once')

    def test_review_change_after_retrieval_cannot_deliver_an_old_body(self):
        # A reviewer commits while the host checks the cited rule authorities.
        original=derived_pages.rule_inputs
        for change in ('narrow','reapprove','revoke','move'):
            with self.subTest(change=change):
                self.authorize(APPROVED,'review before '+change)
                sent=[]
                changes=[change]
                def authority(*args):
                    if changes:
                        changes.pop()
                        self.authorize(OTHER if change=='narrow' else APPROVED,change,
                                       decision='rejected' if change=='revoke' else 'accepted',
                                       scope='D:/other' if change=='move' else SCOPE)
                    return original(*args)

                def generate(evidence):
                    sent.append(evidence['sources'][0]['permalink'])
                    return {'status':'insufficient_evidence'}

                with patch.object(derived_pages,'rule_inputs',authority):
                    with self.assertRaises(ValueError):
                        self.memory.reflect(QUERY,SCOPE,generate)
                self.assertEqual(sent,[])
                retry=self.memory.reflect(QUERY,SCOPE)
                if change in ('move','revoke'):
                    self.assertEqual(retry['status'],'insufficient_evidence')
                else:
                    self.assertEqual(retry['answer'],OTHER if change=='narrow' else PROCESSED)

    def test_unannounced_replacement_at_rule_read_is_not_delivered(self):
        original=derived_pages.rule_inputs
        sent=[]
        def replace(*args):
            self.path.write_text(OTHER,encoding='utf-8')
            return original(*args)
        def generate(evidence):
            sent.append(evidence['sources'][0]['permalink'])
            return {'status':'insufficient_evidence'}
        with patch.object(derived_pages,'rule_inputs',replace):
            result=self.memory.page('returns',QUERY,SCOPE,True,generate)
        self.assertEqual(sent,[])
        self.assertEqual((result['status'],result['error']['kind'],result['content']),
                         ('refresh_rejected','source_changed_during_generation',None))

    def test_retrieval_retry_disposes_of_first_source_before_generation(self):
        validate=self.memory.validate_sources
        changed=[]
        def replace(bindings):
            if not changed:
                changed.append(self.f.source('replacement',OTHER))
                self.path.write_text('Unreviewed content.',encoding='utf-8')
            return validate(bindings)
        with patch.object(self.memory,'validate_sources',replace):
            result=self.memory.reflect(QUERY,SCOPE)
        self.assertEqual((result['answer'],result['citations']),(OTHER,['main/replacement']))
        self.assertEqual(result['evidence']['residue']['loss']['total_source_bytes'],len(OTHER.encode()))

    def test_changed_review_during_generation_still_blocks_publication(self):
        def changed(evidence):
            response=self.answer(evidence)
            self.authorize(OTHER,'replace authorized span')
            return response
        result=self.memory.page('returns',QUERY,SCOPE,True,changed)
        self.assertEqual((result['status'],result['error']['kind'],result['content']),
                         ('refresh_rejected','source_changed_during_generation',None))
        self.assertEqual(self.memory.page('returns',QUERY,SCOPE,True)['content'],OTHER)

    def test_default_scope_uses_legacy_whole_note_review_and_excludes_candidate(self):
        body='LegacyRoute requires a human reviewer.'
        path=self.f.source('global',body,scope='global',approved=False,status='verified')
        self.f.source('pending','LegacyRoute can bypass review.',approved=False,scope='global')
        review(self.memory.db,parse_note(path,self.f.vault),'accepted','global','Full source review',
               [{'source':'manual'}])
        result=self.memory.reflect('LegacyRoute')
        self.assertEqual((result['answer'],result['citations']),(body,['main/global']))

    def test_observation_only_proof_withdrawn_at_handoff_is_not_delivered(self):
        quote='Delivery via air for dispatch.'
        saved=self.memory.retain('route',[dict(subject='Dispatch',predicate='route',value='air',
            quote=quote,source='user',scope=SCOPE,kind='preference')],{'user':quote})
        path=Path(saved['source'])
        admit_note(self.memory,path)
        # The literal conjunction excludes this fact from ranked sources but
        # its subject is still relevant to the independent observation channel.
        query='"Dispatch" AND "warehouse"'
        prior=self.memory.reflect(query,SCOPE)
        self.assertEqual(prior['evidence']['sources'],[])
        self.assertEqual(prior['evidence']['observations'][0]['current'],'air')
        original=derived_pages.rule_inputs
        sent=[]
        def retire(*args):
            review(self.memory.db,parse_note(path,self.f.vault),'rejected',SCOPE,'withdrawn',
                   {'reason':'retired'})
            return original(*args)
        def generate(evidence):
            sent.append(evidence['observations'][0]['current'])
            return {'status':'insufficient_evidence'}
        with patch.object(derived_pages,'rule_inputs',retire):
            result=self.memory.page('routing',query,SCOPE,True,generate)
        self.assertEqual(sent,[])
        self.assertEqual((result['status'],result['error']['kind'],result['content']),
                         ('refresh_rejected','source_changed_during_generation',None))

    def test_generator_cannot_make_a_quote_true_by_editing_its_input(self):
        def changed(evidence):
            evidence['sources'][0]['excerpt']=OTHER
            return dict(answer=OTHER,citations=[SOURCE],support=[dict(citation=SOURCE,quote=OTHER)])
        with self.assertRaises(ValueError):
            self.memory.reflect(QUERY,SCOPE,changed)

    def test_current_event_and_independent_proofs_remain_distinct_from_old_history(self):
        for i,value in enumerate(('mail','air','air'),1):
            quote='Delivery via '+value+' for dispatch.'
            result=self.memory.retain('route-'+str(i),[dict(subject='Dispatch',predicate='route',
                value=value,quote=quote,source='user',scope=SCOPE,kind='preference')],
                {'user':quote},occurred_at='2026-01-0'+str(i)+'T08:00:00+00:00')
            admit_note(self.memory,Path(result['source']))

        def generate(evidence):
            observation,=evidence['observations']
            self.assertEqual([r['value'] for r in observation['history']],['mail','air','air'])
            self.assertEqual([r['value'] for r in observation['current_evidence']],['air','air'])
            citations=[r['source'] for r in observation['current_evidence']]
            self.assertEqual(evidence['allowed_citations'],citations)
            self.assertEqual([r['excerpt'] for r in evidence['sources']],['air\n\n> Delivery via air for dispatch.'])
            return dict(answer='air',citations=citations,
                        support=[dict(citation=c,quote='Delivery via air for dispatch.') for c in citations])
        result=self.memory.reflect('Dispatch',SCOPE,generate)
        self.assertTrue(result['validation']['accepted'])
        self.assertEqual(len(set(result['citations'])),2)
