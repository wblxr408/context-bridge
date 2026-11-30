"""Audited recovery of operational failures; ambiguity never establishes a refund."""
import json,time
from admission import POLICY

def recover(store):
    db=store.db
    db.execute('CREATE TABLE IF NOT EXISTS memory_operational_recovery(job_id TEXT,policy TEXT,prior TEXT,at REAL,PRIMARY KEY(job_id,policy))');db.commit()
    count=0
    with db:
        for row in db.execute("SELECT * FROM jobs WHERE state IN ('failed','verification_failed')").fetchall():
            if db.execute('SELECT 1 FROM memory_operational_recovery WHERE job_id=? AND policy=?',(row['id'],POLICY)).fetchone():continue
            text=(row['error'] or '').lower()
            if not any(s in text for s in ('deadline','timed out','timeout','busy','unavailable','worker exited','model_not_found','model metadata','disconnected')):continue
            db.execute('INSERT INTO memory_operational_recovery VALUES(?,?,?,?)',(row['id'],POLICY,json.dumps(dict(row),ensure_ascii=False),time.time()))
            state='awaiting_index' if row['state']=='verification_failed' else 'ready_to_save' if row['result'] else 'queued'
            db.execute('UPDATE jobs SET state=?,attempts=0,available=?,error=NULL WHERE id=?',(state,time.time(),row['id']));count+=1
    return {'recovered':count,'policy':POLICY}
