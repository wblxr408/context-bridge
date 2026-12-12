"""Project the listener's admitted, outcome-labelled cases into the local authorized team."""

import json
import logging
import os
from pathlib import Path
import sqlite3

from org_personal_runtime import host_module
import org_memory_freshness as freshness


SCHEMA = """CREATE TABLE IF NOT EXISTS kn_personal_cases(team TEXT,scope TEXT,identity TEXT,step TEXT,snapshot TEXT,
PRIMARY KEY(team,scope,identity))"""


def normal(path):
    return os.path.normcase(os.path.normpath(path))


def ingest_cases(db, team, bank, workspaces):
    from org_intelligence import enforce_quota
    from org_rules import RegistryError

    cases = host_module("task_experience") if workspaces else None
    mapped = {normal(p): s for p, s in workspaces.items()}
    old = {
        (scope, identity): (step, snapshot)
        for scope, identity, step, snapshot in db.execute(
            "SELECT scope,identity,step,snapshot FROM kn_personal_cases WHERE team=?",
            (team,),
        )
    }
    unchanged = set()
    additions = []
    for case in cases.closed_cases(bank) if cases else ():
        scope = mapped.get(normal(case["workspace"]))
        if not scope:
            continue
        identity = json.dumps(case["identity"], ensure_ascii=False)
        key = (scope, identity)
        if key in unchanged:
            continue
        signature = json.dumps(
            [
                case["event"],
                case["outcome"],
                [t["event"] for t in case["turns"]],
                case["insights"],
            ],
            ensure_ascii=False,
            sort_keys=True,
        )
        if key in old and old[key][1] == signature:
            saved = db.execute("""SELECT body FROM kn_memory_records WHERE team=? AND scope=?
                                AND kind='raw' AND id=?""", (team,scope,old[key][0])).fetchone()
            original = json.loads(saved[0]) if saved else {}
            if all(case[name]==original.get(name) for name in ("task","turns","result")):
                unchanged.add(key)
                continue
        additions.append((scope, identity, signature, case))

    # Withdrawals must not be rolled back when an incoming projection hits capacity.
    retired = {}
    for (scope, identity), (step, _) in old.items():
        if (scope,identity) not in unchanged:
            retired.setdefault(scope,[]).append(step)
            db.execute("DELETE FROM kn_personal_cases WHERE team=? AND scope=? AND identity=?",
                       (team,scope,identity))
    for scope, steps in retired.items():
        freshness.mark(db, (team,scope), steps, "personal task evidence changed or no longer eligible")
    if not additions:
        return 0
    db.execute("SAVEPOINT task_projection")
    try:
        _store(db,team,cases,additions)
        enforce_quota(db,team)
    except Exception as exc:
        db.execute("ROLLBACK TO task_projection")
        if not isinstance(exc, RegistryError) or exc.status != 429:
            raise
        logging.warning("Deferred %d personal task projections due to team quota",len(additions))
        return 0
    finally:
        db.execute("RELEASE task_projection")
    return len(additions)


def _store(db,team,cases,additions):
    from org_memory_runtime import Corpus, compile_trace, index_current
    touched = set()
    sequence = {}
    for scope, identity, signature, case in additions:
        corpus = Corpus(db, team, scope)
        if scope not in sequence:
            sequence[scope] = db.execute(
                "SELECT coalesce(max(CAST(substr(id,6) AS INTEGER)),0) FROM kn_memory_records WHERE team=? AND scope=? AND kind='raw'",
                (team, scope),
            ).fetchone()[0]
        sequence[scope] += 1
        number = sequence[scope]
        step = f"step-{number:04d}"
        raw = {
            "step": step,
            "task": case["task"],
            "turns": case["turns"],
            "result": case["result"],
            "outcome": case["outcome"],
            "task_case": {
                "id": identity,
                "outcome": case["outcome"],
                "outcome_source": "native_task_status",
            },
        }
        cases.require_outcome(raw["task_case"])
        corpus.put("raw", step, raw)
        items = [
            {k: v for k, v in i.items() if k != "source"} for i in case["insights"][:3]
        ]
        if items:
            compile_trace(
                corpus,
                raw,
                {
                    "analysis": [
                        {"claim": i["quote"], "turn": i["turn"]} for i in items
                    ],
                    "insights": items,
                },
            )
            for source in {i["source"] for i in case["insights"][:3]}:
                record = db.execute(
                    "SELECT root,path FROM kn_original_files WHERE team=? AND scope=? AND source=?",
                    (team, scope, source),
                ).fetchone()
                if record:
                    db.execute(
                        "INSERT OR IGNORE INTO kn_step_files VALUES(?,?,?,?,?)",
                        (team, scope, step, source, freshness.source_stamp(*record)),
                    )
            touched.add(scope)
        db.execute(
            "INSERT OR REPLACE INTO kn_personal_cases VALUES(?,?,?,?,?)",
            (team, scope, identity, step, signature),
        )
    for scope in touched:
        index_current(Corpus(db, team, scope))


def sync(db, team, settings):
    workspaces = settings.get("task_workspaces")
    if workspaces is None:
        return 0
    if not isinstance(workspaces,dict) or any(not isinstance(k,str) or not k or not isinstance(v,str)
                                              or not v.strip() for k,v in workspaces.items()):
        raise ValueError("Invalid workspace mapping")
    if not workspaces:
        return ingest_cases(db, team, None, {})
    home = Path(
        os.environ.get(
            "ENGINEERING_MEMORY_HOME",
            Path.home() / ".codex/services/engineering-memory",
        )
    )
    bank = sqlite3.connect(
        (home / "state.sqlite").resolve().as_uri() + "?mode=ro", uri=True, timeout=10
    )
    try:
        bank.execute("BEGIN")
        return ingest_cases(db, team, bank, workspaces)
    finally:
        bank.close()
