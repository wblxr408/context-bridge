"""Authority-owned rule snapshots and scoped exports of recorded provenance only."""
import base64
import json
from datetime import datetime,timezone
from urllib.parse import quote
from org_access import require_scope

ACTIONS={'rule-read','lineage-export'}
def _id(kind,*parts):
    raw=json.dumps(parts,ensure_ascii=False,separators=(',',':')).encode()
    return 'cb:'+kind+'_'+base64.urlsafe_b64encode(raw).decode().rstrip('=')

def execute(db,team,member,role,action,data):
    from org_rules import RegistryError, clean
    fields={'scope','rule','version'} if action=='rule-read' else {'scope','format'}
    if not isinstance(data,dict) or set(data)!=fields:raise RegistryError(400,'Unexpected reference fields')
    scope=clean(data['scope'],'scope');require_scope(db,team,member,scope,'read')
    if action=='rule-read':
        rule=clean(data['rule'],'rule');v=data['version']
        if type(v) is not int or not 0<v<2**63:raise RegistryError(400,'Invalid pinned version')
        row=db.execute("""SELECT status,text,source FROM rules WHERE team=? AND scope=? AND rule=? AND version=?
                      AND status IN ('active','withdrawn','superseded')""",(team,scope,rule,v)).fetchone()
        if not row:raise RegistryError(404,'No published version at this reference')
        out=dict(schema='context-bridge.rule.v1',team=team,scope=scope,rule=rule,version=v,status=row['status'])
        if row['status']=='active':out.update(text=row['text'],source=row['source'] or None,
                                               evidence='recorded' if row['source'] else 'unknown')
        return out
    if role=='agent':raise RegistryError(403,'Human export permission required')
    fmt=data['format']
    if fmt not in ('prov-json','openlineage'):raise RegistryError(400,'Unknown export format')
    results=db.execute('SELECT task,result,owner FROM results WHERE team=? AND scope=? ORDER BY task,result',(team,scope)).fetchall()
    uses=db.execute("""SELECT u.task,u.result,u.rule,u.version,u.member,r.status,r.source FROM uses u
        JOIN rules r USING(team,rule,version) WHERE u.team=? AND u.scope=? ORDER BY u.task,u.result,u.rule,u.version""",(team,scope)).fetchall()
    edges=db.execute('SELECT parent_task,parent_result,task,result FROM derivations WHERE team=? AND scope=? ORDER BY task,result,parent_task,parent_result',(team,scope)).fetchall()
    prefix='https://github.com/wblxr408/context-bridge#'
    doc={k:{} for k in ('entity','activity','agent','used','wasGeneratedBy','wasDerivedFrom','wasAssociatedWith')}
    doc['prefix']={'cb':prefix}
    def key(kind,*xs):return _id(kind,team,scope,*xs)
    ns='context-bridge://'+quote(team,safe='')+'/'+quote(scope,safe='')
    ds=lambda k:{'namespace':ns,'name':k}
    inputs={};refs={};now=datetime.now(timezone.utc).isoformat()
    for task,result,owner in results:
        item=key('result',task,result);person=key('member',owner);work=key('activity',task,result)
        doc['entity'][item]={'prov:label':result,'cb:task':task,'cb:scope':scope,'cb:evidence':'unknown'}
        doc['agent'][person]={'prov:label':owner}
        doc['activity'][work]={'prov:label':task}
        doc['wasGeneratedBy'][key('generation',task,result)]={'prov:entity':item,'prov:activity':work}
        doc['wasAssociatedWith'][key('association',task,result)]={'prov:activity':work,'prov:agent':person}
        inputs[item]=[]
        refs[work]=dict(kind='activity',team=team,scope=scope,task=task,result=result)
        refs[item]=dict(kind='result',team=team,scope=scope,task=task,result=result,input_coverage='unknown')
    for task,result,rule,v,actor,status,source in uses:
        rid=key('rule',rule,v); item=key('result',task,result)
        refs[rid]=dict(kind='rule',team=team,scope=scope,rule=rule,version=v,status=status,
                       source=source or None,evidence='recorded' if source else 'unknown')
        doc['entity'][rid]={'prov:label':rule,'cb:version':v,'cb:status':status,'cb:source':source or 'unknown'}
        doc['used'][key('use',task,result,rule,v)]={'prov:activity':key('activity',task,result),'prov:entity':rid,'cb:recordedBy':actor}
        doc['entity'][item]['cb:evidence']='recorded';inputs[item].append(ds(rid))
    for pt,pr,t,r in edges:
        item=key('result',t,r); parent=key('result',pt,pr)
        doc['wasDerivedFrom'][key('derivation',t,r,pt,pr)]={'prov:generatedEntity':item,'prov:usedEntity':parent}
        doc['entity'][item]['cb:evidence']='recorded';inputs[item].append(ds(parent))
    if fmt=='prov-json':return {'format':fmt,'document':doc}
    # A JobEvent describes recorded design lineage. Export is not evidence of a new run.
    for item,incoming in inputs.items():
        if incoming:
            refs[item]['input_coverage']='recorded_links_only'
    # The lookup belongs to our export envelope, not to an OpenLineage job facet.
    # A receiver may post individual events while retaining this mapping alongside them.
    return {'format':fmt,'references':refs,'unknown_inputs':[k for k,v in inputs.items() if not v],
        'events':[{'producer':'https://github.com/wblxr408/context-bridge','schemaURL':'https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/JobEvent',
            'eventTime':now,'job':ds(key('activity',t,r)),'inputs':inputs[key('result',t,r)],'outputs':[ds(key('result',t,r))]} for t,r,_ in results]}
