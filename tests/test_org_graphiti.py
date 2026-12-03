import sys
from pathlib import Path
from unittest import TestCase
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry,RegistryError
class GraphitiReadOnly(TestCase):
    def test_only_two_different_authorized_and_dated_originals_can_back_a_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg=OrgRegistry(Path(tmp)/'store.db');u=reg.enroll('t','librarian','reviewer')['token']
            def act(k,**p):
                try:return reg.execute(u,k,p)
                except RegistryError as exc:
                    if str(exc)=='Unknown operation or unexpected/missing fields':self.fail('Graph facts cannot be tied to approved originals')
                    raise
            eps=['00000000-0000-4000-a000-00000000000'+x for x in '12'];edges=['00000000-0000-4000-b000-00000000000'+x for x in '12']
            times=['2026-01-01T00:00:00Z','2026-02-01T00:00:00Z'];quotes=['采购报销上限为 500 元。','采购报销上限为 800 元。']
            facts=[]
            for i in (0,1):
                act('knowledge_sources',scope='docs',source_id='src'+str(i),text=quotes[i],fact_at=times[i])
                ep=dict(uuid=eps[i],group_id='trusted-project-docs',content=quotes[i],valid_at=times[i],created_at=times[i])
                act('knowledge_graphiti_bind',scope='docs',source='src'+str(i),episode=ep)
                facts.append(dict(uuid=edges[i],episodes=[eps[i]],name='SETS_MAX',fact='Description proposed by extractor',valid_at=times[i],created_at=times[i],expired_at=None,invalid_at=None,source_node_uuid=eps[0],target_node_uuid=eps[1]))
            def take(i,**changes):
                return act('knowledge_graphiti_read',scope='docs',response={'facts':[{**facts[i],**changes}]},citations=[{'edge':edges[i],'episode':eps[i],'quote':quotes[i]}])
            empty=act('knowledge_graphiti_read',scope='docs',response={'facts':[]},citations=[])
            self.assertEqual((empty['candidate_ids'],empty['new_observations']),([],0))
            self.assertEqual(take(0)['candidate_ids'],[])
            with self.assertRaises(RegistryError):take(1,valid_at=times[0])
            with self.assertRaises(RegistryError):take(1,group_id='other')
            with self.assertRaises(RegistryError):take(1,episodes=[eps[1],'00000000-0000-4000-a000-000000000003'])
            with self.assertRaises(RegistryError):
                act('knowledge_graphiti_read',scope='docs',response={'facts':[facts[1]]},
                    citations=[{'edge':edges[1],'episode':eps[1],'quote':'采购报销上限为 900 元。'}])
            two=take(1);self.assertEqual(len(two['candidate_ids']),1)
            self.assertEqual(take(1)['new_observations'],0)
            view=act('knowledge_view',scope='docs')
            self.assertEqual(len(view['conflicts']),1);self.assertEqual(view['bundles'],[])
            self.assertEqual(view['conflicts'][0]['graphiti_edges'],edges)
