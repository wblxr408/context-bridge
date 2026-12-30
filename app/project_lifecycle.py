"""Owner-controlled project lifecycle in the listener's existing SQLite database."""

from collections import Counter
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import uuid4

import admission
import archive_methods
from admission import canonical_scope
from checkpoint_lifecycle import safe_path, gate
from knowledge_dedup import _json, ensure_schema as _ensure_schema, invalidate_dependents, remove_evidence, tables, transaction
from knowledge_lifecycle import build_view, document_hash, source_hash

COLD = {"completed", "retired"}
SNAPSHOTS = {"codex_session", "coding_session", "checkpoint", "session_checkpoint"}
MACHINE = SNAPSHOTS | {"task_record", "worklog", "progress", "todo"}
SCHEMA = (
    archive_methods.SCHEMA,
    """CREATE TABLE IF NOT EXISTS project_lifecycle_registry(
        project_id TEXT PRIMARY KEY, state TEXT NOT NULL, lifecycle_revision INTEGER NOT NULL DEFAULT 1,
        missing_observations INTEGER NOT NULL DEFAULT 0, first_missing_at REAL, last_confirmed_present_at REAL,
        last_activity_at REAL, completed_at REAL, retired_at REAL, reason TEXT, updated_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS project_workspace_instances(
        project_id TEXT NOT NULL, root_path TEXT NOT NULL, presence_state TEXT NOT NULL, volume_id TEXT,
        git_common_dir TEXT, missing_streak INTEGER NOT NULL DEFAULT 0, last_probed_at REAL NOT NULL,
        last_present_at REAL, PRIMARY KEY(project_id,root_path))""",
    """CREATE TABLE IF NOT EXISTS project_lifecycle_events(
        event_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, project_id TEXT NOT NULL, event_type TEXT NOT NULL,
        expected_revision INTEGER, applied_revision INTEGER, origin_json TEXT NOT NULL,
        occurred_at REAL NOT NULL, recorded_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS knowledge_triage_records(
        path TEXT NOT NULL, project_id TEXT NOT NULL, document_hash TEXT NOT NULL, lifecycle_revision INTEGER NOT NULL,
        decision TEXT NOT NULL, reusable_score INTEGER NOT NULL, historical_score INTEGER NOT NULL,
        pruning_score INTEGER NOT NULL, protections_json TEXT NOT NULL, reasons_json TEXT NOT NULL,
        sanitized_method_json TEXT, evaluated_at REAL NOT NULL, PRIMARY KEY(path,project_id))""",
    """CREATE TABLE IF NOT EXISTS knowledge_quarantine_records(
        operation_id TEXT PRIMARY KEY, path TEXT NOT NULL, permalink TEXT NOT NULL, project_id TEXT NOT NULL,
        document_hash TEXT NOT NULL, review_id INTEGER, lifecycle_revision INTEGER NOT NULL, state TEXT NOT NULL,
        quarantine_path TEXT NOT NULL, quarantined_at REAL NOT NULL, purge_after REAL NOT NULL,
        summary_permalink TEXT, summary_revision INTEGER, restored_at REAL, purged_at REAL, reason TEXT)""",
    """CREATE TABLE IF NOT EXISTS knowledge_retention_tombstones(
        permalink TEXT PRIMARY KEY, path TEXT NOT NULL, project_id TEXT NOT NULL, document_hash TEXT NOT NULL,
        operation_id TEXT NOT NULL, summary_permalink TEXT, purged_at REAL NOT NULL)""",
)


def ensure_schema(db):
    _ensure_schema(db, SCHEMA)


def _now(now):
    if now is None:
        return time.time()
    if isinstance(now, str):
        from knowledge_lifecycle import instant
        parsed = instant(now)
        if parsed is None:
            raise ValueError("invalid occurred_at timestamp")
        return parsed.timestamp()
    return float(now)


def _id(project):
    value = canonical_scope(project)
    if value in {"unknown", "global"}:
        raise ValueError("a specific project scope is required")
    return value


def _rows(cursor):
    fields = [d[0] for d in cursor.description]
    return [dict(zip(fields, r)) for r in cursor]


def project_status(db, project_id=None):
    ensure_schema(db)
    if project_id is None:
        return _rows(db.execute("SELECT * FROM project_lifecycle_registry ORDER BY project_id"))
    project = _id(project_id)
    rows = _rows(db.execute("SELECT * FROM project_lifecycle_registry WHERE project_id=?", (project,)))
    return (
        rows[0]
        if rows
        else dict(
            project_id=project,
            state="active",
            lifecycle_revision=1,
            missing_observations=0,
            first_missing_at=None,
        )
    )


def _register(db, project, now):
    db.execute(
        """INSERT OR IGNORE INTO project_lifecycle_registry(project_id,state,updated_at)
                  VALUES(?,'active',?)""",
        (project, now),
    )


def _check(row, expected):
    if expected is not None and (type(expected) is not int or row["lifecycle_revision"] != expected):
        raise ValueError("lifecycle_revision_mismatch")


def _changed(db):
    if "memory_catalog_state" in tables(db):
        db.execute("UPDATE memory_catalog_state SET revision=revision+1")


def apply_lifecycle_event(db, envelope):
    ensure_schema(db)
    event = dict(envelope)
    project = _id(event["project_id"])
    event_id = event["event_id"]
    kind = event.get("event_type") or event.get("type") or ""
    expected = event.get("expected_revision")
    if expected is None and "expected_project_revision" in event:
        expected = event.get("expected_project_revision")
    now = _now(event.get("occurred_at"))
    digest = sha256(_json(event).encode()).hexdigest()
    with transaction(db):
        prior = db.execute(
            """SELECT payload_hash,applied_revision FROM project_lifecycle_events
                              WHERE event_id=?""",
            (event_id,),
        ).fetchone()
        if prior and prior[0] != digest:
            raise ValueError("event_identity_conflict")
        normalized_kind = kind.removeprefix("project.").removeprefix("project_").removesuffix("_project")
        state = {
            "complete": "completed",
            "completed": "completed",
            "retire": "retired",
            "retired": "retired",
            "reopen": "active",
            "reopened": "active",
        }.get(normalized_kind)
        if not state or not event_id or not str(event.get("reason") or "").strip():
            raise ValueError("invalid lifecycle event")
        if prior:
            revision = prior[1]
        else:
            _register(db, project, now)
            row = project_status(db, project)
            _check(row, expected)
            revision = row["lifecycle_revision"] + 1
            db.execute(
                """UPDATE project_lifecycle_registry SET state=?,lifecycle_revision=?,
                missing_observations=0,first_missing_at=NULL,completed_at=?,retired_at=?,reason=?,updated_at=?
                WHERE project_id=?""",
                (
                    state,
                    revision,
                    now if state == "completed" else None,
                    now if state == "retired" else None,
                    event["reason"],
                    now,
                    project,
                ),
            )
            db.execute(
                "INSERT INTO project_lifecycle_events VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    digest,
                    project,
                    kind,
                    expected,
                    revision,
                    _json(event.get("origin") or {}),
                    now,
                    time.time(),
                ),
            )
            _changed(db)
        return dict(
            type="project_lifecycle_event",
            event_id=event_id,
            project_id=project,
            state=state,
            applied_revision=revision,
            lifecycle_revision=revision,
            idempotent=bool(prior),
        )


def _transition(db, project, kind, reason, expected, event_id, origin, now):
    event = dict(
        project_id=_id(project),
        event_id=event_id or uuid4().hex,
        event_type=kind,
        reason=reason,
        expected_revision=expected,
        origin=origin or {},
    )
    if now is not None:
        event["occurred_at"] = now
    return apply_lifecycle_event(db, event)


def complete_project(db, project_id, *, reason, expected_revision=None, event_id=None, origin=None, now=None):
    return _transition(db, project_id, "complete", reason, expected_revision, event_id, origin, now)


def retire_project(db, project_id, *, reason, expected_revision=None, event_id=None, origin=None, now=None):
    return _transition(db, project_id, "retire", reason, expected_revision, event_id, origin, now)


def reopen_project(db, project_id, *, reason, expected_revision=None, event_id=None, origin=None, now=None):
    return _transition(db, project_id, "reopen", reason, expected_revision, event_id, origin, now)


def probe_workspace_root(root_path, *, probe_fn=None):
    path = Path(root_path)

    def probe(p):
        try:
            if probe_fn:
                return probe_fn(p)
            p.stat()  # Path.exists may silently swallow access and device errors
            return True
        except FileNotFoundError as exc:
            if getattr(exc, "winerror", None) in {53, 64, 67, 121, 1231}:
                return "unavailable_volume"
            return False

    try:
        present = probe(path)
        if isinstance(present, str):
            return (
                present
                if present in {"present", "missing", "access_denied", "unavailable_volume"}
                else "unavailable_volume"
            )
        if present:
            return "present"
        if path.anchor:
            volume = probe(Path(path.anchor))
            if volume == "access_denied":
                return volume
            if volume is not True and volume != "present":
                return "unavailable_volume"
        parent = probe(path.parent)
        if parent == "access_denied":
            return parent
        if parent is True or parent == "present":
            return "missing"
    except PermissionError:
        return "access_denied"
    except OSError:
        pass
    return "unavailable_volume"


def _worktrees(root, common):
    """Only follow worktrees of the checkout itself, never an enclosing repository."""
    dot = Path(root) / ".git"
    if not common and not dot.exists():
        return None, []

    def git(*args):
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            check=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.decode("utf8")

    try:
        if dot.exists():
            common = git("-C", root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        listing = git("--git-dir", common, "worktree", "list", "--porcelain", "-z")
        return common, [field[9:] for field in listing.split("\0") if field.startswith("worktree ")]
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return common, None


def _workspace(db, project, root, common=None):
    db.execute(
        """INSERT OR IGNORE INTO project_workspace_instances
        (project_id,root_path,presence_state,volume_id,git_common_dir,last_probed_at)
        VALUES(?,?,'unknown',?,?,0)""",
        (project, str(Path(root)), Path(root).anchor, common),
    )


def _observe(db, project, now, minimum, days):
    row = project_status(db, project)
    states = set(
        r[0]
        for r in db.execute(
            "SELECT presence_state FROM project_workspace_instances WHERE project_id=?", (project,)
        )
    )
    old = row["state"]
    if old in COLD:
        return
    if "present" in states:
        new, count, first = "active", 0, None
        db.execute(
            "UPDATE project_lifecycle_registry SET last_confirmed_present_at=? WHERE project_id=?",
            (now, project),
        )
    elif states == {"missing"}:
        first = row["first_missing_at"]
        if first is None:
            first = now
        count = row["missing_observations"] + 1
        new = "retired_candidate" if count >= minimum and now - first >= days * 86400 else "missing_observed"
    else:
        return
    db.execute(
        """UPDATE project_lifecycle_registry SET state=?,missing_observations=?,first_missing_at=?,
        lifecycle_revision=lifecycle_revision+?,updated_at=? WHERE project_id=?""",
        (new, count, first, int(new != old), now, project),
    )
    if new != old:
        _changed(db)


def visibility(db):
    names = tables(db)
    states, tombstones, held = {}, set(), set()
    if "project_lifecycle_registry" in names:
        states = dict(db.execute("SELECT project_id,state FROM project_lifecycle_registry"))
    if "knowledge_retention_tombstones" in names:
        tombstones.update(
            tuple(r) for r in db.execute("SELECT permalink,document_hash FROM knowledge_retention_tombstones")
        )
    if "knowledge_quarantine_records" in names:
        for link, digest, state in db.execute("""SELECT permalink,document_hash,state
                FROM knowledge_quarantine_records WHERE state!='restored'"""):
            (tombstones if state == "purged" else held).add((link, digest))
    return states, tombstones, held


def machine_managed(meta):
    return (
        meta.get("managed_by") == "engineering-memory"
        or meta.get("automatic_capture") is True
        or meta.get("type") in MACHINE
    )


def _scopes(memory, note):
    result = set()
    meta = note["meta"]
    for value in (
        note["scope"],
        meta.get("project_scope"),
        meta.get("scope"),
        meta.get("project_id"),
        meta.get("projects"),
        meta.get("project_ids"),
        meta.get("scopes"),
    ):
        if not value:
            continue
        for item in value if isinstance(value, list) else [value]:
            result.add(canonical_scope(memory.resolve_scope(item)))
    return result


def _readers(memory, notes, now):
    refs = set()
    for n in notes:
        if n.get("_retention_state"):
            continue
        deps = n["meta"].get("depends_on", [])
        deps = deps if isinstance(deps, list) else [deps]
        for item in deps + re.findall(r"(?im)^\s*[-*]?\s*depends_on\s*:?\s*\[\[([^\]|]+)", n["content"]):
            refs.add(str(item).strip("[]").split("|")[0].removeprefix("memory://"))
    data = safe_path(memory.state.parent, "checkpoint-lifecycle.json")
    state = json.loads(data.read_text(encoding="utf8")) if data.exists() else {}
    sessions = set(state.get("active_sessions", []))
    sessions.update(
        s
        for s, leases in state.get("session_leases", {}).items()
        if any(v["expires"] > now for v in leases.values())
    )
    return refs, sessions, set(state.get("pinned", []))


def _protections(memory, n, project, readers, disputed=False):
    refs, sessions, pinned = readers
    m, review = n["meta"], n["_admission"]
    result = []
    if not machine_managed(m):
        result.append("human")
    if m.get("pinned") or m.get("in_use") or n["permalink"] in pinned:
        result.append("pinned")
    if refs.intersection({n["title"], n["path"], n["path"].removesuffix(".md"), n["permalink"]}):
        result.append("dependency")
    if _scopes(memory, n) != {project}:
        result.append("shared_scope")
    if (
        disputed
        or m.get("status") == "disputed"
        or m.get("disputed")
        or n.get("_assertion_state") == "disputed"
    ):
        result.append("disputed")
    if review["decision"] == "candidate" and review["review_id"] is not None:
        result.append("changed_review")
    if m.get("active_session") or m.get("session_active") or m.get("session_id") in sessions:
        result.append("active_session")
    if m.get("type") in SNAPSHOTS:
        result.append("checkpoint_owner")
    if m.get("memory_event") or n.get("_retention_state"):
        result.append("retained_identity")
    return result


_PRIVATE = re.compile(
    r"(?i)(?:[a-z]:[\\/]|\\\\|(?<![\w:])/)[^\s,;]+|"
    r"(?:user(?:name)?|password|passwd|credential|token|api[_-]?key|secret|authorization)"
    r"\s*[:=]\s*(?:bearer\s+)?[^\s,;]+|"
    r"\bbearer\s+\S+|\b(?:sk-|gh[pousr]_|AKIA)[\w.-]+|[\w.+-]+@[\w.-]+\.\w+"
)


def _sanitize(method, project):
    from knowledge_index import _safe

    if not method:
        return None
    clean = {}
    for role, values in method.items():
        clean[role] = []
        for value in values:
            text = _PRIVATE.sub("[redacted]", value)
            text = re.sub(re.escape(project), "[project]", text, flags=re.I)
            if _PRIVATE.search(text) or not _safe(text):
                return None
            clean[role].append(text)
    return clean


def _score(memory, n, project, readers, shared, view, duplicates, hashes):
    from knowledge_facts import rule
    from knowledge_units import qualifications

    meta = {**n["meta"], **n.get("_effective_meta", {})}
    accepted = n["_admission"]["decision"] == "accepted"
    verified = accepted and meta.get("status") == "verified"
    kind = meta.get("knowledge_kind") or meta.get("type")
    protections = _protections(memory, n, project, readers, view["state"] == "disputed")
    method = rule(admission.current_content(n), note=n)
    procedure = bool(method and all(method.get(k) for k in ("when", "action", "verify")))
    clean = _sanitize(method, project)
    constraints = bool(qualifications(n) or method and method.get("avoid") or meta.get("constraints"))
    reusable = (verified, n["permalink"] in shared, procedure, constraints, bool(clean))
    decision = kind in {"decision", "architecture", "architectural_decision", "milestone"} or bool(
        meta.get("decision")
    )
    rationale = bool(kind == "architecture" or meta.get("rationale") or meta.get("rejected_alternatives"))
    duplicate = duplicates[n["content"]] > 1 or bool(meta.get("duplicate"))
    historical = (
        decision,
        rationale,
        verified or kind == "postmortem",
        bool(n.get("links") or meta.get("depends_on") or meta.get("references")),
        not duplicate,
    )
    obsolete = (
        kind in MACHINE
        or kind in {"ephemeral", "snapshot"}
        or meta.get("status") in {"obsolete", "superseded", "duplicate", "ephemeral"}
        or any(meta.get(k) for k in ("obsolete", "ephemeral", "snapshot", "duplicate", "superseded_by"))
        or view["state"] in {"duplicate", "superseded"}
    )
    covered = bool(meta.get("covered_by") or meta.get("trivial") or duplicate or len(n["content"]) <= 240)
    pruning = (
        "human" not in protections,
        "shared_scope" not in protections,
        obsolete,
        covered,
        not set(protections).intersection({"dependency", "pinned", "active_session"}),
    )

    def total(weights, features):
        return sum(w for w, flag in zip(weights, features) if flag)

    r = total((30, 25, 20, 15, 10), reusable)
    h = total((30, 25, 20, 15, 10), historical)
    p = total((25, 25, 20, 15, 15), pruning)
    action = "hold"
    if not set(protections).intersection({"changed_review", "disputed", "retained_identity", "shared_scope"}):
        if verified and clean and (r >= 75 or procedure):
            action = "reusable_candidate"
        elif h >= 50 or accepted and (decision or kind == "postmortem"):
            action = "archive_historical"
        elif p >= 85 and r < 50 and h < 35 and not protections:
            action = "quarantine_candidate"
    reasons = dict(
        review_id=n["_admission"]["review_id"], reusable=reusable, historical=historical, pruning=pruning
    )
    if action == "quarantine_candidate":
        try:
            original = safe_path(memory.vault, n["path"])
            reasons["raw_digest"] = sha256(original.read_bytes()).hexdigest()
        except (ValueError, OSError):
            action = "hold"
            protections.append("unsafe_source")
    return dict(
        path=n["path"],
        permalink=n["permalink"],
        document_hash=source_hash(n, hashes),
        decision=action,
        reusable_score=r,
        historical_score=h,
        pruning_score=p,
        protections=protections,
        reasons=reasons,
        sanitized_method=clean if action == "reusable_candidate" else None,
    )


def _sources(memory, notes, project):
    return [
        n for n in notes if n["meta"].get("type") != "project_retrospective" and project in _scopes(memory, n)
    ]


def _evaluate(memory, project, notes, now, hashes=None):
    from knowledge_transfer import shared

    readers = _readers(memory, notes, now)
    support = {c["source"] for _, group in shared(memory, notes) if len(group)>1 for c in group}
    sources = _sources(memory, notes, project)
    # Compute intrinsic conflicts even after project visibility has gone cold.
    view = build_view(sources, project_states={project: "active"})
    duplicates = Counter(n["content"] for n in sources)
    return [_score(memory, n, project, readers, support, view[n["path"]], duplicates, hashes) for n in sources]


def triage_project(memory, project_id, *, now=None):
    db, project, now = memory.db, _id(memory.resolve_scope(project_id, refresh=True)), _now(now)
    ensure_schema(db)
    with memory.lock, memory.catalog.transaction():
        _register(db, project, now)
        row = project_status(db, project)
        revision = row["lifecycle_revision"]
        hashes = {}
        notes = memory._source_view(reviewed_only=False, hashes=hashes)
        scores = _evaluate(memory, project, notes, now, hashes)
        groups = {
            "reusable_candidate": "reusable_candidates",
            "archive_historical": "archive_candidates",
            "quarantine_candidate": "quarantine_candidates",
            "hold": "held",
        }
        result = dict(
            project_id=project,
            state=row["state"],
            lifecycle_revision=revision,
            counts=dict(Counter(x["decision"] for x in scores)),
        )
        result.update({k: [] for k in groups.values()})
        db.execute("DELETE FROM knowledge_triage_records WHERE project_id=?", (project,))
        for x in scores:
            result[groups[x["decision"]]].append(x)
            db.execute(
                "INSERT INTO knowledge_triage_records VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    x["path"],
                    project,
                    x["document_hash"],
                    revision,
                    x["decision"],
                    x["reusable_score"],
                    x["historical_score"],
                    x["pruning_score"],
                    _json(x["protections"]),
                    _json(x["reasons"]),
                    _json(x["sanitized_method"]) if x["sanitized_method"] else None,
                    now,
                ),
            )
        return result


def close_project(memory, project_id, *, retire, reason, expected_revision=None):
    """One owner CLI operation. A retry in the same closed revision reuses its receipt."""
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    project = _id(memory.resolve_scope(project_id, refresh=True))
    state = "retired" if retire else "completed"
    transition = retire_project if retire else complete_project
    with memory.lock, memory.catalog.transaction():
        current = project_status(memory.db, project)
        if current["state"] == state:
            revision = current["lifecycle_revision"]
            previous = memory.db.execute(
                "SELECT event_id,expected_revision FROM project_lifecycle_events "
                "WHERE project_id=? AND applied_revision=?", (project, revision)
            ).fetchone()
            if not previous or not str(reason or "").strip():
                raise ValueError("invalid lifecycle event")
            if type(expected_revision) is not int or expected_revision != previous[1]:
                _check(current, expected_revision)
            result = dict(type="project_lifecycle_event", event_id=previous[0], project_id=project,
                          state=state, applied_revision=revision, lifecycle_revision=revision, idempotent=True)
        else:
            result = transition(memory.db, project, reason=reason, expected_revision=expected_revision)
        summary = archive_project_history(memory, project)
    return dict(result, counts=summary["counts"], retrospective=summary,
                cross_project=reconcile_project_methods(memory))


def reconcile_project_methods(memory):
    """Refresh derived, non-injectable methods after lifecycle or source changes."""
    from project_methods import reconcile

    return reconcile(memory)


def _review_methods(memory, project, notes, report):
    """Consolidate reviewed project evidence without granting cross-project access."""
    from knowledge_transfer import reviewed_methods

    candidates = {x["path"]: x["sanitized_method"] for x in report["reusable_candidates"]}
    notes = archive_methods.with_retained(memory, notes, project)
    for n in notes:
        if n.get("_compacted"):
            from knowledge_facts import rule
            candidates[n["path"]] = rule(n["content"], note=n)
    if not candidates:
        return []
    groups = {}
    # Ignore only this project's new cold status. Check expiry, supersession,
    # conflicts, review evidence and owner holds against the whole source set.
    sources = sorted(_sources(memory, notes, project), key=lambda n: n["path"])
    for path, key, item in reviewed_methods(memory, sources, project_states={project: "active"}):
        if (item["scope"] != project or candidates.get(path) != item["rule"]
                or _PRIVATE.search(_json(item["conditions"]))):
            continue
        method = groups.setdefault(key, dict(rule=dict(item["rule"], verify=[]),
                                             conditions=item["conditions"], evidence=[]))
        checks = method["rule"]["verify"]
        checks.extend(check for check in item["rule"]["verify"] if check not in checks)
        method["evidence"].append(dict(source=item["source"], review=item["review"]))
    return list(groups.values())


def archive_project_history(memory, project_id, *, now=None):
    from knowledge_facts import ROLES
    from memory_runtime import atomic_text, markdown, parse_note

    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    project = _id(memory.resolve_scope(project_id, refresh=True))
    slug = re.sub(r"[^a-z0-9_.-]+", "_", project).strip(". ")[:80]
    if not slug or slug != project or slug in {"con", "prn", "aux", "nul"}:
        slug = (slug or "project") + "-" + sha256(project.encode()).hexdigest()[:12]
    relative = "engineering/project-history/" + slug + "/retrospective.md"
    with memory.lock, memory.catalog.transaction(), memory._catalog_read():
        report = triage_project(memory, project, now=now)
        notes = {n["path"]: n for n in memory.notes()}
        methods = _review_methods(memory, project, notes.values(), report)
        result = dict(counts=report["counts"], methods=methods, path=None, permalink=None, summary_revision=0)
        empty = not methods and not report["archive_candidates"]
        if empty and not memory.db.execute("""SELECT 1 FROM knowledge_compact_methods
                JOIN knowledge_quarantine_records USING(operation_id) WHERE project_id=?""", (project,)).fetchone():
            return result
        path = safe_path(memory.vault, relative)
        previous = None
        if path.exists():
            prior = admission.attach(memory.db, [parse_note(path, memory.vault)])[0]
            previous = prior["meta"]
            record = prior["_admission"]
            if (
                previous.get("managed_by") != "engineering-memory"
                or previous.get("project_id") != project
                or previous.get("type") != "project_retrospective"
                or record["decision"] != "history"
                or not isinstance(record["evidence"], dict)
                or record["evidence"].get("review_method") != "project_retrospective"
            ):
                raise FileExistsError(path)
        if empty:
            if previous and previous.get("method_bindings") and not previous.get("source_bindings"):
                invalidate_dependents(memory.db, [relative, prior["permalink"]])
                path.unlink()
                memory.catalog_changed(path)
            return result
        title = "项目复盘 · " + project
        bindings, body = [], ["# " + title]
        for candidate in sorted(report["archive_candidates"], key=lambda x: x["path"]):
            n = notes[candidate["path"]]
            bindings.append(dict(path=n["path"], permalink=n["permalink"],
                                 document_hash=candidate["document_hash"], review=n["_admission"]["review_id"]))
            body.append("## " + n["title"])
            for field in (
                "objective",
                "decision",
                "rationale",
                "rejected_alternatives",
                "constraints",
                "verified_outcomes",
                "outcome",
                "references",
            ):
                if n["meta"].get(field):
                    body.append("**" + field.replace("_", " ").title() + "**\n\n" + str(n["meta"][field]))
            body.extend([admission.current_content(n), "[[" + n["permalink"] + "]]"])
        method_bindings = [method["evidence"] for method in methods]
        for method in methods:
            body.append("## 项目内复用候选")
            if method["conditions"]:
                body.extend("- " + field + " · " + str(value) for field, value in method["conditions"].items())
            for role, values in method["rule"].items():
                body.extend("- [" + ROLES[role][0] + "] " + text for text in values)
            body.append(" · ".join("[[" + item["source"] + "]]" for item in method["evidence"]))
        revision = report["lifecycle_revision"]
        result.update(path=relative, permalink="main/" + relative[:-3], summary_revision=1)
        if previous:
            result["summary_revision"] = previous["summary_revision"]
            if (previous["source_bindings"] == bindings and previous["lifecycle_revision"] == revision
                    and previous.get("method_bindings", []) == method_bindings):
                return result
            result["summary_revision"] += 1
        meta = dict(
            title=title,
            type="project_retrospective",
            managed_by="engineering-memory",
            project_id=project,
            scope=project,
            historical=True,
            auto_inject=False,
            lifecycle_revision=revision,
            source_bindings=bindings,
            method_bindings=method_bindings,
            permalink=result["permalink"],
            summary_revision=result["summary_revision"],
        )
        atomic_text(path, markdown(meta, "\n\n".join(body) + "\n"))
        admission.review(memory.db, parse_note(path, memory.vault), "history", project,
                         "Project-local retrospective", {"review_method": "project_retrospective"})
        memory.catalog_changed(path)
        return result


def _paths(memory, record):
    op = record["operation_id"]
    if not re.fullmatch("[a-f0-9]{32}", op) or not record["path"].lower().endswith(".md"):
        raise ValueError("invalid quarantine identity")
    source = safe_path(memory.vault, record["path"])
    target = safe_path(memory.state.parent, Path("knowledge-quarantine") / op / "original.md")
    if target.resolve().is_relative_to(memory.vault.resolve()):
        raise ValueError("quarantine must be outside the vault")
    if record.get("quarantine_path") and target != Path(record["quarantine_path"]):
        raise ValueError("quarantine path mismatch")
    return source, target, safe_path(target.parent, "manifest.json")


def _clean(memory, record):
    db = memory.db
    path = record["path"]
    invalidate_dependents(db, [path, record["permalink"]])
    # The catalog removal triggers handle member/anchor edges and full-text rows.
    for table in (
        "memory_vectors",
        "memory_topic_points",
        "memory_document_topics",
        "memory_unit_index",
        "memory_topic_queue",
        "memory_unit_frames",
        "memory_observation_index",
    ):
        db.execute(f"DELETE FROM {table} WHERE path=?", (path,))
    memory.catalog_changed(path)


def _latest(db, path):
    row = db.execute("SELECT max(id) FROM admission_reviews WHERE path=?", (path,)).fetchone()
    return row[0]


def _verified_copy(memory, record):
    from memory_runtime import parse_note

    source, target, manifest = _paths(memory, record)
    info = json.loads(manifest.read_text(encoding="utf8"))
    for field in (
        "operation_id",
        "path",
        "permalink",
        "project_id",
        "review_id",
        "lifecycle_revision",
        "document_hash",
        "purge_after",
        "reason",
    ):
        if info.get(field) != record[field]:
            raise ValueError("manifest mismatch")
    if sha256(target.read_bytes()).hexdigest() != info["original_digest"]:
        raise ValueError("quarantine bytes changed")
    note = parse_note(target, target.parent)
    if document_hash(note) != record["document_hash"]:
        raise ValueError("quarantine document changed")
    note.update(path=record["path"], permalink=record["permalink"])
    note["title"] = note["meta"].get("title") or source.stem
    attached = admission.attach(memory.db, [note])[0]
    attached["scope"] = memory.resolve_scope(attached["scope"])
    return attached


def _finish_staging(memory, record):
    """A durable staged copy precedes unlink. A crash never grants permission to retry unlink."""
    db = memory.db
    source, target, _ = _paths(memory, record)
    with memory.catalog.transaction():
        status = project_status(db, record["project_id"])
        _check(status, record["lifecycle_revision"])
        original = _verified_copy(memory, record)
        archive_methods.validate(memory, record, original)
        readers = _readers(memory, memory.notes(), record["quarantined_at"])
        if _protections(memory, original, record["project_id"], readers):
            raise ValueError("protection changed while staging")
        if (
            status["state"] not in COLD
            or _latest(db, record["path"]) != record["review_id"]
            or source.read_bytes() != target.read_bytes()
        ):
            raise ValueError("source changed while staging")
        source.unlink()
        _clean(memory, record)
        db.execute(
            "UPDATE knowledge_quarantine_records SET state='quarantined' WHERE operation_id=?",
            (record["operation_id"],),
        )
        record["state"] = "quarantined"


def _recover(memory):
    db = memory.db
    with memory.catalog.transaction():
        for rec in _rows(
            db.execute("""SELECT * FROM knowledge_quarantine_records
                WHERE state IN ('staging','restoring','purging')""")
        ):
            source, target, _ = _paths(memory, rec)
            if rec["state"] == "purging":
                if target.exists():
                    _verified_copy(memory, rec)
                    target.unlink()
                state = "purged"
            elif source.exists():
                if target.exists():
                    _verified_copy(memory, rec)
                    if source.read_bytes() != target.read_bytes():
                        continue
                    target.unlink()
                state = "restored"
                memory.catalog_changed(source)
            else:
                _verified_copy(memory, rec)
                _clean(memory, rec)
                state = "quarantined"
            db.execute(
                "UPDATE knowledge_quarantine_records SET state=? WHERE operation_id=?",
                (state, rec["operation_id"]),
            )
            _changed(db)


def quarantine_eligible(
    memory, project_id, *, grace_days=30, dry_run=False, expected_revision=None, now=None,
    compact=False, selected_review=None, discard_numbers=None
):
    from memory_runtime import atomic_text, parse_note

    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    if discard_numbers is not None and (not compact or type(selected_review) is not int):
        raise ValueError("review-specific disposal requires a bound source")
    db, project, stamp = memory.db, _id(memory.resolve_scope(project_id, refresh=True)), _now(now)
    if not math.isfinite(grace_days) or grace_days < 0 or not math.isfinite(stamp + grace_days * 86400):
        raise ValueError("invalid grace window")
    ensure_schema(db)
    result = dict(project_id=project, dry_run=dry_run, eligible=[], quarantined=[], blocked=[])
    with memory.lock, gate(memory.state.parent):
        if not dry_run:
            _recover(memory)
        status = project_status(db, project)
        _check(status, expected_revision)
        if status["state"] not in COLD:
            raise ValueError("explicit completion or retirement required")
        decision = "reusable_candidate" if compact else "quarantine_candidate"
        rows = _rows(
            db.execute(
                """SELECT * FROM knowledge_triage_records
            WHERE project_id=? AND decision=? ORDER BY path""",
                (project, decision),
            )
        )
        if not rows:
            return result
        memory.catalog.synchronize(verify=True)
        with memory._catalog_read():
            notes = memory.notes()
            scores = {x["path"]: x for x in _evaluate(memory, project, notes, stamp)}
            summary = next(
                (
                    n
                    for n in notes
                    if n["meta"].get("type") == "project_retrospective"
                    and n["meta"].get("project_id") == project
                    and n["meta"].get("lifecycle_revision") == status["lifecycle_revision"]
                ),
                None,
            )
            for row in rows:
                name = row["path"]
                current = scores.get(name)
                binding = json.loads(row["reasons_json"])
                review = binding["review_id"]
                if selected_review is not None and selected_review != review:
                    continue
                if (
                    not current
                    or current["decision"] != decision
                    or current["document_hash"] != row["document_hash"]
                    or current["reasons"]["review_id"] != review
                    or (not compact and current["reasons"]["raw_digest"] != binding.get("raw_digest"))
                    or row["lifecycle_revision"] != status["lifecycle_revision"]
                ):
                    result["blocked"].append(name)
                    continue
                rec = dict(
                    operation_id=uuid4().hex,
                    path=name,
                    permalink=current["permalink"],
                    project_id=project,
                    document_hash=row["document_hash"],
                    review_id=review,
                    lifecycle_revision=row["lifecycle_revision"],
                    state="staging",
                    reason="reviewed_method" if compact else None,
                    quarantined_at=stamp,
                    purge_after=stamp + grace_days * 86400,
                    summary_permalink=summary["permalink"] if summary else None,
                    summary_revision=summary["meta"]["summary_revision"] if summary else None,
                )
                source, target, manifest = _paths(memory, rec)
                with memory.catalog.transaction():
                    _check(project_status(db, project), rec["lifecycle_revision"])
                    if compact:
                        note = next(n for n in notes if n["path"] == name)
                        if (current["protections"] or not review or db.execute(
                                "SELECT 1 FROM knowledge_quarantine_records WHERE path=? AND review_id=?",
                                (name, review)).fetchone()):
                            result["blocked"].append(name)
                            continue
                        reduced = archive_methods.covered(memory, note, summary, notes, project,
                                                          rec["lifecycle_revision"], discard_numbers)
                        if not reduced:
                            result["blocked"].append(name)
                            continue
                        binding["raw_digest"] = sha256(source.read_bytes()).hexdigest()
                    if (
                        _latest(db, name) != review
                        or document_hash(parse_note(source, memory.vault)) != row["document_hash"]
                        or sha256(source.read_bytes()).hexdigest() != binding["raw_digest"]
                        or source.stat().st_nlink != 1
                    ):
                        result["blocked"].append(name)
                        continue
                    result["eligible"].append(name)
                    if dry_run:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=False)
                    rec["quarantine_path"] = str(target)
                    shutil.copyfile(source, target)
                    if sha256(target.read_bytes()).hexdigest() != binding["raw_digest"]:
                        target.unlink()
                        result["blocked"].append(name)
                        result["eligible"].remove(name)
                        continue
                    atomic_text(
                        manifest,
                        _json(dict(rec, type="quarantine_manifest", original_digest=binding["raw_digest"])),
                    )
                    db.execute(
                        """INSERT INTO knowledge_quarantine_records(operation_id,path,permalink,project_id,
                        document_hash,review_id,lifecycle_revision,state,quarantine_path,quarantined_at,purge_after,
                        summary_permalink,summary_revision,reason) VALUES(:operation_id,:path,:permalink,:project_id,
                        :document_hash,:review_id,:lifecycle_revision,:state,:quarantine_path,:quarantined_at,
                        :purge_after,:summary_permalink,:summary_revision,:reason)""",
                        rec,
                    )
                    if compact:
                        db.execute("INSERT INTO knowledge_compact_methods(operation_id,retained) VALUES(?,?)",
                                   (rec["operation_id"], _json(reduced)))
                _finish_staging(memory, rec)
                result["quarantined"].append(rec)
    return result


def restore_quarantined(memory, identifier, *, now=None):
    db = memory.db
    ensure_schema(db)
    with memory.lock, gate(memory.state.parent):
        _recover(memory)
        with memory.catalog.transaction():
            records = _rows(
                db.execute(
                    """SELECT * FROM knowledge_quarantine_records WHERE state='quarantined'
                AND (operation_id=? OR permalink=?)""",
                    (identifier, identifier),
                )
            )
            if len(records) != 1:
                raise ValueError("unknown or ambiguous quarantine identity")
            rec = records[0]
            source, target, _ = _paths(memory, rec)
            _verified_copy(memory, rec)
            if source.exists():
                raise FileExistsError(source)
            db.execute(
                "UPDATE knowledge_quarantine_records SET state='restoring',restored_at=? WHERE operation_id=?",
                (_now(now), rec["operation_id"]),
            )
        source.parent.mkdir(parents=True, exist_ok=True)
        temporary = source.with_name("." + uuid4().hex + ".tmp")
        try:
            with target.open("rb") as src, temporary.open("xb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            # Atomic no-clobber publication, even across different vault/home volumes.
            os.link(temporary, source)
        finally:
            temporary.unlink(missing_ok=True)
        _recover(memory)
        return dict(operation_id=rec["operation_id"], state="restored", path=rec["path"])


def purge_expired(memory, *, now=None):
    db, stamp = memory.db, _now(now)
    ensure_schema(db)
    result = {"purged": [], "blocked": []}
    with memory.lock, gate(memory.state.parent):
        _recover(memory)
        pending = _rows(
            db.execute(
                """SELECT * FROM knowledge_quarantine_records
            WHERE state='quarantined' AND purge_after<=?""",
                (stamp,),
            )
        )
        if not pending:
            return result
        if probe_workspace_root(memory.vault) != "present":
            result["blocked"] = [r["operation_id"] for r in pending]
            return result
        memory.catalog.synchronize(verify=True)
        for rec in pending:
            op = rec["operation_id"]
            try:
                with memory.catalog.transaction():
                    status = project_status(db, rec["project_id"])
                    _check(status, rec["lifecycle_revision"])
                    if (
                        status["state"] not in COLD
                        or not db.execute(
                            """SELECT 1 FROM knowledge_quarantine_records
                            WHERE operation_id=? AND state='quarantined' AND purge_after<=?""",
                            (op, stamp),
                        ).fetchone()
                    ):
                        raise ValueError("authorization changed")
                    original = _verified_copy(memory, rec)
                    archive_methods.validate(memory, rec, original)
                    source, target, _ = _paths(memory, rec)
                    readers = _readers(memory, memory.notes(), stamp)
                    if (
                        source.exists()
                        or original["_admission"]["review_id"] != rec["review_id"]
                        or _protections(memory, original, rec["project_id"], readers)
                    ):
                        raise ValueError("protected original")
                    _clean(memory, rec)
                    remove_evidence(db, rec["permalink"], rec["document_hash"])
                    marker = _json(dict(purged=True, operation_id=op))
                    if "memory_review_work" in tables(db):
                        db.execute("""UPDATE memory_review_work SET source_document=?,dependency=NULL
                            WHERE path=? AND source_document=?""",
                            (_json(dict(purged=True, operation_id=op, meta={})), rec["path"], admission.document(original)))
                    db.execute(
                        """UPDATE admission_reviews SET document=?,evidence='{}'
                        WHERE path=? AND document=?""",
                        (
                            marker,
                            rec["path"],
                            admission.document(original),
                        ),
                    )
                    db.execute(
                        """INSERT OR REPLACE INTO knowledge_retention_tombstones VALUES(?,?,?,?,?,?,?)""",
                        (
                            rec["permalink"],
                            rec["path"],
                            rec["project_id"],
                            rec["document_hash"],
                            op,
                            rec["summary_permalink"],
                            stamp,
                        ),
                    )
                    db.execute(
                        """UPDATE knowledge_quarantine_records SET state='purging',purged_at=?
                        WHERE operation_id=?""",
                        (stamp, op),
                    )
                _recover(memory)
                result["purged"].append(op)
            except (OSError, ValueError):
                result["blocked"].append(op)
    return result


def revoke_compact(memory, project_id, review_id, *, now=None):
    """Withdraw a reviewed basis without promoting or restoring its original."""
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    project = _id(memory.resolve_scope(project_id, refresh=True))
    ensure_schema(memory.db)
    with memory.lock, gate(memory.state.parent), memory.catalog.transaction():
        rows = _rows(memory.db.execute("""SELECT q.*,c.revoked_at FROM knowledge_quarantine_records q
            JOIN knowledge_compact_methods c USING(operation_id)
            WHERE q.project_id=? AND q.review_id=? AND q.state IN ('quarantined','purged')""",
            (project, review_id)))
        if len(rows) != 1:
            raise ValueError("unknown compact evidence for this project")
        row = rows[0]
        if row["revoked_at"] is None:
            if row["state"] == "quarantined" and _latest(memory.db, row["path"]) == review_id:
                # Revoke the admitted version even if its quarantine copy was lost.
                original = json.loads(memory.db.execute(
                    "SELECT document FROM admission_reviews WHERE id=?", (review_id,)).fetchone()[0])
                original["path"] = row["path"]
                admission.review(memory.db, original, "rejected", project, "Owner revoked retained evidence",
                                 {"source_review": review_id})
            memory.db.execute("""UPDATE knowledge_compact_methods SET revoked_at=?,retained=NULL
                WHERE operation_id=?""", (_now(now), row["operation_id"]))
            _changed(memory.db)
        result = dict(project_id=project, review=review_id, revoked=True)
        try:
            archive_project_history(memory, project)
        except FileExistsError:
            result["blocked_retrospective"] = True
        result["methods"] = reconcile_project_methods(memory)
        return result


def reconcile_projects(
    memory, *, now=None, limit=32, probe_fn=None, min_missing_observations=3, missing_days=7,
    learning_config=None, learning_cache=None, learning_embed=None
):
    db, stamp = memory.db, _now(now)
    ensure_schema(db)
    report = {"probed": 0, "presence": Counter(), "triaged": {}, "retrospectives": {}, "blocked_retrospectives": []}
    with memory.lock:
        with memory.catalog.transaction():
            for root, identity in db.execute("SELECT alias,identity FROM admission_scope_aliases"):
                project = canonical_scope(identity)
                if project in {"unknown", "global"}:
                    continue
                _register(db, project, stamp)
                if Path(root).is_absolute() and Path(root) != Path(Path(root).anchor):
                    _workspace(db, project, root)
            roots = _rows(
                db.execute(
                    """SELECT * FROM project_workspace_instances
                ORDER BY last_probed_at,root_path LIMIT ?""",
                    (max(0, limit),),
                )
            )
        touched = set()
        for item in roots:
            project, root = item["project_id"], item["root_path"]
            state = probe_workspace_root(root, probe_fn=probe_fn)
            common = item["git_common_dir"]
            siblings = []
            if not probe_fn and state in {"present", "missing"}:
                common, siblings = _worktrees(root, common)
                if siblings is None and state == "missing":
                    state = "unavailable_volume"
            with memory.catalog.transaction():
                for other in siblings or []:
                    if Path(other) != Path(root):
                        _workspace(db, project, other, common)
                db.execute(
                    """UPDATE project_workspace_instances SET presence_state=?,git_common_dir=?,
                    missing_streak=CASE ? WHEN 'missing' THEN missing_streak+1 WHEN 'present' THEN 0
                    ELSE missing_streak END,last_probed_at=?,
                    last_present_at=CASE WHEN ?='present' THEN ? ELSE last_present_at END
                    WHERE project_id=? AND root_path=?""",
                    (state, common, state, stamp, state, stamp, project, root),
                )
                touched.add(project)
            report["probed"] += 1
            report["presence"][state] += 1
        with memory.catalog.transaction():
            for project in touched:
                _observe(db, project, stamp, min_missing_observations, missing_days)
        pending = [r for r in project_status(db) if r["state"] in COLD | {"retired_candidate"}]
        if pending:
            with memory._catalog_read():
                notes = memory.notes()
                for row in pending:
                    project = row["project_id"]
                    saved = {
                        path: (digest, rev, json.loads(reasons)["review_id"])
                        for path, digest, rev, reasons in db.execute(
                            """SELECT path,document_hash,lifecycle_revision,reasons_json
                                           FROM knowledge_triage_records WHERE project_id=?""",
                            (project,),
                        )
                    }
                    current = {
                        n["path"]: (document_hash(n), row["lifecycle_revision"], n["_admission"]["review_id"])
                        for n in _sources(memory, notes, project)
                    }
                    if current == saved and not archive_methods.changed(memory, project, notes):
                        continue
                    if row["state"] not in COLD:
                        report["triaged"][project] = triage_project(memory, project, now=stamp)["counts"]
                        continue
                    try:
                        summary = archive_project_history(memory, project, now=stamp)
                    except FileExistsError:
                        report["blocked_retrospectives"].append(project)
                        continue
                    report["triaged"][project] = summary["counts"]
                    if summary["path"]:
                        report["retrospectives"][project] = {
                            "summary_revision": summary["summary_revision"], "methods": len(summary["methods"])
                        }
        compact = [r[0] for r in db.execute("""SELECT DISTINCT t.project_id FROM knowledge_triage_records t
            JOIN project_lifecycle_registry p USING(project_id)
            JOIN admission_reviews a ON a.path=t.path AND a.id=json_extract(t.reasons_json,'$.review_id')
            WHERE p.state IN ('completed','retired') AND t.decision='reusable_candidate'
              AND json_type(a.evidence,'$.archive_discard_spans')='array'""")]
        report["condensed"] = 0
        for project in compact:
            if project not in report["blocked_retrospectives"]:
                result = quarantine_eligible(memory, project, compact=True, now=stamp)
                report["condensed"] += len(result["quarantined"])
        purge = purge_expired(memory, now=stamp)
        report.update({k: len(v) for k, v in purge.items()})
        from archive_coverage import report as coverage
    # Never hold the catalog writer or owner lock during local inference.
    def learn(entries, catalog):
        from snapshot_learning import analyze
        try:
            report["learning"] = analyze(entries, catalog, learning_config or {}, cache=learning_cache,
                                         limit=32, embed=learning_embed)
        except Exception:
            import logging
            logging.exception("Snapshot comparison deferred; sources retained")
            report["learning"] = {"mode": "deferred"}
    report["coverage"] = coverage(memory, on_inventory=learn)
    return report
