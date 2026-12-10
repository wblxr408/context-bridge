"""Scoped case deliberation, source conflicts, deterministic decisions and declared support.
The caller supplies an authenticated identity and a transaction. No client identity is trusted.
"""
from datetime import datetime, timezone
import json
import uuid
from org_knowledge_engines import claim_lines, clashes, package, call_opa
import org_graphiti_read
import org_memory_review
import org_memory_runtime

SCHEMA="""
CREATE TABLE IF NOT EXISTS kn_sources(
 team TEXT,scope TEXT,source_id TEXT,body TEXT NOT NULL,fact_at TEXT NOT NULL,recorded_at TEXT NOT NULL,
 recorder TEXT NOT NULL,PRIMARY KEY(team,scope,source_id));
CREATE TABLE IF NOT EXISTS kn_claims(
 team TEXT,scope TEXT,source_id TEXT,topic TEXT,value TEXT NOT NULL,quote TEXT NOT NULL,
 PRIMARY KEY(team,scope,source_id,topic),FOREIGN KEY(team,scope,source_id) REFERENCES kn_sources);
CREATE INDEX IF NOT EXISTS kn_claim_topic ON kn_claims(team,scope,topic);
CREATE TABLE IF NOT EXISTS kn_claim_details(
 team TEXT,scope TEXT,source_id TEXT,topic TEXT,kind TEXT NOT NULL,unit TEXT,
 PRIMARY KEY(team,scope,source_id,topic),FOREIGN KEY(team,scope,source_id,topic) REFERENCES kn_claims);
CREATE TABLE IF NOT EXISTS kn_conflicts(
 id INTEGER PRIMARY KEY,team TEXT,scope TEXT,topic TEXT,first_source TEXT,second_source TEXT,
 noticed_at TEXT NOT NULL,status TEXT NOT NULL,resolver TEXT,note TEXT,resolved_at TEXT,
 linked_rule TEXT,linked_version INTEGER,effective_at TEXT,
 UNIQUE(team,scope,topic,first_source,second_source));
CREATE TABLE IF NOT EXISTS kn_bundles(
 team TEXT,rule TEXT,version INTEGER,scope TEXT,author TEXT,evidence TEXT,cases TEXT,policy TEXT,
 amends INTEGER,reason TEXT,PRIMARY KEY(team,rule,version),FOREIGN KEY(team,rule,version) REFERENCES rules);
CREATE TABLE IF NOT EXISTS kn_objections(
 id INTEGER PRIMARY KEY,team TEXT,scope TEXT,rule TEXT,version INTEGER,member TEXT,
 source TEXT,quote TEXT,note TEXT,status TEXT,decider TEXT,decision_note TEXT,
 FOREIGN KEY(team,rule,version) REFERENCES kn_bundles);
CREATE TABLE IF NOT EXISTS kn_decisions(
 decision_id TEXT PRIMARY KEY,team TEXT,scope TEXT,rule TEXT,version INTEGER,
 member TEXT,outcome TEXT,clause_no INTEGER,at TEXT,FOREIGN KEY(team,rule,version) REFERENCES kn_bundles);
CREATE TABLE IF NOT EXISTS kn_support(
 team TEXT,scope TEXT,task TEXT,result TEXT,revision INTEGER,groups_json TEXT,
 owner TEXT,at TEXT,PRIMARY KEY(team,scope,task,result,revision),
 FOREIGN KEY(team,scope,task,result) REFERENCES results);
CREATE TABLE IF NOT EXISTS kn_engines(decision_id TEXT PRIMARY KEY REFERENCES kn_decisions,engine TEXT NOT NULL);
"""+org_graphiti_read.SCHEMA+org_memory_review.SCHEMA+org_memory_runtime.SCHEMA
ACTIONS=frozenset('knowledge_graphiti_bind knowledge_graphiti_read knowledge_propose knowledge_object knowledge_decide knowledge_sources knowledge_conflict knowledge_policy_diff knowledge_policy_export knowledge_evaluate knowledge_support knowledge_support_status knowledge_view'.split())
ACTIONS = ACTIONS | {'knowledge_trace_bind','knowledge_maintenance','knowledge_memory'}
OUTCOMES={'allow','deny','out_of_scope','review'}
FACTS={'operation','kind','region','channel','clearance','exception','unit','classification','urgency','category'}
def fail(code,msg):
    from org_rules import RegistryError
    raise RegistryError(code,msg)
def audit(*args,**kwargs):
    from org_rules import audit as record_event
    return record_event(*args,**kwargs)
def now():return datetime.now(timezone.utc).isoformat()
def enc(value):return json.dumps(value,ensure_ascii=False,separators=(',',':'),sort_keys=True)
def shape(data,required,optional=''):
    required=set(required.split());optional=set(optional.split())
    if not isinstance(data,dict) or not required<=data.keys() or data.keys()-required-optional:
        fail(400,'Missing or unexpected knowledge fields')
def text(v,limit=240):
    if not isinstance(v,str) or not v.strip() or len(v)>limit or '\x00' in v:fail(400,'Invalid or overlong knowledge text')
    return v.strip()
def enum(v,choices):
    if not isinstance(v,str) or v not in choices:fail(400,'Unknown knowledge value')
    return v
def num(v,minimum=1):
    if type(v) is not int or not minimum<=v<2**63:fail(400,'Invalid version or identifier')
    return v
def seq(v,low,high):
    if not isinstance(v,list) or not low<=len(v)<=high:fail(400,'List has an invalid size')
    return v
def scope_access(db,team,member,scope,mode):
    try:from .org_access import require_scope
    except ImportError:from org_access import require_scope
    require_scope(db,team,member,scope,mode)
def row(db,sql,args):
    val=db.execute(sql,args).fetchone()
    if not val:fail(404,'No such scoped record')
    return val
def rule_at(db,t,r,v):
    return row(db,'SELECT * FROM rules WHERE team=? AND rule=? AND version=?',(t,text(r),num(v)))
def source_at(db,t,m,s,source):
    source=text(source);rec=row(db,'SELECT * FROM kn_sources WHERE team=? AND scope=? AND source_id=?',(t,s,source))
    scope_access(db,t,m,rec['scope'],'read');return rec
def quote_from(db,t,m,s,source,quote):
    rec=source_at(db,t,m,s,source);q=text(quote,2000)
    if q not in rec['body']:fail(400,'Quoted evidence is absent from the source')
    return q
def facts(v,empty=True):
    if not isinstance(v,dict) or (not empty and not v) or set(v)-FACTS:fail(400,'Facts must use declared nonpersonal fields')
    return {k:text(val,90) for k,val in v.items()}
def policy_doc(p):
    shape(p,'clauses default')
    clauses=[]
    for clause in seq(p['clauses'],1,32):
        shape(clause,'when outcome')
        clauses.append({'when':facts(clause['when'],False),'outcome':enum(clause['outcome'],OUTCOMES)})
    return {'clauses':clauses,'default':enum(p['default'],OUTCOMES)}
def judge(policy,data):
    for i,c in enumerate(policy['clauses'],1):
        if all(data.get(k)==v for k,v in c['when'].items()):return c['outcome'],i
    return policy['default'],None

def add_source(db,t,m,p):
    shape(p,'scope source_id text fact_at');s=text(p['scope']);sid=text(p['source_id'])
    scope_access(db,t,m,s,'write');text(p['text'],16000);body=p['text']
    raw=text(p['fact_at'],64)
    try: dt=datetime.fromisoformat(raw.replace('Z','+00:00'))
    except ValueError:fail(400,'Use an ISO timestamp with a time zone')
    if dt.tzinfo is None:fail(400,'Fact time requires a time zone')
    fact_at=dt.astimezone(timezone.utc).isoformat()
    previous=db.execute('SELECT body,fact_at FROM kn_sources WHERE team=? AND scope=? AND source_id=?',(t,s,sid)).fetchone()
    if previous:
        if previous['body']!=body or previous['fact_at']!=fact_at:fail(409,'A source ID identifies one immutable original')
        return {'source_id':sid,'new':False,'conflicts_created':0}
    assertions={}
    for topic,val,quote,kind,unit in claim_lines(body):
        if not val:continue
        if topic in assertions and assertions[topic][0]!=val:fail(400,'Separate conflicting observations into distinct source records')
        assertions[topic]=(val,quote,kind,unit)
    if len(assertions)>48:fail(400,'At most 48 claims per source')
    when=now();db.execute('INSERT INTO kn_sources VALUES(?,?,?,?,?,?,?)',(t,s,sid,body,fact_at,when,m))
    added=0
    for key,(val,quote,kind,unit) in assertions.items():
        existing=db.execute('SELECT source_id,value FROM kn_claims WHERE team=? AND scope=? AND topic=? AND value!=?',(t,s,key,val))
        for e in existing:
            if not clashes(e['value'],val,kind):continue
            first,second=sorted((sid,e['source_id']))
            added+=db.execute("""INSERT OR IGNORE INTO kn_conflicts(team,scope,topic,first_source,second_source,noticed_at,status)
                VALUES(?,?,?,?,?,?,'open')""",(t,s,key,first,second,when)).rowcount
        db.execute('INSERT INTO kn_claims VALUES(?,?,?,?,?,?)',(t,s,sid,key,val,quote))
        db.execute('INSERT INTO kn_claim_details VALUES(?,?,?,?,?,?)',(t,s,sid,key,kind,unit))
    if added:
        from org_federation import signal
        signal(db,t,s,'conflict')
    ev=audit(db,t,m,'knowledge_sources',detail=enc({'scope':s,'source':sid,'conflicts':added}))
    db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(ev,s))
    return {'source_id':sid,'new':True,'claims':len(assertions),'conflicts_created':added}
def dispose_conflict(db,t,m,role,p):
    shape(p,'id disposition note','rule version')
    f=row(db,'SELECT * FROM kn_conflicts WHERE team=? AND id=?',(t,num(p['id'])))
    scope_access(db,t,m,f['scope'],'review')
    if role!='reviewer':fail(403,'Human reviewer required')
    if f['status']!='open':fail(409,'Conflict already resolved')
    for k in ('first_source','second_source'):source_at(db,t,m,f['scope'],f[k])
    disposition=enum(p['disposition'],{'different_period','contradiction','not_conflict','insufficient'})
    reason=text(p['note'],2000);rule=version=effective=None
    if 'rule' in p or 'version' in p:
        if not {'rule','version'}<=p.keys():fail(400,'Link both rule and version')
        rr=rule_at(db,t,p['rule'],p['version']);scope_access(db,t,m,rr['scope'],'read')
        if rr['scope']!=f['scope'] or rr['status']!='active':fail(409,'Link only a current rule in this scope')
        rule,version=rr['rule'],rr['version']
        effective=row(db,"SELECT at FROM events WHERE team=? AND rule=? AND version=? AND kind='publish' ORDER BY id DESC LIMIT 1",(t,rule,version))['at']
    closed=now()
    db.execute('UPDATE kn_conflicts SET status=?,resolver=?,note=?,resolved_at=?,linked_rule=?,linked_version=?,effective_at=? WHERE id=?',
               (disposition,m,reason,closed,rule,version,effective,f['id']))
    from org_federation import signal
    signal(db,t,f['scope'],'conflict',rule,version)
    ev=audit(db,t,m,'knowledge_conflict',rule,version,enc({'id':f['id'],'disposition':disposition}))
    db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(ev,f['scope']))
    return {'id':f['id'],'disposition':disposition,'effective_at':effective,
            'review_elapsed_seconds':(datetime.fromisoformat(closed)-datetime.fromisoformat(f['noticed_at'])).total_seconds()}

def new_proposal(db,t,m,p):
    shape(p,'rule scope text source base evidence cases policy','amends reason')
    r,s,base=text(p['rule']),text(p['scope']),num(p['base'],0)
    scope_access(db,t,m,s,'write');body=text(p['text'],4000);src=source_at(db,t,m,s,p['source'])['source_id']
    # A shared rule identifier can exist in a project hidden from this author.
    # Authorize its stored scopes before exposing a base, scope or status conflict.
    for previous, in db.execute('SELECT DISTINCT scope FROM rules WHERE team=? AND rule=?',(t,r)):
        scope_access(db,t,m,previous,'write')
    history=list(db.execute('SELECT version,scope,status FROM rules WHERE team=? AND rule=? ORDER BY version',(t,r)))
    if any(h['scope']!=s for h in history):fail(409,'A governed rule must retain its registered scope')
    head=max((h['version'] for h in history if h['status'] in ('active','withdrawn','superseded')),default=0)
    if base!=head:fail(409,'Proposal base is no longer current')
    tip=max((h['version'] for h in history),default=0)
    evidence=[];ids=set()
    for e in seq(p['evidence'],1,32):
        shape(e,'id source quote stance')
        k=text(e['id'],80);source=text(e['source']);quote=quote_from(db,t,m,s,source,e['quote'])
        if k in ids:fail(400,'Duplicate evidence ID')
        ids.add(k);evidence.append(dict(id=k,source=source,quote=quote,stance=enum(e['stance'],{'support','oppose'})))
    if not any(e['stance']=='support' for e in evidence):fail(400,'A proposal requires at least one supporting original')
    cases=[];caseids=set()
    for c in seq(p['cases'],2,48):
        shape(c,'id category facts expect evidence')
        cid=text(c['id'],80);cat=enum(c['category'],{'in_scope','out_of_scope','exception','denied'})
        if cid in caseids or text(c['evidence']) not in ids:fail(400,'Duplicate case or unknown supporting evidence')
        caseids.add(cid);expect=enum(c['expect'],OUTCOMES)
        if cat=='out_of_scope' and expect!='out_of_scope':fail(400,'An outside case must be expected outside scope')
        cases.append(dict(id=cid,category=cat,facts=facts(c['facts']),expect=expect,evidence=c['evidence']))
    if not any(c['category']=='out_of_scope' for c in cases) or not any(c['category']=='in_scope' for c in cases):
        fail(400,'Provide both an applicable case and an outside case')
    policy=policy_doc(p['policy']);amends=None;reason=None
    if ('amends' in p)!=('reason' in p):fail(400,'Amendments need the frozen parent version and reason')
    if 'amends' in p:
        amends=num(p['amends']);reason=text(p['reason'],2000);old=rule_at(db,t,r,amends)
        scope_access(db,t,m,old['scope'],'write')
        if old['status']!='proposed' or old['author']!=m or old['base']!=base:fail(409,'Only the author can replace this pending revision')
        row(db,'SELECT 1 FROM kn_bundles WHERE team=? AND rule=? AND version=?',(t,r,amends))
        if db.execute("SELECT 1 FROM kn_objections WHERE team=? AND rule=? AND version=? AND status='open'",(t,r,amends)).fetchone():
            fail(409,'Await independent decisions before amending')
        db.execute("UPDATE rules SET status='obsolete' WHERE team=? AND rule=? AND version=?",(t,r,amends))
    elif db.execute("""SELECT 1 FROM kn_objections o JOIN rules r USING(team,rule,version)
        WHERE o.team=? AND o.rule=? AND r.status='proposed' AND o.status IN ('open','incorporate')""",(t,r)).fetchone():
        fail(409,'Amend the contested proposal explicitly')
    v=tip+1
    db.execute("INSERT INTO rules VALUES(?,?,?,?,?,?,?,?,'proposed')",(t,r,v,base,s,body,src,m))
    db.execute('INSERT INTO kn_bundles VALUES(?,?,?,?,?,?,?,?,?,?)',(t,r,v,s,m,enc(evidence),enc(cases),enc(policy),amends,reason))
    audit(db,t,m,'propose',r,v,src)
    return {'rule':r,'version':v,'status':'proposed','amends':amends}
def before_publish(db,team,member,rule,version):
    prior=db.execute('SELECT 1 FROM kn_bundles WHERE team=? AND rule=?',(team,rule)).fetchone()
    if not prior:return
    b=row(db,'SELECT * FROM kn_bundles WHERE team=? AND rule=? AND version=?',(team,rule,version))
    scope_access(db,team,member,b['scope'],'review')
    contested=db.execute("""SELECT 1 FROM kn_objections o JOIN rules r USING(team,rule,version)
       WHERE o.team=? AND o.rule=? AND r.status='proposed' AND o.status IN ('open','incorporate')""",(team,rule)).fetchone()
    if contested:fail(409,'Resolve the objection; incorporated objections require a new frozen revision')
def objection(db,t,m,p):
    shape(p,'rule version source quote note');rr=rule_at(db,t,p['rule'],p['version']);s=rr['scope']
    scope_access(db,t,m,s,'write');row(db,'SELECT 1 FROM kn_bundles WHERE team=? AND rule=? AND version=?',(t,rr['rule'],rr['version']))
    if rr['status']!='proposed':fail(409,'Add objections only to a pending frozen revision')
    q=quote_from(db,t,m,s,p['source'],p['quote'])
    ident=db.execute("""INSERT INTO kn_objections(team,scope,rule,version,member,source,quote,note,status)
      VALUES(?,?,?,?,?,?,?,?,'open')""",(t,s,rr['rule'],rr['version'],m,text(p['source']),q,text(p['note'],2000))).lastrowid
    audit(db,t,m,'knowledge_object',rr['rule'],rr['version'],str(ident));return {'id':ident,'status':'open'}
def decide(db,t,m,role,p):
    shape(p,'objection_id disposition reason');o=row(db,'SELECT * FROM kn_objections WHERE team=? AND id=?',(t,num(p['objection_id'])))
    rr=rule_at(db,t,o['rule'],o['version']);scope_access(db,t,m,rr['scope'],'review')
    if role!='reviewer' or m==rr['author']:fail(403,'Independent reviewer required')
    if rr['status']!='proposed' or o['status']!='open':fail(409,'Objection no longer pending')
    disp=enum(p['disposition'],{'dismiss','incorporate'})
    db.execute('UPDATE kn_objections SET status=?,decider=?,decision_note=? WHERE id=?',(disp,m,text(p['reason'],2000),o['id']))
    audit(db,t,m,'knowledge_decide',rr['rule'],rr['version'],enc({'id':o['id'],'disposition':disp}))
    return {'id':o['id'],'disposition':disp}
def get_bundle(db,t,m,r,v,mode):
    rr=rule_at(db,t,r,v);scope_access(db,t,m,rr['scope'],mode)
    return row(db,'SELECT * FROM kn_bundles WHERE team=? AND rule=? AND version=?',(t,r,v)),rr
def diff_policy(db,t,m,role,p):
    shape(p,'rule old new','cases')
    r=text(p['rule']);before,_=get_bundle(db,t,m,r,num(p['old']),'read');after,_=get_bundle(db,t,m,r,num(p['new']),'read')
    if before['scope']!=after['scope']:fail(409,'Compare two bundles in the same scope')
    if p['old']>=p['new']:fail(400,'New version must follow the old version')
    # The proposed version's cases supply a common evaluation set. Optional holdouts
    # replace it with independent cases and are not appended to any original bundle.
    cases=json.loads(after['cases'])
    if 'cases' in p:
        cases=[];ids=set()
        for c in seq(p['cases'],1,48):
            shape(c,'id facts expect');cid=text(c['id'],80)
            if cid in ids:fail(400,'Duplicate holdout case')
            ids.add(cid);cases.append(dict(id=cid,facts=facts(c['facts']),expect=enum(c['expect'],OUTCOMES)))
    old,new=json.loads(before['policy']),json.loads(after['policy']);out=[]
    for c in cases:
        a,_=judge(old,c['facts']);b,_=judge(new,c['facts'])
        out.append({'case':c['id'],'expected':c['expect'],'before':a,'after':b,'changed':a!=b})
    def counts(key):
        return dict(false_allow=sum(c[key]=='allow' and c['expected']=='deny' for c in out),
                    false_deny=sum(c[key]=='deny' and c['expected']=='allow' for c in out),
                    outside_as_allowed=sum(c['expected']=='out_of_scope' and c[key]=='allow' for c in out),
                    total=len(out),correct=sum(c['expected']==c[key] for c in out))
    return {'rule':r,'from':p['old'],'to':p['new'],'old':counts('before'),'new':counts('after'),'cases':out}
def evaluate(db,t,m,p):
    shape(p,'rule version facts','engine');r=text(p['rule']);v=num(p['version'])
    b,rr=get_bundle(db,t,m,r,v,'read')
    if rr['status']!='active':fail(409,'Live decisions must use the active policy; use a case diff for proposed versions')
    policy=json.loads(b['policy']);inputs=facts(p['facts'])
    decision=uuid.uuid4().hex;engine=enum(p.get('engine','builtin'),{'builtin','opa'})
    if engine=='opa':
        ans=call_opa(package(r,v,policy,FACTS),{'facts':inputs,'decision_id':decision},fail)
        if (not isinstance(ans,dict) or ans.get('rule')!=r or ans.get('version')!=v
                or ans.get('decision_id')!=decision or ans.get('outcome') not in OUTCOMES):fail(503,'OPA decision binding mismatch')
        outcome,clause=ans['outcome'],ans.get('clause_no')
        if clause is not None and (type(clause) is not int or not 1<=clause<=len(policy['clauses'])):fail(503,'OPA returned unknown clause')
    else:outcome,clause=judge(policy,inputs)
    db.execute('INSERT INTO kn_decisions VALUES(?,?,?,?,?,?,?,?,?)',(decision,t,b['scope'],r,v,m,outcome,clause,now()))
    db.execute('INSERT INTO kn_engines VALUES(?,?)',(decision,engine))
    audit(db,t,m,'knowledge_evaluate',r,v,decision)
    return {'decision_id':decision,'rule':r,'version':v,'outcome':outcome,'clause_no':clause,'engine':engine}

def support(db,t,m,role,p,write):
    shape(p,'scope task result groups base' if write else 'scope task result')
    s,task,result=(text(p[k]) for k in ('scope','task','result'))
    scope_access(db,t,m,s,'write' if write else 'read')
    owner=row(db,'SELECT owner FROM results WHERE team=? AND scope=? AND task=? AND result=?',(t,s,task,result))['owner']
    prior=db.execute('SELECT * FROM kn_support WHERE team=? AND scope=? AND task=? AND result=? ORDER BY revision DESC LIMIT 1',(t,s,task,result)).fetchone()
    if write:
        if owner!=m:
            if role!='reviewer':fail(403,'Only the owner or a project reviewer may declare these grounds')
            scope_access(db,t,m,s,'review')
        cur=prior['revision'] if prior else 0
        if num(p['base'],0)!=cur:fail(409,'The support declaration has changed')
        groups=[];seen_groups=set()
        for group in seq(p['groups'],1,16):
            refs=[];unique=set()
            for ref in seq(group,1,16):
                shape(ref,'rule version','kind');r,v=text(ref['rule']),num(ref['version'])
                rr=rule_at(db,t,r,v);scope_access(db,t,m,rr['scope'],'read')
                if rr['scope']!=s or rr['status']!='active':fail(409,'Declare current supports within the result scope')
                if (r,v) in unique:fail(400,'Duplicate rule within a required group')
                unique.add((r,v));kind=enum(ref.get('kind','structured'),{'structured','human'})
                refs.append({'rule':r,'version':v,'kind':kind})
                # Declaring a dependency is a real use; preserving it lets core version
                # changes enqueue the owner for review. A support state never closes a case.
                added=db.execute('INSERT OR IGNORE INTO uses VALUES(?,?,?,?,?,?,?)',(t,r,v,s,task,result,owner)).rowcount
                if added:
                    audit(db,t,m,'use',r,v,enc([task,result]))
                db.execute('DELETE FROM independent_results WHERE team=? AND rule=? AND scope=? AND task=? AND result=?',(t,r,s,task,result))
            key=tuple(sorted((ref['rule'],ref['version'],ref['kind']) for ref in refs))
            if key in seen_groups:fail(400,'Duplicate alternative')
            seen_groups.add(key);groups.append(refs)
        revision=cur+1
        if prior:
            removed={a['rule'] for g in json.loads(prior['groups_json']) for a in g}-{a['rule'] for g in groups for a in g}
            for r in removed:
                db.execute('INSERT OR IGNORE INTO independent_results VALUES(?,?,?,?,?)',(t,r,s,task,result))
        db.execute('INSERT INTO kn_support VALUES(?,?,?,?,?,?,?,?)',(t,s,task,result,revision,enc(groups),m,now()))
        ev=audit(db,t,m,'knowledge_support',detail=enc({'scope':s,'task':task,'result':result,'revision':revision}))
        db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(ev,s))
    else:
        if not prior:fail(404,'No support declaration for this result')
        revision=prior['revision'];groups=json.loads(prior['groups_json'])
    group_results=[]
    for conjunction in groups:
        refs=[]
        for ref in conjunction:
            rr=rule_at(db,t,ref['rule'],ref['version']);scope_access(db,t,m,rr['scope'],'read')
            if rr['scope']!=s:fail(409,'Support cannot cross a scope')
            state='human_review' if ref['kind']=='human' else ('supported' if rr['status']=='active' else 'unsupported')
            refs.append({**ref,'status':rr['status'],'state':state})
        states=[r['state'] for r in refs]
        state='unsupported' if 'unsupported' in states else ('human_review' if 'human_review' in states else 'supported')
        group_results.append({'state':state,'all_of':refs})
    states=[f['state'] for f in group_results]
    overall='supported' if 'supported' in states else ('human_review' if 'human_review' in states else 'unsupported')
    return dict(scope=s,task=task,result=result,revision=revision,state=overall,any_of=group_results)

def view(db,t,m,p):
    shape(p,'scope');s=text(p['scope']);scope_access(db,t,m,s,'read')
    def many(sql):return [dict(z) for z in db.execute(sql,(t,s))]
    bundles=many("""SELECT b.rule,b.version,b.scope,b.author,b.evidence,b.cases,b.policy,b.amends,b.reason,
        r.status,r.text,r.source,r.base,
        (SELECT e.member FROM events e WHERE e.team=b.team AND e.rule=b.rule AND e.version=b.version AND e.kind='publish' ORDER BY id DESC LIMIT 1) AS published_by
        FROM kn_bundles b JOIN rules r USING(team,rule,version) WHERE b.team=? AND b.scope=? ORDER BY b.rule,b.version""")
    for b in bundles:
        for k in ('evidence','cases','policy'):b[k]=json.loads(b[k])
    conflicts=many("SELECT id,scope,topic,first_source,second_source,noticed_at,status,resolver,note,resolved_at,linked_rule,linked_version,effective_at FROM kn_conflicts WHERE team=? AND scope=? ORDER BY id")
    for c in conflicts:
        c['originals']=[]
        c['graphiti_edges']=org_graphiti_read.backed(db,t,s,c)
        for k in ('first_source','second_source'):
            sid=c[k];src=source_at(db,t,m,s,sid)
            claim=row(db,'SELECT quote,value,COALESCE(d.kind,\'field\') kind,d.unit FROM kn_claims LEFT JOIN kn_claim_details d USING(team,scope,source_id,topic) WHERE team=? AND scope=? AND source_id=? AND topic=?',(t,s,sid,c['topic']))
            c['originals'].append({'source_id':sid,**dict(claim),'fact_at':src['fact_at'],'recorded_at':src['recorded_at']})
        if c['resolved_at']:
            c['review_elapsed_seconds']=(datetime.fromisoformat(c['resolved_at'])-datetime.fromisoformat(c['noticed_at'])).total_seconds()
    coordinates=many('SELECT DISTINCT task,result FROM kn_support WHERE team=? AND scope=? ORDER BY task,result')
    states=[support(db,t,m,'member',dict(scope=s,**a),False) for a in coordinates]
    return {'scope':s,'bundles':bundles,'conflicts':conflicts,'support_statuses':states,
      'graphiti_observations':many('SELECT edge,episode,source,topic,valid_at,created_at AS upstream_created_at,invalid_at,expired_at,recorded_at FROM kn_graph_observations WHERE team=? AND scope=? ORDER BY recorded_at'),
      'sources':many('SELECT source_id,body AS text,fact_at,recorded_at,recorder FROM kn_sources WHERE team=? AND scope=? ORDER BY recorded_at'),
      'objections':many('SELECT id,rule,version,member,source,quote,note,status,decider,decision_note FROM kn_objections WHERE team=? AND scope=? ORDER BY id'),
      'decisions':many("SELECT decision_id,rule,version,outcome,clause_no,at,member,COALESCE(engine,'builtin') engine FROM kn_decisions LEFT JOIN kn_engines USING(decision_id) WHERE team=? AND scope=? ORDER BY at DESC LIMIT 100"),
      'support_history':many('SELECT task,result,revision,owner,at FROM kn_support WHERE team=? AND scope=? ORDER BY task,result,revision')}
def execute(db,team,member,role,action,data):
    if role not in ('member','reviewer'):fail(403,'Knowledge governance requires an authenticated human member')
    if action=='knowledge_graphiti_bind':return org_graphiti_read.bind(db,team,member,role,data)
    if action=='knowledge_graphiti_read':return org_graphiti_read.consume(db,team,member,data)
    if action=='knowledge_memory':return org_memory_runtime.execute(db,team,member,data)
    if action=='knowledge_trace_bind':return org_memory_review.bind(db,team,member,data)
    if action=='knowledge_maintenance':return org_memory_review.maintenance(db,team,member,data)
    if action=='knowledge_view':return view(db,team,member,data)
    if action=='knowledge_sources':return add_source(db,team,member,data)
    if action=='knowledge_conflict':return dispose_conflict(db,team,member,role,data)
    if action=='knowledge_propose':return new_proposal(db,team,member,data)
    if action=='knowledge_object':return objection(db,team,member,data)
    if action=='knowledge_decide':return decide(db,team,member,role,data)
    if action=='knowledge_evaluate':return evaluate(db,team,member,data)
    if action=='knowledge_policy_export':
        shape(data,'rule version');r=text(data['rule']);v=num(data['version'])
        b,_=get_bundle(db,team,member,r,v,'read');return package(r,v,json.loads(b['policy']),FACTS)
    if action=='knowledge_policy_diff':return diff_policy(db,team,member,role,data)
    if action in ('knowledge_support','knowledge_support_status'):return support(db,team,member,role,data,action=='knowledge_support')
    fail(400,'Unknown knowledge action')
