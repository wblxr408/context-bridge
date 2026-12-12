"""Grounded synthesis through the existing no-tools classifier and shared budgets."""
import json
import time
import threading
from contextlib import nullcontext

_lock=threading.Lock()

class BudgetExceeded(RuntimeError):
    pass

class UnconfirmedReservation(BudgetExceeded):
    kind = 'reconciliation_required'

def gateway_call_history(db, limit=100):
    """Gateway records exposed to the competition workbench."""
    _gateway_table(db)
    rows = db.execute('SELECT call_id,state,metadata FROM memory_gateway_calls ORDER BY call_id DESC LIMIT ?',
                      (min(500, max(1, int(limit))),)).fetchall()
    return [dict(json.loads(row[2]), call_id=row[0], state=row[1]) for row in rows]

def _gateway_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS memory_gateway_calls('
               'call_id INTEGER PRIMARY KEY,state TEXT NOT NULL,metadata TEXT NOT NULL)')

def ledger(db):
    """Keep the installed listener's ledger in the existing shared database."""
    db.execute('CREATE TABLE IF NOT EXISTS memory_call_ledger('
               'call_id INTEGER PRIMARY KEY,owner TEXT,phase TEXT,reserved INTEGER,actual INTEGER,reason TEXT)')


def _tables(db):
    db.execute('CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,started REAL,tokens INTEGER DEFAULT 0)')
    ledger(db)
    db.execute('CREATE TABLE IF NOT EXISTS memory_model_operations(operation_id TEXT PRIMARY KEY,call_id INTEGER NOT NULL)')


def _not_inferred(error):
    if error is None:
        return False
    if (getattr(error, 'inference_started', None) is False or
            getattr(error, 'dispatched', None) is False or str(error).startswith('NO_INFERENCE:')):
        return True
    # A transport dispatch is not necessarily a model dispatch. Only a matching
    # refusal status proves this boundary; a label on a 5xx response does not.
    return (getattr(error, 'status', None) in {401, 402, 403, 429} and
            getattr(error, 'kind', None) in {'authentication', 'budget_exceeded', 'permission_denied', 'rate_limited'})


def settle_call(db, call, usage=None, error=None, *, join_transaction=False):
    """Reconcile one reservation; incomplete usage remains unknown, including after errors."""
    if call is None:
        return
    if usage is None:
        usage = getattr(error, 'usage', None)
    usage = usage if isinstance(usage, dict) else {}
    incoming, outgoing = usage.get('input_tokens'), usage.get('output_tokens')
    known = all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in (incoming, outgoing))
    metadata = usage.get('otari') or getattr(error, 'metadata', None)
    if join_transaction and not db.in_transaction:
        raise ValueError('Settlement requires the owning transaction')
    with nullcontext() if join_transaction else db:
        if not join_transaction:db.execute('BEGIN IMMEDIATE')
        _tables(db)
        prior = db.execute('SELECT c.tokens,l.phase,l.actual FROM calls c LEFT JOIN memory_call_ledger l '
                           'ON l.call_id=c.id WHERE c.id=?', (call,)).fetchone()
        if prior is None:
            raise ValueError('Cannot settle a call without a shared reservation')
        if prior[1] == 'released' or prior[1] == 'settled' and prior[2] is not None:
            return
        db.execute("INSERT OR IGNORE INTO memory_call_ledger VALUES(?,NULL,'uncertain',?,NULL,NULL)",
                   (call, prior[0]))
        if known:
            phase, actual = 'settled', incoming + outgoing
        elif _not_inferred(error):
            phase, actual = 'released', 0
        else:
            phase, actual = 'uncertain', None
        reason = str(error)[-600:] if error else None
        db.execute('UPDATE memory_call_ledger SET phase=?,actual=?,reason=CASE WHEN ?>reserved '
                   "THEN 'actual_exceeded_reservation; future estimates must include full input and output' "
                   'ELSE ? END WHERE call_id=?', (phase, actual, actual, reason, call))
        if actual is not None:
            db.execute('UPDATE calls SET tokens=? WHERE id=?', (actual, call))
        if isinstance(metadata, dict) and metadata:
            _gateway_table(db)
            record = {key: metadata.get(key) for key in (
                'request_id', 'operation_id', 'role', 'requested_model', 'model', 'provider',
                'fallback', 'attempt_count', 'cost_usd', 'pricing_source', 'latency_ms', 'idempotent_replay')}
            record.update(input_tokens=incoming, output_tokens=outgoing,
                          error_kind=getattr(error, 'kind', None))
            db.execute('INSERT OR REPLACE INTO memory_gateway_calls VALUES(?,?,?)',
                       (call, 'failed' if error else 'succeeded', json.dumps(record)))


def _capacity(rows,at,reserve,config,owner):
    active=[r for r in rows if r[0]>at-86400]
    hour=[r for r in active if r[0]>at-3600]
    org=str(owner or '').startswith('org_')
    other=[r for r in active if str(r[2] or '').startswith('org_')!=org]
    other_hour=sum(r[0]>at-3600 for r in other)
    hour_floor=max(0,config.get('guaranteed_hourly_calls_per_lane',0)-other_hour)
    day_floor=max(0,config.get('guaranteed_daily_calls_per_lane',0)-len(other))
    token_floor=max(0,config.get('guaranteed_daily_tokens_per_lane',0)-sum(r[1] for r in other))
    return (len(hour)<config['max_calls_per_hour']-hour_floor and
            len(active)<config['max_calls_per_day']-day_floor and
            sum(r[1] for r in active)+reserve<=config['max_tokens_per_day']-token_floor)


def _recent(db,now):
    return db.execute("SELECT c.started,c.tokens,l.owner FROM calls c LEFT JOIN memory_call_ledger l ON l.call_id=c.id "
                      "WHERE c.started>? AND coalesce(l.phase,'legacy')!='released' ORDER BY c.started",(now-86400,)).fetchall()


def _release_legacy_refusal(db,call_id,operation_id):
    """Only the old Otari transport's unambiguous HTTP rejections qualify."""
    _gateway_table(db)
    row=db.execute("SELECT metadata FROM memory_gateway_calls WHERE call_id=? AND state='failed'",
                   (call_id,)).fetchone()
    receipt=json.loads(row[0]) if row else {}
    # The legacy adapter produced these kinds only on the specific status.
    # budget_exceeded could also mean an ambiguous 5xx response.
    codes={'authentication':401,'permission_denied':403,'rate_limited':429}
    code=codes.get(receipt.get('error_kind'))
    if (not code or receipt.get('operation_id')!=operation_id or receipt.get('status',code)!=code
            or any(receipt.get(key) is not None for key in ('cost_usd','input_tokens','output_tokens'))):
        raise UnconfirmedReservation('Legacy operation needs reconciliation before dispatch')
    db.execute("INSERT INTO memory_call_ledger VALUES(?,NULL,'released',NULL,0,?)",
               (call_id,'legacy_http_refusal_'+str(code)))


def reserve_call(db,config,estimate=None,operation_id=None,*,owner=None,join_transaction=False):
    now=time.time()
    reserve=max(config.get('reserve_tokens_per_call',12000),estimate or 0)
    if join_transaction and not db.in_transaction:
        raise ValueError('A reservation requires an active caller transaction')
    with nullcontext() if join_transaction else db:
        if not join_transaction:db.execute('BEGIN IMMEDIATE')
        _tables(db)
        prior = db.execute('SELECT c.id,l.phase,c.tokens,l.call_id FROM memory_model_operations o JOIN calls c ON c.id=o.call_id '
                           'LEFT JOIN memory_call_ledger l ON l.call_id=c.id WHERE o.operation_id=?',
                           (operation_id,)).fetchone() if operation_id else None
        # An ambiguous dispatch already owns its reservation, even if the task
        # journal was interrupted before storing call_id. Both bindings commit
        # in this transaction rather than relying on an in-memory assignment.
        if prior and prior[3] is None and prior[2]==0 and operation_id.startswith('bridge-'):
            _release_legacy_refusal(db,prior[0],operation_id)
        elif prior and prior[1] != 'released':
            return prior[0]
        if not _capacity(_recent(db,now),now,reserve,config,owner):
            raise BudgetExceeded('Existing shared memory model budget exhausted; use evidence-only recall or cached pages')
        call = db.execute('INSERT INTO calls(started,tokens) VALUES(?,?)',(now,reserve)).lastrowid
        db.execute("INSERT INTO memory_call_ledger VALUES(?,?,'reserved',?,NULL,NULL)",(call,owner,reserve))
        if operation_id:
            db.execute('INSERT INTO memory_model_operations VALUES(?,?) ON CONFLICT(operation_id) '
                       'DO UPDATE SET call_id=excluded.call_id',(operation_id,call))
        return call


def available_at(db,config,estimate=None,owner=None):
    """Read capacity before retrieval; reserve atomically immediately before dispatch."""
    now=time.time();reserve=max(config.get('reserve_tokens_per_call',12000),estimate or 0)
    _tables(db)
    rows=_recent(db,now)
    def fits(at):
        return _capacity(rows,at,reserve,config,owner)
    if fits(now):return now
    for at in sorted({r[0]+interval+.1 for r in rows for interval in (3600,86400) if r[0]+interval>now}):
        if fits(at):return at
    return now+86400


def estimate_call(payload,existing=()):
    return 20000+len(json.dumps({'event':payload,'existing_notes':existing},ensure_ascii=False,default=str).encode('utf-8'))


def budget_report(db,config):
    next_at=available_at(db,config)
    rows=db.execute("SELECT c.tokens,l.phase,l.actual FROM calls c LEFT JOIN memory_call_ledger l "
                    "ON l.call_id=c.id WHERE c.started>?",(time.time()-86400,)).fetchall()
    charged=[r for r in rows if r[1]!='released']
    return {'charged_calls':len(charged),'attempts_including_released':len(rows),
        'actual_tokens':sum(r[2] or 0 for r in rows),
        'uncertain_tokens':sum(r[0] for r in charged if r[1] in (None,'uncertain') or r[1]=='settled' and r[2] is None),
        'reserved_tokens':sum(r[0] for r in charged if r[1] in {'reserved','dispatching'}),
        'accounted_tokens':sum(r[0] for r in charged),'next_minimum_capacity_at':next_at,
        'limits':{k:config[k] for k in ('max_calls_per_day','max_calls_per_hour','max_tokens_per_day')},
        'semantics':'sliding 24h; actual != legacy uncertainty/reservations; per-request conservative estimate is not provider-side token cutoff'}


def generator_from_config(config,home,memory):
    def generate(evidence):
        from listener import judge,HERE
        # A single process serializes its model worker. BEGIN IMMEDIATE serializes budget reservations across processes.
        with _lock:
            import tempfile
            with tempfile.TemporaryDirectory(prefix='reflection-',dir=home) as run:
                call=reserve_call(memory.db,config,estimate_call(evidence),owner='reflection')
                try:
                    result,usage=judge(config,run,evidence,[],HERE/'reflect-schema.json',HERE/'reflect-instructions.txt')
                except Exception as exc:
                    settle_call(memory.db,call,error=exc)
                    raise
            settle_call(memory.db,call,usage)
            return result
    return generate
