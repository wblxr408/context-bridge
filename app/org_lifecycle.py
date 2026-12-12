"""Rule dependencies, revision fences and auditable retention for organization memory."""

import json
import time
from org_knowledge import enum, fail, num, seq, text

SCHEMA = """
CREATE TABLE IF NOT EXISTS org_trace_owners(team TEXT,scope TEXT,step TEXT,member TEXT,lease TEXT,refs TEXT,PRIMARY KEY(team,scope,step));
CREATE TABLE IF NOT EXISTS memory_rule_links(team TEXT,scope TEXT,step TEXT,rule TEXT,version INTEGER,
 PRIMARY KEY(team,scope,step,rule,version));
CREATE INDEX IF NOT EXISTS memory_by_rule ON memory_rule_links(team,rule,version);
CREATE TABLE IF NOT EXISTS memory_state(team TEXT,scope TEXT,step TEXT,reason TEXT,created INTEGER,
 PRIMARY KEY(team,scope,step));
CREATE TABLE IF NOT EXISTS org_actor_versions(team TEXT,actor TEXT,version TEXT,PRIMARY KEY(team,actor));
CREATE TABLE IF NOT EXISTS org_generations(team TEXT,scope TEXT,kind TEXT,generation INTEGER,parent INTEGER,
 author TEXT,state TEXT,validation TEXT,shadow TEXT,PRIMARY KEY(team,scope,kind,generation));
CREATE TABLE IF NOT EXISTS memory_revisions(team TEXT,scope TEXT,revision INTEGER,PRIMARY KEY(team,scope));
CREATE TABLE IF NOT EXISTS org_snapshots(team TEXT,scope TEXT,bank TEXT,id TEXT,state TEXT,PRIMARY KEY(team,scope,bank,id));
CREATE TRIGGER IF NOT EXISTS org_snapshot_created AFTER INSERT ON kn_memory_records
WHEN NEW.kind GLOB 'native_bank_*' AND json_type(NEW.body,'$.snapshot')='text'
BEGIN INSERT INTO org_snapshots VALUES(NEW.team,NEW.scope,NEW.kind,NEW.id,'current'); END;
CREATE TRIGGER IF NOT EXISTS org_trace_age AFTER INSERT ON kn_memory_records WHEN NEW.kind='raw'
BEGIN INSERT OR IGNORE INTO memory_samples VALUES(NEW.team,NEW.scope,NEW.id,unixepoch()); END;
CREATE TABLE IF NOT EXISTS memory_samples(team TEXT,scope TEXT,step TEXT,created INTEGER,PRIMARY KEY(team,scope,step));
CREATE TABLE IF NOT EXISTS org_review_due(id INTEGER PRIMARY KEY,due INTEGER);
"""
ACTIONS = {"memory-decay", "memory-archive", "generation-review", "generation-status"}


def migrate(db):
    # Reconcile pointers left by older source-retirement transactions.
    if not db.execute("SELECT 1 FROM lineage_upgrades WHERE name='retired-generations-v1'").fetchone():
        db.execute("""UPDATE org_generations SET state='needs_reeval' WHERE state!='rolled_back'
            AND EXISTS(SELECT 1 FROM kn_derived_retirement d WHERE d.team=org_generations.team
            AND d.scope=org_generations.scope AND d.kind=org_generations.kind
            AND d.id=CAST(org_generations.generation AS TEXT))""")
        db.execute("INSERT INTO lineage_upgrades VALUES('retired-generations-v1')")
    if db.execute(
        "SELECT 1 FROM lineage_upgrades WHERE name='intelligent-org-workflow-v1'"
    ).fetchone():
        return
    db.execute("INSERT INTO lineage_upgrades VALUES('intelligent-org-workflow-v1')")
    db.execute("""INSERT OR IGNORE INTO memory_rule_links
        SELECT t.team,r.scope,json_extract(t.compilation,'$.step_id'),t.rule,t.version
        FROM kn_run_traces t JOIN rules r USING(team,rule,version)""")
    db.execute(
        """INSERT OR IGNORE INTO memory_state SELECT l.team,l.scope,l.step,'tainted_by_rule_change',?
        FROM memory_rule_links l JOIN rules r USING(team,rule,version) WHERE r.status IN ('withdrawn','superseded')""",
        (int(time.time()),),
    )
    db.execute("""INSERT OR IGNORE INTO org_snapshots SELECT team,scope,kind,id,'needs_reeval' FROM kn_memory_records
                  WHERE kind GLOB 'native_bank_*' AND json_type(body,'$.snapshot')='text'""")
    db.execute("""INSERT OR IGNORE INTO org_generations SELECT team,scope,kind,cast(id AS INTEGER),0,'[legacy]',
                  'needs_reeval',NULL,NULL FROM kn_memory_records WHERE kind IN ('native_generation','generation')""")
    for key in db.execute(
        "SELECT DISTINCT team,scope FROM org_snapshots UNION SELECT DISTINCT team,scope FROM memory_state"
    ).fetchall():
        bump(db, tuple(key))
    db.execute(
        """INSERT OR IGNORE INTO memory_samples SELECT team,scope,id,? FROM kn_memory_records WHERE kind='raw'""",
        (int(time.time()),),
    )
    db.execute(
        """INSERT OR IGNORE INTO org_review_due SELECT id,? FROM review_cases WHERE status='open'""",
        (int(time.time()) + 7 * 86400,),
    )


def revision(db, key):
    r = db.execute(
        "SELECT revision FROM memory_revisions WHERE team=? AND scope=?", key
    ).fetchone()
    return r[0] if r else 0


def bump(db, key):
    db.execute(
        """INSERT INTO memory_revisions VALUES(?,?,1) ON CONFLICT(team,scope)
        DO UPDATE SET revision=revision+1""",
        key,
    )


def invalidate(db, t, rule, version):
    scopes = db.execute(
        "SELECT DISTINCT scope FROM memory_rule_links WHERE team=? AND rule=? AND version=?",
        (t, rule, version),
    )
    for (s,) in scopes.fetchall():
        db.execute(
            """INSERT OR REPLACE INTO memory_state SELECT team,scope,step,'tainted_by_rule_change',?
                      FROM memory_rule_links WHERE team=? AND scope=? AND rule=? AND version=?""",
            (int(time.time()), t, s, rule, version),
        )
        retire(db, (t, s))


def retire(db, key):
    db.execute(
        "UPDATE org_snapshots SET state='needs_reeval' WHERE team=? AND scope=?", key
    )
    db.execute(
        """UPDATE org_generations SET state='needs_reeval' WHERE team=? AND scope=? AND state!='rolled_back'""",
        key,
    )
    bump(db, key)


def blocked(db, key):
    return {
        r[0]
        for r in db.execute(
            "SELECT step FROM memory_state WHERE team=? AND scope=? AND reason!='decayed'",
            key,
        )
    }


def link(db, key, step, refs):
    from org_knowledge import shape

    for ref in seq(refs, 0, 32):
        shape(ref, "rule version")
        args = (*key, text(ref["rule"]), num(ref["version"]))
        if not db.execute(
            "SELECT 1 FROM rules WHERE team=? AND scope=? AND rule=? AND version=? AND status='active'",
            args,
        ).fetchone():
            fail(409, "Trace dependency must name an active scoped rule version")
        db.execute(
            "INSERT OR IGNORE INTO memory_rule_links VALUES(?,?,?,?,?)",
            (*key, step, *args[2:]),
        )


def overdue(db, t, s):
    return [
        r[0]
        for r in db.execute(
            """SELECT c.id FROM review_cases c JOIN org_review_due d USING(id)
        WHERE c.team=? AND c.scope=? AND c.status='open' AND d.due<=? ORDER BY c.id""",
            (t, s, int(time.time())),
        )
    ]


def archive(db, key, d, decay=False):
    days = num(d.get("idle_days", 30))
    if days > 3650:
        fail(400, "Idle period too long")
    steps = seq(d.get("steps"), 1, 128)
    since = int(time.time()) - days * 86400
    archived = []
    from org_memory_runtime import Corpus

    corpus = Corpus(db, *key)
    cited = {r["step"] for e in corpus.all("citation") for r in e["references"]}
    low = {
        v["input"].get("step")
        for v in corpus.all("coevo_close")
        if isinstance(v["input"].get("reward"), (int, float))
        and v["input"]["reward"] < 0.25
    }
    for step in steps:
        step = text(step)
        sample = db.execute(
            "SELECT created FROM memory_samples WHERE team=? AND scope=? AND step=?",
            (*key, step),
        ).fetchone()
        if not sample:
            fail(404, "Unknown trace")
        if (
            step not in blocked(db, key)
            and step not in low
            and (step in cited or sample[0] > since)
        ):
            fail(409, "Trace is still in use")
        if decay and step in blocked(db, key):
            fail(409, "Stale memory may only be archived")
        db.execute(
            "INSERT OR REPLACE INTO memory_state VALUES(?,?,?,?,?)",
            (*key, step, "decayed" if decay else "archived", int(time.time())),
        )
        archived.append(step)
    if decay:
        bump(db, key)
    else:
        retire(db, key)
    return {"decayed" if decay else "archived": archived}


def active(db, key, kind):
    r = db.execute(
        "SELECT generation FROM org_generations WHERE team=? AND scope=? AND kind=? AND state='active'",
        (*key, kind),
    ).fetchone()
    return r[0] if r else 0


def candidate(db, key, kind, result, actor):
    generation = result["generation"]
    db.execute(
        "INSERT OR IGNORE INTO org_generations VALUES(?,?,?,?,?,?,'candidate',NULL,NULL)",
        (*key, kind, generation, active(db, key, kind), actor),
    )


def govern(db, key, member, role, d, *, evidence=None, inspect=False):
    kind = enum(d.get("kind", "native_generation"), {"native_generation", "generation"})
    gen = num(d.get("generation"))
    state = enum(d.get("transition"), {"validate", "shadow", "activate", "rollback"})
    item = db.execute(
        "SELECT * FROM org_generations WHERE team=? AND scope=? AND kind=? AND generation=?",
        (*key, kind, gen),
    ).fetchone()
    if not item:
        fail(404, "Generation is not registered")
    current = active(db, key, kind)
    expected = {
        "validate": "candidate",
        "shadow": "validated",
        "activate": "shadow",
        "rollback": "active",
    }[state]
    if item["state"] != expected or (state != "rollback" and current != item["parent"]):
        fail(409, "Generation or parent changed")
    if role != "reviewer" or member == item["author"]:
        fail(403, "Independent reviewer required")
    if inspect:
        return kind, gen, current
    params = (*key, kind, gen)
    if state in ("activate", "rollback"):
        if current:
            db.execute(
                "UPDATE org_generations SET state=? WHERE team=? AND scope=? AND kind=? AND generation=?",
                (
                    "rolled_back" if state == "rollback" else "standby",
                    *key,
                    kind,
                    current,
                ),
            )
        target = gen if state == "activate" else item["parent"]
        if target:
            db.execute(
                "UPDATE org_generations SET state='active' WHERE team=? AND scope=? AND kind=? AND generation=?",
                (*key, kind, target),
            )
    else:
        if evidence is None:
            fail(409, "Server evaluation is required")
        column = "validation" if state == "validate" else "shadow"
        db.execute(
            f"UPDATE org_generations SET state=?,{column}=? WHERE team=? AND scope=? AND kind=? AND generation=?",
            (
                "validated" if state == "validate" else "shadow",
                json.dumps(evidence),
                *params,
            ),
        )
    from org_workflow import audit

    audit(
        db,
        key[0],
        member,
        "generation-" + state,
        dict(scope=key[1], kind=kind, generation=gen, parent=current),
    )
    bump(db, key)
    return {"generation": gen, "active": active(db, key, kind), "transition": state}


def assess(reg, token, d, *, direct_identity=None):
    """Score an isolated scoped snapshot. Activate and rollback never wait for a model."""
    import sqlite3
    import org_access
    from org_memory_runtime import Corpus, SCHEMA as corpus_schema
    from org_generation_checks import compare

    scope = text(d.get("scope"))

    def principal(db):
        oid = org_access.introspect(token[5:]) if token.startswith("oidc:") else None
        team, member, role = reg.identity(db, token, oid, direct_identity=direct_identity)
        org_access.require_scope(db, team, member, scope, "review")
        return (team, scope), member, role

    scratch = sqlite3.connect(":memory:")
    try:
        scratch.executescript(corpus_schema + SCHEMA)
        from org_memory_freshness import recheck
        with reg.transaction() as db:
            key, member, role = principal(db)
            recheck(db, key)
        with reg.transaction(False) as db:
            key, member, role = principal(db)
            kind, gen, current = govern(db, key, member, role, d, inspect=True)
            before = revision(db, key)
            records = db.execute(
                """SELECT r.rowid,r.* FROM kn_memory_records r WHERE team=? AND scope=?
                AND kind IN ('raw','compilation','insight_id','feedback','native_generation','generation')
                AND NOT EXISTS(SELECT 1 FROM kn_derived_retirement d WHERE
                (r.team,r.scope,r.kind,r.id)=(d.team,d.scope,d.kind,d.id))""",
                key,
            )
            scratch.executemany(
                "INSERT INTO kn_memory_records(rowid,team,scope,kind,id,body) VALUES(?,?,?,?,?,?)",
                records,
            )
            scratch.executemany(
                "INSERT INTO memory_state VALUES(?,?,?,?,?)",
                db.execute("SELECT * FROM memory_state WHERE team=? AND scope=?", key),
            )
            scratch.executemany("INSERT INTO kn_dirty_steps VALUES(?,?,?,?,?)",
                                db.execute("SELECT * FROM kn_dirty_steps WHERE team=? AND scope=?",key))
        corpus = Corpus(scratch, *key)
        corpus.decayed = {r[0] for r in scratch.execute("SELECT step FROM memory_state WHERE reason='decayed'")}
        parent = corpus.get(kind, str(current)) if current else None
        evidence = compare(
            corpus,
            kind,
            corpus.get(kind, str(gen)),
            parent,
            shadow=d["transition"] == "shadow",
        )
        with reg.transaction() as db:
            if principal(db) != (key, member, role) or before != revision(db, key) or recheck(db,key,detect_only=True):
                fail(409, "Generation changed during evaluation")
            return govern(db, key, member, role, d, evidence=evidence)
    finally:
        scratch.close()
