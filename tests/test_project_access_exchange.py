import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry, RegistryError

class Projects(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.r=OrgRegistry(Path(self.tmp.name)/'team.sqlite')
        self.tokens={m:self.r.enroll('co',m,'reviewer' if m in ('review','other') else 'member')['token'] for m in ('amy','review','other')}
    def act(self,m,a,**d):return self.r.execute(self.tokens[m],a,d)
    def publish(self,name,scope):
        self.act('amy','propose-reviewed',rule=name,scope=scope,base=0,text='Need invoice',source='guide §2',
                 source_text='An invoice is required for purchases.',fact_at='2026-12-01T12:00:00Z',
                 quote='An invoice is required for purchases.',operation='purchase request',outside_operation='room booking',outcome='allow')
        self.act('review','publish',rule=name,version=1)
    def denied(self,fun):
        with self.assertRaises(RegistryError) as e:fun()
        self.assertIn(e.exception.status,(403,404))
    def test_department_grant_revocation_filters_old_references_and_sponsored_actor(self):
        self.publish('proof','finance')
        self.r.access_admin('project',team='co',scope='finance')
        self.r.access_admin('department-member',team='co',department='accounts',member='amy',enabled=True)
        self.r.access_admin('grant',team='co',scope='finance',subject_type='department',subject='accounts',level='write')
        self.r.access_admin('grant',team='co',scope='finance',subject_type='member',subject='review',level='review')
        self.tokens['bot']=self.r.assign_agent('co','bot','amy','finance')['token']
        d=dict(scope='finance',rule='proof',version=1)
        self.assertEqual(self.act('bot','rule-read',**d)['text'],'Need invoice')
        self.assertEqual(self.act('other','view')['rules'],[])
        self.assertFalse(self.act('other','view')['events'])
        self.denied(lambda:self.act('other','propose-reviewed',scope='open',rule='proof',base=1,text='edited',source='x',source_text='quoted',quote='quoted',fact_at='2026-12-02T00:00:00Z',operation='x',outside_operation='y',outcome='deny'))
        self.r.access_admin('department-member',team='co',department='accounts',member='amy',enabled=False)
        for m in ('bot','amy'):self.denied(lambda:self.act(m,'rule-read',**d))
        self.assertEqual(self.act('review','rule-read',**d)['status'],'active')
    def test_exact_version_export_and_actual_use_are_distinct(self):
        self.publish('proof','finance')
        ref=dict(scope='finance',rule='proof',version=1)
        self.assertEqual(self.act('amy','rule-read',**ref)['source'],'guide §2')
        self.assertEqual(self.act('amy','view')['uses'],[])
        self.act('amy','use',**ref,task='purchase',result='voucher@1')
        self.act('amy','result',scope='finance',task='summary',result='week@1')
        self.act('amy','derive',scope='finance',parent_task='purchase',parent_result='voucher@1',task='summary',result='week@1')
        self.act('amy','result',scope='finance',task='unlinked',result='unknown@1')
        prov=self.act('amy','lineage-export',scope='finance',format='prov-json')['document']
        self.assertEqual((len(prov['used']),len(prov['wasDerivedFrom'])),(1,1))
        self.assertTrue(any(e.get('cb:evidence')=='unknown' for e in prov['entity'].values()))
        ol=self.act('amy','lineage-export',scope='finance',format='openlineage')['events']
        self.assertEqual(sorted(len(e['inputs']) for e in ol),[0,1,1])
        self.act('review','withdraw',rule='proof',version=1,reason='policy changed')
        history=self.act('amy','rule-read',**ref)
        self.assertEqual(history['status'],'withdrawn');self.assertNotIn('text',history)
    def test_external_identity_requires_verified_live_claims_and_mapping(self):
        self.publish('proof','finance');self.r.access_admin('identity',team='co',member='amy',issuer='https://id.example/realms/work',subject='subject-17')
        with patch('org_access.introspect',return_value=('https://id.example/realms/work','subject-17')):
            self.assertEqual(self.r.execute('oidc:issued-token','view',{})['member'],'amy')
            self.r.revoke('co','amy')
            with self.assertRaises(RegistryError):self.r.execute('oidc:issued-token','view',{})


    def test_offline_enqueue_requires_durable_local_authority_and_relation_export_respects_revocation(self):
        self.r.access_admin('identity',team='co',member='amy',issuer='https://id.example/realms/work',subject='id-1')
        with patch('org_access.introspect',return_value=('https://id.example/realms/work','id-1')):
            with self.assertRaises(RegistryError) as e:self.r.execute('oidc:short-session','workflow-enqueue',{})
            self.assertEqual(e.exception.status,403)
        self.r.access_admin('project',team='co',scope='quality')
        self.r.access_admin('department-member',team='co',member='amy',department='qa',enabled=True)
        self.r.access_admin('grant',team='co',scope='quality',subject_type='department',subject='qa',level='review')
        x=self.r.access_admin('export-relations',team='co')
        subject=x['ids']['members']['amy'];dept=x['ids']['departments']['qa'];project=x['ids']['projects']['quality']
        tuples=x['tuples']
        self.assertIn({'user':subject,'relation':'member','object':dept},tuples)
        self.assertIn({'user':dept+'#member','relation':'review_grant','object':project},tuples)
        self.assertNotIn({'user':subject,'relation':'qualified_reviewer','object':project},tuples)
        self.r.revoke('co','amy')
        y=self.r.access_admin('export-relations',team='co')
        self.assertFalse(any(row['user']==subject for row in y['tuples']))
