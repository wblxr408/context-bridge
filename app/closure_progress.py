"""Source snapshots and observable completion proof; invoked only by the existing listener."""
import json,time

TERMINAL={'capture':{'saved','skipped','filtered'},'review':{'reviewed_admitted','reviewed_reference','review_source_changed'}}

def track(store):
    db=store.db
    db.execute('CREATE TABLE IF NOT EXISTS memory_closure_members(job_id TEXT PRIMARY KEY,kind TEXT NOT NULL,original TEXT NOT NULL,at REAL NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS memory_closure_recovery(id INTEGER PRIMARY KEY CHECK(id=1),blocked_at REAL NOT NULL,completed_call INTEGER,proof TEXT)')
    db.commit()
    # Snapshot before triage and before normal processing can change the job.
    with db:
        for row in db.execute("SELECT j.* FROM jobs j LEFT JOIN memory_closure_members m ON m.job_id=j.id WHERE m.job_id IS NULL AND (j.state IN ('queued','retry','processing','ready_to_save','awaiting_index') OR json_extract(j.payload,'$.kind')='knowledge_review')").fetchall():
            kind='review' if json.loads(row['payload']).get('kind')=='knowledge_review' else 'capture'
            db.execute('INSERT OR IGNORE INTO memory_closure_members VALUES(?,?,?,?)',(row['id'],kind,json.dumps(dict(row),ensure_ascii=False),time.time()))

def report(store,config,budget):
    db=store.db;track(store);groups={'capture':{},'review':{}}
    for kind,state,count in db.execute('SELECT m.kind,j.state,count(*) FROM memory_closure_members m JOIN jobs j ON j.id=m.job_id GROUP BY m.kind,j.state'):
        groups[kind][state]=count
    result={}
    for kind,states in groups.items():
        done=sum(v for k,v in states.items() if k in TERMINAL[kind]);total=sum(states.values())
        result[kind]={'total':total,'completed':done,'pending':sum(v for k,v in states.items() if k in {'queued','retry','processing','ready_to_save','awaiting_index'}),
            'attention':sum(v for k,v in states.items() if k not in TERMINAL[kind]|{'queued','retry','processing','ready_to_save','awaiting_index'}),'states':states}
    recovery=db.execute('SELECT * FROM memory_closure_recovery WHERE id=1').fetchone()
    if recovery is None and result['capture']['pending'] and budget['next_minimum_capacity_at']>time.time()+1:
        with db:db.execute('INSERT INTO memory_closure_recovery(id,blocked_at) VALUES(1,?)',(time.time(),))
        recovery=db.execute('SELECT * FROM memory_closure_recovery WHERE id=1').fetchone()
    proof={'state':'not_yet_budget_blocked','actual_recovery_observed':False}
    if recovery:
        proof={'state':'waiting_for_budget','blocked_at':recovery['blocked_at'],'actual_recovery_observed':False,'next_minimum_capacity_at':budget['next_minimum_capacity_at']}
        if budget['next_minimum_capacity_at']<=time.time()+1:proof['state']='capacity_available_awaiting_execution'
        if recovery['proof']:proof=json.loads(recovery['proof'])
        else:
            for call in db.execute("SELECT l.call_id,l.owner,l.phase,l.actual,c.started FROM memory_call_ledger l JOIN calls c ON c.id=l.call_id WHERE c.started>? ORDER BY c.started",(recovery['blocked_at'],)):
                try:ids=json.loads(call['owner'])
                except (TypeError,ValueError):continue
                if not isinstance(ids,list) or not ids:continue
                rows=[db.execute('SELECT j.state,j.result,m.kind FROM jobs j JOIN memory_closure_members m ON m.job_id=j.id WHERE j.id=?',(i,)).fetchone() for i in ids]
                if any(r is None for r in rows):continue
                proof.update(state='resumed_awaiting_terminal_completion',resumed_call_id=call['call_id'])
                if call['phase']=='settled' and call['actual'] is not None and all(r['state'] in TERMINAL[r['kind']] for r in rows):
                    proof.update(state='completed_cycle',actual_recovery_observed=True,completed_call_id=call['call_id'],
                        actual_tokens=call['actual'],outcomes=[{'id':i,'state':r['state']} for i,r in zip(ids,rows)],completed_at=time.time())
                    with db:db.execute('UPDATE memory_closure_recovery SET completed_call=?,proof=? WHERE id=1',(call['call_id'],json.dumps(proof,ensure_ascii=False)))
                    break
    result['budget_recovery']=proof
    result['all_backlog_complete']=all(result[k]['pending']==0 and result[k]['attention']==0 for k in ('capture','review'))
    return result
