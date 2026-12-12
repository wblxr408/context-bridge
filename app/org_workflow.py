"""Transactional shared drafts and an outbox for explicitly configured team integrations."""
from datetime import datetime, timezone
import hashlib
import json
import time
from urllib.parse import quote, urlsplit
import uuid

ACTIONS=frozenset({'draft-create','draft-edit','draft-submit','workflow-import','workflow-enqueue',
                   'workflow-detail','workflow-page'})
SCHEMA="""
CREATE TABLE IF NOT EXISTS wf_drafts(team TEXT,draft TEXT,rule TEXT,scope TEXT,head INTEGER,
 PRIMARY KEY(team,draft));
CREATE TABLE IF NOT EXISTS wf_revisions(team TEXT,draft TEXT,revision INTEGER,base INTEGER,text TEXT,source TEXT,
 gov TEXT,editor TEXT,at TEXT,proposal INTEGER,PRIMARY KEY(team,draft,revision),
 FOREIGN KEY(team,draft) REFERENCES wf_drafts(team,draft));
CREATE TABLE IF NOT EXISTS wf_bindings(team TEXT,scope TEXT,adapter TEXT,endpoint TEXT,space TEXT,generation INTEGER,
 PRIMARY KEY(team,scope,adapter),UNIQUE(adapter,endpoint,space));
CREATE TABLE IF NOT EXISTS wf_secret_slots(name TEXT PRIMARY KEY,team TEXT,scope TEXT,adapter TEXT,endpoint TEXT,space TEXT);
CREATE TABLE IF NOT EXISTS wf_binding_secrets(team TEXT,scope TEXT,adapter TEXT,secret_env TEXT,
 PRIMARY KEY(team,scope,adapter),FOREIGN KEY(team,scope,adapter) REFERENCES wf_bindings(team,scope,adapter));
CREATE TABLE IF NOT EXISTS wf_jobs(id INTEGER PRIMARY KEY,team TEXT,member TEXT,scope TEXT,adapter TEXT,
 opkey TEXT,rule TEXT,version INTEGER,task TEXT,result TEXT,external_id TEXT,binding_gen INTEGER,auth_epoch TEXT,
 status TEXT,attempts INTEGER DEFAULT 0,next_at INTEGER DEFAULT 0,wire TEXT,receipt TEXT,reason TEXT,
 UNIQUE(team,opkey));
CREATE TABLE IF NOT EXISTS wf_limits(job_id INTEGER PRIMARY KEY REFERENCES wf_jobs(id),expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wf_started(job_id INTEGER PRIMARY KEY REFERENCES wf_jobs(id),receipt TEXT NOT NULL,finish_time TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wf_completion_budget(job_id INTEGER PRIMARY KEY REFERENCES wf_jobs(id),start_attempt INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wf_external(id INTEGER PRIMARY KEY,team TEXT,scope TEXT,adapter TEXT,space TEXT,
 external_id TEXT,edition TEXT,record TEXT,member TEXT,via TEXT,at TEXT,UNIQUE(team,scope,adapter,space,external_id,edition));
CREATE TABLE IF NOT EXISTS wf_availability(team TEXT,scope TEXT,adapter TEXT,space TEXT,external_id TEXT,state TEXT,
 PRIMARY KEY(team,scope,adapter,space,external_id));
CREATE TABLE IF NOT EXISTS wf_origins(id INTEGER PRIMARY KEY REFERENCES wf_external(id),endpoint TEXT,generation INTEGER,
 display_edition TEXT,availability_key TEXT);
CREATE INDEX IF NOT EXISTS wf_job_due ON wf_jobs(status,next_at,id);
"""
ADAPTERS=('paperclip','openlineage')
JOB_PUBLIC='id,member,scope,adapter,opkey AS key,rule,version,task,result,external_id,status,attempts,next_at,receipt,reason'
PRODUCER='https://github.com/wblxr408/context-bridge'
OL_SCHEMA='https://openlineage.io/spec/1-0-5/OpenLineage.json#/$defs/RunEvent'


def fail(status, why):
    from org_rules import RegistryError
    raise RegistryError(status,why)


def obj(v, needed, optional=()):
    if not isinstance(v,dict) or not set(needed)<=v.keys() or v.keys()-set(needed)-set(optional):
        fail(400,'Missing or unexpected workflow fields')


def string(v, maxlen=240):
    if not isinstance(v,str) or not v.strip() or len(v)>maxlen or '\0' in v:fail(400,'Invalid workflow text')
    return v.strip()


def integer(n, minimum=0):
    if type(n)!=int or not minimum<=n<2**63:fail(400,'Invalid workflow revision')
    return n


def canon(v):
    try: return json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
    except (TypeError,ValueError,RecursionError): fail(400,'Invalid JSON value')


def gov_value(v):
    if not isinstance(v,dict) or v.keys()-{'cases','evidence','policy','amends','reason'} or len(canon(v).encode())>40000:
        fail(400,'Invalid governance draft')
    return v


def instant():return datetime.now(timezone.utc).isoformat()
def epoch(token_hash):return hashlib.sha256(token_hash.encode('utf-8')).hexdigest()


def scope_access(db,team,member,scope,mode):
    from org_access import require_scope
    return require_scope(db,team,member,scope,mode)


def audit(db,team,member,kind,detail):
    from org_rules import audit as log
    eid=log(db,team,member,kind,detail=canon(detail))
    if detail.get('scope'):
        db.execute('INSERT OR IGNORE INTO org_event_scopes VALUES(?,?)',(eid,detail['scope']))
    return eid


def before_publish(db,team,member,rule,version):
    stale=db.execute("""SELECT 1 FROM wf_drafts d JOIN wf_revisions r USING(team,draft)
                     WHERE d.team=? AND d.rule=? AND r.proposal=? AND d.head!=r.revision""",
                     (team,rule,version)).fetchone()
    if stale:fail(409,'This frozen draft has changed; submit its new revision for approval')


def draft_at(db,team,draft,revision=None):
    clause='r.revision=d.head' if revision is None else 'r.revision=?'
    row=db.execute("""SELECT d.draft,d.rule,d.scope,r.revision,r.base,r.text,r.source,r.gov,r.editor,r.at,r.proposal
        FROM wf_drafts d JOIN wf_revisions r USING(team,draft) WHERE d.team=? AND d.draft=? AND """+clause,
        (team,draft) if revision is None else (team,draft,revision)).fetchone()
    if not row:fail(404,'Unknown draft revision')
    d=dict(row);d['gov']=json.loads(d['gov']);return d


def change_draft(db,team,member,role,action,p):
    if action=='draft-create':
        obj(p,('draft','rule','scope','base','text','source'),('gov',))
        draft,rule,scope=(string(p[k]) for k in ('draft','rule','scope'))
        scope_access(db,team,member,scope,'write')
        if db.execute('SELECT 1 FROM wf_drafts WHERE team=? AND draft=?',(team,draft)).fetchone():fail(409,'Draft ID is already used')
        base=integer(p['base']);text,source=(string(p[k],4000) for k in ('text','source'));gov=gov_value(p.get('gov',{}))
        db.execute('INSERT INTO wf_drafts VALUES(?,?,?,?,1)',(team,draft,rule,scope))
        rev=1
    else:
        obj(p,('draft','revision','changes') if action=='draft-edit' else ('draft','revision'),
            () if action=='draft-edit' else ('reason',))
        draft=string(p['draft']);seen=integer(p['revision'],1)
        cur=draft_at(db,team,draft);scope,rule=cur['scope'],cur['rule']
        scope_access(db,team,member,scope,'write')
        if action=='draft-submit':
            if cur['revision']!=seen:fail(409,'Draft changed; read the current revision before submission')
            if cur['proposal'] is not None:return {'draft':draft,'revision':seen,'version':cur['proposal'],'new':False}
            data={k:cur[k] for k in ('rule','scope','base','text','source')}
            if cur['gov']:
                from org_knowledge import execute as propose_rich
                governance=dict(cur['gov'])
                pending=db.execute("""SELECT r.proposal FROM wf_revisions r JOIN rules q ON q.team=r.team
                      AND q.rule=? AND q.version=r.proposal WHERE r.team=? AND r.draft=? AND r.revision<?
                      AND q.status='proposed' ORDER BY r.revision DESC LIMIT 1""",(rule,team,draft,seen)).fetchone()
                if pending:
                    if governance.get('amends',pending[0])!=pending[0]:fail(409,'Amend the preceding frozen revision')
                    governance['amends']=pending[0]
                    governance['reason']=string(p.get('reason') or governance.get('reason'),2000)
                elif 'reason' in p:
                    fail(400,'Supply an amendment reason only for a pending frozen proposal')
                proposal=propose_rich(db,team,member,role,'knowledge_propose',{**data,**governance})
            else:
                if db.execute('SELECT 1 FROM kn_bundles WHERE team=? AND rule=?',(team,rule)).fetchone():
                    # Do not reveal whether a rule in another private project has governed history.
                    from org_access import require_rule_scopes
                    require_rule_scopes(db,team,member,rule,'write')
                    fail(409,'Governed rule requires sources, cases, and policy on resubmission')
                from org_rules import propose_legacy
                proposal=propose_legacy(db,team,member,data)
            v=proposal['version']
            db.execute('UPDATE wf_revisions SET proposal=? WHERE team=? AND draft=? AND revision=?',(v,team,draft,seen))
            audit(db,team,member,action,{'draft':draft,'revision':seen,'rule':rule,'version':v,'scope':scope})
            return {'draft':draft,'revision':seen,'version':v,'new':True}
        changes=p['changes'];obj(changes,(),('text','source','base','gov'))
        if not changes:fail(400,'Provide at least one edited field')
        old=draft_at(db,team,draft,seen);values={}
        for k,v in changes.items():
            values[k]=gov_value(v) if k=='gov' else integer(v) if k=='base' else string(v,4000)
        conflicts=sorted(k for k in values if cur[k]!=old[k] and values[k]!=cur[k])
        if conflicts:
            return {'conflict':True,'draft':draft,'revision':cur['revision'],'fields':conflicts,
                    'base':{k:old[k] for k in conflicts},'current':{k:cur[k] for k in conflicts},
                    'attempted':{k:values[k] for k in conflicts}}
        if all(cur[k]==v for k,v in values.items()):return {**cur,'conflict':False,'new':False}
        state={**cur,**values}
        if cur['proposal'] is not None:
            status=db.execute('SELECT status FROM rules WHERE team=? AND rule=? AND version=?',(team,rule,cur['proposal'])).fetchone()
            if status and status[0]=='proposed' and not cur['gov']:
                db.execute("UPDATE rules SET status='obsolete' WHERE team=? AND rule=? AND version=?",(team,rule,cur['proposal']))
            elif status and status[0]=='active' and 'base' not in values:state['base']=cur['proposal']
        text,source,base,gov=(state[k] for k in ('text','source','base','gov'))
        rev=cur['revision']+1
        db.execute('UPDATE wf_drafts SET head=? WHERE team=? AND draft=?',(rev,team,draft))
    db.execute('INSERT INTO wf_revisions VALUES(?,?,?,?,?,?,?,?,?,NULL)',
               (team,draft,rev,base,text,source,canon(gov),member,instant()))
    audit(db,team,member,action,{'draft':draft,'revision':rev,'scope':scope})
    return {**draft_at(db,team,draft),'new':True,'conflict':False}


def binding(db,team,scope,adapter):
    if adapter not in ADAPTERS:fail(400,'Unknown workflow adapter')
    row=db.execute('SELECT b.*,s.secret_env FROM wf_bindings b JOIN wf_binding_secrets s USING(team,scope,adapter) WHERE team=? AND scope=? AND adapter=?',(team,scope,adapter)).fetchone()
    if not row:fail(409,'Host must bind this adapter and scope first')
    return row


def canonical_id(s):
    try:return str(uuid.UUID(string(s,64)))
    except ValueError:fail(400,'Expected a UUID')


def timestamp(s):
    s=string(s,100)
    try:
        val=datetime.fromisoformat(s.replace('Z','+00:00'))
        if not val.tzinfo:raise ValueError()
        return val.astimezone(timezone.utc).isoformat()
    except ValueError:fail(400,'Expected a timezone-aware event timestamp')


def external_key(cfg,record):
    if not isinstance(record,dict) or len(canon(record).encode())>512000:fail(400,'Invalid external record')
    if cfg['adapter']=='paperclip':
        if record.get('companyId')!=cfg['space']:fail(403,'Issue belongs to another configured company')
        external=canonical_id(record.get('id'));string(record.get('title'),4000);string(record.get('status'))
        return external,timestamp(record.get('updatedAt'))
    job=record.get('job');run=record.get('run')
    if not isinstance(job,dict) or not isinstance(run,dict):fail(400,'Missing OpenLineage job or run')
    if job.get('namespace')!=cfg['space']:fail(403,'Run belongs to another configured namespace')
    job_name=string(job.get('name'),500);rid=canonical_id(run.get('runId'))
    typ=record.get('eventType')
    if typ not in ('START','RUNNING','COMPLETE','ABORT','FAIL','OTHER'):fail(400,'Expected an OpenLineage RunEvent')
    producer=string(record.get('producer'),2000);schema=string(record.get('schemaURL'),2000)
    if not urlsplit(producer).scheme or not urlsplit(schema).scheme:fail(400,'RunEvent needs producer and schema URIs')
    for k in ('inputs','outputs'):
        items=record.get(k,[])
        if not isinstance(items,list) or len(items)>250:fail(400,'Invalid dataset list')
        for x in items:
            if not isinstance(x,dict) or x.get('namespace')!=cfg['space']:fail(403,'Dataset outside configured namespace')
            string(x.get('name'),2000)
    return rid,canon([job_name,typ,timestamp(record.get('eventTime')),producer])


def ingest(db,team,member,cfg,record,via):
    external,edition=external_key(cfg,record);encoded=canon(record)
    key=(team,cfg['scope'],cfg['adapter'],cfg['space'],external)
    edition_key=canon([cfg['endpoint'],edition]);availability=canon([cfg['endpoint'],external])
    previous=db.execute('SELECT id,record FROM wf_external WHERE team=? AND scope=? AND adapter=? AND space=? AND external_id=? AND edition=?',
                        (*key,edition_key)).fetchone()
    if previous and previous['record']!=encoded:fail(409,'Same external event identity has different content')
    if previous:r=previous['id']
    else:
        r=db.execute('INSERT INTO wf_external(team,scope,adapter,space,external_id,edition,record,member,via,at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                     (*key,edition_key,encoded,member,via,instant())).lastrowid
        db.execute('INSERT INTO wf_origins VALUES(?,?,?,?,?)',(r,cfg['endpoint'],cfg['generation'],edition,availability))
        audit(db,team,member,'workflow-import',{'scope':cfg['scope'],'adapter':cfg['adapter'],'external_id':external,'evidence_id':r,'via':via})
    db.execute('INSERT OR REPLACE INTO wf_availability VALUES(?,?,?,?,?,?)',(*key[:-1],availability,'observed'))
    return {'id':r,'new':not bool(previous),'state':'observed','external_id':external}


def live_authority(db,team,member,scope,rule,version,task,result):
    who=db.execute('SELECT token,role FROM members WHERE team=? AND member=?',(team,member)).fetchone()
    if not who or not who['token'] or who['role']=='agent':fail(403,'Submitting member is no longer authorized')
    scope_access(db,team,member,scope,'write')
    owner=db.execute('SELECT owner FROM results WHERE team=? AND scope=? AND task=? AND result=?',(team,scope,task,result)).fetchone()
    if not owner:fail(403,'Expected a registered result')
    if owner[0]!=member:scope_access(db,team,member,scope,'review')
    q=db.execute("""SELECT 1 FROM uses u JOIN rules r USING(team,rule,version)
                   WHERE u.team=? AND u.scope=? AND u.rule=? AND u.version=? AND u.task=? AND u.result=?
                   AND r.scope=u.scope AND r.status='active'""",(team,scope,rule,version,task,result)).fetchone()
    if not q:fail(409,'Rule is no longer active or this result has no direct use record for it')
    return epoch(who['token'])


def enqueue(db,team,member,p):
    keys=('key','adapter','scope','rule','version','task','result','external_id');obj(p,keys,('expires_at',))
    key,adapter,scope,rule,task,result,external=(string(p[k]) for k in keys if k!='version')
    version=integer(p['version'],1)
    if adapter=='paperclip':external=canonical_id(external)
    scope_access(db,team,member,scope,'write')
    existing=db.execute('SELECT * FROM wf_jobs WHERE team=? AND opkey=?',(team,key)).fetchone()
    if existing:
        if tuple(existing[k] for k in ('member','scope','adapter','rule','version','task','result','external_id'))!=(member,scope,adapter,rule,version,task,result,external):
            fail(409,'Job key was already used for a different operation')
        if 'expires_at' in p and integer(p['expires_at'])!=db.execute(
                'SELECT expires_at FROM wf_limits WHERE job_id=?',(existing['id'],)).fetchone()[0]:
            fail(409,'Job key already has a different deadline')
        return {'id':existing['id'],'new':False,'status':existing['status']}
    now=int(time.time());deadline=integer(p.get('expires_at',now+7*86400))
    if not now<deadline<=now+30*86400:fail(400,'Choose a deadline within the next 30 days')
    auth=live_authority(db,team,member,scope,rule,version,task,result);cfg=binding(db,team,scope,adapter)
    request_id=str(uuid.uuid5(uuid.NAMESPACE_URL,canon([cfg['endpoint'],cfg['space'],team,key])))
    if adapter=='paperclip':
        wire={'clientRequestId':request_id,
              'body':f'Context Bridge · {team} / {scope}\n\nTask: {task}\nResult: {result}\nRule: {rule} v{version}\n\nReference: {key}'}
    else:
        ns=cfg['space'];rid=request_id
        wire={'eventType':'COMPLETE','eventTime':instant(),'producer':PRODUCER,'schemaURL':OL_SCHEMA,
              'job':{'namespace':ns,'name':external},'run':{'runId':rid},
              'inputs':[{'namespace':ns,'name':'rules/'+quote(rule,safe='')+'/v'+str(version)}],
              'outputs':[{'namespace':ns,'name':'results/'+quote(task,safe='')+'/'+quote(result,safe='')}]}
    i=db.execute("""INSERT INTO wf_jobs(team,member,scope,adapter,opkey,rule,version,task,result,external_id,
                   binding_gen,auth_epoch,status,wire) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'queued',?)""",
                 (team,member,scope,adapter,key,rule,version,task,result,external,cfg['generation'],auth,canon(wire))).lastrowid
    db.execute('INSERT INTO wf_limits VALUES(?,?)',(i,deadline))
    audit(db,team,member,'workflow-enqueue',{'id':i,'scope':scope,'adapter':adapter,'key':key,'rule':rule,'version':version})
    return {'id':i,'new':True,'status':'queued'}


def execute(db,team,member,role,action,data):
    if role=='agent':fail(403,'Agent cannot manage collaborative or external workflow')
    if action.startswith('draft-'):return change_draft(db,team,member,role,action,data)
    if action=='workflow-enqueue':return enqueue(db,team,member,data)
    if action=='workflow-page':
        obj(data,('external_limit',),('external_before',))
        return external_page(db,team,member,data)
    if action=='workflow-detail':
        obj(data,('id',))
        identity=integer(data['id'],1)
        item=db.execute('SELECT scope FROM wf_external WHERE team=? AND id=?',(team,identity)).fetchone()
        if not item:fail(404,'Unknown external record')
        scope_access(db,team,member,item['scope'],'read')
        record=db.execute('SELECT record FROM wf_external WHERE team=? AND id=?',(team,identity)).fetchone()
        return {'id':identity,'record':json.loads(record[0])}
    if action=='workflow-import':
        obj(data,('scope','adapter','record'));scope=string(data['scope'])
        scope_access(db,team,member,scope,'write');cfg=binding(db,team,scope,data['adapter'])
        return ingest(db,team,member,cfg,data['record'],'member_submission')
    fail(400,'Unknown workflow action')


def view(db,team,member,role,options=None):
    from org_rules import RegistryError
    out={'drafts':[],'jobs':[],'external_records':[]}
    if role=='agent':return out
    allowed={}
    def can(scope):
        if scope not in allowed:
            try:scope_access(db,team,member,scope,'read');allowed[scope]=True
            except RegistryError:allowed[scope]=False
        return allowed[scope]
    for r in db.execute('SELECT draft,scope FROM wf_drafts WHERE team=? ORDER BY draft',(team,)):
        if can(r['scope']):out['drafts'].append(draft_at(db,team,r['draft']))
    for r in db.execute(f"""SELECT {JOB_PUBLIC},l.expires_at FROM wf_jobs j
                           LEFT JOIN wf_limits l ON l.job_id=j.id WHERE team=? ORDER BY id DESC""",(team,)):
        if can(r['scope']):out['jobs'].append(dict(r))
    out.update(external_page(db,team,member,options or {}))
    return out


def external_page(db,team,member,options):
    import org_access
    limit=integer(options['external_limit'],1) if 'external_limit' in options else None
    if (limit and limit>100) or ('external_before' in options and not limit):
        fail(400,'Use pages of 1-100 records')
    before=integer(options['external_before'],1) if 'external_before' in options else 2**63-1
    projection="" if limit else "x.record,"
    rows=db.execute(f"""SELECT x.id,x.scope,x.adapter,x.space,x.external_id,COALESCE(o.display_edition,x.edition) AS edition,
                       {projection}x.member,x.via,x.at,a.state,o.endpoint,o.generation
                       FROM wf_external x LEFT JOIN wf_origins o ON o.id=x.id JOIN wf_availability a ON
                       a.team=x.team AND a.scope=x.scope AND a.adapter=x.adapter AND a.space=x.space AND
                       a.external_id=COALESCE(o.availability_key,x.external_id)
                       WHERE x.team=? AND x.id<? ORDER BY x.id DESC""",(team,before))
    result=[]
    allowed={}
    for r in rows:
        scope=r['scope']
        if scope not in allowed:
            allowed[scope]=org_access.allowed(db,team,member,scope,'read')
        if not allowed[scope]:continue
        if limit and len(result)==limit:
            return {'external_records':result,'next_external':result[-1]['id']}
        result.append(dict(r) if limit else {**dict(r),'record':json.loads(r['record'])})
    return {'external_records':result,**({'next_external':None} if limit else {})}
