"""Capture progress and recovery evidence in the listener's existing database."""
import json
import sqlite3
import time

ACTIVE = {'queued', 'retry', 'processing', 'ready_to_save', 'awaiting_index'}
TERMINAL = {
    'capture': {'saved', 'skipped', 'filtered', 'reviewed_reference', 'review_rejected', 'cancelled'},
    'review': {'reviewed_admitted', 'reviewed_reference', 'review_source_changed', 'cancelled'},
}


# Cache only the fallback classification, never a transcript or a decision.
# SQLite updates the index in the same transaction as any external writer.
# A closure member's original kind still takes precedence over the current row.
_CATEGORY = """CASE WHEN payload IS NULL THEN 'capture' WHEN json_valid(payload)
               THEN CASE WHEN json_extract(payload,'$.kind')='knowledge_review'
                         THEN 'review' ELSE 'capture' END END"""
_UNFINISHED = """state NOT IN ('saved','skipped','filtered','cancelled',
                  'reviewed_admitted','reviewed_reference','review_source_changed','review_rejected')"""
PROGRESS_INDEXES = f"""
CREATE INDEX IF NOT EXISTS jobs_progress ON jobs(state,id,({_CATEGORY}));
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created);
CREATE INDEX IF NOT EXISTS jobs_unfinished ON jobs(id) WHERE {_UNFINISHED};
"""


def track(store):
    db = store.db
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS memory_closure_members('
                   'job_id TEXT PRIMARY KEY,kind TEXT NOT NULL,original TEXT NOT NULL,at REAL NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS closure_summary ON memory_closure_members(job_id,kind)')
        # Preserve the old singleton proof as historical evidence only. It has no affected job IDs.
        db.execute('CREATE TABLE IF NOT EXISTS memory_budget_cycles('
                   'id INTEGER PRIMARY KEY,blocked_at REAL NOT NULL,available_at REAL,proof TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS memory_budget_affected('
                   'cycle INTEGER NOT NULL,job_id TEXT NOT NULL,PRIMARY KEY(cycle,job_id))')
        rows = db.execute(f"""SELECT j.* FROM jobs j
            LEFT JOIN memory_closure_members m ON m.job_id=j.id
            WHERE m.job_id IS NULL AND j.{_UNFINISHED}""")
        for row in rows:
            kind = 'review' if json.loads(row['payload']).get('kind') == 'knowledge_review' else 'capture'
            db.execute('INSERT OR IGNORE INTO memory_closure_members VALUES(?,?,?,?)',
                       (row['id'], kind, json.dumps(dict(row), ensure_ascii=False), time.time()))


def _totals(states, active, terminal):
    pending = sum(states.get(k, 0) for k in active)
    done = sum(states.get(k, 0) for k in terminal)
    total = sum(states.values())
    return {'total':total, 'completed':done, 'pending':pending,
            'attention':total-pending-done, 'states':states}


def _recovery(db, budget):
    now = time.time()
    capacity = budget['next_minimum_capacity_at']
    blocked = capacity > now+1
    cycle = db.execute('SELECT * FROM memory_budget_cycles ORDER BY id DESC LIMIT 1').fetchone()
    if blocked and (cycle is None or cycle['available_at'] is not None or cycle['proof']):
        affected = """SELECT id FROM jobs WHERE state IN ('queued','retry')
            AND json_extract(payload,'$.kind') NOT IN ('document','git','knowledge_review')
            AND NOT EXISTS(SELECT 1 FROM memory_capture_batch_members m JOIN memory_capture_batches b
                ON b.id=m.batch_id WHERE m.job_id=jobs.id AND b.state='returned')"""
        if db.execute(affected+' LIMIT 1').fetchone():
            identity = db.execute('INSERT INTO memory_budget_cycles(blocked_at) VALUES(?)', (now,)).lastrowid
            db.execute('INSERT INTO memory_budget_affected SELECT ?,id FROM ('+affected+')', (identity,))
            cycle = db.execute('SELECT * FROM memory_budget_cycles WHERE id=?', (identity,)).fetchone()
    if cycle is None:
        return {'state':'not_yet_budget_blocked', 'actual_recovery_observed':False}
    if not blocked and cycle['available_at'] is None:
        db.execute('UPDATE memory_budget_cycles SET available_at=? WHERE id=?', (now, cycle['id']))
    statuses = dict(db.execute('SELECT j.state,count(*) FROM memory_budget_affected a JOIN jobs j ON j.id=a.job_id '
                               'WHERE a.cycle=? GROUP BY j.state', (cycle['id'],)))
    proof = {'state':'waiting_for_budget' if blocked else 'capacity_available_awaiting_execution',
             'cycle':cycle['id'], 'blocked_at':cycle['blocked_at'], 'actual_recovery_observed':False}
    if cycle['proof']:
        proof = json.loads(cycle['proof'])
    elif not blocked:
        from model_synthesis import ledger
        ledger(db)
        calls = db.execute("""SELECT l.call_id,l.owner,l.phase,l.actual FROM memory_call_ledger l
            JOIN calls c ON c.id=l.call_id WHERE c.started>=? AND l.phase!='released' ORDER BY c.started""",
                           (cycle['blocked_at'],))
        for call in calls:
            try:ids = json.loads(call['owner'])
            except (TypeError, ValueError):continue
            if not isinstance(ids, list) or not ids or not all(isinstance(j,str) for j in ids):continue
            outcomes = []
            for jid in dict.fromkeys(ids):
                row = db.execute('SELECT j.state FROM memory_budget_affected a JOIN jobs j ON j.id=a.job_id '
                                 'WHERE a.cycle=? AND a.job_id=?', (cycle['id'], jid)).fetchone()
                if row and row[0]!='cancelled':outcomes.append({'id':jid, 'state':row[0]})
            if not outcomes:continue
            proof.update(state='resumed_awaiting_terminal_completion', resumed_call_id=call['call_id'])
            if (call['phase']=='settled' and call['actual'] is not None
                    and all(r['state'] in TERMINAL['capture'] for r in outcomes)):
                proof.update(state='completed_cycle', actual_recovery_observed=True, completed_call_id=call['call_id'],
                             actual_tokens=call['actual'], outcomes=outcomes, completed_at=now)
                db.execute('UPDATE memory_budget_cycles SET proof=? WHERE id=?',
                           (json.dumps(proof,ensure_ascii=False), cycle['id']))
                break
    # A proved resumption and completion of all original work are separate facts.
    proof['affected'] = _totals(statuses, ACTIVE, TERMINAL['capture'])
    proof['next_minimum_capacity_at'] = capacity
    return proof


def report(store, config, budget):
    db = store.db
    track(store)
    groups = {'capture':{}, 'review':{}}
    with db:
        db.execute('BEGIN IMMEDIATE')
        # Keep the aggregate's sorter from pulling the entire payload for a
        # second evaluation of the grouping expression.
        rows = db.execute(f"""WITH classified AS MATERIALIZED (
                       SELECT coalesce(m.kind,({_CATEGORY})) AS category,j.state
                       FROM jobs j INDEXED BY jobs_progress
                       LEFT JOIN memory_closure_members m INDEXED BY closure_summary ON j.id=m.job_id)
                       SELECT category,state,count(*) FROM classified GROUP BY category,state""")
        for kind, state, count in rows:
            if kind is None:
                raise sqlite3.OperationalError('malformed JSON')
            groups[kind][state] = count
        result = {kind:_totals(states, ACTIVE, TERMINAL[kind]) for kind, states in groups.items()}
        deliveries = dict(db.execute('SELECT state,count(*) FROM delivery_inbox GROUP BY state'))
        writes = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_write_intents'").fetchone():
            writes = dict(db.execute('SELECT state,count(*) FROM native_write_intents GROUP BY state'))
        result['deliveries'] = _totals(deliveries, {'queued','retry'}, {'delivered','cancelled'})
        result['deferred_writes'] = _totals(writes, {'queued','running','confirming'}, {'saved','cancelled'})
        result['outstanding'] = sum(g['pending']+g['attention'] for g in result.values())
        result['all_backlog_complete'] = result['outstanding']==0
        result['budget_recovery'] = _recovery(db,budget)
    return result
