"""Compact research history and immutable, per-attempt billing projections."""
import json
import time

INDEX = 'otari_task_summaries'
PROJECTION = f"SELECT pos,id,query,created,status,version,until_at,error,blocked,sent,transport,native FROM {INDEX}"
# Callers of the old journal can still update the JSON directly. Maintain the
# compact projections in that same transaction and backfill existing history once.
def install(db):
    db.execute(f"""CREATE TABLE IF NOT EXISTS {INDEX}(
        pos INTEGER PRIMARY KEY,id TEXT UNIQUE,query TEXT,created TEXT,status TEXT,
        version TEXT,until_at REAL,error TEXT,blocked INTEGER,sent REAL,transport TEXT,native INTEGER)""")
    db.execute(f'CREATE INDEX IF NOT EXISTS otari_by_status ON {INDEX}(status,pos)')
    db.execute("""CREATE TABLE IF NOT EXISTS otari_step_owners(
        task_id TEXT, operation TEXT, call_id INTEGER, PRIMARY KEY(task_id,operation))""")
    db.execute('CREATE INDEX IF NOT EXISTS otari_by_operation ON otari_step_owners(operation)')
    db.execute('CREATE INDEX IF NOT EXISTS otari_by_call ON otari_step_owners(call_id)')
    for verb in ('INSERT','UPDATE'):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS otari_summarize_{verb} AFTER {verb} ON otari_tasks
        BEGIN
          INSERT OR REPLACE INTO {INDEX}
          SELECT NEW.rowid,NEW.id,json_extract(NEW.body,'$.query'),json_extract(NEW.body,'$.created_at'),
           json_extract(NEW.body,'$.status'),json_extract(NEW.body,'$.updated_at'),NEW.lease_until,
           json_extract(NEW.body,'$.error.kind'),
           CASE WHEN json_extract(NEW.body,'$.source_policy')='remote_only'
                     AND (coalesce(json_array_length(NEW.body,'$.answer_context.observations'),0)>0
                          OR EXISTS(SELECT 1 FROM json_each(NEW.body,'$.answer_context.sources') src
                                    WHERE json_extract(src.value,'$.kind') IS NOT 'remote_mcp'))
                THEN 2 ELSE max(json_extract(j.value,'$.replay_blocked')) END,
           min(json_extract(j.value,'$.dispatched_at')),
           json_extract(NEW.body,'$.gateway.tool_transport'),
           max(json_extract(j.value,'$.dispatched_at') IS NOT NULL AND json_extract(j.value,'$.name') IN ('mcp','analyze'))
          FROM json_each(NEW.body,'$.steps') j WHERE json_extract(j.value,'$.state')!='completed';
          DELETE FROM otari_step_owners WHERE task_id=NEW.id;
          INSERT OR REPLACE INTO otari_step_owners
            SELECT NEW.id,json_extract(value,'$.arguments.operation_id'),json_extract(value,'$.call_id')
            FROM json_each(NEW.body,'$.steps');
        END""")
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS otari_remove_summary AFTER DELETE ON otari_tasks
        BEGIN
          DELETE FROM {INDEX} WHERE id=OLD.id;
          DELETE FROM otari_step_owners WHERE task_id=OLD.id;
        END""")
    missing=f'WHERE id NOT IN (SELECT id FROM {INDEX})'
    # A no-op UPDATE still asks SQLite for the only writer slot.
    if db.execute(f'SELECT 1 FROM otari_tasks {missing} LIMIT 1').fetchone():
        db.execute(f'UPDATE otari_tasks SET lease_until=lease_until {missing}')


def unassigned(db):
    from decimal import Decimal, InvalidOperation
    rows = db.execute("""SELECT json_extract(metadata,'$.cost_usd') FROM memory_gateway_calls g
          LEFT JOIN memory_call_ledger l ON g.call_id=l.call_id
          WHERE json_extract(g.metadata,'$.operation_id') GLOB 'bridge-*'
            AND coalesce(l.phase,'')!='released' AND
            NOT EXISTS (SELECT 1 FROM otari_step_owners o WHERE o.operation=json_extract(g.metadata,'$.operation_id'))
          """)
    count, unknown, total = 0, 0, Decimal('0')
    for row in rows:
        count += 1
        try:
            cost = Decimal(str(row[0]))
            if not cost.is_finite() or cost < 0:
                raise InvalidOperation
            total += cost
        except InvalidOperation:
            unknown += 1
    return dict(calls=count,known_cost_usd=str(total),unpriced=unknown)


def summary(row):
    position, task_id, query, created, state, version, lease, error, blocked, sent, transport, native = row
    reason = None
    if blocked == 2:
        reason = 'reconciliation_required'
    elif state not in ('pending', 'paused', 'running'):
        reason = 'terminal'
    elif lease and lease > time.time():
        reason = 'active_worker'
    elif blocked or (native and transport == 'messages') or error == 'reconciliation_required':
        reason = 'reconciliation_required'
    elif error == 'replay_expired' or (sent and time.time()-sent >= 23*3600):
        reason = 'replay_expired'
    elif error == 'configuration':
        reason = 'configuration' if not sent else 'reconciliation_required'
    return dict(id=task_id,query=query,created_at=created,status=state,version=version,
                can_resume=reason is None,resume_reason=reason)


def progress(db, task_id):
    row = db.execute(PROJECTION+' WHERE id=?',(task_id,)).fetchone()
    if row is None:
        raise KeyError('Unknown task')
    return summary(row)


def page(db, limit, cursor, status):
    limit = min(100,max(1,int(limit)))
    if status == 'continue':
        statuses = ['pending','paused','running']
    elif status in (None,'','all'):
        statuses = []
    elif status in ('pending','running','completed','failed','paused'):
        statuses = [status]
    else:
        raise ValueError('Unknown research status')
    where = " WHERE status IN (" + ','.join('?' for _ in statuses) + ')' if statuses else ' WHERE 1'
    if status=='continue':
        where += """ AND coalesce(until_at,0)<=? AND coalesce(blocked,0)=0
          AND NOT (coalesce(native,0)=1 AND coalesce(transport,'')='messages')
          AND coalesce(error,'') NOT IN ('replay_expired','reconciliation_required')
          AND (sent IS NULL OR (sent>? AND coalesce(error,'')!='configuration'))"""
        statuses.extend([time.time(),time.time()-23*3600])
    if cursor is None:
        high = db.execute(f'SELECT coalesce(max(pos),0) FROM {INDEX}').fetchone()[0]
        last = high
    else:
        try:
            anchor, end, original = cursor.split(':')
            high, last = int(anchor), int(end)
            if original != (status or '') or not 0 <= last <= high < 2**63:
                raise ValueError
        except (AttributeError,ValueError):
            raise ValueError('Invalid history cursor') from None
    total = db.execute(f'SELECT count(*) FROM {INDEX}'+where+' AND pos<=?',(*statuses,high)).fetchone()[0]
    rows = db.execute(PROJECTION+where+' AND pos<=? ORDER BY pos DESC LIMIT ?',
                      (*statuses,last,limit+1)).fetchall()
    more = f"{high}:{rows[limit-1][0]-1}:{status or ''}" if len(rows)>limit else None
    return {'items':[summary(row) for row in rows[:limit]],'total':total,'next_cursor':more,
            'unassigned_billing':unassigned(db)}


def attempts(db, task):
    """Join by operation identity, including legacy receipts without a successful result."""
    steps = task.get('steps',[])
    owners = {s['arguments']['operation_id']:s for s in steps if s.get('arguments',{}).get('operation_id')}
    ids = {s['call_id']:s for s in steps if s.get('call_id')}
    if not ids and not owners:
        return []
    placeholders = lambda keys: ','.join('?' for _ in keys) or 'NULL'
    rows = db.execute(f"""SELECT g.call_id,g.state,g.metadata,l.phase FROM memory_gateway_calls g
                          LEFT JOIN memory_call_ledger l ON l.call_id=g.call_id
                          WHERE g.call_id IN ({placeholders(ids)})
                          OR json_extract(g.metadata,'$.operation_id') IN ({placeholders(owners)})
                          ORDER BY g.call_id""", (*ids,*owners))
    result, seen = [], set()
    for call,state,raw,phase in rows:
        record = json.loads(raw)
        op = record.get('operation_id')
        step = owners.get(op) if op else ids.get(call)
        if not step or phase == 'released':
            continue
        seen.add(call)
        result.append(dict(call_id=call,step=step['name'],state=state,
                           usage={'input_tokens':record.get('input_tokens'),'output_tokens':record.get('output_tokens'),
                                  'otari':record}))
    for call,step in ids.items():
        if call not in seen and step.get('result'):
            result.append(dict(call_id=call,step=step['name'],state='succeeded',usage=step['result']['usage']))
    return result


def gateway_settings(config):
    allowed = {'base_url','api_key_env','models','timeout_seconds','max_output_tokens',
               'max_request_bytes','max_response_bytes','max_tool_iterations','allow_loopback_http',
               'reasoning_effort','tool_transport','response_modes'}
    return {k:v for k,v in (config.get('otari') or {}).items() if k in allowed}


def record_late_outcome(db,task_id,phase,*,step=None,call_id=None,outcome='superseded'):
    """A stale worker may append a receipt, never an answer or a second bill."""
    if phase not in ('settle','execute','release') or outcome not in ('superseded','succeeded','failed'):
        raise ValueError('Invalid late outcome')
    if step not in ('answer','answer_revision','review','review_revision','discover','mcp','extract','analyze'):
        step=None
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS otari_late_outcomes(
            sequence INTEGER PRIMARY KEY,task_id TEXT NOT NULL,observed_at REAL NOT NULL,
            phase TEXT NOT NULL,step TEXT,call_id INTEGER,outcome TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS otari_late_tasks ON otari_late_outcomes(task_id,sequence)")
        db.execute("INSERT INTO otari_late_outcomes(task_id,observed_at,phase,step,call_id,outcome) "
                   "VALUES(?,?,?,?,?,?)",(task_id,time.time(),phase,step,call_id,outcome))
