"""Executable source-qualification reviews in the existing jobs/SQLite owner."""
import json,time,uuid
from pathlib import Path
from admission import document,review,user_units,preference_scope
from canonical import canonical_path
from memory_runtime import MemoryRuntime,parse_note

SCHEMA='''CREATE TABLE IF NOT EXISTS memory_review_work(
 job_id TEXT PRIMARY KEY,path TEXT NOT NULL,source_document TEXT NOT NULL,source_review_id INTEGER NOT NULL,
 created REAL NOT NULL,completed REAL,outcome TEXT,checks TEXT,
 UNIQUE(path,source_document,source_review_id));
 CREATE INDEX IF NOT EXISTS review_work_path ON memory_review_work(path);'''

def dependency(db,meta):
    event=meta.get('memory_event') or meta.get('source_event')
    row=db.execute('SELECT payload FROM jobs WHERE id=?',(event,)).fetchone() if isinstance(event,str) else None
    p=json.loads(row['payload']) if row else None
    return json.dumps({'event':event,'input':{k:p.get(k) for k in ('kind','user','final','cwd','occurred_at')} if p else None},ensure_ascii=False,sort_keys=True)

def initialize(db):
    db.executescript(SCHEMA)
    if 'dependency' not in {r[1] for r in db.execute('PRAGMA table_info(memory_review_work)')}:
        db.execute('ALTER TABLE memory_review_work ADD COLUMN dependency TEXT')
        # Enrich existing audit rows without redoing unchanged reviews.
        for row in db.execute('SELECT * FROM memory_review_work').fetchall():
            meta=json.loads(row['source_document'])['meta'];dep=json.loads(dependency(db,meta))
            if row['checks'] and 'original_completed_event_found' not in json.loads(row['checks']):dep['input']=None
            db.execute('UPDATE memory_review_work SET dependency=? WHERE job_id=?',(json.dumps(dep,ensure_ascii=False,sort_keys=True),row['job_id']))
    db.commit()

def enroll(memory,store,limit=512):
    from project_methods import owned_reference
    db=store.db;initialize(db);count=0
    for n in memory.notes():
        if count>=limit:break
        decision=n.get('_admission',{}).get('decision')
        if decision not in {'candidate','needs_review','reference'}:continue
        if decision=='reference' and owned_reference(memory.db,n):continue
        raw=document(n);prior=n.get('_admission',{}).get('review_id') or 0
        dep=dependency(db,n['meta'])
        if decision=='reference':
            latest=db.execute('SELECT dependency,source_document FROM memory_review_work WHERE path=? ORDER BY created DESC LIMIT 1',(n['path'],)).fetchone()
            if latest and latest['dependency']==dep and latest['source_document']==raw:continue
        if db.execute('SELECT 1 FROM memory_review_work WHERE path=? AND source_document=? AND source_review_id=?',(n['path'],raw,prior)).fetchone():continue
        identity='review-'+uuid.uuid4().hex;now=time.time()
        payload={'kind':'knowledge_review','review_job':identity,'source':n['path'],'cwd':str(memory.vault)}
        with db:
            db.execute('INSERT INTO memory_review_work(job_id,path,source_document,source_review_id,created,dependency) VALUES(?,?,?,?,?,?)',(identity,n['path'],raw,prior,now,dep))
            db.execute("INSERT INTO jobs(id,source,payload,state,created,available,attempts) VALUES(?,?,?,'queued',?,?,0)",(identity,n['path'],json.dumps(payload,ensure_ascii=False),now,now))
        count+=1
    return count

def qualify(memory,n,original_id):
    """Qualification is not independent technical fact verification; missing proof stays reference."""
    from knowledge_lifecycle import temporal
    from learning_origin import project_candidate
    from listener import validate_notes
    checks=['source_version_bound'];meta=n['meta']
    proof={'review_method':'original_source_qualification_v1','original_review_id':original_id,'checks':checks,
        'source_scope':n['scope'],'source_temporal_state':temporal(meta)['state']}
    if any(meta.get(k) is True for k in ('is_example','acceptance_fixture','synthetic','test_fixture')):
        checks.append('example_veto');return 'example',n['scope'],proof
    if meta.get('type') in {'codex_session','coding_session','checkpoint','session','handoff'}:
        checks.append('session_snapshot');return 'history',n['scope'],proof
    if meta.get('type') in {'task','task_record','worklog','progress','todo'}:
        checks.append('one_off_task_type');return 'task_record',n['scope'],proof
    if meta.get('status') in {'obsolete','revoked','withdrawn','superseded','rejected','draft'}:
        checks.append('explicit_withdrawal_or_unaccepted_draft');return 'reference',n['scope'],proof
    event=meta.get('memory_event') or meta.get('source_event')
    row=memory.db.execute('SELECT payload FROM jobs WHERE id=?',(event,)).fetchone() if isinstance(event,str) else None
    if not row:
        checks.append('original_authority_missing');return 'reference',n['scope'],proof
    p=project_candidate(json.loads(row['payload']),event)
    if p.get('kind') not in {'codex','claude'} or not p['_origin']['eligible_for_learning']:
        checks.append('original_source_not_an_owned_user_event');return 'reference',n['scope'],proof
    checks.append('original_completed_event_found');proof['event_id']=event
    if (meta.get('knowledge_kind') or meta.get('type'))!='preference':
        checks.append('technical_claim_requires_independent_validation');return 'reference',n['scope'],proof
    approved=[]
    for unit in user_units(p.get('user','')):
        if unit not in n['content']:continue
        proposal={'title':n['title'][:120],'kind':'preference','scope':'Original user applicability','lesson':unit,'limitations':'Original declaration only',
            'related_path':'','subject':'用户声明','predicate':'持续约定','value':unit,'evidence':[{'source':'user','quote':unit}],
            'durability':'explicit_future_preference','durability_quote':unit}
        try:validate_notes({'notes':[proposal]},p,[])
        except ValueError:continue
        approved.append(unit)
    if not approved:
        checks.append('no_complete_continuing_user_declaration');return 'reference',n['scope'],proof
    if meta.get('memory_event'):
        claims=meta.get('memory_payload',{}).get('claims',[])
        if not claims or any(c.get('value') not in approved or c.get('quote')!=c.get('value') or c.get('source')!='user' or c.get('kind')!='preference' for c in claims):
            checks.append('retained_claims_not_fully_bound');return 'reference',n['scope'],proof
        approved=list(dict.fromkeys(c['value'] for c in claims))
    scope=p.get('cwd') or 'unknown'
    if scope=='unknown':checks.append('original_scope_unknown');return 'reference',scope,proof
    scope='global' if all(preference_scope(x,scope)=='global' for x in approved) else scope
    effective={'status':'accepted','type':'preference','knowledge_kind':'preference','date':p.get('occurred_at') or meta.get('date')}
    if not temporal({**meta,**effective})['usable_as_current']:
        checks.append('source_temporal_veto');return 'reference',scope,proof
    checks.extend(['complete_user_declaration_verified','applicability_bound_to_original_event','source_lifecycle_allows_current'])
    proof.update(current_spans=approved,effective_metadata=effective)
    return 'accepted',scope,proof

_READY = """ FROM jobs j INDEXED BY jobs_progress
    CROSS JOIN memory_review_work w ON w.job_id=j.id
    WHERE j.state IN ('queued','retry','processing') AND j.available<=?"""

def step(memory,store,limit=8):
    db=store.db;initialize(db);completed=0
    rows=db.execute("SELECT w.*,j.state"+_READY+" ORDER BY w.created LIMIT ?",(time.time(),limit)).fetchall()
    for row in rows:
        path=memory.vault/row['path'];decision='reference';checks=[];proof={}
        with db:db.execute("UPDATE jobs SET state='processing',attempts=attempts+1 WHERE id=?",(row['job_id'],))
        try:
            if not canonical_path(path).is_relative_to(memory.vault):raise ValueError('source_path_outside_vault')
            n=parse_note(path,memory.vault)
            if document(n)!=row['source_document']:
                state='review_source_changed';checks=['source_changed_before_review'];proof={'checks':checks}
            else:
                decision,scope,proof=qualify(memory,n,row['source_review_id']);checks=proof['checks']
                if decision=='reference':proof['effective_metadata']={'status':'reference'}
                # A later decision can supersede this job even if the file is unchanged.
                with memory.catalog.transaction():
                    latest=memory.db.execute('SELECT coalesce(max(id),0) FROM admission_reviews WHERE path=?',
                                             (row['path'],)).fetchone()[0]
                    if latest!=row['source_review_id']:
                        state='review_source_changed';checks.append('review_changed_before_publication')
                    elif document(parse_note(path,memory.vault))!=row['source_document']:
                        state='review_source_changed';checks.append('source_changed_during_review')
                    else:
                        review(memory.db,n,decision,scope,'Automatic source qualification: '+'; '.join(checks),proof)
                        state='reviewed_admitted' if decision=='accepted' else 'reviewed_reference'
            result={'review_method':'original_source_qualification_v1','source_path':row['path'],'source_snapshot':row['job_id'],
                'decision':decision,'checks':checks,'current_spans':proof.get('current_spans',[]),'technical_truth_verified':False}
            with db:
                db.execute('UPDATE jobs SET state=?,result=?,error=NULL WHERE id=?',(state,json.dumps(result,ensure_ascii=False),row['job_id']))
                db.execute('UPDATE memory_review_work SET completed=?,outcome=?,checks=? WHERE job_id=?',(time.time(),state,json.dumps(checks),row['job_id']))
            if state=='reviewed_admitted':memory.governance(refresh=True)
            completed+=1
        except (OSError,ValueError) as exc:
            # Missing original content cannot be guessed; the immutable snapshot remains.
            with db:
                db.execute("UPDATE jobs SET state='review_evidence_unavailable',error=? WHERE id=?",(str(exc),row['job_id']))
                db.execute("UPDATE memory_review_work SET completed=?,outcome='review_evidence_unavailable',checks=? WHERE job_id=?",(time.time(),json.dumps([str(exc)]),row['job_id']))
    return completed

def tick(service,limit=8):
    db=service.store.db
    row=db.execute("SELECT value FROM meta WHERE key='review_enroll_after'").fetchone()
    due=not row or float(row[0])<=time.time()
    # No cached idle flag: an external writer or a retry can become ready
    # between any two passes. Avoid opening a second catalog just to poll.
    if not due and not db.execute("SELECT 1 FROM memory_turn_feedback LIMIT 1").fetchone():
        initialize(db)
        if not db.execute("SELECT 1"+_READY+" LIMIT 1",(time.time(),)).fetchone():
            return 0
    local=MemoryRuntime(service.config['vault'],service.home/'state.sqlite',use_models=False)
    try:
        if due:
            enroll(local,service.store)
            with service.store.db:service.store.db.execute("INSERT OR REPLACE INTO meta VALUES('review_enroll_after',?)",(str(time.time()+60),))
        from knowledge_feedback import reconcile_turns
        import sqlite3,logging
        try:
            reconcile_turns(local,service.store)
        except (sqlite3.OperationalError,OSError,ValueError) as exc:
            # Receipt processing is idempotent. Its pending coordinates must
            # survive a busy writer without stopping the capture owner.
            logging.warning("Deferred context feedback (%s)",type(exc).__name__)
        return step(local,service.store,limit)
    finally:local.close()
