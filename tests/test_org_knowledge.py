"""Knowledge proposals, immutable sources, scoped policy decisions and alternative evidence."""
from pathlib import Path
import sys,tempfile,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry,RegistryError
class KnowledgeFlows(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.r=OrgRegistry(Path(tmp.name)/'reg.db')
        self.a=self.r.enroll('T','writer')['token'];self.b=self.r.enroll('T','reader','reviewer')['token']
    def act(self,action,data,actor=None):
        try:return self.r.execute(actor or self.a,action,data)
        except RegistryError as exc:
            if str(exc)=='Unknown operation or unexpected/missing fields' and action.startswith('knowledge_'):
                self.fail(f'The team cannot perform the required {action} workflow')
            raise
    def source(self,id='guide',text='fee.max = 60\nMembers may submit reports.',when='2026-01-01T10:00:00Z'):
        return self.act('knowledge_sources',dict(scope='ops',source_id=id,text=text,fact_at=when))
    def draft(self,base=0,outcome='allow',**changes):
        data=dict(rule='R',scope='ops',text='Members may submit reports.',source='guide',base=base,
                  evidence=[dict(id='e',source='guide',quote='Members may submit reports.',stance='support')],
                  cases=[dict(id='normal',category='in_scope',facts={'operation':'submit'},expect='allow',evidence='e'),
                         dict(id='other',category='out_of_scope',facts={'operation':'unrelated'},expect='out_of_scope',evidence='e')],
                  policy={'clauses':[{'when':{'operation':'submit'},'outcome':outcome}],'default':'out_of_scope'})
        return self.act('knowledge_propose',{**data,**changes})
    def pub(self,r,v):return self.act('publish',{'rule':r,'version':v},self.b)
    def test_memevolve_failures_can_change_the_maintenance_recommendation(self):
        import json
        self.source()
        self.source('exception','Capture the fee waiver.')
        self.draft(evidence=[dict(id='e',source='guide',quote='Members may submit reports.',stance='support'),
                             dict(id='waiver',source='exception',quote='fee waiver',stance='support')])
        stats=dict(task_summaries=[dict(task_id='trial-1',is_correct=False,success=True)])
        self.source('analysis',json.dumps(dict(success=True,stats=stats)))
        params=dict(rule='R',version=1,limit=1,holdout=[dict(id='unseen-waiver',evidence='waiver')],
                    memevolve=dict(source='analysis',mapping={'trial-1':'waiver'}))
        try:
            result=self.act('knowledge_maintenance',params)
        except RegistryError as exc:
            self.fail(f'The reviewer cannot compare an experience-informed candidate: {exc}')
        self.assertEqual(result['recommended'],'observed_failures')
        self.assertEqual(result['strategies']['observed_failures']['covered'],['unseen-waiver'])
        self.assertEqual(result['analysis']['failed_tasks'],['trial-1'])
        self.assertEqual(result['status'],'proposed')

    def test_native_wikitrace_files_must_point_to_the_cited_turn(self):
        import json, os, subprocess
        from unittest.mock import patch
        self.source('guide','Members may submit reports.')
        self.draft()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'compilation').mkdir()
            step=root/'raw'/'step-0004'
            step.mkdir(parents=True)
            record=dict(step_id='step-0004',outcome='failure',body='The scope was missed.',
                        insight_items=[dict(title='Scope',guideline='Read scope.',applicability='')])
            (root/'compilation'/'compilations.jsonl').write_text(json.dumps(record)+'\n',encoding='utf8')
            (step/'solver.full.jsonl').write_text('{"text":"Unrelated."}\n{"text":"Members may submit reports."}\n',encoding='utf8')
            args=[sys.executable,str(Path(__file__).resolve().parents[1]/'app'/'memory_cli.py'),'org','--db',str(self.r.path),
                  'import-wikitrace','--corpus',folder,'--step','step-0004','--rule','R','--version','1','--evidence','e','--line']
            with patch.dict(os.environ,BRIDGE_MEMBER_TOKEN=self.a):
                bad=subprocess.run(args+['1'],capture_output=True,text=True)
                self.assertEqual(bad.returncode,1,bad.stderr)
                self.assertIn('registered original',json.loads(bad.stderr)['error'])
                good=subprocess.run(args+['2'],capture_output=True,text=True)
            self.assertEqual(good.returncode,0,good.stderr)
            report=self.act('knowledge_maintenance',dict(rule='R',version=1,limit=1))
            self.assertEqual(report['evidence'][0]['trace']['raw_locator'],dict(path='raw/step-0004/solver.full.jsonl',line=2))

    def test_wikitrace_evidence_and_case_based_maintenance(self):
        self.source('log', 'attempt 1 stopped at signoff')
        self.source()
        self.draft(evidence=[dict(id='log', source='log', quote='stopped at signoff', stance='oppose'),
                             dict(id='e', source='guide', quote='Members may submit reports.', stance='support')])
        record = dict(step_id='step-0004', outcome='failure', body='Run stopped.',
                      insight_items=[dict(title='Check signoff', guideline='Confirm approval.',
                                          applicability='Requests requiring signoff')])
        binding = dict(rule='R', version=1, evidence='log', record=record)
        self.assertTrue(self.act('knowledge_trace_bind', binding)['recorded'])
        self.assertFalse(self.act('knowledge_trace_bind', binding)['recorded'])
        with self.assertRaises(RegistryError):
            self.act('knowledge_trace_bind', {**binding, 'record': {**record, 'body':'Changed.'}})
        self.pub('R', 1)
        self.act('use', dict(rule='R', version=1, scope='ops', task='release', result='report'))
        self.act('result', dict(scope='ops',task='publish',result='manual'))
        self.act('derive',dict(scope='ops',parent_task='release',parent_result='report',task='publish',result='manual'))
        report = self.act('knowledge_maintenance',dict(rule='R',version=1,limit=1,
            holdout=[dict(id='review-example', evidence='e')]))
        self.assertEqual(report['evidence'][0]['original'], 'attempt 1 stopped at signoff')
        self.assertEqual(report['evidence'][0]['trace']['outcome'], 'failure')
        self.assertEqual(report['evidence'][0]['trace']['insight_items'][0]['guideline'], 'Confirm approval.')
        self.assertEqual([(x['task'], x['impact']) for x in report['dependents']],
                         [('release', 'direct'), ('publish','indirect')])
        self.assertEqual(report['recommended'], 'case_coverage')
        self.assertEqual(report['strategies']['case_coverage']['covered'], ['review-example'])
        self.assertEqual(report['status'], 'active')
        self.r.access_admin('project',team='T',scope='ops')
        with self.assertRaises(RegistryError):
            self.act('knowledge_maintenance',dict(rule='R',version=1,limit=1))

    def test_unresolved_objection_requires_independent_decision_and_addressed_new_version(self):
        self.source();self.draft()
        o=self.act('knowledge_object',dict(rule='R',version=1,source='guide',quote='fee.max = 60',note='Fee condition is absent.'),self.b)
        with self.assertRaises(RegistryError):self.pub('R',1)
        self.act('knowledge_decide',dict(objection_id=o['id'],disposition='incorporate',reason='Add a fee exception.'),self.b)
        with self.assertRaises(RegistryError):self.pub('R',1)
        v=self.draft(amends=1,reason='Fee condition added.',text='Members may submit reports subject to the fee condition.');self.pub('R',v['version'])
        view=self.act('knowledge_view',{'scope':'ops'})
        self.assertEqual(view['objections'][0]['decider'],'reader')
        self.assertEqual(view['bundles'][-1]['amends'],1)
        self.assertEqual(view['bundles'][-1]['author'],'writer')
    def test_source_conflicts_are_deduplicated_and_need_a_human_disposition(self):
        self.source();res=self.source('meeting','fee.max = 90','2026-03-01T00:00:00Z')
        self.source('meeting','fee.max = 90','2026-03-01T00:00:00Z')
        view=self.act('knowledge_view',{'scope':'ops'});self.assertEqual(len(view['conflicts']),1)
        f=view['conflicts'][0]; self.assertFalse(view['bundles']);self.assertEqual(f['status'],'open')
        self.assertIsNone(f['effective_at']);self.assertNotEqual(view['sources'][0]['fact_at'],view['sources'][0]['recorded_at'])
        with self.assertRaises(RegistryError):self.act('knowledge_conflict',{'id':f['id'],'disposition':'different_period','note':'Newer meeting.',})
        self.act('knowledge_conflict',{'id':f['id'],'disposition':'different_period','note':'Different event dates.'},self.b)
        self.assertEqual(self.act('knowledge_view',{'scope':'ops'})['conflicts'][0]['resolver'],'reader')
    def test_policy_diff_keeps_version_and_error_types_without_logging_personal_input(self):
        self.source();self.draft();self.pub('R',1);self.draft(1,'deny')
        diff=self.act('knowledge_policy_diff',dict(rule='R',old=1,new=2),self.b)
        self.assertEqual((diff['new']['false_deny'],diff['new']['false_allow']),(1,0))
        self.assertTrue(any(c['case']=='normal' and c['before']=='allow' and c['after']=='deny' for c in diff['cases']))
        ans=self.act('knowledge_evaluate',dict(rule='R',version=1,facts={'operation':'submit'}))
        self.assertEqual(ans['outcome'],'allow');self.assertTrue(ans['decision_id'])
        with self.assertRaises(RegistryError):
            self.act('knowledge_evaluate',dict(rule='R',version=1,facts={'operation':'submit','email':'not-retained'}))
        self.assertNotIn('facts',self.act('knowledge_view',{'scope':'ops'})['decisions'][0])
    def test_withdraw_one_alternative_joint_or_uncertain_support(self):
        self.source()
        for rule in ('A','B'):
            self.draft(rule=rule);self.pub(rule,1)
        for name,groups in [('alternative',[[{'rule':'A','version':1}],[{'rule':'B','version':1}]]),
                            ('joint',[[{'rule':'A','version':1},{'rule':'B','version':1}]]),
                            ('ambiguous',[[{'rule':'A','version':1,'kind':'human'}]])]:
            self.act('result',dict(scope='ops',task='T',result=name))
            self.act('knowledge_support',dict(scope='ops',task='T',result=name,groups=groups,base=0))
        self.act('withdraw',dict(rule='A',version=1,reason='Retired.'),self.b)
        for result,expected in [('alternative','supported'),('joint','unsupported'),('ambiguous','human_review')]:
            self.assertEqual(self.act('knowledge_support_status',dict(scope='ops',task='T',result=result))['state'],expected)
        self.assertEqual({r['result']:r['state'] for r in self.act('knowledge_view',{'scope':'ops'}).get('support_statuses',[])},
                         {'alternative':'supported','joint':'unsupported','ambiguous':'human_review'})
    def test_hidden_project_history_is_not_exposed_to_a_writer_in_another_scope(self):
        self.act('knowledge_sources',dict(scope='secret-review',source_id='guide',text='Members may submit reports.',fact_at='2026-01-01T00:00:00Z'))
        self.draft(scope='secret-review');self.pub('R',1)
        self.r.access_admin('project',team='T',scope='secret-review')
        self.source()
        with self.assertRaises(RegistryError) as denied:self.draft()
        self.assertEqual(denied.exception.status,403)
        self.assertNotIn('secret-review',str(denied.exception))
        self.assertNotIn('registered scope',str(denied.exception))
    def test_policy_prose_yields_unit_aware_and_deontic_candidate_pairs_with_originals(self):
        self.source('handbook','采购报销上限为 500 元。\n承办人必须登记访客。\nOperators must sign the ledger.\nTravel reimbursement limit is 400 EUR.')
        self.source('minutes','采购报销上限为 800 元。\n承办人不得登记访客。\nOperators must not sign the ledger.\nTravel reimbursement limit is 600 EUR.')
        fs=self.act('knowledge_view',{'scope':'ops'})['conflicts']
        self.assertEqual(len(fs),4)
        quotes=[[(e['quote'],e['unit']) for e in f['originals']] for f in fs]
        self.assertIn([('采购报销上限为 500 元。','CNY'),('采购报销上限为 800 元。','CNY')],quotes)
        self.source('second-copy','Visitors may present an ID.')
        self.source('third-copy','Visitors must present an ID.')
        self.assertEqual(len(self.act('knowledge_view',{'scope':'ops'})['conflicts']),4)
    def test_actual_opa_uses_the_frozen_bundle_and_records_only_the_decision(self):
        import os
        if not os.environ.get('BRIDGE_OPA_BINARY'):self.skipTest('Set host OPA v1 executable to exercise real backend')
        self.source();self.draft();self.pub('R',1)
        bundle=self.act('knowledge_policy_export',{'rule':'R','version':1})
        self.assertEqual(bundle['entrypoint'],'data.bridge.policy.decision')
        for operation,expected in [('submit','allow'),('unrelated','out_of_scope')]:
            input_={'rule':'R','version':1,'facts':{'operation':operation}}
            py=self.act('knowledge_evaluate',input_)
            opa=self.act('knowledge_evaluate',{**input_,'engine':'opa'})
            self.assertEqual((py['outcome'],opa['outcome'],opa['version']),(expected,expected,1))
            log=next(r for r in self.act('knowledge_view',{'scope':'ops'})['decisions'] if r['decision_id']==opa['decision_id'])
            self.assertEqual(log['engine'],'opa');self.assertNotIn('facts',log)
    def test_review_cannot_be_seeded_with_missing_or_fabricated_source_text(self):
        self.source()
        with self.assertRaises(RegistryError):
            self.act('knowledge_sources',dict(scope='ops',source_id='rumour',text='',fact_at='2026-02-01T00:00:00Z'))
        with self.assertRaises(RegistryError):
            self.draft(evidence=[dict(id='e',source='guide',quote='All approvals are automatic.',stance='support')])
        view=self.act('knowledge_view',{'scope':'ops'})
        self.assertEqual(([r['source_id'] for r in view['sources']],view['conflicts'],view['bundles']),(['guide'],[],[]))
    def test_replacing_a_basis_keeps_the_receipt_and_requires_project_review_for_delegated_edits(self):
        self.source()
        for rule in ('A','B'):
            self.draft(rule=rule);self.pub(rule,1)
        self.act('result',dict(scope='ops',task='deliver',result='v1'))
        self.r.access_admin('project',team='T',scope='ops')
        for member,level in [('writer','write'),('reader','write')]:
            self.r.access_admin('grant',team='T',scope='ops',subject_type='member',subject=member,level=level)
        basis=dict(scope='ops',task='deliver',result='v1',base=0,groups=[[{'rule':'A','version':1}]])
        with self.assertRaises(RegistryError):self.act('knowledge_support',basis,self.b)
        self.act('knowledge_support',basis)
        self.act('knowledge_support',{**basis,'base':1,'groups':[[{'rule':'B','version':1}]]})
        self.r.access_admin('grant',team='T',scope='ops',subject_type='member',subject='reader',level='review')
        changed=self.act('withdraw',dict(rule='A',version=1,reason='Retired.'),self.b)
        self.assertEqual(changed['direct_count'],0)
        self.assertTrue(any(u['rule']=='A' and u['result']=='v1' for u in self.act('view',{})['uses']))
        self.assertEqual(self.act('knowledge_support_status',dict(scope='ops',task='deliver',result='v1'))['state'],'supported')
    def test_denied_and_outside_examples_do_not_replace_an_explicit_in_scope_case(self):
        self.source()
        with self.assertRaises(RegistryError):self.draft(cases=[
            dict(id='denied',category='denied',facts={'operation':'private'},expect='deny',evidence='e'),
            dict(id='out',category='out_of_scope',facts={'operation':'irrelevant'},expect='out_of_scope',evidence='e')])
