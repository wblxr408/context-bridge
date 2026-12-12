"""Explicit promotion, signed reads and review of actual citations."""

import hashlib
import hmac
import json
import os
import secrets
import time

import capture_sanitizer as sanitation
import org_access
import org_exchange
import org_leases as leases
import org_lifecycle as life
import org_workflow
from context_mode_errors import classify_error
from context_mode_tools import normalize_tool_name
from org_knowledge import enc, fail, row, seq, shape, text

ACTIONS = (
    {
        "org-policy-check",
        "promote_candidate",
        "candidate-inbox",
        "candidate-accept",
        "experience-draft",
        "expose-rule",
        "expose-memory",
        "exposure_ack",
        "confirm-citations",
        "pending-citations",
    }
    | leases.ACTIONS
    | life.ACTIONS
)
SCHEMA = (
    leases.SCHEMA
    + life.SCHEMA
    + """
CREATE TABLE IF NOT EXISTS candidate_inbox(team TEXT,scope TEXT,member TEXT,anchor TEXT,body TEXT,
 PRIMARY KEY(team,scope,member,anchor));
CREATE TABLE IF NOT EXISTS org_signing(singleton INTEGER PRIMARY KEY, secret BLOB);
CREATE TABLE IF NOT EXISTS org_exposures(id TEXT PRIMARY KEY,team TEXT,scope TEXT,actor TEXT,
 task TEXT,ref TEXT,expires INTEGER,lease TEXT);
CREATE TABLE IF NOT EXISTS org_citations(team TEXT,scope TEXT,actor TEXT,task TEXT,result TEXT,
 refs TEXT,state TEXT,PRIMARY KEY(team,scope,actor,task,result));
"""
)


def enforce_quota(db, team):
    used = db.execute(
        "SELECT coalesce(sum(length(cast(body as blob))),0) FROM kn_memory_records WHERE team=?",
        (team,),
    ).fetchone()[0]
    used += db.execute(
        "SELECT coalesce(sum(length(cast(body as blob))),0) FROM candidate_inbox WHERE team=?",
        (team,),
    ).fetchone()[0]
    if used > int(os.environ.get("BRIDGE_ORG_MEMORY_BYTES", 256 * 1024 * 1024)):
        fail(429, "Team memory quota exceeded")


def issue_receipt(db, t, s, actor, task, ref, lease):
    identity = secrets.token_hex(16)
    expires = (
        min(int(time.time()) + 86400, lease["expires"])
        if lease
        else int(time.time()) + 86400
    )
    secret = db.execute("SELECT secret FROM org_signing WHERE singleton=1").fetchone()[
        0
    ]
    signature = hmac.new(secret, identity.encode(), hashlib.sha256).hexdigest()
    db.execute(
        "INSERT INTO org_exposures VALUES(?,?,?,?,?,?,?,?)",
        (
            identity,
            t,
            s,
            actor,
            task,
            enc(ref),
            expires,
            lease["id"] if lease else None,
        ),
    )
    return identity + "." + signature


def receipt(db, token, t, s, m, task, lease):
    identity, _, sig = text(token).partition(".")
    secret = db.execute("SELECT secret FROM org_signing WHERE singleton=1").fetchone()[
        0
    ]
    expected = hmac.new(secret, identity.encode(), hashlib.sha256).hexdigest()
    if not sig.isascii() or not hmac.compare_digest(sig, expected):
        fail(403, "Invalid exposure receipt")
    r = row(
        db,
        "SELECT * FROM org_exposures WHERE id=? AND team=? AND scope=? AND actor=? AND task=?",
        (identity, t, s, m, task),
    )
    if r["expires"] <= time.time() or r["lease"] != (lease["id"] if lease else None):
        fail(403, "Expired or unrelated receipt")
    return json.loads(r["ref"])


def citations(db, t, s, m, role, action, d, lease):
    if action == "pending-citations":
        return {
            "items": [
                dict(r)
                for r in db.execute(
                    "SELECT actor,task,result,state,refs FROM org_citations WHERE team=? AND scope=? AND state='pending'",
                    (t, s),
                )
            ]
        }
    task, result = text(d.get("task")), text(d.get("result"))
    if action == "exposure_ack":
        refs = [
            receipt(db, r, t, s, m, task, lease) for r in seq(d.get("receipts"), 0, 128)
        ]
        key = (t, s, m, task, result)
        body = enc([json.loads(v) for v in sorted(set(map(enc, refs)))])
        old = db.execute(
            "SELECT refs FROM org_citations WHERE team=? AND scope=? AND actor=? AND task=? AND result=?",
            key,
        ).fetchone()
        if old and old[0] != body:
            fail(409, "Completion already reported with different references")
        if refs:
            db.execute(
                "INSERT OR IGNORE INTO org_citations VALUES(?,?,?,?,?,?,'pending')",
                (*key, body),
            )
        return {"reported": len(set(map(enc, refs))), "task": task, "result": result}
    actor = text(d.get("actor"))
    key = (t, s, actor, task, result)
    entry = row(
        db,
        "SELECT * FROM org_citations WHERE team=? AND scope=? AND actor=? AND task=? AND result=?",
        key,
    )
    if role != "reviewer":
        grant = db.execute(
            "SELECT sponsor FROM agent_grants WHERE team=? AND member=?", (t, actor)
        ).fetchone()
        if actor != m and (not grant or grant[0] != m):
            fail(403, "Sponsor or reviewer required")
    elif not org_access.allowed(db, t, m, s, "review"):
        fail(403, "Scope reviewer required")
    if entry["state"] == "confirmed":
        return {"confirmed": True}
    from org_rules import register_result

    register_result(db, t, actor, s, task, result)
    owner = row(
        db,
        "SELECT owner FROM results WHERE team=? AND scope=? AND task=? AND result=?",
        (t, s, task, result),
    )[0]
    if owner != actor:
        fail(409, "Result belongs to another actor")
    memory = []
    for ref in json.loads(entry["refs"]):
        if "rule" in ref:
            rule, version = ref["rule"], ref["version"]
            status = row(
                db,
                "SELECT status FROM rules WHERE team=? AND scope=? AND rule=? AND version=?",
                (t, s, rule, version),
            )[0]
            db.execute(
                "INSERT OR IGNORE INTO uses VALUES(?,?,?,?,?,?,?)",
                (t, rule, version, s, task, result, actor),
            )
            if status != "active":
                from org_rules import encode_path

                db.execute(
                    """INSERT OR IGNORE INTO review_cases(team,rule,version,scope,task,result,status,impact,owner,path)
                           VALUES(?,?,?,?,?,?,'open','direct',?,?)""",
                    (
                        t,
                        rule,
                        version,
                        s,
                        task,
                        result,
                        actor,
                        encode_path(s, [(task, result)]),
                    ),
                )
                db.execute(
                    """INSERT OR IGNORE INTO org_review_due SELECT id,unixepoch()+604800 FROM review_cases
                           WHERE team=? AND scope=? AND rule=? AND version=? AND task=? AND result=?""",
                    (t, s, rule, version, task, result),
                )
            db.execute(
                "DELETE FROM independent_results WHERE team=? AND rule=? AND scope=? AND task=? AND result=?",
                (t, rule, s, task, result),
            )
        else:
            memory.append(ref)
    if memory:
        from org_memory_runtime import execute

        execute(
            db,
            t,
            m,
            dict(
                scope=s,
                op="cite",
                task="use-" + hashlib.sha256(enc(key).encode()).hexdigest(),
                references=memory,
            ),
        )
    db.execute(
        "UPDATE org_citations SET state='confirmed' WHERE team=? AND scope=? AND actor=? AND task=? AND result=?",
        key,
    )
    enforce_quota(db, t)
    org_workflow.audit(
        db,
        t,
        m,
        "confirm-citations",
        dict(scope=s, actor=actor, task=task, result=result),
    )
    return {"confirmed": True}


def draft(db, t, s, m, role, d):
    from org_memory_runtime import Corpus
    from org_personal_runtime import host_module
    import org_knowledge as k

    corpus = Corpus(db, t, s)
    steps = list(dict.fromkeys(text(v) for v in seq(d.get("steps"), 1, 16)))
    if any(v in life.blocked(db, (t, s)) for v in steps):
        fail(409, "Evidence is stale")
    raws = [corpus.get("raw", v) for v in steps]
    cites = sum(
        any(r["step"] in steps for r in item["references"])
        for item in corpus.all("citation")
    )
    from collections import Counter

    failures = Counter(r["task"] for r in raws if r["outcome"] == "failure")
    if cites < 2 and max(failures.values(), default=0) < 2:
        fail(409, "Repeated failure or citations required")
    if "operation" not in d and len(raws[0]["task"]) > 90:
        fail(400, "Specify an exact operation of at most 90 characters")
    op = text(d.get("operation", raws[0]["task"]), 90)
    if "outside_operation" not in d and len("outside " + op) > 90:
        fail(400, "Specify an exact outside_operation of at most 90 characters")
    out = text(d.get("outside_operation", "outside " + op), 90)
    if op == out:
        fail(400, "Choose distinct inside and outside operations")
    rule = text(d.get("rule"))
    org_access.require_rule_scopes(db, t, m, rule, "write")
    paragraphs = host_module("task_experience").paragraphs
    manual = " Read the original steps with knowledge_memory op=read layer=raw and draft manually."
    pending = {}
    passages = []
    for raw in raws:
        compilation = corpus.get("compilation", raw["step"])
        # Analysis and insights may cite the same paragraph. Follow the
        # original order, never the generated labels or a clipped prefix.
        cited = {}
        for item in compilation["insights"] + compilation["analysis"]:
            number, quote = item.get("turn"), item.get("quote")
            if type(number) is not int or not 1 <= number <= len(raw["turns"]) or not isinstance(quote, str):
                fail(400, "Missing original turn or quotation." + manual)
            cited.setdefault(number, set()).add(quote)
        if not cited:
            fail(400, "No grounded paragraphs for this step." + manual)
        for number, selected in sorted(cited.items()):
            content = raw["turns"][number - 1].get("content")
            original = paragraphs(content)
            if not selected.issubset(original):
                fail(409, "Quotation does not match its original paragraph." + manual)
            body = sanitation.clean_text(content if isinstance(content, str) else "\n\n".join(original)).strip()
            if len(body) > 16000:
                fail(400, "Original source exceeds 16000 characters." + manual)
            parts = paragraphs(body)
            if not selected.issubset(parts):
                fail(400, "Quotation cannot be preserved after sanitization." + manual)
            source = f"trace/{raw['step']}/turn/{number}"
            prior = db.execute(
                "SELECT body FROM kn_sources WHERE team=? AND scope=? AND source_id=?",
                (t, s, source),
            ).fetchone()
            if prior and prior[0].strip() != body:
                fail(409, "A different original already owns this source identifier." + manual)
            if not prior:
                pending[source] = body
            quoted = [body] if selected == set(parts) else [p for p in parts if p in selected]
            passages.extend((source, q) for q in quoted)
    body = "\n\n".join(dict.fromkeys(q for _, q in passages))
    if len(body) > 4000:
        fail(400, "The complete draft exceeds 4000 characters." + manual)
    evidence = []
    for source, passage in passages:
        while passage:
            end = min(len(passage), 2000)
            # Submission strips each quote. Keep whitespace inside a quote
            # so the approved evidence still reconstructs the full passage.
            while 0 < end < len(passage) and (passage[end - 1].isspace() or passage[end].isspace()):
                end -= 1
            if not end:
                fail(400, "The passage cannot be split into exact 2000-character quotations." + manual)
            if len(evidence) >= 32:
                fail(400, "More than 32 quotations are required." + manual)
            evidence.append(dict(id=f"e{len(evidence)}", source=source, quote=passage[:end], stance="support"))
            passage = passage[end:]
    base = db.execute(
        "SELECT coalesce(max(version),0) FROM rules WHERE team=? AND rule=? AND status IN ('withdrawn','active','superseded')",
        (t, rule),
    ).fetchone()[0]
    gov = dict(
        evidence=evidence,
        cases=[
            dict(
                id="applicable",
                category="in_scope",
                facts={"operation": op},
                expect="review",
                evidence="e0",
            ),
            dict(
                id="outside",
                category="out_of_scope",
                facts={"operation": out},
                expect="out_of_scope",
                evidence="e0",
            ),
        ],
        policy={
            "clauses": [{"when": {"operation": op}, "outcome": "review"}],
            "default": "out_of_scope",
        },
    )
    if len(org_workflow.canon(gov).encode()) > 40000:
        fail(400, "The evidence and policy exceed 40000 UTF-8 bytes." + manual)
    proposal = dict(scope=s, rule=rule, draft=text(d.get("draft")), base=base,
                    text=body, source=evidence[0]["source"], gov=gov)
    # The registry owns the transaction, including source conflicts and audit events.
    for source, original in pending.items():
        k.execute(db, t, m, role, "knowledge_sources",
                  dict(scope=s, source_id=source, text=original, fact_at=k.now()))
    return org_workflow.change_draft(db, t, m, role, "draft-create", proposal)


def execute(db, t, m, role, action, d, lease=None):
    if action in leases.ACTIONS:
        return leases.execute(db, t, m, role, action, d, lease)
    s = text(d.get("scope"))
    mode = (
        "read"
        if action
        in {
            "candidate-inbox",
            "generation-status",
            "expose-rule",
            "pending-citations",
            "org-policy-check",
        }
        else "write"
    )
    org_access.require_scope(db, t, m, s, mode)
    if role == "agent" and (
        not lease or action not in {"expose-rule", "exposure_ack", "org-policy-check"}
    ):
        fail(403, "Human or scoped runtime credential required")
    if action == "org-policy-check":
        from org_knowledge import evaluate, rule_at

        rule = rule_at(db, t, d.get("rule"), d.get("version"))
        if rule["scope"] != s:
            fail(403, "Rule outside task scope")
        return evaluate(
            db,
            t,
            m,
            {k: d.get(k) for k in ("rule", "version", "facts")} | {"engine": "opa"},
        )
    if action == "promote_candidate":
        shape(d, "scope anchor excerpt", "tool error")
        try:
            anchor = sanitation.require_safe_identity(text(d["anchor"]))
            body = sanitation.sanitize_capture(
                {
                    "excerpt": text(d["excerpt"], 16000),
                    "tool": text(d["tool"]) if "tool" in d else "",
                },
                "memory",
            ).value
        except sanitation.CaptureError:
            fail(400, "Source or content failed sanitization")
        body["tool"] = normalize_tool_name(body["tool"])
        if "error" in d:
            body["error"] = classify_error(text(d["error"], 2000), body["tool"])
        key = (t, s, m, anchor)
        old = db.execute(
            "SELECT body FROM candidate_inbox WHERE team=? AND scope=? AND member=? AND anchor=?",
            key,
        ).fetchone()
        if old and old[0] != enc(body):
            fail(409, "Source anchor already identifies another excerpt")
        db.execute(
            "INSERT OR IGNORE INTO candidate_inbox VALUES(?,?,?,?,?)", (*key, enc(body))
        )
        enforce_quota(db, t)
        return {"scope": s, "anchor": anchor}
    if action == "candidate-accept":
        from org_memory_runtime import Corpus, operate
        from org_personal_runtime import host_module

        key = (t, s)
        who, anchor, step = (text(d.get(k)) for k in ("member", "anchor", "step"))
        item = json.loads(
            row(
                db,
                "SELECT body FROM candidate_inbox WHERE team=? AND scope=? AND member=? AND anchor=?",
                (*key, who, anchor),
            )[0]
        )
        corpus = Corpus(db, *key)
        corpus.active = {"generation": life.active(db, key, "generation")}
        corpus.excluded = life.blocked(db, key)
        if step in corpus.excluded:
            fail(409, "Archived or stale identifier")
        # Recall delivers insights, not the analysis. Each insight must cite
        # exactly one whole paragraph and the compiler accepts at most three.
        excerpts = host_module("task_experience").paragraphs(item["excerpt"])
        if not 1 <= len(excerpts) <= 3:
            fail(400, "Submit one to three complete paragraphs under each source anchor.")
        outcome = d.get("outcome")
        raw = operate(
            corpus,
            "record",
            dict(
                scope=s,
                op="record",
                step=step,
                task=text(d.get("task")),
                outcome=outcome,
                turns=[
                    {
                        "role": "user",
                        "content": item["excerpt"],
                        "source_anchor": anchor,
                        "member": who,
                    }
                ],
                result=item["excerpt"],
            ),
        )
        analysis, insights = [], []
        for number, excerpt in enumerate(excerpts, 1):
            # Review accepts 4,000 characters per display field.
            # The exact quote remains the authoritative guideline at retrieval.
            label = excerpt if len(excerpt) <= 4000 else f"见第 1 轮第 {number} 段完整引文。"
            analysis.append(dict(claim=label, turn=1, quote=excerpt))
            insights.append(dict(title=raw["task"], guideline=label, applicability=raw["task"],
                                 turn=1, quote=excerpt))
        operate(
            corpus,
            "compile",
            dict(
                scope=s,
                op="compile",
                step=step,
                compilation={"analysis": analysis, "insights": insights},
            ),
        )
        db.execute(
            "INSERT OR IGNORE INTO memory_samples VALUES(?,?,?,unixepoch())",
            (*key, step),
        )
        enforce_quota(db, t)
        return {"step": step, "anchor": anchor}
    if action == "candidate-inbox":
        return {
            "items": [
                {"anchor": a, "member": who, **json.loads(body)}
                for a, who, body in db.execute(
                    "SELECT anchor,member,body FROM candidate_inbox WHERE team=? AND scope=? ORDER BY rowid",
                    (t, s),
                )
            ]
        }
    if action == "experience-draft":
        return draft(db, t, s, m, role, d)
    if action == "expose-rule":
        task = text(d.get("task"))
        rule = org_exchange.execute(
            db,
            t,
            m,
            role,
            "rule-read",
            {k: d.get(k) for k in ("rule", "version", "scope")},
        )
        if rule["status"] == "active":
            rule["exposure_id"] = issue_receipt(
                db,
                t,
                s,
                m,
                task,
                {"rule": rule["rule"], "version": rule["version"]},
                lease,
            )
        return rule
    if action in {"exposure_ack", "confirm-citations", "pending-citations"}:
        return citations(db, t, s, m, role, action, d, lease)
    if action == "generation-status":
        return {
            "snapshots": [
                dict(r)
                for r in db.execute(
                    "SELECT bank,id,state FROM org_snapshots WHERE team=? AND scope=? ORDER BY rowid",
                    (t, s),
                )
            ],
            "generations": [
                dict(r)
                for r in db.execute(
                    "SELECT kind,generation,parent,state,validation,shadow FROM org_generations WHERE team=? AND scope=? ORDER BY generation",
                    (t, s),
                )
            ],
        }
    org_access.require_scope(db, t, m, s, "review")
    if action == "generation-review":
        return life.govern(db, (t, s), m, role, d)
    return life.archive(db, (t, s), d, decay=action == "memory-decay")
