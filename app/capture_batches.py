"""Frozen classifier work in the existing listener database, with explicit recovery."""
import json
from pathlib import Path
import time
from uuid import uuid4

from admission import POLICY
from capture_sanitizer import sanitize_capture
from model_synthesis import reserve_call, settle_call, estimate_call, BudgetExceeded, _not_inferred

SCHEMA = '''
CREATE TABLE IF NOT EXISTS memory_capture_batches(
 id TEXT PRIMARY KEY,request TEXT NOT NULL,entries TEXT NOT NULL,routing TEXT NOT NULL,
 contract TEXT NOT NULL,estimate INTEGER NOT NULL,policy TEXT NOT NULL,state TEXT NOT NULL,
 call_id INTEGER,result TEXT,usage TEXT,error TEXT,created REAL NOT NULL,updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS memory_capture_batch_members(job_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS capture_batch_state ON memory_capture_batches(state);
CREATE TABLE IF NOT EXISTS memory_capture_batch_reconciliations(
 id INTEGER PRIMARY KEY,batch_id TEXT NOT NULL,operation_id TEXT NOT NULL,evidence TEXT NOT NULL,
 result TEXT NOT NULL,usage TEXT NOT NULL,at REAL NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
 error TEXT,updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS memory_capture_legacy_recovery(
 job_id TEXT PRIMARY KEY,prior TEXT NOT NULL,disposition TEXT NOT NULL,at REAL NOT NULL);
'''

ROUTING_KEYS = {'model_backend', 'model', 'codex_executable', 'codex_runtime_home', 'judge_timeout_seconds', 'otari'}
OTARI_KEYS = {'base_url', 'models', 'api_key_env', 'timeout_seconds', 'max_response_bytes',
              'max_request_bytes', 'max_output_tokens', 'allow_loopback_http', 'tool_transport'}

# Admission measures UTF-8 JSON bytes. Only the gateway owns the provider token limit.
EVENT_OUTPUT_BYTES = 12288
EVENT_OUTPUT_TOKEN_TARGET = 768


def member_limit(config):
    if config.get('model_backend') == 'otari':
        cap = int(config.get('otari', {}).get('max_output_tokens', 2048))
        return min(8, max(1, cap // EVENT_OUTPUT_TOKEN_TARGET))
    return 8


def batch_estimate(request):
    # estimate_call already reserves overhead for one event. Reserve room for
    # each extra source before accepting it into an immutable dispatch.
    return estimate_call(request) + max(0,len(request['batch'])-1)*EVENT_OUTPUT_BYTES


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def routing(config):
    result = {k: config[k] for k in ROUTING_KEYS - {'otari'} if k in config}
    result.setdefault('model_backend', 'codex')
    if result['model_backend'] not in {'codex', 'otari'}:
        raise ValueError('NO_INFERENCE: unknown classifier backend')
    if result['model_backend'] == 'codex' and not result.get('model'):
        import tomllib
        settings = tomllib.loads((Path.home() / '.codex/config.toml').read_text(encoding='utf-8-sig'))
        model = settings.get('model')
        if not isinstance(model, str) or not model.strip():
            raise ValueError('NO_INFERENCE: a concrete model is required to freeze classifier work')
        result['model'] = model
    if result['model_backend'] == 'otari':
        result['otari'] = {k: v for k, v in config.get('otari', {}).items() if k in OTARI_KEYS}
    return result


def for_job(db, identity):
    return db.execute('SELECT b.* FROM memory_capture_batches b JOIN memory_capture_batch_members m '
                      'ON m.batch_id=b.id WHERE m.job_id=?', (identity,)).fetchone()


def adopt_legacy(service):
    """The serialized owner adopts old work without inventing a dispatch receipt."""
    db = service.store.db
    key = 'capture-batches-legacy-adopted-v1'
    if db.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():return
        rows = db.execute("SELECT * FROM jobs WHERE state IN ('retry','processing','failed') "
                          "AND (result IS NOT NULL OR attempts>0 OR state='processing') "
                          'AND id NOT IN (SELECT job_id FROM memory_capture_batch_members)').fetchall()
        for row in rows:
            if row['result']:
                state, disposition, error = 'ready_to_save', 'retained_response', None
            elif _not_inferred(RuntimeError(row['error'] or '')):
                continue
            else:
                state, disposition = 'reconciliation_required', 'unknown_legacy_dispatch'
                error = 'Legacy attempt has no frozen dispatch/result receipt; original source and existing charges retained'
            db.execute('INSERT OR IGNORE INTO memory_capture_legacy_recovery VALUES(?,?,?,?)',
                       (row['id'], encoded(dict(row)), disposition, time.time()))
            db.execute('UPDATE jobs SET state=?,available=?,error=? WHERE id=?',
                       (state, time.time(), error, row['id']))
        db.execute('INSERT INTO meta VALUES(?,?)', (key, str(time.time())))


def _request(entries, identity):
    return {'batch': [{k: v for k, v in e.items() if not k.startswith('_')} for e in entries],
            '_gateway_operation_id': identity}


def _contract():
    directory = Path(__file__).parent
    return {'schema': json.loads((directory / 'judge-batch-schema.json').read_text(encoding='utf-8')),
            'instructions': (directory / 'judge-batch-instructions.txt').read_text(encoding='utf-8'),
            'output_policy': {'version':2,'bytes_per_event':EVENT_OUTPUT_BYTES,'notes_per_event':3}}


def input_cost(config, entries):
    """Include the fixed-width operation ID before accepting an immutable request."""
    request = _request(entries, 'capture-' + '0' * 32)
    estimate = batch_estimate(request)
    if config.get('model_backend') != 'otari':
        return estimate, True
    from otari_gateway import encode_gateway_request
    settings = routing(config)['otari']
    contract = _contract()
    messages = [{'role':'system', 'content':contract['instructions']},
                {'role':'user', 'content':json.dumps({'event':request,'existing_notes':[]}, ensure_ascii=False)}]
    model = str(settings.get('models', {}).get('extract', '')).strip()
    wire, _ = encode_gateway_request(settings, model, messages, role='extract', schema=contract['schema'])
    return estimate, len(wire) <= int(settings.get('max_request_bytes', 512 * 1024))


def alternative(config,route):
    fallback=config.get('capture_fallback_model') or config.get('knowledge_context',{}).get('capture_fallback_model')
    if (route.get('model_backend')=='codex' and isinstance(fallback,str)
            and fallback.strip() and route.get('model')!=fallback):
        return fallback.strip()


def refused(reason):
    return any(t in (reason or '') for t in ('model_not_found','not supported when using Codex with a ChatGPT account'))


def dispatch_route(db,config):
    route=routing(config)
    fallback=alternative(config,route)
    if fallback:
        # Only an explicit, uncharged provider refusal opens this circuit.
        recent=db.execute("""SELECT l.phase,l.reason FROM memory_capture_batches b
            JOIN memory_call_ledger l ON l.call_id=b.call_id JOIN calls c ON l.call_id=c.id
            WHERE c.started>? AND json_extract(b.routing,'$.model_backend')='codex'
            AND json_extract(b.routing,'$.model')=? ORDER BY c.id DESC LIMIT 1""",
            (time.time()-86400,route["model"])).fetchone()
        if recent and recent[0]=='released' and refused(recent[1]):route["model"]=fallback
    return route


def freeze(service, entries, estimate):
    identity = 'capture-' + uuid4().hex
    request = _request(entries, identity)
    snapshots = [{k: v for k, v in e.items() if k != '_row'} for e in entries]
    contract = _contract()
    db = service.store.db
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO memory_capture_batches(id,request,entries,routing,contract,estimate,policy,state,created,updated) '
                   "VALUES(?,?,?,?,?,?,?,'prepared',?,?)",
                   (identity, encoded(request), encoded(snapshots), encoded(dispatch_route(db,service.config)), encoded(contract),
                    max(estimate, batch_estimate(request)), POLICY, time.time(), time.time()))
        for e in entries:
            db.execute('INSERT INTO memory_capture_batch_members VALUES(?,?)', (e['id'], identity))
    return db.execute('SELECT * FROM memory_capture_batches WHERE id=?', (identity,)).fetchone()


def transition(service, batch, state, *, job_state=None, error=None, delay=0):
    db = service.store.db
    with db:
        db.execute('UPDATE memory_capture_batches SET state=?,error=?,updated=? WHERE id=?',
                   (state, error, time.time(), batch['id']))
        if job_state:
            db.execute("UPDATE jobs SET state=?,available=?,error=? WHERE id IN "
                       "(SELECT job_id FROM memory_capture_batch_members WHERE batch_id=?) AND state!='cancelled'",
                       (job_state, time.time() + delay, error, batch['id']))
        cancel_members(db, json.loads(batch['entries']))


def cancel_members(db, entries):
    """Called within the existing owner's transaction, including a late response."""
    active = []
    for entry in entries:
        row = db.execute('SELECT j.state,c.cancel_requested FROM jobs j LEFT JOIN job_control c '
                         'ON c.job_id=j.id WHERE j.id=?', (entry['id'],)).fetchone()
        if row is None:raise ValueError('Original batch member is unavailable')
        if row[0] == 'cancelled' or row[1]:
            db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (entry['id'],))
            db.execute("UPDATE job_control SET stage='cancelled',cancel_requested=0,next_retry=NULL,updated=? WHERE job_id=?",
                       (time.time(), entry['id']))
        else:active.append(entry)
    return active


def recover_started(service):
    """Only the existing serialized listener calls this between processing passes."""
    rows = service.store.db.execute("SELECT * FROM memory_capture_batches WHERE state='dispatching'").fetchall()
    for batch in rows:
        error = RuntimeError('Classifier owner stopped after dispatch began; outcome requires reconciliation')
        settle_call(service.store.db, batch['call_id'], error=error)
        transition(service, batch, 'reconciliation_required', job_state='reconciliation_required', error=str(error))


def _uncovered_declaration(entry, output):
    from admission import durable_note, user_units
    user = entry['_payload']['user']
    cited = {n['value'] for n in output['notes']}
    existing = [item.get('excerpt','') for item in entry['existing_notes']
                if item.get('status') in {'accepted','verified'}]
    for unit in user_units(user):
        if unit in cited or any(unit in excerpt for excerpt in existing):
            continue
        for kind, basis in (('preference','explicit_future_preference'), ('decision','consequential_decision')):
            candidate = {'kind':kind,'value':unit,'durability':basis,'durability_quote':unit,
                         'evidence':[{'source':'user','quote':unit}]}
            try:
                durable_note(candidate,entry['_payload'])
            except ValueError:
                continue
            return True
    return False


def _partial_input(entry):
    return any(entry['event'][role] != entry['_payload'][role] for role in ('user','final'))


def _hold_partial(db, identity):
    changed = db.execute("UPDATE jobs SET state='needs_review',error='deferred_input_window' "
                         "WHERE id=? AND state IN ('queued','retry','ready_to_save')", (identity,))
    if changed.rowcount:
        db.execute("INSERT INTO job_control(job_id,stage,reason,updated) VALUES(?,'needs_review','deferred_input_window',?) "
                   "ON CONFLICT(job_id) DO UPDATE SET stage=excluded.stage,reason=excluded.reason,"
                   "next_retry=NULL,updated=excluded.updated", (identity,time.time()))


def hold_legacy_publication(db, identity):
    """A pre-policy response can already have reached the local save queue."""
    row = db.execute("SELECT b.entries FROM memory_capture_batches b JOIN memory_capture_batch_members m "
                     "ON b.id=m.batch_id WHERE m.job_id=? AND b.state='completed' "
                     "AND json_extract(b.contract,'$.output_policy') IS NULL", (identity,)).fetchone()
    if row and any(e['id']==identity and _partial_input(e) for e in json.loads(row[0])):
        with db:_hold_partial(db, identity)
        return True
    return False


def _event_outcome(entry, output):
    reason = output['reason']
    notes = output['notes']
    if reason in {'missing_event','deferred_output_budget','deferred_input_window','deferred_review'}:
        return reason
    if _partial_input(entry):
        return 'deferred_input_window'
    if _uncovered_declaration(entry,output):
        return 'uncovered_declaration'
    if notes:
        return 'retained'
    if reason == 'no_durable_evidence' or reason == 'already_covered' and entry['existing_notes']:
        return reason
    return 'unclassified_empty'


def validate_result(batch, result):
    from otari_gateway import validate_json, GatewayError
    from listener import publication_judgment
    contract = json.loads(batch['contract'])
    try:validate_json(result, contract['schema'])
    except GatewayError as exc:raise ValueError(str(exc)) from exc
    entries = json.loads(batch['entries'])
    outputs = result['events']
    ids = [r['id'] for r in outputs]
    policy = contract.get('output_policy')
    if len(ids) != len(set(ids)) or set(ids) - {e['id'] for e in entries} or (not policy and len(ids)!=len(entries)):
        raise ValueError('Batch result identities do not bind original events')
    if not policy and sum(len(r['notes']) for r in outputs) > 3:
        raise ValueError('Batch exceeds bounded note output allowance')
    by_id = {r['id']: r for r in outputs}
    for entry in entries:
        output = by_id.setdefault(entry['id'], {'id':entry['id'],'notes':[],'reason':'missing_event'})
        if policy:
            size = len(json.dumps(output,ensure_ascii=False,separators=(',',':')).encode('utf-8'))
            if size > policy['bytes_per_event'] or len(output['notes']) > policy['notes_per_event']:
                by_id[entry['id']] = {'id':entry['id'],'notes':[],'reason':'deferred_output_budget'}
                continue
            for note in output['notes']:
                if any(q['quote'] not in entry['event'][q['source']] for q in note['evidence']):
                    raise ValueError('Returned quote is outside the frozen input window')
        by_id[entry['id']] = publication_judgment(output, entry['_payload'], entry['existing_notes'])
    return entries, by_id


def publish(service, batch):
    db = service.store.db
    try:
        result, usage = json.loads(batch['result']), json.loads(batch['usage'])
        settle_call(db, batch['call_id'], usage=usage)
        entries, outputs = validate_result(batch, result)
        policy = json.loads(batch['contract']).get('output_policy')
        with db:
            db.execute('BEGIN IMMEDIATE')
            for entry in cancel_members(db, entries):
                judgment = outputs[entry['id']]
                envelope = {'judgment': judgment, 'existing': entry['existing_notes'],
                            'admission_policy': batch['policy'], 'call_id': batch['call_id'], 'batch_id': batch['id']}
                job_state,error = 'ready_to_save',None
                if policy or _partial_input(entry):
                    outcome = _event_outcome(entry,judgment)
                    complete = outcome in {'retained','already_covered','no_durable_evidence'}
                    envelope['capture_outcome'] = {'disposition':outcome,'complete':complete,'notes':len(judgment['notes'])}
                    if not complete:
                        job_state,error = 'needs_review',outcome
                db.execute("UPDATE jobs SET state=?,payload=?,result=?,available=?,error=? WHERE id=?",
                           (job_state,encoded(entry['_payload']),encoded(envelope),time.time(),error,entry['id']))
            db.execute("UPDATE memory_capture_batches SET state='completed',error=NULL,updated=? WHERE id=?",
                       (time.time(), batch['id']))
        return True
    except (ValueError, KeyError, TypeError) as exc:
        transition(service, batch, 'needs_review', job_state='needs_review', error=str(exc)[-1200:])
    except Exception as exc:
        # Model output is already durable. Retry only the local publication.
        transition(service, batch, 'returned', job_state='retry', error=str(exc)[-1200:], delay=300)
    return False


def _replace_inactive(db, batch, active, *, partial):
    """Retire the frozen request, preserving its journal and all prior receipts."""
    now = time.time()
    state = 'needs_review' if partial else 'cancelled'
    reason = 'deferred_input_window' if partial else None
    db.execute("UPDATE memory_capture_batches SET state=?,error=coalesce(?,error),updated=? WHERE id=?",
               (state,reason,now,batch['id']))
    if not active:return None
    identity = 'capture-' + uuid4().hex
    request = json.loads(batch['request'])
    selected = {e['id'] for e in active}
    request['batch'] = [e for e in request['batch'] if e['id'] in selected]
    request['_gateway_operation_id'] = identity
    db.execute('INSERT INTO memory_capture_batches(id,request,entries,routing,contract,estimate,policy,state,created,updated) '
               "VALUES(?,?,?,?,?,?,?,'prepared',?,?)", (identity, encoded(request), encoded(active), batch['routing'],
               batch['contract'], batch_estimate(request), batch['policy'], now, now))
    db.executemany("UPDATE memory_capture_batch_members SET batch_id=? WHERE batch_id=? AND job_id=?",
                   [(identity, batch['id'], jid) for jid in selected])
    return db.execute('SELECT * FROM memory_capture_batches WHERE id=?', (identity,)).fetchone()


def execute(service, batch):
    if batch['state'] == 'returned':return publish(service, batch)
    if batch['state'] != 'prepared':return False
    db = service.store.db
    with db:
        db.execute('BEGIN IMMEDIATE')
        batch = db.execute("SELECT * FROM memory_capture_batches WHERE id=? AND state='prepared'", (batch['id'],)).fetchone()
        if batch is None:return False
        entries = json.loads(batch['entries'])
        active = cancel_members(db, entries)
        # Retain old windows as evidence without paying for an incomplete request.
        partial = {e['id'] for e in active if _partial_input(e)}
        if partial:
            for identity in partial:_hold_partial(db, identity)
            active = [e for e in active if e['id'] not in partial]
        if len(active) != len(entries):
            batch = _replace_inactive(db, batch, active, partial=bool(partial))
        if not active:return False
        # The refusal must belong to this exact request and have released its
        # reservation. A changed route gets a new operation, never a replay.
        route=json.loads(batch['routing'])
        fallback=alternative(service.config,route)
        if fallback:
            refusal=db.execute("SELECT reason FROM memory_call_ledger WHERE call_id=? AND phase='released'",(batch['call_id'],)).fetchone()
            if refusal and refused(refusal[0]):
                batch=_replace_inactive(db,batch,active,partial=False)
                db.execute("UPDATE memory_capture_batches SET routing=? WHERE id=?",
                           (encoded(dict(route,model=fallback)),batch['id']))
                batch=for_job(db,active[0]['id'])
        # Retrieval and the writer lock can outlast a stop request. Keep the
        # prepared operation, without reserving or dispatching it on shutdown.
        if service._stop_requested():return False
        try:
            call = reserve_call(db, service.config, estimate=batch['estimate'], operation_id=batch['id'],
                                owner=encoded([e['id'] for e in active]), join_transaction=True)
        except BudgetExceeded:
            db.execute("UPDATE memory_capture_batches SET error='model_budget_exhausted',updated=? WHERE id=?",
                       (time.time(),batch['id']))
            from model_synthesis import available_at
            capacity=available_at(db,service.config,batch['estimate'])
            db.executemany("UPDATE jobs SET state='retry',available=?,error='model_budget_exhausted' WHERE id=?",
                           [(max(time.time()+1,capacity),e['id']) for e in active])
            return False
        db.execute("UPDATE memory_capture_batches SET state='dispatching',call_id=?,updated=? WHERE id=?",
                   (call, time.time(), batch['id']))
        db.execute("UPDATE memory_call_ledger SET phase='dispatching' WHERE call_id=?", (call,))
        for entry in active:
            db.execute("UPDATE jobs SET state='processing',attempts=attempts+1 WHERE id=? AND state!='cancelled'", (entry['id'],))
    try:
        from listener import judge
        request = json.loads(batch['request'])
        contract = json.loads(batch['contract'])
        selected_routing = json.loads(batch['routing'])
        if service.config.get('resource_manager', {}).get('enabled'):
            result, usage = service.memory.invoke('judge', request, [], contract=contract, routing=selected_routing)
        else:
            result, usage = judge({**service.config, **selected_routing}, service.home, request, [], contract=contract)
        result = sanitize_capture(result, 'memory').value
        with db:
            db.execute("UPDATE memory_capture_batches SET state='returned',result=?,usage=?,error=NULL,updated=? WHERE id=?",
                       (encoded(result), encoded(usage), time.time(), batch['id']))
        returned = db.execute('SELECT * FROM memory_capture_batches WHERE id=?', (batch['id'],)).fetchone()
        return publish(service, returned)
    except Exception as exc:
        usage=getattr(exc, 'usage', None)
        settle_call(db, call, usage=usage, error=exc)
        unsent = _not_inferred(exc)
        invalid = getattr(exc, 'kind', None) in {'invalid_output', 'output_limit'}
        state = 'prepared' if unsent else 'needs_review' if invalid else 'reconciliation_required'
        with db:
            if usage is not None:db.execute('UPDATE memory_capture_batches SET usage=? WHERE id=?', (encoded(usage), batch['id']))
        attempts=max(db.execute('SELECT attempts FROM jobs WHERE id=?',(e['id'],)).fetchone()[0] for e in active)
        # Refusals can be retried, but repeated provider outages must not
        # consume the entire worker. Unknown results still require a receipt.
        delay=min(21600,300*(2**min(7,max(0,attempts-1))))
        transition(service, batch, state, job_state='retry' if unsent else state,
                   error=str(exc)[-1200:], delay=delay if unsent else 0)
        return False


def receipt_values(db, batch_id, operation_id, result, usage, evidence):
    if not isinstance(evidence, str) or not evidence.strip():raise ValueError('Reconciliation needs receipt evidence')
    if len(evidence) > 8000:raise ValueError('Receipt evidence exceeds limit')
    if not isinstance(usage, dict):raise ValueError('Receipt usage must be an object')
    batch = db.execute('SELECT * FROM memory_capture_batches WHERE id=?', (batch_id,)).fetchone()
    if batch is None or operation_id != batch['id']:raise ValueError('Receipt does not identify this batch operation')
    if batch['state'] not in {'reconciliation_required', 'returned', 'completed'}:
        raise ValueError('Batch is not awaiting a provider receipt')
    result = sanitize_capture(result, 'memory').value
    validate_result(batch, result)
    if batch['result'] is not None and json.loads(batch['result']) != result:
        raise ValueError('Receipt conflicts with the already retained response')
    if batch['usage']:
        prior = json.loads(batch['usage'])
        for key in ('input_tokens', 'output_tokens'):
            if isinstance(prior.get(key), int) and key in usage and prior[key] != usage[key]:
                raise ValueError('Receipt conflicts with retained actual usage')
    return batch, result, usage, sanitize_capture(evidence.strip(), 'memory').value


def submit_receipt(store, *, batch_id, operation_id, result, usage, evidence):
    """Persist an explicit receipt; only the existing listener publishes knowledge."""
    db = store.db
    with db:
        db.execute('BEGIN IMMEDIATE')
        _, result, usage, evidence = receipt_values(db, batch_id, operation_id, result, usage, evidence)
        prior = db.execute('SELECT id,state FROM memory_capture_batch_reconciliations WHERE batch_id=? '
                           'AND operation_id=? AND result=? AND usage=? AND evidence=?',
                           (batch_id, operation_id, encoded(result), encoded(usage), evidence)).fetchone()
        if prior:return dict(prior)
        identity = db.execute('INSERT INTO memory_capture_batch_reconciliations'
                              '(batch_id,operation_id,evidence,result,usage,at,updated) VALUES(?,?,?,?,?,?,?)',
                              (batch_id, operation_id, evidence, encoded(result), encoded(usage), time.time(), time.time())).lastrowid
    return {'id': identity, 'state': 'pending'}


def drain_receipts(service, limit=4):
    db = service.store.db
    rows = db.execute("SELECT * FROM memory_capture_batch_reconciliations WHERE state='pending' ORDER BY id LIMIT ?", (limit,)).fetchall()
    for receipt in rows:
        try:
            batch, result, usage, _ = receipt_values(db, receipt['batch_id'], receipt['operation_id'],
                                                     json.loads(receipt['result']), json.loads(receipt['usage']), receipt['evidence'])
            with db:
                if batch['state'] != 'completed':
                    db.execute("UPDATE memory_capture_batches SET state='returned',result=?,usage=?,error=NULL,updated=? WHERE id=?",
                               (encoded(result), encoded(usage), time.time(), batch['id']))
            settle_call(db, batch['call_id'], usage=usage)
            if batch['state'] == 'completed' or publish(service, db.execute('SELECT * FROM memory_capture_batches WHERE id=?', (batch['id'],)).fetchone()):
                with db:db.execute("UPDATE memory_capture_batch_reconciliations SET state='applied',updated=? WHERE id=?", (time.time(), receipt['id']))
        except (ValueError, KeyError, TypeError) as exc:
            with db:db.execute("UPDATE memory_capture_batch_reconciliations SET state='rejected',error=?,updated=? WHERE id=?",
                               (str(exc)[-1200:], time.time(), receipt['id']))


def status(store, *, limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:raise ValueError('Batch status limit requires 1..100')
    rows = store.db.execute('SELECT id,state,entries,routing,call_id,error FROM memory_capture_batches ORDER BY created DESC LIMIT ?', (limit,)).fetchall()
    return {'batches': [{'id': r['id'], 'state': r['state'], 'members': [e['id'] for e in json.loads(r['entries'])],
                         'backend': json.loads(r['routing'])['model_backend'], 'call_id': r['call_id'], 'error': r['error'],
                         'outcomes': {row[0]: json.loads(row[1]) for row in store.db.execute(
                             "SELECT j.id,json_extract(j.result,'$.capture_outcome') FROM jobs j "
                             "JOIN memory_capture_batch_members m ON j.id=m.job_id WHERE m.batch_id=? "
                             "AND json_valid(j.result) AND json_type(j.result,'$.capture_outcome')='object'",(r['id'],))}} for r in rows],
            'receipts': [dict(r) for r in store.db.execute('SELECT id,batch_id,state,error FROM memory_capture_batch_reconciliations ORDER BY id DESC LIMIT ?', (limit,))],
            'legacy': [dict(r) for r in store.db.execute('SELECT r.job_id,r.disposition,j.state,j.error '
                'FROM memory_capture_legacy_recovery r JOIN jobs j ON j.id=r.job_id ORDER BY r.at DESC LIMIT ?', (limit,))]}
