"""Exercise official SearchResults serialization with two synthetic authorized originals."""
from pathlib import Path
import argparse,json,sys,tempfile
from uuid import UUID
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'app'))
from org_rules import OrgRegistry

def run(upstream):
    sys.path[:0]=[str(upstream/'server'),str(upstream)]
    from graph_service.dto.retrieve import SearchResults
    with tempfile.TemporaryDirectory() as d:
        registry=OrgRegistry(Path(d)/'local.db')
        member=registry.enroll('research','reviewer','reviewer')['token']
        def call(action,**data):return registry.execute(member,action,dict(scope='purchase',**data))
        facts=[];citations=[];receipts=[]
        for i,limit in enumerate((500,800),1):
            quote=f'采购报销上限为 {limit} 元。';when=f'2026-0{i}-01T00:00:00Z'
            source=f'purchase-{i}';episode=str(UUID(int=i));edge=str(UUID(int=i+2))
            call('knowledge_sources',source_id=source,text=quote,fact_at=when)
            call('knowledge_graphiti_bind',source=source,episode=dict(uuid=episode,
                 group_id='purchase-records',content=quote,valid_at=when,created_at=when))
            payload=dict(uuid=edge,name='AMOUNT_LIMIT',fact='Extraction supplied by a graph.',
                episodes=[episode],valid_at=when,created_at=when,expired_at=None,invalid_at=None,
                source_node_uuid=str(UUID(int=5)),target_node_uuid=str(UUID(int=6)))
            facts.append(payload);citations.append(dict(edge=edge,episode=episode,quote=quote))
        def upstream_json(rows):
            return json.loads(SearchResults.model_validate({'facts':rows}).model_dump_json())
        for i in range(2):
            receipts.append(call('knowledge_graphiti_read',response=upstream_json(facts[i:i+1]),citations=citations[i:i+1]))
        repeat=call('knowledge_graphiti_read',response=upstream_json(facts),citations=citations)
        current=call('knowledge_view');f,=current['conflicts']
        assert receipts[0]['candidate_ids']==[] and receipts[1]['candidate_ids']==[f['id']]
        assert len(f['graphiti_edges'])==2 and not current['bundles'] and repeat['new_observations']==0
        return {'upstream_model':f'{SearchResults.__module__}.{SearchResults.__name__}',
            'source_commit':'736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2','upstream_server_contacted':False,
            'materials':'two synthetic Chinese originals','reads':receipts,'repeat':repeat,'conflict':f,
            'authoritative_rules_created':len(current['bundles'])}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--upstream',required=True,type=Path);p.add_argument('--out',required=True,type=Path)
    args=p.parse_args();data=run(args.upstream.resolve())
    with args.out.open('x',encoding='utf-8') as file:json.dump(data,file,ensure_ascii=False,indent=2)
    print(data['upstream_model'],data['reads'])
