"""Source spans for optional delivery. Admission and time filtering always belong to MemoryRuntime."""
import json
import re

from admission import canonical_scope, current_content
from knowledge_facts import clause, fields, observations, semantic_value

# This is a rebuildable index in the same transaction as FTS. Never publish its
# contents directly: raw/withdrawn sources remain searchable for explicit history.
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_unit_index(
    path TEXT PRIMARY KEY, version TEXT NOT NULL, review INTEGER, spans TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_unit_frames(
    path TEXT, start INTEGER, predicate TEXT, actor INTEGER, actor_size INTEGER,
    target INTEGER, target_size INTEGER, PRIMARY KEY(path,start));
CREATE TRIGGER IF NOT EXISTS memory_frames_remove AFTER DELETE ON memory_catalog_notes
BEGIN DELETE FROM memory_unit_frames WHERE path=old.path; END;
CREATE TABLE IF NOT EXISTS memory_observation_index(
    path TEXT PRIMARY KEY, items TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS observation_remove AFTER DELETE ON memory_catalog_notes
BEGIN DELETE FROM memory_observation_index WHERE path=old.path; END;
CREATE TRIGGER IF NOT EXISTS memory_units_remove AFTER DELETE ON memory_catalog_notes
BEGIN DELETE FROM memory_unit_index WHERE path=old.path; END;
"""
POLICY = "knowledge-spans-topics-v5"
ITEM = re.compile(r"(?m)^[-*] \[([^\]\n]{1,40})\][ \t]+")
BOUNDARY = {"exception", "limitation", "constraint", "condition", "boundary", "scope", "correction",
            "例外", "限制", "条件", "边界", "范围", "纠正", "更正"}
LIMIT = re.compile(r"除非|例外|除外|仅限|仅适用|(?:except|unless)\s", re.I)
LITERAL_CONDITION = re.compile(
    r"(?<!\S)([A-Za-z][A-Za-z0-9_-]+)[ \t]+(?:except|unless)[ \t]+"
    r"[A-Za-z0-9][^.!?。！？;；\r\n]*[.!?。！？](?=\s|$)", re.I)


def literal_condition(body, anchors):
    """Allow an exact, self-contained code and its only exception as one span."""
    if not anchors or ITEM.search(body) or len(LIMIT.findall(body)) != 1:
        return
    match = LITERAL_CONDITION.search(body)
    if not match or match[1].casefold() not in anchors:
        return
    # Never detach the subject from a preceding English clause or separate
    # a second qualification. Anything ambiguous stays a readback pointer.
    prefix = body[:match.start()].rstrip(" \t")
    suffix = body[match.end():].lstrip(" \t")
    if prefix and prefix[-1].isascii() and prefix[-1] not in ".!?\n":
        return
    if suffix and suffix[0].isascii() and suffix[0] not in "\r\n":
        return
    if re.search(r"\b(?:only|except|unless|if|until|without|never|not|but|however)\b|"
                 r"仅|不得|禁止|不适用|除外|但|例外|除非|条件|限制", prefix+"\n"+suffix, re.I):
        return
    return match.start(), match[0]


def install(db):
    import knowledge_topics
    db.executescript(SCHEMA)
    db.executescript(knowledge_topics.SCHEMA)
    if not db.execute("SELECT 1 FROM memory_catalog_index_policy WHERE name='adaptive-neighbourhood-v1'").fetchone():
        db.execute("INSERT OR IGNORE INTO memory_topic_dirty SELECT DISTINCT partition FROM memory_topic_points")
        db.execute("INSERT OR IGNORE INTO memory_catalog_index_policy VALUES('adaptive-neighbourhood-v1')")
    if not db.execute("SELECT 1 FROM memory_catalog_index_policy WHERE name='owner-document-v1'").fetchone():
        db.execute("INSERT OR IGNORE INTO memory_topic_queue SELECT path FROM memory_unit_index")
        db.execute("INSERT OR IGNORE INTO memory_catalog_index_policy VALUES('owner-document-v1')")
    if not db.execute("SELECT 1 FROM memory_catalog_index_policy WHERE name=?", (POLICY,)).fetchone():
        db.execute("INSERT OR IGNORE INTO memory_catalog_index_pending SELECT path FROM memory_catalog_notes")
        db.execute("INSERT OR IGNORE INTO memory_catalog_index_policy VALUES(?)", (POLICY,))


def spans(body):
    """Independent labelled observations only. Unmarked prose retains its context."""
    items = list(ITEM.finditer(body))
    if not items or any(m.group(1).casefold() in BOUNDARY for m in items):
        return [[0, len(body), "passage"]] if body.strip() else []
    prefix = body[:items[0].start()].strip()
    # Qualifiers in an introduction or fenced examples must not be severed.
    if (prefix and not all(row.startswith("#") or not row.strip() for row in prefix.splitlines())) or "\x60\x60\x60" in body:
        return [[0, len(body), "passage"]]
    result = []
    for i, item in enumerate(items):
        start = item.start()
        end = items[i+1].start() if i+1 < len(items) else len(body)
        length = len(body[start:end].rstrip())
        if length:
            result.append([start, length, item.group(1).casefold()])
    return result


def index_note(db, note, version):
    from knowledge_topics import enqueue
    content=current_content(note)
    parts = spans(content)
    hints = observations(content)
    db.execute("INSERT OR REPLACE INTO memory_observation_index VALUES(?,?)",
               (note["path"],json.dumps(hints,ensure_ascii=False,separators=(",",":"))))
    db.execute("DELETE FROM memory_unit_frames WHERE path=?",(note["path"],))
    db.executemany("INSERT INTO memory_unit_frames VALUES(?,?,?,?,?,?,?)",
                   ((note["path"],start,*frame) for start,size,_ in parts
                    if (frame:=fields(content[start:start+size]))))
    prior=db.execute("SELECT version,review FROM memory_unit_index WHERE path=?",(note["path"],)).fetchone()
    if not prior or tuple(prior)!=(version,note["_admission"]["review_id"]):
        enqueue(db,note["path"])
    elif hints:
        # During migration the leading vector is still valid. Reuse it.
        db.execute("INSERT OR IGNORE INTO memory_topic_queue VALUES(?)",(note["path"],))
    db.execute("INSERT OR REPLACE INTO memory_unit_index VALUES(?,?,?,?)",
               (note["path"], version, note["_admission"]["review_id"], json.dumps(parts, ensure_ascii=False)))


def qualifications(note):
    from knowledge_lifecycle import QUALIFIERS
    meta={**note["meta"],**note.get("_effective_meta",{})}
    return json.loads(json.dumps({k:meta[k] for k in QUALIFIERS if meta.get(k) is not None},
                                 ensure_ascii=False,default=str))


def identity(note, kind, body):
    meta = {**note["meta"], **note.get("_effective_meta", {})}
    # A free-standing decision can be repeated as prose. Other categories
    # (especially limitations, historical quotations and examples) stay separate.
    category = "passage" if kind == "decision" else kind
    return json.dumps([canonical_scope(note["scope"]), category, note["status"],
                       [meta.get(k) for k in ("subject", "predicate", "fact_key", "value")],
                       qualifications(note),
                       semantic_value(body)], ensure_ascii=False, sort_keys=True, default=str)


def units(memory, notes):
    """Never project more than the selected, already authorized content."""
    for note in notes:
        body = note["content"]
        row = memory.db.execute("""SELECT spans FROM memory_unit_index u
              JOIN memory_catalog_notes c ON c.path=u.path AND c.version=u.version
              WHERE u.path=? AND review IS ?""", (note["path"], note["_admission"]["review_id"])).fetchone()
        # Event projections change when a different event supersedes a claim.
        parts = json.loads(row[0]) if row and not note["meta"].get("memory_event") else spans(body)
        for start, size, kind in parts:
            text = body[start:start+size]
            yield note, start, text, kind, len(parts)


def select_rows(memory, scope, prompt, rows, payload, *, deadline=None):
    """Resolve independently reusable claims against their exact source offsets."""
    if (not rows and payload.get("_stage")!="verify" and not payload.get("_lexical_only")) or not hasattr(memory, "_selected"):
        return rows
    from knowledge_route import Task, reviewed_subject
    from knowledge_signals import boosts
    from knowledge_feedback import weights
    from hook_delivery import _identity
    from capture_sanitizer import sanitize_capture, CaptureError
    import time
    task=Task.from_prompt(prompt,scope,payload.get("_stage") if payload.get("_stage")!="research" else None)
    ledger,rail={},{}
    if deadline is None or deadline-time.monotonic()>.5:
        ledger,rail=boosts(memory,payload,{r["permalink"] for r in rows})
    with memory.lock, memory._catalog_read():
        by_path = {n["path"]: n for n in memory._selected(scope, None, None, False, None)}
        feedback = weights(memory, scope, by_path.values())
        from knowledge_facts import rule
        def candidate(note):
            return {k:note[k] for k in ("path","permalink","governance","status","title","scope","evidence_sources")}
        rows=list(rows)
        if payload.get("_lexical_only") and not task.explicit and len(prompt)<=1024:
            # Keep caller-visible text search literal. Native fallback still
            # understands the same approved subject vocabulary as adaptive mode.
            keyed={r["path"]:r for r in rows}
            for n in by_path.values():
                if reviewed_subject(n,task.question,n["content"],matcher=task.matcher):
                    prior=keyed.get(n["path"]) or candidate(n)
                    keyed[n["path"]]=dict(prior,retrieval={**prior.get("retrieval",{}),"reviewed_subject":True})
            rows=list(keyed.values())
        continued=set()
        if payload.get("_stage")=="verify" and payload.get("_lane"):
            # Only the latest concrete request in this exact task/window. An
            # intervening unrelated prompt (even a miss) closes the subject.
            previous=payload.get("_subject_receipt")
            if previous:
                refs=set(map(tuple,memory.db.execute("SELECT source,review FROM memory_hook_claims WHERE receipt=? AND detail='full'",(previous,)).fetchall()))
                for n in by_path.values():
                    if (n["permalink"],n["_admission"]["review_id"]) not in refs:continue
                    if "verify" not in (rule(n["content"],note=n) or {}):continue
                    continued.add(n["path"])
                    if not any(r["path"]==n["path"] for r in rows):
                        rows.append(candidate(n))

        from knowledge_feedback import owner_effects
        effects=owner_effects(memory.db,scope)
        selected = [by_path[r["path"]] for r in rows
                    if r["path"] in by_path and task.allows_automatic(by_path[r["path"]])]
        originals = {r["path"]: r for r in rows}
        restricted={}
        grouped = {}
        for note, start, body, kind, count in units(memory, selected):
            row = originals[note["path"]]
            if row["permalink"] != note["permalink"]:
                continue
            semantic = count==1 and bool({"semantic","topic"} & row.get("retrieval",{}).keys())
            reviewed=not task.explicit and row.get("retrieval",{}).get("reviewed_subject") and (
                reviewed_subject(note,task.question,body,matcher=task.matcher))
            rank = task.relevance(note,body,count,semantic=semantic,reviewed=reviewed)
            if note["path"] in continued:rank=(1,0,1,15)
            if rank is None:
                continue
            # Inspect the complete projection once, after relevance filtering
            # but before forming any candidate, including structured rules.
            if note["path"] not in restricted:
                try:
                    text=note["content"]
                    restricted[note["path"]]=sanitize_capture(text,"memory").value != text
                except CaptureError:
                    restricted[note["path"]]=True
            structured=rule(body,task.stage,note) if count==1 and not restricted[note["path"]] else None
            key = identity(note, kind, body)
            if structured:key+=json.dumps(structured,ensure_ascii=False,sort_keys=True)
            signal=effects.get((note["permalink"],note["_admission"]["review_id"]),0)
            if signal is None:continue
            if key in grouped:
                prior = grouped[key]
                prior["evidence_sources"] = sorted(set(prior["evidence_sources"]) | set(row["evidence_sources"]))
                continue
            # Keep the legacy literal-hit window for long passages.
            plain=ITEM.sub("",body,count=1).strip()
            boost=ledger.get((row["permalink"], plain),0) + rail.get(plain,0)
            boost+=feedback.get(_identity(key),0)+signal
            mandatory,prior,operation,strength=rank
            item=dict(row,unit_key=key,rank=(prior,strength,mandatory,operation,boost),stage=task.stage)
            conditions=qualifications(note)
            if conditions:
                item["when"]=sanitize_capture(conditions,"memory").value
            item["unit_complete"]=len(body)<=1200 or count>1
            # Narrow windows are useful for unstructured search hits. A labelled
            # decision, an inline restriction or a separate scope line is atomic.
            atomic=bool(rank[0] or conditions or kind!="passage" or clause(body)
                or any(m.group(1).casefold() in BOUNDARY for m in ITEM.finditer(body)))
            item["requires_whole"]=atomic or bool(LIMIT.search(body))
            if count > 1 or len(body) <= 1200:
                item.update(excerpt=body, excerpt_start=start)
            if restricted[note["path"]]:
                item.update(requires_whole=True, unit_complete=False)
            if structured:
                item.update(rule=structured,requires_whole=True,unit_complete=True,excerpt=body,excerpt_start=start)
            elif item["requires_whole"] and not atomic and not restricted[note["path"]] and count==1:
                condition=literal_condition(body,task.anchors)
                if condition:
                    offset,exact=condition
                    item["qualified_excerpt"]=(start+offset,exact)
                    # The search window may cut the condition in two. Keep
                    # offsets in the approved projection for unseen-span checks.
                    if not item["unit_complete"]:
                        item.update(excerpt=exact, excerpt_start=start+offset)
            grouped[key] = item
    ordered=sorted(grouped.values(),key=lambda r:r["rank"],reverse=True)
    if not ordered:
        return ordered
    prior,strongest=ordered[0]["rank"][:2]
    # Never fill the remaining slots just because the budget permits it.
    return [r for r in ordered if r["rank"][0] or
            (not prior and (r["rank"][1]>=strongest*.70 or
             (task.explicit and strongest<=3)))]
