"""Local owner feedback. Requests and transport receipts are never votes."""
import argparse
import json
from pathlib import Path
import time

from memory_runtime import scope_key

OUTCOMES=("used","helpful","failed","corrected")


def install(db):
    # A task can survive compaction. No transcript text, user query or secret is needed.
    db.execute("""CREATE TABLE IF NOT EXISTS memory_context_outcomes(
        id INTEGER PRIMARY KEY, scope TEXT, session TEXT, task TEXT, unit TEXT,
        source TEXT, review INTEGER, version TEXT, outcome TEXT, receipt TEXT, at REAL,
        proof TEXT, proof_review INTEGER, proof_version TEXT,
        UNIQUE(scope,session,task,unit,source,review,version,outcome))""")
    db.execute("""CREATE INDEX IF NOT EXISTS context_scores
               ON memory_context_outcomes(scope,source,review,at)""")
    db.execute("""CREATE TABLE IF NOT EXISTS memory_turn_adoptions(
        job TEXT,receipt TEXT,unit TEXT,at REAL,PRIMARY KEY(job,receipt,unit))""")
    db.execute("""CREATE TABLE IF NOT EXISTS memory_owner_signals(
        scope TEXT, source TEXT, review INTEGER, session TEXT, task TEXT,
        signal TEXT, event TEXT, at REAL, PRIMARY KEY(scope,source,review,session,task,signal))""")
    db.execute("""CREATE TABLE IF NOT EXISTS memory_hook_trials(
        receipt TEXT PRIMARY KEY, run TEXT NOT NULL)""")


def mark_operator_trials(db,run,receipts):
    """Local audit only. Native clients, not the operator, assign their session IDs."""
    if not isinstance(run,str) or not run.startswith("knowledge-eval-"):
        raise ValueError("Use a named operator evaluation")
    added=0
    with db:
        for receipt in dict.fromkeys(receipts):
            changed=db.execute("""INSERT OR IGNORE INTO memory_hook_trials(receipt,run)
                SELECT receipt,? FROM memory_hook_deliveries d
                WHERE d.receipt=? AND phase='flushed' AND NOT EXISTS
                (SELECT 1 FROM memory_context_outcomes f WHERE f.receipt=d.receipt)""",
                (run,receipt)).rowcount
            if not changed and not db.execute("SELECT 1 FROM memory_hook_trials WHERE receipt=? AND run=?",
                                              (receipt,run)).fetchone():
                raise ValueError("Only completed receipts without user outcomes can be labelled")
            added+=changed
    return added


def report(db,scope,session=None,task=None):
    result=dict.fromkeys(("retrieved","selected","delivered","pointers","excerpts","delivery_bytes",
                          "estimated_tokens","requests","outputs",*OUTCOMES),0)
    result["claims"]=[]
    result["pending_corrections"]=db.execute("""SELECT count(DISTINCT source) FROM memory_owner_signals s
        WHERE scope=? AND signal='hold' AND (? IS NULL OR session=?) AND (? IS NULL OR task=?)
        AND review=(SELECT max(id) FROM admission_reviews a WHERE a.path=(SELECT path FROM admission_reviews WHERE id=s.review))""",
        (scope,session,session,task,task)).fetchone()[0]
    where="""json_extract(d.lane,'$[2]')=? AND (? IS NULL OR json_extract(d.lane,'$[1]')=?)
             AND (? IS NULL OR json_extract(d.lane,'$[3]')=?)"""
    params=(scope,session,session,task,task)
    if session is None:
        where+=" AND json_extract(d.lane,'$[1]') NOT LIKE 'knowledge-eval-%'"
        where+=" AND NOT EXISTS (SELECT 1 FROM memory_hook_trials t WHERE t.receipt=d.receipt)"
    totals=db.execute(f"""SELECT count(*),sum(retrieved),sum(selected),
        sum(CASE WHEN phase='flushed' AND output!='{{}}' THEN 1 ELSE 0 END),
        sum(CASE WHEN phase='flushed' AND output!='{{}}' THEN output_bytes ELSE 0 END),
        sum(CASE WHEN phase='flushed' THEN estimated_tokens ELSE 0 END),
        sum(CASE WHEN phase='prepared' THEN 1 ELSE 0 END),
        sum(CASE WHEN phase='flushed' AND selected=0 THEN 1 ELSE 0 END),
        sum(CASE WHEN phase='flushed' AND selected>0 AND output='{{}}' THEN 1 ELSE 0 END)
        FROM memory_hook_costs JOIN memory_hook_deliveries d USING(receipt) WHERE {where}""",params).fetchone()
    result.update(zip(("requests","retrieved","selected","outputs","delivery_bytes","estimated_tokens",
                       "unconfirmed","no_match","withheld"),
                      (v or 0 for v in totals)))
    result["interrupted"]=db.execute(f"""SELECT count(*) FROM memory_hook_deliveries d
        WHERE phase='retrieving' AND expires<=? AND {where}""",(time.time(),*params)).fetchone()[0]
    for row in db.execute(f"""SELECT c.*,event FROM memory_hook_claims c
            JOIN memory_hook_deliveries d USING(receipt) JOIN memory_hook_costs USING(receipt)
            WHERE d.phase='flushed' AND {where} ORDER BY at DESC,c.rowid""",params):
        result[{"full":"delivered","pointer":"pointers","excerpt":"excerpts"}[row["detail"]]]+=1
        if session:
            result["claims"].append(dict(row))
    for outcome,count in db.execute("""SELECT outcome,count(*) FROM memory_context_outcomes WHERE scope=?
        AND (? IS NULL OR session=?) AND (? IS NULL OR task=?) GROUP BY outcome""",params):
        result[outcome]=count
    return result


def _current(notes,source,review):
    n=notes.get(source)
    return n and review is not None and n["_admission"]["review_id"]==review


def record(memory,scope,session,task,receipt,unit,outcome,evidence=None):
    """Only the local owner can report use. A result requires independent current evidence."""
    rejected={"accepted":False}
    if (not session or session.startswith("knowledge-eval-") or outcome not in OUTCOMES
            or bool(evidence)!=(outcome!="used")):
        return rejected
    db=memory.db
    with memory.lock,memory._catalog_read(),memory.catalog.transaction():
        claim=db.execute("""SELECT c.*,d.bindings FROM memory_hook_claims c JOIN memory_hook_deliveries d
            USING(receipt) WHERE c.receipt=? AND c.unit=? AND c.detail='full' AND d.phase='flushed'
            AND json_extract(d.lane,'$[1]')=? AND json_extract(d.lane,'$[2]')=?
            AND json_extract(d.lane,'$[3]')=?
            AND NOT EXISTS (SELECT 1 FROM memory_hook_trials t WHERE t.receipt=d.receipt)""",
            (receipt,unit,session,scope,task)).fetchone()
        if not claim:
            return rejected
        notes={n["permalink"]:n for n in memory._selected(scope,None,None,False,None)}
        source,review=claim["source"],claim["review"]
        if not _current(notes,source,review) or source==evidence:
            return rejected
        current={b["source"]:b for b in memory.catalog.bindings([source]+([evidence] if evidence else []))}
        if source not in current or current[source] not in json.loads(claim["bindings"]):
            return rejected
        proof_review=proof_version=None
        if evidence:
            if evidence not in current or evidence not in notes:
                return rejected
            proof_review=notes[evidence]["_admission"]["review_id"]
            proof_version=current[evidence]["version"]
            if proof_review is None or evidence in notes[source]["evidence_sources"]:
                return rejected
        key=(scope,session,task,unit,source,review,current[source]["version"])
        prior={r[0]:tuple(r[1:]) for r in db.execute("""SELECT outcome,proof,proof_review,proof_version
            FROM memory_context_outcomes WHERE scope=? AND session=? AND task=? AND unit=?
            AND source=? AND review=? AND version=?""",key)}
        proof=(evidence,proof_review,proof_version)
        if outcome in prior:
            return {"accepted":prior[outcome]==proof,"recorded":False}
        if "corrected" in prior or (outcome in {"helpful","failed"} and
                ("used" not in prior or {"helpful","failed"}.intersection(prior))):
            return rejected
        db.execute("""INSERT INTO memory_context_outcomes
             (scope,session,task,unit,source,review,version,outcome,receipt,at,proof,proof_review,proof_version)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(*key,outcome,receipt,time.time(),*proof))
        return {"accepted":True,"recorded":True}


def weights(memory,scope,notes):
    """Bounded tie-breaks only. Expire unverifiable, corrected and old outcomes."""
    notes={n["permalink"]:n for n in notes}
    db=memory.db
    rows=db.execute("""SELECT f.* FROM memory_context_outcomes f
        JOIN memory_catalog_notes s ON s.permalink=f.source AND s.version=f.version
        JOIN memory_catalog_notes p ON p.permalink=f.proof AND p.version=f.proof_version
        WHERE f.scope=? AND f.at>? ORDER BY f.id DESC LIMIT 512""",
        (scope_key(scope),time.time()-90*86400))
    seen=set()
    scores={}
    for r in rows:
        key=(r["session"],r["task"],r["unit"],r["source"],r["review"])
        if key in seen or not _current(notes,r["source"],r["review"]):
            continue
        seen.add(key)
        if not _current(notes,r["proof"],r["proof_review"]):
            continue
        change={"corrected":-2,"helpful":1,"failed":-1}[r["outcome"]]
        scores[r["unit"]]=scores.get(r["unit"],0)+change
    return {k:max(-3,min(3,v)) for k,v in scores.items()}


def cli(argv):
    from hook_delivery import _table
    from memory_runtime import MemoryRuntime
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=("context-report","context-feedback"))
    parser.add_argument("--home",type=Path,default=Path.home()/".codex/services/engineering-memory")
    parser.add_argument("--scope",required=True)
    for name in ("session","task","receipt","unit","evidence"):
        parser.add_argument("--"+name)
    parser.add_argument("--outcome",choices=OUTCOMES)
    args=parser.parse_args(argv)
    scope=scope_key(args.scope)
    if scope=="unknown":
        parser.error("A concrete workspace is required")
    config=json.loads((args.home/"config.json").read_text(encoding="utf-8"))
    memory=MemoryRuntime(config["vault"],args.home/"state.sqlite",use_models=False)
    try:
        with memory.db:
            _table(memory.db)
        if args.action=="context-report":
            result=report(memory.db,scope,args.session,args.task)
        else:
            result=record(memory,scope,args.session,args.task or args.session,args.receipt,args.unit,
                          args.outcome,args.evidence)
        print(json.dumps(result,ensure_ascii=False))
    finally:
        memory.close()


def stage_turn(db,job,client,session,payload):
    """Called in the existing stream transaction. Retain coordinates only."""
    from closure_queue import generated
    import datetime
    if not session or session.startswith("knowledge-eval-") or generated(payload):return
    if any((payload.get("_native_user_flags") or {}).values()):return
    try:
        at=datetime.datetime.fromisoformat(payload["occurred_at"].replace("Z","+00:00")).timestamp()
    except (KeyError,ValueError,TypeError,AttributeError):return
    if abs(time.time()-at)>86400:return
    db.execute("INSERT OR IGNORE INTO memory_turn_feedback VALUES(?,?,?,?,?)",
               (job,client,session,at,time.time()))


def _statement(text,source,path,vault,claim):
    """Require a claim-specific source, not topical similarity or mere presence."""
    import re
    if not isinstance(text,str) or "\x60\x60\x60" in text:return None,None
    if claim and len(claim)>=10:
        literal=re.escape(claim)
        if re.fullmatch(r"(?:之前说的|纠正|撤回)[：: ]*[“「]"+literal+r"[”」](?:有误|错误|已失效|不再适用)[，。 ]*(?:撤回这条规则。?)?",text):
            return "hold",None
        if re.search(r"(?m)^(?:已经|已)(?:按这条规则实现了|采用|遵守|落实|应用)[：: ]+[“「]?"+literal+r"[”」]?$",text):
            return "used",None
    token=r"(?:memory://"+re.escape(source)+r"|"+re.escape((vault/path).as_posix())+r")(?=$|[\s。，,;；)】])"
    ref=r"(?:\[[^\]\n]+\]\()?"+token+r"\)?"
    for line in text.replace("\\","/").strip().splitlines():
        m=re.fullmatch(r"(?:[-*] )?(已采用|已应用|已按|已依据|采用了|已使用|Applied|Used|未采用|纠正|更正|撤回)[：: ]*"+ref+r"([^\n]*)",line,re.I)
        if not m:continue
        tail=m[2]
        if re.search(r"[?？]|如果|是否|假设|示例|并未|未能",tail):continue
        if m[1] in ("纠正","更正","撤回"):
            if re.fullmatch(r"[ ，,：:]*(?:已|已经)?(?:错误|有误|不再适用|失效|停用|撤销|作废)(?:[，, ]+(?:以后)?(?:不再采用|停止使用|不再使用|请停用))?[。！!]?",tail):return "hold",None
            continue
        if m[1]=="未采用":return "unused",None
        proof=re.fullmatch(r"[，, ]*(验证通过|验证失败)[，, ]*依据[：: ]*memory://(main/[^ ，。；\n]+)[。]?",tail)
        if proof:return ("helpful" if proof[1]=="验证通过" else "failed"),proof[2]
        return "used",None
    return None,None


def prior_correction(db,turn,user):
    """An unnamed correction must identify exactly one immediately preceding use."""
    import re
    if not re.fullmatch(r"刚才那条(?:建议|规则|经验|知识)(?:有误|错了|不适用|已失效)[，, ]*(?:请)?(?:撤回|停用|不要再用)[。！!]?",user):
        return None
    links=db.execute("""SELECT receipt,unit FROM memory_turn_adoptions WHERE at BETWEEN ? AND ?
        AND job=(SELECT prev.id FROM jobs prev JOIN jobs cur ON prev.source=cur.source
                 WHERE cur.id=? AND prev.rowid<cur.rowid ORDER BY prev.rowid DESC LIMIT 1)
        LIMIT 2""",(turn["at"]-600,turn["at"],turn["job"])).fetchall()
    if len(links)==1:return tuple(links[0])


def observe(memory,turn,payload):
    from native_event_stream import hook_generation
    db=memory.db
    client,session=turn["client"],turn["session"]
    cwd=payload.get("cwd")
    if not cwd or not payload.get("source"):return
    gen=hook_generation(db,client,cwd,session,payload["source"])
    if gen is None:return
    scope=scope_key(cwd)
    task_id=payload.get("task_case",{}).get("id")
    rows=db.execute("""SELECT c.*,d.lane,h.at FROM memory_hook_claims c
        JOIN memory_hook_deliveries d USING(receipt) JOIN memory_hook_costs h USING(receipt)
        WHERE d.phase='flushed' AND c.detail='full' AND h.at BETWEEN ? AND ?
        AND json_extract(d.lane,'$[1]')=? AND json_extract(d.lane,'$[2]')=?
        AND NOT EXISTS(SELECT 1 FROM memory_hook_trials t WHERE t.receipt=d.receipt)
        ORDER BY h.at DESC LIMIT 128""",(turn["at"]-86400,turn["at"],session,scope)).fetchall()
    applicable={}
    for r in rows:
        lane=json.loads(r["lane"])
        if lane[4]!=[client,gen] or lane[3] not in (session,task_id):continue
        applicable.setdefault(r["source"],{}).setdefault(r["unit"],r)
    if not applicable:return
    with memory.lock,memory._catalog_read():
        notes={n["permalink"]:n for n in memory._selected(cwd,None,None,False,None)}
    user=payload.get("user","").strip()
    correction=prior_correction(db,turn,user)
    for source,claims in applicable.items():
        if source not in notes:continue
        note=notes[source]
        review=note["_admission"]["review_id"]
        matching=[r for r in claims.values() if r["review"]==review]
        if not matching:continue
        claim=None
        if len(matching)==1:
            r=matching[0]
            claim=note["content"][r["start"]:r["start"]+r["size"]]
            from knowledge_facts import rule
            if rule(claim,note=note):claim=None
        signal,proof=_statement(user,source,note["path"],memory.vault,claim) if "\n" not in user else (None,None)
        if correction and any((r["receipt"],r["unit"])==correction for r in matching):signal="hold"
        if signal in ("hold","unused"):
            with db:db.execute("INSERT OR IGNORE INTO memory_owner_signals VALUES(?,?,?,?,?,?,?,?)",
                (scope,source,review,session,json.loads(matching[0]["lane"])[3],signal,turn["job"],turn["at"]))
            continue
        if not signal:
            final=payload.get("final","")
            signal,_=_statement(final,source,note["path"],memory.vault,claim)
            if signal not in ("used","helpful","failed"):continue
            signal,proof="used",None
        if len(matching)!=1:continue
        r=matching[0]
        args=(memory,scope,session,json.loads(r["lane"])[3],r["receipt"],r["unit"])
        if record(*args,"used")["accepted"]:
            with db:
                db.execute("DELETE FROM memory_turn_adoptions WHERE at<?",(time.time()-86400,))
                db.execute("INSERT OR IGNORE INTO memory_turn_adoptions VALUES(?,?,?,?)",
                           (turn["job"],r["receipt"],r["unit"],turn["at"]))
            if proof:record(*args,signal,proof)


def reconcile_turns(memory,store,limit=16):
    db=store.db
    # Drive from the FIFO even when only the historical jobs have ANALYZE
    # statistics. A reversed join scans every job and sorts before LIMIT.
    rows=db.execute("""SELECT f.*,j.payload FROM memory_turn_feedback f CROSS JOIN jobs j ON j.id=f.job
        ORDER BY f.rowid LIMIT ?""",(limit,)).fetchall()
    if not rows:return
    from hook_delivery import _table
    with memory.db:_table(memory.db)
    for r in rows:
        observe(memory,r,json.loads(r["payload"]))
        with db:db.execute("DELETE FROM memory_turn_feedback WHERE job=?",(r["job"],))


def owner_effects(db,scope):
    """Unconfirmed silence cannot penalize an item. Only explicit declines count."""
    result={}
    for source,review,hold,unused in db.execute("""SELECT source,review,max(signal='hold'),
        count(DISTINCT CASE WHEN signal='unused' AND at>? THEN session END)
        FROM memory_owner_signals WHERE scope=? GROUP BY source,review""",(time.time()-90*86400,scope_key(scope))):
        if hold or unused>=3:result[source,review]=None if hold else -1
    for source,review in db.execute("SELECT source,review FROM memory_context_outcomes WHERE scope=? AND outcome='corrected'",(scope_key(scope),)):
        result[source,review]=None
    return result
