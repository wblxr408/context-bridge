"""Audited recovery of operational failures; ambiguity never establishes a refund."""
import json,time
from admission import POLICY

def recover(store):
    db=store.db
    db.execute('CREATE TABLE IF NOT EXISTS memory_operational_recovery(job_id TEXT,policy TEXT,prior TEXT,at REAL,PRIMARY KEY(job_id,policy))');db.commit()
    count=0
    with db:
        for row in db.execute("SELECT * FROM jobs WHERE state IN ('failed','verification_failed')").fetchall():
            from capture_publication import needs_repair
            try:publication=row['state']=='verification_failed' and row['result'] and needs_repair(row['id'],json.loads(row['files'] or '[]'))
            except (ValueError,KeyError,TypeError):publication=False
            policy=POLICY+':capture-filename-v1' if publication else POLICY
            if db.execute('SELECT 1 FROM memory_operational_recovery WHERE job_id=? AND policy=?',(row['id'],policy)).fetchone():continue
            text=(row['error'] or '').lower()
            if not publication and not any(s in text for s in ('deadline','timed out','timeout','busy','unavailable','worker exited','model_not_found','model metadata','disconnected')):continue
            db.execute('INSERT INTO memory_operational_recovery VALUES(?,?,?,?)',(row['id'],policy,json.dumps(dict(row),ensure_ascii=False),time.time()))
            state='awaiting_index' if row['state']=='verification_failed' else 'ready_to_save' if row['result'] else 'queued'
            db.execute('UPDATE jobs SET state=?,attempts=0,available=?,error=NULL WHERE id=?',(state,time.time(),row['id']));count+=1
    return {'recovered':count,'policy':POLICY}
