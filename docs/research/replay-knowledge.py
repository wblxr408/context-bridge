"""Exercise the governed workflow over the real loopback HTTP API with synthetic records."""
import argparse,json,os,sys,tempfile,threading
from pathlib import Path
from urllib.request import Request,build_opener,ProxyHandler
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'app'))
from org_web import make_server
def run():
    with tempfile.TemporaryDirectory() as tmp:
        server=make_server(Path(tmp)/'registry.sqlite3',0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            base='http://127.0.0.1:'+str(server.server_port)
            members={m:server.registry.enroll('demo',m,role)['token'] for m,role in [('author','member'),('reviewer','reviewer')]}
            http=build_opener(ProxyHandler({}))
            def api(m,a,p):
                req=Request(base+'/api',data=json.dumps({'action':a,'data':p}).encode(),headers={'Authorization':'Bearer '+members[m],'Content-Type':'application/json','Origin':base})
                with http.open(req,timeout=20) as res:return json.load(res)
            scope='purchasing';r='reimbursement'
            s1=api('author','knowledge_sources',dict(scope=scope,source_id='minutes-A',text='采购报销上限为 500 元。',fact_at='2026-01-01T09:00:00+08:00'))
            s2=api('author','knowledge_sources',dict(scope=scope,source_id='minutes-B',text='采购报销上限为 800 元。',fact_at='2026-02-01T09:00:00+08:00'))
            proposal=dict(rule=r,scope=scope,base=0,text='正式采买可申请；借用设备不属此范围。',source='minutes-B',
                evidence=[dict(id='eB',source='minutes-B',quote='采购报销上限为 800 元。',stance='support'),dict(id='eA',source='minutes-A',quote='采购报销上限为 500 元。',stance='oppose')],
                cases=[dict(id='purchase',category='in_scope',facts={'operation':'purchase'},expect='allow',evidence='eB'),
                       dict(id='loan',category='out_of_scope',facts={'operation':'loan'},expect='out_of_scope',evidence='eB'),
                       dict(id='private',category='denied',facts={'operation':'private'},expect='deny',evidence='eB'),
                       dict(id='exception',category='exception',facts={'operation':'private','exception':'approved'},expect='allow',evidence='eB')],
                policy=dict(clauses=[dict(when={'operation':'purchase'},outcome='allow'),dict(when={'operation':'private'},outcome='deny')],default='out_of_scope'))
            p1=api('author','knowledge_propose',proposal)
            o=api('reviewer','knowledge_object',dict(rule=r,version=1,source='minutes-B',quote='采购报销上限为 800 元。',note='确认经批准的特殊领用另行处理。'))
            decision=api('reviewer','knowledge_decide',dict(objection_id=o['id'],disposition='incorporate',reason='在优先条款内明确例外。'))
            p2=api('author','knowledge_propose',{**proposal,'text':'正式采买及已批准特殊领用可申请。','amends':1,'reason':'补充已批准的例外。',
                'policy':{'clauses':[dict(when={'operation':'private','exception':'approved'},outcome='allow')]+proposal['policy']['clauses'],'default':'out_of_scope'}})
            diff=api('reviewer','knowledge_policy_diff',dict(rule=r,old=1,new=2))
            pub=api('reviewer','publish',dict(rule=r,version=2))
            f=api('author','knowledge_view',{'scope':scope})['conflicts'][0]
            resolved=api('reviewer','knowledge_conflict',dict(id=f['id'],disposition='different_period',note='两份会议记录的事实日期不同，由审核人确认当前组织规则。',rule=r,version=2))
            bundle=api('reviewer','knowledge_policy_export',dict(rule=r,version=2))
            called={}
            for engine in ['builtin','opa'] if os.environ.get('BRIDGE_OPA_BINARY') else ['builtin']:
                called[engine]=api('author','knowledge_evaluate',dict(rule=r,version=2,engine=engine,facts={'operation':'private','exception':'approved'}))
            # The public registry owns publication and historical review, including references declared below.
            for name in ('S','T'):
                api('author','propose',dict(rule=name,scope=scope,text='补充凭据。',source='登记人',base=0))
                api('reviewer','publish',dict(rule=name,version=1))
            groups={'alternative':[[{'rule':'S','version':1}],[{'rule':'T','version':1}]],
                    'joint':[[{'rule':'S','version':1},{'rule':'T','version':1}]],'interpretation':[[{'rule':'S','version':1,'kind':'human'}]]}
            for result,g in groups.items():
                api('author','result',dict(scope=scope,task='report',result=result))
                api('author','knowledge_support',dict(scope=scope,task='report',result=result,base=0,groups=g))
            impact=api('reviewer','withdraw',dict(rule='S',version=1,reason='适用范围有变。'))
            v=api('author','knowledge_view',{'scope':scope});outcomes={z['result']:z['state'] for z in v['support_statuses']}
            if outcomes!={'alternative':'supported','joint':'unsupported','interpretation':'human_review'}:raise AssertionError(outcomes)
            if diff['old']['false_deny']!=1 or diff['new']['false_deny']!=0 or any(z['outcome']!='allow' for z in called.values()):raise AssertionError('Unexpected policy result')
            return {'setting':'temporary loopback HTTP; synthetic software members; no human trial','source_registration':[s1,s2],
                'proposals':[p1,p2],'objection':o,'disposition':decision,'published':pub,'case_diff':diff,'resolved_conflict':resolved,
                'candidate_originals':v['conflicts'][0]['originals'],'exported_entrypoint':bundle['entrypoint'],'decisions':called,
                'recorded_decisions_without_input_facts':v['decisions'],'withdrawal':impact,'support_after_withdrawal':outcomes}
        finally:server.shutdown();server.server_close();thread.join()
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--out',required=True);dest=Path(p.parse_args().out)
    value=run()
    with dest.open('x',encoding='utf-8') as f:json.dump(value,f,ensure_ascii=False,indent=2)
    print(json.dumps({'decisions':{k:v['outcome'] for k,v in value['decisions'].items()},'support':value['support_after_withdrawal']},ensure_ascii=True))
