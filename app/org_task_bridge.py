"""Project the listener's admitted, outcome-labelled cases into the local authorized team."""

import json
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
    from org_memory_runtime import Corpus, compile_trace, index_current

    cases = host_module("task_experience")
    mapped = {normal(p): s for p, s in workspaces.items()}
    old = {
        (scope, identity): (step, snapshot)
        for scope, identity, step, snapshot in db.execute(
            "SELECT scope,identity,step,snapshot FROM kn_personal_cases WHERE team=?",
            (team,),
        )
    }
    seen = set()
    touched = set()
    count = 0
    for case in cases.closed_cases(bank):
        scope = mapped.get(normal(case["workspace"]))
        if not scope:
            continue
        identity = json.dumps(case["identity"], ensure_ascii=False)
        key = (scope, identity)
        seen.add(key)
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
        if key in old:
            if old[key][1] == signature:
                continue
            freshness.mark(
                db, (team, scope), [old[key][0]], "personal task evidence revised"
            )
        corpus = Corpus(db, team, scope)
        number = db.execute(
            "SELECT coalesce(max(CAST(substr(id,6) AS INTEGER)),0)+1 FROM kn_memory_records WHERE team=? AND scope=? AND kind='raw'",
            (team, scope),
        ).fetchone()[0]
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
        count += 1
    for key, (step, _) in old.items():
        if key not in seen:
            freshness.mark(
                db,
                (team, key[0]),
                [step],
                "personal task outcome or workspace no longer eligible",
            )
            db.execute(
                "DELETE FROM kn_personal_cases WHERE team=? AND scope=? AND identity=?",
                (team, *key),
            )
    for scope in touched:
        index_current(Corpus(db, team, scope))
    return count


def sync(db, team, settings):
    workspaces = settings.get("task_workspaces")
    if not workspaces:
        return 0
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
