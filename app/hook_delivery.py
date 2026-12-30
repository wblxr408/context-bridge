"""Scoped optional-context receipts in the existing memory database."""
from contextlib import contextmanager, nullcontext
from itertools import islice
import json
import sqlite3
import time
from uuid import uuid4,uuid5,NAMESPACE_URL

from memory_runtime import scope_key,literal_anchors

POLICY = 'scoped-hook-delivery-v3'


def _transaction(memory):
    return getattr(memory, 'lock', None) or nullcontext()

class _Busy(Exception):
    pass


@contextmanager
def _write(memory,deadline):
    # Never leave a modified busy handler on a shared connection during
    # retrieval, callbacks or after returning to another request.
    db=memory.db
    with _transaction(memory),db:
        previous=None
        if deadline is not None:
            previous=db.execute('PRAGMA busy_timeout').fetchone()[0]
            # Topic batches and transcript commits can overlap foreground input.
            # Absorb a short writer but keep the absolute foreground deadline.
            wait=min(previous,1050,max(0,int((deadline-time.monotonic()-.035)*1000)))
            db.execute(f'PRAGMA busy_timeout={wait}')
        try:
            db.execute('BEGIN' if getattr(memory,"_receipt_buffer",None) else 'BEGIN IMMEDIATE')
            yield
        except sqlite3.OperationalError as exc:
            if deadline is not None and getattr(exc,'sqlite_errorcode',0)&255 in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                raise _Busy() from exc
            raise
        finally:
            if previous is not None:db.execute(f'PRAGMA busy_timeout={previous}')


def _identity(value):
    return 'request:'+uuid5(NAMESPACE_URL,value).hex


def _prune(db, lane):
    # Keep a retry window for interrupted transports. Retire old, inactive
    # generations in bounded batches, deleting their proof bodies as well.
    now=time.time()
    expired=db.execute("""SELECT receipt FROM memory_hook_deliveries
        WHERE expires<? AND (lane!=? OR phase!='flushed') ORDER BY expires LIMIT 128""",
        (now-30*86400,lane)).fetchall()
    if expired:
        db.executemany('DELETE FROM memory_hook_claims WHERE receipt=?',expired)
        db.executemany('DELETE FROM memory_hook_costs WHERE receipt=?',expired)
        db.executemany('DELETE FROM memory_hook_spans WHERE receipt=?',expired)
        db.executemany('DELETE FROM memory_hook_deliveries WHERE receipt=?',expired)
    # Empty answers cache a query miss, never a delivered claim. Bound these
    # separately from active proof spans and still-retryable prepared output.
    db.execute("""DELETE FROM memory_hook_deliveries WHERE rowid IN (
        SELECT rowid FROM memory_hook_deliveries WHERE lane=? AND phase='flushed' AND output='{}'
        ORDER BY rowid DESC LIMIT 128 OFFSET 64)""",(lane,))


def _table(db):
    from knowledge_feedback import install
    install(db)
    db.execute('''CREATE TABLE IF NOT EXISTS memory_hook_claims(
        receipt TEXT,unit TEXT,source TEXT,review INTEGER,stage TEXT,detail TEXT,
        start INTEGER,size INTEGER,PRIMARY KEY(receipt,unit,start))''')
    db.execute('CREATE INDEX IF NOT EXISTS delivered_unit ON memory_hook_claims(unit,detail)')
    db.execute('''CREATE TABLE IF NOT EXISTS memory_hook_costs(
        receipt TEXT PRIMARY KEY, event TEXT, at REAL, retrieved INTEGER,
        selected INTEGER, estimated_tokens INTEGER, output_bytes INTEGER, token_limit INTEGER)''')
    db.execute('''CREATE TABLE IF NOT EXISTS memory_hook_deliveries(
        identity TEXT PRIMARY KEY,receipt TEXT UNIQUE,revision TEXT,phase TEXT,
        output TEXT,expires REAL,lane TEXT,bindings TEXT)''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS expire_delivery_costs AFTER DELETE ON memory_hook_deliveries
        BEGIN DELETE FROM memory_hook_costs WHERE receipt=old.receipt;
        DELETE FROM memory_hook_claims WHERE receipt=old.receipt; END''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS expire_delivery_trials AFTER DELETE ON memory_hook_deliveries
        BEGIN DELETE FROM memory_hook_trials WHERE receipt=old.receipt; END''')
    columns={row[1] for row in db.execute('PRAGMA table_info(memory_hook_deliveries)')}
    if 'basis' not in columns:
        db.execute('ALTER TABLE memory_hook_deliveries ADD COLUMN basis INTEGER')
    db.execute('''CREATE TABLE IF NOT EXISTS memory_hook_spans(
        receipt TEXT, source_key TEXT, start INTEGER, body TEXT, PRIMARY KEY(receipt,source_key,start))''')
    db.execute('CREATE INDEX IF NOT EXISTS memory_hook_span_source ON memory_hook_spans(source_key,start)')
    if 'bindings' not in columns:
        db.execute('ALTER TABLE memory_hook_deliveries ADD COLUMN bindings TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS memory_hook_lane ON memory_hook_deliveries(lane,phase)')
    db.execute('CREATE INDEX IF NOT EXISTS memory_hook_expiry ON memory_hook_deliveries(expires)')
    # Previous releases put full prompts in the primary key. Migrate existing
    # identities lazily without invalidating a previously flushed delivery.
    legacy=db.execute("""SELECT identity FROM memory_hook_deliveries
                         WHERE identity >= '[' AND identity < ']' LIMIT 64""").fetchall()
    for (old,) in legacy:
        db.execute('UPDATE memory_hook_deliveries SET identity=? WHERE identity=?',(_identity(old),old))


def _revision(memory):
    result = memory.query_revision()
    value = result.get('revision') if isinstance(result, dict) else None
    if not isinstance(value, str) or not value:
        raise ValueError('Optional memory delivery needs a source revision')
    feedback=memory.db.execute('SELECT max(id) FROM memory_context_outcomes').fetchone()[0]
    signals=memory.db.execute("SELECT max(rowid) FROM memory_owner_signals").fetchone()[0]
    return json.dumps([value,feedback,signals])


def _flush_count(db, lane):
    # Completed nonempty receipts are immutable, including after a query refresh.
    return db.execute("SELECT count(*) FROM memory_hook_deliveries WHERE lane=? AND phase='flushed' AND output!='{}'",
                      (lane,)).fetchone()[0]


def _unseen(db,lane,key,start,excerpt):
    end=start+len(excerpt)
    cursor=start
    rows=db.execute("""SELECT s.start,s.body FROM memory_hook_spans s JOIN memory_hook_deliveries d USING(receipt)
        WHERE d.lane=? AND d.phase='flushed' AND s.source_key=? AND s.start<? AND s.start+length(s.body)>?
        ORDER BY s.start""",(lane,key,end,start))
    for past,body in rows:
        left,right=max(start,past),min(end,past+len(body))
        if right<=cursor or excerpt[left-start:right-start]!=body[left-past:right-past]:
            continue
        if left>cursor:
            yield cursor,excerpt[cursor-start:left-start]
        cursor=max(cursor,right)
        if cursor>=end:return
    if cursor<end:yield cursor,excerpt[cursor-start:]


def _window(original, chars, room, anchors):
    """Keep the hit and nearby qualifiers on both sides in a bounded UTF-8 slice."""
    if len(original)<=chars and len(original.encode())<=room:return 0,original
    if chars<2 or room<=3:return 0,''
    first=original[:chars-1].encode()[:room-3].decode('utf-8','ignore')
    normalized=original.replace('\\','/').lower()
    for anchor in anchors:
        pos=normalized.find(anchor)
        if pos<0:continue
        if pos+len(anchor)<=len(first)//2:return 0,first
        end=pos+len(anchor)
        free_chars=chars-2-len(anchor)
        free_bytes=room-6-len(original[pos:end].encode())
        if free_chars<0 or free_bytes<0:continue
        tail=original[end:]
        left_chars=free_chars-min(len(tail),free_chars//2)
        left_bytes=free_bytes-min(len(tail.encode()),free_bytes//2)
        left=original[max(0,pos-left_chars):pos].encode()
        left=left[max(0,len(left)-left_bytes):].decode('utf-8','ignore')
        offset=pos-len(left)
        return offset,original[offset:offset+chars-2].encode()[:room-6].decode('utf-8','ignore')
    return 0,first


def _render(db, lane, rows, bindings, max_chars, max_bytes, anchors=(), *,
            event="UserPromptSubmit", budget=None):
    """Allocate whole claims in priority order. Repeated sources pay one header."""
    from native_lifecycle import readback
    from knowledge_packet import Frame
    frame=Frame(event,max_chars,max_bytes,budget)
    spans=[]
    claims=[]
    groups={}
    for row in rows:
        source=row["permalink"]
        sources={source,*row.get("evidence_sources",[])}
        proofs=sorted((b["path"],b["source"],b["version"]) for b in bindings if b["source"] in sources)
        gov=row.get("governance",{})
        scope=gov.get("scope",row.get("scope"))
        review=gov.get("admission",{}).get("review_id")
        parts=[row.get("path"),source,row["title"],row["status"],proofs,scope,review]
        if row.get("rule"):parts.append(row["rule"])
        if "excerpt_start" not in row:
            parts.append(row["excerpt"])
        key=json.dumps(parts,ensure_ascii=False)
        unit=_identity(row.get("unit_key",key))
        row["unit"]=unit
        history=db.execute("""SELECT c.source,c.review,d.bindings FROM memory_hook_claims c
             JOIN memory_hook_deliveries d USING(receipt) WHERE d.lane=? AND d.phase='flushed'
             AND c.unit=? AND c.detail='full'""",(lane,unit))
        # Suppress a new duplicate only while its previously shown proof is still
        # alive. A new review or a replacement with identical words is a new basis.
        if any(prior in sources and (prior!=source or old_review==review) and
               any(b["source"]==prior and (b["path"],prior,b["version"]) in proofs
                   for b in json.loads(old_bindings)) for prior,old_review,old_bindings in history):
            continue
        meta={"excerpt_only":True,"readback":readback(source),"scope":scope,"review_id":review}
        if row.get("rule"):meta["rule"]=row["rule"]
        if row.get("when"):
            meta["when"]=row["when"]
        extra=sorted(sources-{source})
        if extra:
            meta["also"]=extra[:4]
            if len(extra)>4:
                meta["evidence_count"]=len(sources)
        pending=groups.setdefault(key,(meta,[]))[1]
        for start,body in islice(_unseen(db,lane,key,row.get("excerpt_start",0),row["excerpt"]),4):
            pending.append((row,start,body))
    fallbacks=[]
    for key,(meta,items) in groups.items():
        if not items or len(spans)>=4:
            continue
        selected=[]
        # Highest-scoring claims get first choice. Reorder adjacent spans by
        # source offset for faithful reading, including intervening caveats.
        for row,start,body in items:
            if len(selected)+len(spans)>=4:
                break
            if row.get("requires_whole") and not row.get("unit_complete",False):
                continue
            proposal=sorted([*selected,(row,start,body)],key=lambda x:x[1])
            if frame.offer(key,meta,proposal):
                selected=proposal
        if selected:
            for row,start,body in selected:
                spans.append((key,start,body))
                detail="full" if row.get("unit_complete") and len(body)==len(row["excerpt"]) else "excerpt"
                claims.append((row,detail,start,len(body)))
            continue
        row,start,body=items[0]
        if "rule" in meta:meta={k:v for k,v in meta.items() if k!="rule"}
        # Reserve references for independent sources before filling spare
        # space with an oversized passage. A failed offer leaves its old block
        # intact, so only the final successful allocation enters the receipt.
        reserved=frame.offer(key,meta,[])
        fallbacks.append((key,meta,row,start,body,reserved))
    for key,meta,row,start,body,reserved in fallbacks:
        if row.get("qualified_excerpt"):
            offset,exact=row["qualified_excerpt"]
            if (start<=offset and body.startswith(exact,offset-start)
                    and frame.offer(key,meta,[(row,offset,exact)],partial=True)):
                spans.append((key,offset,exact))
                claims.append((row,"excerpt",offset,len(exact)))
                continue
        if not row.get("requires_whole"):
            # Keep an exact passage around a deep hit for unstructured evidence.
            lo,hi=1,min(max_chars,max_bytes,len(body))
            best=None
            while lo<=hi:
                mid=(lo+hi)//2
                shift,fragment=_window(body,mid,max_bytes,anchors)
                if fragment and frame.offer(key,meta,[(row,start+shift,fragment)],partial=True):
                    best=(start+shift,fragment)
                    lo=mid+1
                else:
                    hi=mid-1
            if best:
                spans.append((key,*best))
                claims.append((row,"excerpt",best[0],len(best[1])))
                continue
        if reserved:
            claims.append((row,"pointer",start,0))
    return frame.text(),spans,claims,frame.cost()


def _discard(memory, receipt, deadline):
    with _write(memory,deadline):
        memory.db.execute('DELETE FROM memory_hook_deliveries WHERE receipt=? AND phase!=?', (receipt, 'flushed'))


def prepare(memory, payload, max_chars=6000, max_bytes=3072, *, deadline=None, mode=None):
    try:return _prepare(memory,payload,max_chars,max_bytes,deadline=deadline,mode=mode)
    except _Busy:return {'output': {}, 'receipt': None,'deferred':'storage_busy'}
    except sqlite3.OperationalError as exc:
        from knowledge_receipts import busy
        if deadline is None or not busy(exc):
            raise
        return {'output':{},'receipt':None,'deferred':'source_busy'}


def _prepare(memory, payload, max_chars, max_bytes, *, deadline, mode):
    empty = {'output': {}, 'receipt': None}
    from knowledge_events import lookup
    prompt,stage=lookup(payload)
    event=payload.get('hook_event_name','UserPromptSubmit')
    payload={**payload,'prompt':prompt,'_stage':stage}
    session, cwd = payload.get('session_id'), payload.get('cwd')
    if (not isinstance(session, str) or not session or not isinstance(prompt, str) or
            not prompt.strip() or not isinstance(cwd, str) or scope_key(cwd) == 'unknown'):
        return empty
    if any(type(n) is not int or n < 1 for n in (max_chars, max_bytes)):
        raise ValueError('Hook output limits must be positive integers')
    mode = mode or 'adaptive'
    if mode not in {'adaptive','text'}:
        raise ValueError('Optional Hook mode must be adaptive or text')
    if deadline is not None and time.monotonic()>=deadline:return empty
    policy = POLICY+':subject-v3:'+mode
    generation=payload.get('context_generation',0)
    client=payload.get('_native_hook_client') or ('codex' if payload.get('_native_codex_hook') is True else None)
    if client in ('codex','claude'):
        from native_event_stream import hook_generation
        with _transaction(memory):
            confirmed=hook_generation(memory.db,client,cwd,session,payload.get('transcript_path'),
                                      pending=getattr(getattr(memory,'_receipt_buffer',None),'windows',None))
        # Without a native window or caught-up stream, never consult an older
        # flush. Missing a needed memory is worse than retrying its delivery.
        generation=[client,confirmed] if confirmed is not None else ['unconfirmed',uuid4().hex]
    parts=[session,scope_key(cwd),payload.get('task_id') or session,generation]
    settings=getattr(memory,'knowledge_config',{})
    cutoff=settings.get('prompt_tokens',600) if event=='UserPromptSubmit' else settings.get('tool_tokens',340)
    budget={'max_tokens':cutoff,'tokenizer':settings.get('tokenizer')}
    original=json.dumps([policy,*parts,event,stage,prompt,max_chars,max_bytes,cutoff],ensure_ascii=False,sort_keys=True)
    identity=_identity(original)
    lane=json.dumps([POLICY,*parts],ensure_ascii=False,sort_keys=True)
    validated_receipt = None
    staging=getattr(memory,"_receipt_buffer",None)
    payload['_lane']=lane
    if staging and not staging.load(lane):
        return {**empty,'deferred':'receipt_capacity'}
    if not getattr(memory,"_delivery_ready",False):
        with _write(memory,deadline):
            _table(memory.db)
        memory._delivery_ready=True
    if stage=="verify":
        with _transaction(memory):
            prior_subject=memory.db.execute("""SELECT d.receipt FROM memory_hook_deliveries d
                JOIN memory_hook_costs h USING(receipt)
                WHERE d.lane=? AND d.phase='flushed' AND h.at>=? AND
                (h.event='UserPromptSubmit' OR EXISTS(SELECT 1 FROM memory_hook_claims c
                WHERE c.receipt=d.receipt AND c.stage='code' AND c.detail='full'))
                ORDER BY h.at DESC,d.rowid DESC LIMIT 1""",(lane,time.time()-1800)).fetchone()
        payload["_subject_receipt"]=prior_subject[0] if prior_subject else None
        identity=_identity(original+str(payload["_subject_receipt"]))
    with _transaction(memory):
        cached = memory.db.execute("SELECT receipt,bindings FROM memory_hook_deliveries WHERE identity=? AND phase='prepared'", (identity,)).fetchone()
    if deadline is not None and time.monotonic()>=deadline:return empty
    if cached and cached[1] is not None and memory.validate_sources(json.loads(cached[1])):
        validated_receipt = cached[0]
    revision = _revision(memory)
    receipt = uuid4().hex
    with _write(memory,deadline):
        _prune(memory.db,lane)
        memory.db.execute('UPDATE memory_hook_deliveries SET identity=? WHERE identity=?',(identity,original))
        prior = memory.db.execute('SELECT receipt,revision,phase,output,expires,basis FROM memory_hook_deliveries '
                                  'WHERE identity=?', (identity,)).fetchone()
        if prior and prior[1] == revision:
            if prior[2] == 'flushed' or prior[2] == 'retrieving' and prior[4] > time.time():
                return empty
            if prior[2] == 'prepared' and prior[0] == validated_receipt and prior[5]==_flush_count(memory.db,lane):
                return {'output': json.loads(prior[3]), 'receipt': prior[0]}
        if prior and prior[2]!='flushed':
            memory.db.execute('DELETE FROM memory_hook_spans WHERE receipt=?',(prior[0],))
        if prior and (prior[2]!='flushed' or prior[3] in (None,'{}')):
            memory.db.execute('DELETE FROM memory_hook_deliveries WHERE receipt=?',(prior[0],))
        if prior and prior[2] == 'flushed' and prior[3] not in (None, '{}'):
            # Keep the completed delivery proof when this query needs a fresh
            # candidate. Its receipt remains immutable; the new attempt gets a
            # new receipt under the original query identity.
            memory.db.execute('UPDATE memory_hook_deliveries SET identity=? WHERE identity=?',
                              ('flushed:'+prior[0], identity))
        memory.db.execute('INSERT INTO memory_hook_deliveries(identity,receipt,revision,phase,output,expires,lane) VALUES(?,?,?,\'retrieving\',NULL,?,?) '
                          'ON CONFLICT(identity) DO UPDATE SET receipt=excluded.receipt,revision=excluded.revision,'
                          'phase=excluded.phase,output=NULL,expires=excluded.expires,lane=excluded.lane,bindings=NULL',
                          (identity, receipt, revision, time.time() + (30 if deadline is None else max(0,deadline-time.monotonic())), lane))
    try:
        if deadline is not None and time.monotonic()>=deadline:
            _discard(memory,receipt,deadline)
            return empty
        payload['_lexical_only']=mode=='text' or len(prompt)>1024
        found = memory.recall(prompt, scope=cwd, limit=16, rerank_limit=8,
                              mode='text' if payload['_lexical_only'] else mode)
        from knowledge_units import select_rows
        retrieved=len(found['results'])
        found['results'] = select_rows(memory, cwd, prompt, found['results'], payload, deadline=deadline)[:4]
        sources = set(r['permalink'] for r in found['results'])
        sources.update(s for r in found['results'] for s in r.get('evidence_sources', []))
        bindings = memory.source_bindings(list(sources))
        # Do not publish a cached candidate across a source/review change.
        if set(b['source'] for b in bindings) != sources or not memory.validate_sources(bindings) or _revision(memory) != revision:
            _discard(memory, receipt,deadline)
            return empty
        if deadline is not None and time.monotonic()>=deadline:
            _discard(memory,receipt,deadline)
            return empty
        with _write(memory,deadline):
            context,spans,claims,cost=_render(memory.db,lane,found['results'],bindings,max_chars,max_bytes,
                                             literal_anchors(prompt),event=event,budget=budget)
            output={'hookSpecificOutput':{'hookEventName':payload.get('hook_event_name','UserPromptSubmit'),
                                          'additionalContext':context}} if context else {}
            serialized = json.dumps(output, ensure_ascii=False)
            # A catalog change may be unrelated to this answer. Retrieval has
            # already rechecked current eligibility; suppress only the same
            # rendered answer from the same originals in this task/generation.
            source_keys = {(b['path'], b['source'], b['version']) for b in bindings}
            delivered = False
            for row in memory.db.execute("SELECT bindings FROM memory_hook_deliveries WHERE lane=? "
                                         "AND phase='flushed' AND output=?", (lane, serialized)):
                if row[0] is not None and {(b['path'], b['source'], b['version']) for b in json.loads(row[0])} == source_keys:
                    delivered = True
                    break
            if delivered:
                output = {}
            changed = memory.db.execute("UPDATE memory_hook_deliveries SET phase='prepared',output=?,bindings=?,basis=? "
                                        "WHERE receipt=? AND phase='retrieving'",
                                        (json.dumps(output, ensure_ascii=False), json.dumps(bindings,ensure_ascii=False), _flush_count(memory.db,lane), receipt)).rowcount
            if changed:
                memory.db.execute('INSERT INTO memory_hook_costs VALUES(?,?,?,?,?,?,?,?)',
                                  (receipt,event,time.time(),retrieved,len(found['results']),
                                   cost['estimated_tokens'] if output else 0,cost['output_bytes'] if output else 2,cutoff))
            if changed and output:
                memory.db.executemany('INSERT INTO memory_hook_claims VALUES(?,?,?,?,?,?,?,?)',[
                    (receipt,r['unit'],r['permalink'],r.get('governance',{}).get('admission',{}).get('review_id'),
                     stage or r.get('stage') or 'general',detail,start,size) for r,detail,start,size in claims])
                memory.db.executemany('INSERT INTO memory_hook_spans VALUES(?,?,?,?)',[(receipt,*span) for span in spans])
        return {'output': output, 'receipt': receipt} if changed else empty
    except BaseException:
        _discard(memory, receipt,deadline)
        raise


def acknowledge(memory, receipt):
    """The owner calls this after stdout flush; it never means model understanding."""
    if receipt is None:
        return
    with _transaction(memory), memory.db:
        _table(memory.db)
        memory.db.execute("UPDATE memory_hook_deliveries SET phase='flushed' WHERE receipt=? AND phase='prepared'", (receipt,))
