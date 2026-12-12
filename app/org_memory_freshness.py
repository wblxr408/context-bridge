"""Source bindings and deferred removal of derived memory on the existing ledger."""

import json
import time
from pathlib import Path

QUIET_SECONDS = 7 * 24 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS kn_memory_clock(team TEXT,scope TEXT,revision INTEGER NOT NULL,PRIMARY KEY(team,scope));
CREATE TRIGGER IF NOT EXISTS kn_memory_added AFTER INSERT ON kn_memory_records BEGIN
  INSERT INTO kn_memory_clock VALUES(NEW.team,NEW.scope,1) ON CONFLICT(team,scope) DO UPDATE SET revision=revision+1;
END;
CREATE TABLE IF NOT EXISTS kn_dirty_steps(team TEXT,scope TEXT,step TEXT,reason TEXT,at REAL,
 PRIMARY KEY(team,scope,step));
CREATE TABLE IF NOT EXISTS kn_derived_retirement(team TEXT,scope TEXT,kind TEXT,id TEXT,marked REAL,reason TEXT,
 purged REAL,PRIMARY KEY(team,scope,kind,id));
CREATE INDEX IF NOT EXISTS kn_due_retirement ON kn_derived_retirement(purged,marked);
CREATE TABLE IF NOT EXISTS kn_original_files(team TEXT,scope TEXT,source TEXT,root TEXT,path TEXT,
 PRIMARY KEY(team,scope,source));
CREATE TABLE IF NOT EXISTS kn_step_files(team TEXT,scope TEXT,step TEXT,source TEXT,stamp TEXT,
 PRIMARY KEY(team,scope,step,source));
CREATE TABLE IF NOT EXISTS kn_retired_versions(row INTEGER PRIMARY KEY,team TEXT,scope TEXT,kind TEXT,id TEXT,
 marked REAL,reason TEXT,body TEXT,purged REAL);
CREATE TABLE IF NOT EXISTS kn_file_observations(team TEXT,scope TEXT,step TEXT,source TEXT,stamp TEXT,
 PRIMARY KEY(team,scope,step,source));
CREATE TABLE IF NOT EXISTS kn_retirement_audit(team TEXT,scope TEXT,kind TEXT,id TEXT,marked REAL,reason TEXT,
 decision TEXT,PRIMARY KEY(team,scope,kind,id,marked));
"""


def register_original(db, team, scope, source, root, path):
    base = Path(root).resolve()
    file = (base / path).resolve()
    if file == base or not file.is_relative_to(base):
        return
    db.execute(
        "INSERT OR REPLACE INTO kn_original_files VALUES(?,?,?,?,?)",
        (team, scope, source, str(base), str(file.relative_to(base))),
    )


def source_stamp(root, path):
    try:
        base = Path(root)
        file = (base / path).resolve()
        if not file.is_relative_to(base):
            return None
        stat = file.stat()
        return json.dumps([stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns])
    except OSError:
        return None


def bind_notes(db, key, refs):
    import org_knowledge as k

    result = {}
    for ref in k.seq(refs, 0, 64):
        source = k.text(ref)
        file = db.execute(
            "SELECT root,path FROM kn_original_files WHERE team=? AND scope=? AND source=?",
            (*key, source),
        ).fetchone()
        stamp = source_stamp(*file) if file else None
        if not stamp:
            k.fail(409, "Bound note is unavailable in this project")
        result[source] = stamp
    return result


def recheck(db, key, *, step=None, detect_only=False):
    changed = set()
    for step, source, stamp, root, path in db.execute(
        """SELECT b.step,b.source,coalesce(o.stamp,b.stamp),f.root,f.path FROM kn_step_files b
        LEFT JOIN kn_original_files f USING(team,scope,source)
        LEFT JOIN kn_file_observations o USING(team,scope,step,source) WHERE b.team=? AND b.scope=?"""
        + (" AND b.step=?" if step is not None else ""),
        (*key,step) if step is not None else key,
    ):
        observed = (source_stamp(root, path) if root else None) or "missing"
        if observed != stamp:
            if detect_only:
                return True
            changed.add(step)
            db.execute(
                "INSERT OR REPLACE INTO kn_file_observations VALUES(?,?,?,?,?)",
                (*key, step, source, observed),
            )
    if not detect_only:
        mark(db, key, changed, "source note changed")
    return bool(changed)


def clock(db, key):
    row = db.execute(
        "SELECT revision FROM kn_memory_clock WHERE team=? AND scope=?", key
    ).fetchone()
    return row[0] if row else 0


def validate_bindings(db, team, scope, bindings):
    import org_knowledge as k

    for binding in k.seq(bindings, 0, 64):
        k.shape(binding, "rule version")
        rule, version = k.text(binding["rule"]), k.num(binding["version"])
        if not db.execute(
            "SELECT 1 FROM rules WHERE team=? AND scope=? AND rule=? AND version=? AND status='active'",
            (team, scope, rule, version),
        ).fetchone():
            k.fail(409, "Source rule is unavailable or no longer current")


def mark(db, key, steps, reason, at=None):
    steps = set(steps)
    if not steps:
        return
    import org_lifecycle
    org_lifecycle.retire(db, key)
    at = time.time() if at is None else at
    db.executemany(
        "INSERT INTO kn_dirty_steps VALUES(?,?,?,?,?) ON CONFLICT(team,scope,step) DO UPDATE SET at=excluded.at,reason=excluded.reason",
        ((*key, step, reason, at) for step in steps),
    )
    db.execute(
        "INSERT INTO kn_memory_clock VALUES(?,?,1) ON CONFLICT(team,scope) DO UPDATE SET revision=revision+1",
        key,
    )
    for kind, identity, body in db.execute(
        "SELECT kind,id,body FROM kn_memory_records WHERE team=? AND scope=?", key
    ):
        if kind not in {
            "compilation",
            "insight_id",
            "generation",
            "native_generation",
            "coevo_state",
            "coevo_open",
            "coevo_close",
            "evolution_checkpoint",
        } and not kind.startswith(("provider_index_", "native_bank_")):
            continue
        if kind in ("compilation", "insight_id") or kind.startswith("provider_index_"):
            if json.loads(body).get("step", identity) not in steps:
                continue
        record = json.loads(body)
        info = {
            k: record[k]
            for k in ("step", "ordinal", "generation", "parent", "winner", "event")
            if k in record
        }
        if kind in {"coevo_open", "coevo_close"}:
            info.update(
                {
                    k: v
                    for k, v in record.get("input", {}).items()
                    if k in {"query", "op", "event", "step", "reward", "success"}
                }
            )
            info["exposed"] = [h["id"] for h in record.get("hits", []) if "id" in h]
            if kind == "coevo_close":
                db.execute(
                    "INSERT OR IGNORE INTO kn_memory_records VALUES(?,?,'task_audit',?,?)",
                    (*key, identity, json.dumps(info, ensure_ascii=False)),
                )
        db.execute(
            "INSERT OR IGNORE INTO kn_retirement_audit VALUES(?,?,?,?,?,?,?)",
            (*key, kind, identity, at, reason, json.dumps(info, ensure_ascii=False)),
        )
        # Provider snapshots, evolution programs and pending interactions can combine
        # multiple steps. Retire the snapshot as a unit rather than serving partial state.
        db.execute(
            """INSERT INTO kn_derived_retirement VALUES(?,?,?,?,?,?,NULL)
            ON CONFLICT(team,scope,kind,id) DO UPDATE SET marked=excluded.marked,reason=excluded.reason
            WHERE kn_derived_retirement.purged IS NULL""",
            (*key, kind, identity, at, reason),
        )
    for archive, kind, identity, body in db.execute(
        "SELECT row,kind,id,body FROM kn_retired_versions WHERE team=? AND scope=? AND purged IS NULL",
        key,
    ):
        if (
            kind not in {"compilation", "insight_id"}
            and not kind.startswith("provider_index_")
        ) or json.loads(body).get("step", identity) in steps:
            db.execute(
                "UPDATE kn_retired_versions SET marked=? WHERE row=?", (at, archive)
            )


def invalidate_rule(db, team, scope, rule, version):
    steps = {
        r[0]
        for r in db.execute(
            """SELECT json_extract(compilation,'$.step_id') FROM kn_run_traces
            WHERE team=? AND rule=? AND version=?""",
            (team, rule, version),
        )
    }
    source = db.execute(
        "SELECT source FROM rules WHERE team=? AND rule=? AND version=?",
        (team, rule, version),
    ).fetchone()
    already = {
        r[0]
        for r in db.execute(
            "SELECT step FROM kn_dirty_steps WHERE team=? AND scope=?", (team, scope)
        )
    }
    for identity, body in db.execute(
        "SELECT id,body FROM kn_memory_records WHERE team=? AND scope=? AND kind='raw'",
        (team, scope),
    ):
        raw = json.loads(body)
        if (
            (
                identity in already
                and any(b["rule"] == rule for b in raw.get("source_bindings", []))
            )
            or {"rule": rule, "version": version} in raw.get("source_bindings", [])
            or (source and raw.get("result") == source[0] and raw.get("task") == rule)
        ):
            steps.add(identity)
    mark(db, (team, scope), steps, "rule version retired")


def collect(db, now=None):
    now = time.time() if now is None else now
    due = db.execute(
        """SELECT team,scope,kind,id FROM kn_derived_retirement
        WHERE purged IS NULL AND marked<=? ORDER BY marked LIMIT 512""",
        (now - QUIET_SECONDS,),
    ).fetchall()
    for key in due:
        db.execute(
            "DELETE FROM kn_memory_records WHERE team=? AND scope=? AND kind=? AND id=?",
            tuple(key),
        )
        db.execute(
            "UPDATE kn_derived_retirement SET purged=? WHERE team=? AND scope=? AND kind=? AND id=?",
            (now, *key),
        )
    archives = db.execute(
        "UPDATE kn_retired_versions SET body=NULL,purged=? WHERE purged IS NULL AND marked<=?",
        (now, now - QUIET_SECONDS),
    ).rowcount
    return {"deleted": len(due) + archives}


def publish_record(db, record):
    team, scope, kind, identity, body = record
    key = (team, scope, kind, identity)
    old = db.execute(
        "SELECT marked,reason,purged FROM kn_derived_retirement WHERE team=? AND scope=? AND kind=? AND id=?",
        key,
    ).fetchone()
    if old:
        db.execute(
            """INSERT INTO kn_retired_versions(team,scope,kind,id,marked,reason,body,purged)
            VALUES(?,?,?,?,?,?,(SELECT body FROM kn_memory_records WHERE (team,scope,kind,id)=(?,?,?,?)),?)""",
            (*key, old[0], old[1], *key, old[2]),
        )
        db.execute(
            "DELETE FROM kn_derived_retirement WHERE (team,scope,kind,id)=(?,?,?,?)",
            key,
        )
        db.execute(
            "DELETE FROM kn_memory_records WHERE (team,scope,kind,id)=(?,?,?,?)", key
        )
    db.execute("INSERT INTO kn_memory_records VALUES(?,?,?,?,?)", record)
    if kind == "coevo_close":
        value = json.loads(body).get("input", {})
        facts = {
            key: value[key]
            for key in ("op", "event", "step", "reward", "success")
            if key in value
        }
        db.execute(
            "INSERT OR IGNORE INTO kn_memory_records VALUES(?,?,'task_audit',?,?)",
            (team, scope, identity, json.dumps(facts, ensure_ascii=False)),
        )


def maintain(reg):
    with reg.transaction() as db:
        for key in list(db.execute("SELECT DISTINCT team,scope FROM kn_step_files")):
            recheck(db, tuple(key))
        result = collect(db)
    with reg.transaction(write=False) as db:
        profiles = list(db.execute("SELECT team,settings FROM vc_bindings"))
    import org_task_bridge

    for team, settings in profiles:
        if settings:
            with reg.transaction() as db:
                org_task_bridge.sync(
                    db, team, json.loads(Path(settings).read_text(encoding="utf-8-sig"))
                )
    return result


def retire_note_imports(db, team):
    """The old vault importer used note publication status as a proxy for task outcome."""
    groups = {}
    for scope, step in db.execute(
        """SELECT DISTINCT m.scope,m.id FROM kn_memory_records m JOIN rules r
        ON r.team=m.team AND r.scope=m.scope AND r.source=json_extract(m.body,'$.result')
        AND r.rule=json_extract(m.body,'$.task')
        WHERE m.team=? AND m.kind='raw' AND json_extract(m.body,'$.task_case') IS NULL
        AND NOT EXISTS(SELECT 1 FROM kn_dirty_steps d WHERE (d.team,d.scope,d.step)=(m.team,m.scope,m.id))""",
        (team,),
    ):
        groups.setdefault(scope, []).append(step)
    for scope, steps in groups.items():
        mark(
            db,
            (team, scope),
            steps,
            "imported note status is not a terminal task outcome",
        )


def visible_records(db, key):
    return db.execute(
        """SELECT r.* FROM kn_memory_records r WHERE r.team=? AND r.scope=?
        AND NOT EXISTS (SELECT 1 FROM kn_derived_retirement d WHERE
        (d.team,d.scope,d.kind,d.id)=(r.team,r.scope,r.kind,r.id)) ORDER BY r.rowid""",
        key,
    )
