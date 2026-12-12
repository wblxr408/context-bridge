"""Cheap evidence-preserving triage and fair scheduling in the existing jobs owner."""
import json,re,time
from admission import POLICY,durable_note,user_units
from learning_origin import project_candidate
from task_experience import task_payload
TRIAGE=POLICY+':terminal-task-v2'

def triage(payload):
    from listener import meaningful
    p=project_candidate(payload,payload.get('_event',{}).get('id'))
    if not p['_origin']['eligible_for_learning']:return 'filtered','history_or_meta_source',[]
    if p.get('kind') in {'document','git'}:
        return 'import_review_required','independent_source_review',[]
    if not meaningful(p.get('user',''),p.get('final','')):return 'filtered','no_durable_signal',[]
    notes=[]
    if p.get('kind') in {'codex','claude'}:
        for unit in user_units(p.get('user','')):
            if not re.search(r'(?:以后|今后|默认|长期|from now on|by default|I prefer)',unit,re.I):continue
            # A narrow, directly stated language preference is evidence of itself.
            # Other topics retain semantic review; no generic model-free promotion.
            if not (re.search(r'回复|回答|reply|respond',unit,re.I) and re.search(r'中文|英文|Chinese|English',unit,re.I)):continue
            n={'title':'用户回复语言约定','kind':'preference','scope':'完整用户声明中的适用条件','lesson':unit,'limitations':'仅声明的语言和适用范围；不推定技术效果',
               'related_path':'','subject':'用户回复','predicate':'语言约定','value':unit,'evidence':[{'source':'user','quote':unit}],
               'durability':'explicit_future_preference','durability_quote':unit}
            try:durable_note(n,p)
            except ValueError:continue
            notes.append(n)
            if len(notes)==3:break
    if notes:return 'ready_to_save','direct_explicit_language_preference',notes
    text=p.get('user','')+'\n'+p.get('final','')
    # Require a formed reusable signal, rather than every 'done/fixed' progress log.
    durable=re.search(r'根因|原因是|教训|失败原因|root cause|because|workaround|以后|今后|长期|默认|决定|from now on|by default|we decided',text,re.I)
    verified=re.search(r'验证通过|测试通过|已验证|验证结果|\bpassed\b|\bverified\b',text,re.I)
    if not durable and not verified:return 'filtered','task_or_progress_without_reusable_evidence',[]
    continuing=re.search(r'以后|今后|长期|默认|决定|确定采用|统一采用|from now on|by default|we decided',p.get('user',''),re.I)
    cause=re.search(r'根因|原因是|失败原因|root cause|workaround',text,re.I)
    action=re.search(r'已修复|修复了|修复后|已解决|改为|回退|fixed|resolved|implemented',text,re.I)
    if not continuing and not (cause and action and verified):return 'filtered','no_verified_event_basis',[]
    if not continuing and p.get('task_case',{}).get('outcome') not in {'success','failure'}:
        return 'filtered','task_outcome_unconfirmed',[]
    return 'queued','semantic_review_required',[]

def sweep(store,limit=64):
    db=store.db
    db.execute('CREATE TABLE IF NOT EXISTS memory_job_triage(job_id TEXT PRIMARY KEY,policy TEXT,disposition TEXT,reason TEXT,at REAL)')
    rows=db.execute("SELECT j.id,j.payload FROM jobs j LEFT JOIN memory_job_triage t ON t.job_id=j.id AND t.policy=? WHERE j.state IN ('queued','retry') AND json_extract(j.payload,'$.kind')!='knowledge_review' AND t.job_id IS NULL AND j.id NOT IN (SELECT job_id FROM memory_capture_batch_members) ORDER BY j.created LIMIT ?",(TRIAGE,limit)).fetchall()
    counts={}
    with db:
        for row in rows:
            p=json.loads(row['payload'])
            p=task_payload(db,p.get('_event',{}).get('id') or row['id'],p)
            state,reason,notes=triage(p);counts[state]=counts.get(state,0)+1
            db.execute('INSERT OR REPLACE INTO memory_job_triage VALUES(?,?,?,?,?)',(row['id'],TRIAGE,state,reason,time.time()))
            if state=='ready_to_save':
                envelope={'judgment':{'notes':notes},'existing':[],'admission_policy':POLICY,'evaluation':'deterministic_exact_user_declaration'}
                db.execute("UPDATE jobs SET state='ready_to_save',result=?,available=?,error=NULL WHERE id=? AND state IN ('queued','retry')",(json.dumps(envelope,ensure_ascii=False),time.time(),row['id']))
            elif state in {'filtered','import_review_required'}:
                db.execute("UPDATE jobs SET state=?,error=? WHERE id=? AND state IN ('queued','retry')",(state,reason,row['id']))
    return {'examined':len(rows),'outcomes':counts}

def choose(store,judge_blocked,index_blocked):
    db=store.db;now=time.time()
    if not index_blocked:
        turnrow=db.execute("SELECT value FROM meta WHERE key='closure_ready_turn'").fetchone();turn=int(turnrow[0]) if turnrow else 0
        order='created' if turn%4==3 else "CASE WHEN created>=? THEN 0 ELSE 1 END,CASE WHEN created>=? THEN -created ELSE created END"
        args=(now,) if turn%4==3 else (now,now-3600,now-3600)
        ready=db.execute("SELECT * FROM jobs WHERE (state IN ('awaiting_index','ready_to_save') OR "
            "state='retry' AND id IN (SELECT m.job_id FROM memory_capture_batch_members m "
            "JOIN memory_capture_batches b ON b.id=m.batch_id WHERE b.state='returned')) "
            "AND available<=? ORDER BY "+order+" LIMIT 1",args).fetchone()
        if ready and ready['state']=='ready_to_save':
            from capture_batches import hold_legacy_publication
            if hold_legacy_publication(db,ready['id']):return None
        if ready:
            with db:db.execute("INSERT OR REPLACE INTO meta VALUES('closure_ready_turn',?)",(str(turn+1),))
        if ready:return ready
    if judge_blocked:return None
    row=db.execute("SELECT value FROM meta WHERE key='closure_fair_turn'").fetchone();turn=int(row[0]) if row else 0
    order='created' if turn%4==3 else "CASE WHEN created>=? THEN 0 ELSE 1 END,CASE WHEN created>=? THEN -created ELSE created END"
    args=(now,) if turn%4==3 else (now,now-3600,now-3600)
    picked=db.execute("SELECT * FROM jobs WHERE state IN ('queued','retry') AND json_extract(payload,'$.kind') NOT IN ('knowledge_review','document','git') AND available<=? ORDER BY "+order+" LIMIT 1",args).fetchone()
    if picked:
        with db:db.execute("INSERT OR REPLACE INTO meta VALUES('closure_fair_turn',?)",(str(turn+1),))
    return picked

def _hold_for_review(db,jid,reason):
    """Keep the original job visible without freezing or charging an impossible request."""
    with db:
        changed=db.execute("UPDATE jobs SET state='context_budget_blocked',error=? "
                           "WHERE id=? AND state IN ('queued','retry')",(reason,jid))
        if changed.rowcount:
            db.execute("INSERT INTO job_control(job_id,stage,reason,updated) VALUES(?,'context_budget_blocked',?,?) "
                       "ON CONFLICT(job_id) DO UPDATE SET stage=excluded.stage,reason=excluded.reason,"
                       "next_retry=NULL,updated=excluded.updated",(jid,reason,time.time()))
    return False

def judge_group(service,first,first_payload=None):
    """One shared reservation for up to eight source-isolated events; durable results first."""
    from listener import existing_notes
    from model_synthesis import available_at
    from capture_sanitizer import sanitize_capture
    import ingest_delivery
    db=service.store.db
    from capture_batches import input_cost,for_job,freeze,execute,member_limit
    frozen=for_job(db,first['id'])
    if frozen is not None:return execute(service,frozen)
    daily=service.config['max_tokens_per_day']-max(0,service.config.get('guaranteed_daily_tokens_per_lane',0))
    if service.config.get('reserve_tokens_per_call',12000)>daily:
        return _hold_for_review(db,first['id'],'capture_exceeds_daily_budget')
    capacity=available_at(db,service.config)
    if capacity>time.time()+1:
        ingest_delivery.defer(service.store,first['id'],'model_budget_exhausted',capacity-time.time(),shared_stage='judge');return False
    # A live member and historical members share one bounded request without starvation.
    rows=db.execute("SELECT * FROM jobs WHERE state IN ('queued','retry') AND json_extract(payload,'$.kind')!='knowledge_review' AND available<=? AND id!=? AND id NOT IN (SELECT job_id FROM memory_capture_batch_members) ORDER BY created LIMIT 32",(time.time(),first['id'])).fetchall()
    entries=[];size=0
    max_members = member_limit(service.config)
    for row in [first,*rows]:
        if len(entries)>=max_members or size>=8000:break
        p=first_payload if row['id']==first['id'] and first_payload is not None else project_candidate(sanitize_capture(json.loads(row['payload']),'memory').value,row['id'])
        p=task_payload(db,p.get('_event',{}).get('id') or row['id'],p)
        disposition,_,_=triage(p)
        if disposition!='queued':continue
        selected={k:p[k] for k in ('kind','cwd','occurred_at','task_case','user','final') if k in p}
        weight=len(selected['user'])+len(selected['final'])
        if entries and size+weight>8000:continue
        # Stop before the next RPC. Leave the unfinished group eligible for
        # one shared dispatch when the next owner resumes the queue.
        if service._stop_requested():return False
        existing=[{k:v for k,v in e.items() if k in {'path','excerpt','status','date','permalink'}} for e in existing_notes(service.config['vault'],p,service.memory)[:3]]
        entries.append({'id':row['id'],'event':selected,'existing_notes':existing,'_payload':p,'_row':row});size+=weight
    if not entries:return False
    # Split only at event boundaries. Leave omitted members eligible for the next pass.
    while entries:
        estimate,fits_wire=input_cost(service.config,entries)
        if estimate<=daily and fits_wire:
            capacity=available_at(db,service.config,estimate)
            if capacity<=time.time()+1:
                return execute(service,freeze(service,entries,estimate))
        if len(entries)>1:
            entries.pop()
            continue
        jid=entries[0]['id']
        if estimate>daily:return _hold_for_review(db,jid,'capture_exceeds_daily_budget')
        if not fits_wire:return _hold_for_review(db,jid,'capture_exceeds_request_bytes')
        # This event must wait, but the remaining allowance may cover a smaller one.
        ingest_delivery.defer(service.store,jid,'model_budget_exhausted',capacity-time.time())
        return False
