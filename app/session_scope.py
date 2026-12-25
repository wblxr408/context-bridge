"""Server-side session scope binding, monotonic narrowing, bounded user grants, and append-only audit.

Implements deterministic controls mapped to A2ABreak Security Baseline v2.0:
- A2AB-03 (Context Attribution & Cross-Tenant Isolation): authoritative server-side
  scope binding and pre-return filtering across all read channels.
- A2AB-08 (Structured Authorization & Monotonic Privilege Narrowing): caller scope
  arguments may only narrow within the session's bound scope; widening requires an
  explicit, bounded, non-agent-issued time-limited user grant.
- A2AB-16 (Runtime Policy Enforcement & Anti-Asset-Leakage): deterministic runtime
  interception hiding out-of-scope directories, filenames, identifiers, and bodies.
- A2AB-18 (Multi-Hop Causal Audit): append-only SQLite audit log (with UPDATE/DELETE
  triggers) recording every cross-scope access attempt without storing secret bodies.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
import secrets
import sqlite3
from typing import Literal
from urllib.parse import unquote, urlsplit

from admission import canonical_scope

A2ABREAK_BASELINE_VERSION = "2.0"
MAX_GRANT_DURATION_MINUTES = 1440  # Bounded at most 24 hours per grant.
GrantMode = Literal["once", "multi"]
VALID_GRANT_MODES = frozenset({"once", "multi"})
FORBIDDEN_GRANT_ISSUERS = frozenset(
    {"agent", "mcp", "tool", "llm", "assistant", "model", "bot", "auto", "system"}
)


@dataclass(frozen=True)
class ScopeGrant:
    grant_id: str
    session_id: str | None
    bound_scope: str | None
    target_scope: str
    issued_by: str
    reason: str
    issued_at: str
    expires_at: str
    revoked_at: str | None = None
    grant_mode: GrantMode = "once"
    uses_remaining: int | None = 1
    used_count: int = 0
    last_used_at: str | None = None


SCOPE_SCHEMA = """
CREATE TABLE IF NOT EXISTS scope_grants (
    grant_id TEXT PRIMARY KEY,
    session_id TEXT,
    bound_scope TEXT,
    target_scope TEXT NOT NULL,
    issued_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    grant_mode TEXT NOT NULL DEFAULT 'once' CHECK(grant_mode IN ('once', 'multi')),
    uses_remaining INTEGER,
    used_count INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS scope_grants_target ON scope_grants(target_scope, expires_at);
CREATE INDEX IF NOT EXISTS scope_grants_session ON scope_grants(session_id, expires_at);

CREATE TABLE IF NOT EXISTS scope_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    session_id TEXT,
    tool_name TEXT NOT NULL,
    bound_scope TEXT NOT NULL,
    requested_scope TEXT,
    requested_identifier TEXT,
    resolved_target_scope TEXT,
    decision TEXT NOT NULL CHECK(decision IN ('denied', 'allowed_via_grant')),
    grant_id TEXT,
    grant_mode TEXT,
    remaining_uses INTEGER,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS scope_audit_time ON scope_audit_log(timestamp, id);

CREATE TRIGGER IF NOT EXISTS scope_audit_no_update
BEFORE UPDATE ON scope_audit_log
BEGIN
    SELECT RAISE(ABORT, 'scope_audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS scope_audit_no_delete
BEFORE DELETE ON scope_audit_log
BEGIN
    SELECT RAISE(ABORT, 'scope_audit_log is append-only');
END;
"""


def ensure_scope_schema(db: sqlite3.Connection) -> None:
    """Create scope grant and append-only audit tables/triggers and migrate legacy DBs."""
    db.executescript(SCOPE_SCHEMA)
    grant_cols = {row[1] for row in db.execute("PRAGMA table_info(scope_grants)").fetchall()}
    # Legacy Batch-1 rows predate grant_mode and had time-limited multi-use semantics.
    if "grant_mode" not in grant_cols:
        db.execute("ALTER TABLE scope_grants ADD COLUMN grant_mode TEXT NOT NULL DEFAULT 'multi'")
    if "uses_remaining" not in grant_cols:
        db.execute("ALTER TABLE scope_grants ADD COLUMN uses_remaining INTEGER")
    if "used_count" not in grant_cols:
        db.execute("ALTER TABLE scope_grants ADD COLUMN used_count INTEGER NOT NULL DEFAULT 0")
    if "last_used_at" not in grant_cols:
        db.execute("ALTER TABLE scope_grants ADD COLUMN last_used_at TEXT")

    audit_cols = {row[1] for row in db.execute("PRAGMA table_info(scope_audit_log)").fetchall()}
    if "grant_mode" not in audit_cols:
        db.execute("ALTER TABLE scope_audit_log ADD COLUMN grant_mode TEXT")
    if "remaining_uses" not in audit_cols:
        db.execute("ALTER TABLE scope_audit_log ADD COLUMN remaining_uses INTEGER")


def utc_now(clock=None) -> datetime:
    current = clock() if clock is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def iso_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def parse_iso_utc(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Timestamp must be a nonempty ISO-8601 string")
    parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def scope_from_uri(value: str) -> str:
    """Convert a file:// URI (e.g. MCP root URI) into a filesystem path string."""
    text = str(value).strip()
    if text.casefold().startswith("file://"):
        parsed = urlsplit(text)
        path = unquote(parsed.path or "")
        # Handle Windows drive URIs: file:///D:/sandbox -> D:/sandbox
        if len(path) >= 3 and path[0] == "/" and path[2] == ":" and path[1].isalpha():
            path = path[1:]
        elif parsed.netloc and parsed.netloc.lower() != "localhost":
            path = f"//{parsed.netloc}{path}"
        return path
    return text


def has_invalid_scope_syntax(value) -> bool:
    if not isinstance(value, str):
        return True
    raw = scope_from_uri(value).strip()
    if not raw:
        return True
    if any(ch in raw for ch in ("\x00", "\r", "\n", "*", "?")):
        return True
    normalized = raw.replace("\\", "/")
    parts = [segment for segment in normalized.split("/") if segment]
    if ".." in parts:
        return True
    return False


def canonicalize_scope(value, *, strict: bool = False) -> str | None:
    if value is None:
        return None
    if has_invalid_scope_syntax(value):
        if strict:
            raise ValueError(f"Invalid scope value: {value!r}")
        return "unknown"
    unwrapped = scope_from_uri(value)
    result = canonical_scope(unwrapped)
    if strict and result == "unknown":
        raise ValueError(f"Scope cannot be empty or unknown: {value!r}")
    return result


def scope_within(child, parent) -> bool:
    """Return True iff `child` is monotonically within `parent` (child <= parent).

    `global` is always within any bound scope because global notes are already
    accessible in every session; requesting `global` strictly narrows results.
    """
    child_k = canonicalize_scope(child)
    parent_k = canonicalize_scope(parent)
    if not child_k or not parent_k or child_k == "unknown" or parent_k == "unknown":
        return False
    if child_k == "global":
        return True
    if parent_k == "global":
        return False
    return child_k == parent_k or child_k.startswith(parent_k + "/")


def note_in_scope(note_scope, effective_scope, *, allow_parent_inheritance: bool = False) -> bool:
    """Return True iff a note with `note_scope` is allowed under `effective_scope`.

    In bound-session enforcement (`allow_parent_inheritance=False`):
    - `unknown` notes are never allowed.
    - `global` notes are always allowed.
    - When `effective_scope == 'global'`, only `global` notes are allowed.
    - Otherwise, notes in `effective_scope` or sub-scopes of `effective_scope` are allowed.
    """
    if effective_scope is None:
        return True
    note_k = canonicalize_scope(note_scope)
    eff_k = canonicalize_scope(effective_scope)
    if not note_k or note_k == "unknown" or not eff_k or eff_k == "unknown":
        return False
    if note_k == "global":
        return True
    if eff_k == "global":
        return False
    if note_k == eff_k or note_k.startswith(eff_k + "/"):
        return True
    if allow_parent_inheritance and eff_k.startswith(note_k + "/"):
        return True
    return False


def extract_mcp_roots(params: dict | None) -> list[str]:
    """Extract canonical workspace scopes from MCP initialize parameters."""
    if not isinstance(params, dict):
        return []
    candidates: list[str] = []
    for key in ("roots", "workspaceFolders"):
        items = params.get(key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, str):
                    candidates.append(entry)
                elif isinstance(entry, dict):
                    uri = entry.get("uri") or entry.get("path")
                    if isinstance(uri, str):
                        candidates.append(uri)
    for key in ("rootUri", "rootPath"):
        val = params.get(key)
        if isinstance(val, str):
            candidates.append(val)
    client_info = params.get("clientInfo")
    if isinstance(client_info, dict):
        ws = client_info.get("workspace") or client_info.get("rootUri")
        if isinstance(ws, str):
            candidates.append(ws)
    roots: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        canonical = canonicalize_scope(raw)
        if canonical and canonical != "unknown" and canonical not in seen:
            seen.add(canonical)
            roots.append(canonical)
    return roots


def resolve_startup_session_scope(
    *, explicit_scope=None, config: dict | None = None, env=None
) -> str | None:
    """Resolve server-side session scope from trusted startup inputs."""
    environ = os.environ if env is None else env
    raw = explicit_scope
    if raw is None:
        env_scope = environ.get("BRIDGE_SESSION_SCOPE")
        if env_scope:
            if env_scope.strip().casefold() in {"pwd", "cwd", "auto"}:
                raw = environ.get("PWD") or os.getcwd()
            else:
                raw = env_scope
    if raw is None and isinstance(config, dict) and config.get("session_scope"):
        raw = config["session_scope"]
    if raw is None and (
        environ.get("BRIDGE_BIND_PWD") == "1"
        or (isinstance(config, dict) and config.get("bind_session_pwd") is True)
    ):
        raw = environ.get("PWD") or os.getcwd()
    if raw is None:
        return None
    return canonicalize_scope(raw, strict=True)


def issue_scope_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    expires_at: str | datetime | None = None,
    duration_minutes: int | float | None = None,
    issued_by: str = "user",
    reason: str = "",
    session_id: str | None = None,
    bound_scope: str | None = None,
    grant_mode: GrantMode = "once",
    now: datetime | None = None,
) -> dict:
    """Issue a bounded time-limited cross-scope read grant (human/CLI only).

    `grant_mode` defaults to `'once'` (single-use cross-scope crossing) unless
    the user explicitly specifies `'multi'` (persistent until expiry/revocation).
    """
    ensure_scope_schema(db)
    if grant_mode not in VALID_GRANT_MODES:
        raise ValueError("grant_mode must be 'once' or 'multi'")
    if not isinstance(issued_by, str) or not issued_by.strip():
        raise ValueError("issued_by must be a nonempty human issuer identifier")
    issuer_clean = issued_by.strip()
    issuer_prefix = issuer_clean.split(":", 1)[0].strip().casefold()
    if issuer_clean.casefold() in FORBIDDEN_GRANT_ISSUERS or issuer_prefix in FORBIDDEN_GRANT_ISSUERS:
        raise ValueError("Agents and MCP tools cannot self-issue scope grants")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("A nonempty grant reason is required")
    target = canonicalize_scope(target_scope, strict=True)
    if target is None or target == "unknown":
        raise ValueError("Valid target_scope is required")
    bound = canonicalize_scope(bound_scope, strict=True) if bound_scope is not None else None
    current = utc_now() if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    if expires_at is not None and duration_minutes is not None:
        raise ValueError("Specify either expires_at or duration_minutes, not both")
    if duration_minutes is not None:
        if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, (int, float)):
            raise ValueError("duration_minutes must be a positive number")
        if duration_minutes <= 0 or duration_minutes > MAX_GRANT_DURATION_MINUTES:
            raise ValueError(f"duration_minutes must be in (0, {MAX_GRANT_DURATION_MINUTES}]")
        expiry = current + timedelta(minutes=float(duration_minutes))
    elif expires_at is not None:
        expiry = expires_at if isinstance(expires_at, datetime) else parse_iso_utc(expires_at)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        else:
            expiry = expiry.astimezone(timezone.utc)
        if expiry <= current:
            raise ValueError("Grant expires_at must be in the future")
        if expiry > current + timedelta(minutes=MAX_GRANT_DURATION_MINUTES):
            raise ValueError(f"Grant lifetime cannot exceed {MAX_GRANT_DURATION_MINUTES} minutes")
    else:
        raise ValueError("Grant requires expires_at or duration_minutes")

    grant_id = "grant_" + secrets.token_hex(12)
    issued_iso = iso_utc(current)
    expires_iso = iso_utc(expiry)
    uses_remaining = 1 if grant_mode == "once" else None
    with db:
        db.execute(
            """INSERT INTO scope_grants(
                grant_id, session_id, bound_scope, target_scope, issued_by, reason,
                issued_at, expires_at, revoked_at, grant_mode, uses_remaining, used_count, last_used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 0, NULL)""",
            (
                grant_id,
                session_id,
                bound,
                target,
                issuer_clean,
                reason.strip(),
                issued_iso,
                expires_iso,
                grant_mode,
                uses_remaining,
            ),
        )
    return {
        "grant_id": grant_id,
        "session_id": session_id,
        "bound_scope": bound,
        "target_scope": target,
        "issued_by": issuer_clean,
        "reason": reason.strip(),
        "issued_at": issued_iso,
        "expires_at": expires_iso,
        "revoked_at": None,
        "grant_mode": grant_mode,
        "uses_remaining": uses_remaining,
        "used_count": 0,
        "last_used_at": None,
    }


def revoke_scope_grant(
    db: sqlite3.Connection, grant_id: str, *, now: datetime | None = None
) -> dict:
    ensure_scope_schema(db)
    revoked_iso = iso_utc(utc_now() if now is None else now)
    with db:
        changed = db.execute(
            "UPDATE scope_grants SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL",
            (revoked_iso, grant_id),
        ).rowcount
    return {"grant_id": grant_id, "revoked": bool(changed), "revoked_at": revoked_iso if changed else None}


_GRANT_SELECT = """SELECT grant_id, session_id, bound_scope, target_scope, issued_by, reason,
                          issued_at, expires_at, revoked_at, grant_mode, uses_remaining,
                          used_count, last_used_at
                   FROM scope_grants"""


def _row_to_grant(row) -> dict:
    mode = row[9] if len(row) > 9 and row[9] in VALID_GRANT_MODES else "multi"
    uses_rem = row[10] if len(row) > 10 else None
    used_cnt = int(row[11]) if len(row) > 11 and row[11] is not None else 0
    last_used = row[12] if len(row) > 12 else None
    return {
        "grant_id": row[0],
        "session_id": row[1],
        "bound_scope": row[2],
        "target_scope": row[3],
        "issued_by": row[4],
        "reason": row[5],
        "issued_at": row[6],
        "expires_at": row[7],
        "revoked_at": row[8],
        "grant_mode": mode,
        "uses_remaining": uses_rem,
        "used_count": used_cnt,
        "last_used_at": last_used,
    }


def _grant_is_exhausted(grant: dict) -> bool:
    return grant["grant_mode"] == "once" and (
        grant["uses_remaining"] is None or int(grant["uses_remaining"]) <= 0
    )


def list_scope_grants(
    db: sqlite3.Connection,
    *,
    active_only: bool = False,
    session_id: str | None = None,
    now: datetime | None = None,
) -> list[dict]:
    ensure_scope_schema(db)
    current = utc_now() if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    rows = db.execute(f"{_GRANT_SELECT} ORDER BY issued_at DESC, grant_id DESC").fetchall()
    grants = []
    for row in rows:
        item = _row_to_grant(row)
        if session_id is not None and item["session_id"] not in (None, session_id):
            continue
        exhausted = _grant_is_exhausted(item)
        is_active = (
            item["revoked_at"] is None
            and parse_iso_utc(item["expires_at"]) > current
            and not exhausted
        )
        if active_only and not is_active:
            continue
        item["active"] = is_active
        item["exhausted"] = exhausted
        grants.append(item)
    return grants


def find_active_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Find a valid, non-expired, non-revoked, non-exhausted grant covering `target_scope`."""
    ensure_scope_schema(db)
    target = canonicalize_scope(target_scope)
    if not target or target == "unknown":
        return None
    bound = canonicalize_scope(bound_scope) if bound_scope is not None else None
    current = utc_now() if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    rows = db.execute(
        f"{_GRANT_SELECT} WHERE revoked_at IS NULL ORDER BY expires_at DESC, grant_id DESC"
    ).fetchall()
    for row in rows:
        grant = _row_to_grant(row)
        if grant["session_id"] is not None and grant["session_id"] != session_id:
            continue
        if grant["bound_scope"] is not None and grant["bound_scope"] != bound:
            continue
        if parse_iso_utc(grant["expires_at"]) <= current:
            continue
        if _grant_is_exhausted(grant):
            continue
        if scope_within(target, grant["target_scope"]):
            return grant
    return None


def consume_scope_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Atomically acquire and (for `once` grants) consume one authorized cross-scope use.

    For `grant_mode == 'once'`, uses an atomic conditional SQLite UPDATE
    (`uses_remaining > 0`) so concurrent callers can never consume the same
    single-use grant more than once (A2AB-08).
    """
    ensure_scope_schema(db)
    target = canonicalize_scope(target_scope)
    if not target or target == "unknown":
        return None
    bound = canonicalize_scope(bound_scope) if bound_scope is not None else None
    current = utc_now() if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    stamp = iso_utc(current)
    with db:
        rows = db.execute(
            f"{_GRANT_SELECT} WHERE revoked_at IS NULL ORDER BY expires_at DESC, grant_id DESC"
        ).fetchall()
        for row in rows:
            grant = _row_to_grant(row)
            if grant["session_id"] is not None and grant["session_id"] != session_id:
                continue
            if grant["bound_scope"] is not None and grant["bound_scope"] != bound:
                continue
            if parse_iso_utc(grant["expires_at"]) <= current:
                continue
            if _grant_is_exhausted(grant):
                continue
            if not scope_within(target, grant["target_scope"]):
                continue
            if grant["grant_mode"] == "once":
                updated = db.execute(
                    """UPDATE scope_grants
                       SET uses_remaining = uses_remaining - 1,
                           used_count = used_count + 1,
                           last_used_at = ?
                       WHERE grant_id = ?
                         AND revoked_at IS NULL
                         AND grant_mode = 'once'
                         AND uses_remaining > 0""",
                    (stamp, grant["grant_id"]),
                ).rowcount
                if updated == 1:
                    grant["uses_remaining"] = int(grant["uses_remaining"]) - 1
                    grant["used_count"] = int(grant["used_count"]) + 1
                    grant["last_used_at"] = stamp
                    return grant
                continue
            updated = db.execute(
                """UPDATE scope_grants
                   SET used_count = used_count + 1,
                       last_used_at = ?
                   WHERE grant_id = ?
                     AND revoked_at IS NULL
                     AND grant_mode = 'multi'""",
                (stamp, grant["grant_id"]),
            ).rowcount
            if updated == 1:
                grant["used_count"] = int(grant["used_count"]) + 1
                grant["last_used_at"] = stamp
                return grant
    return None


def find_exhausted_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Return a matching non-revoked, non-expired `once` grant whose single use was already consumed."""
    ensure_scope_schema(db)
    target = canonicalize_scope(target_scope)
    if not target or target == "unknown":
        return None
    bound = canonicalize_scope(bound_scope) if bound_scope is not None else None
    current = utc_now() if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    rows = db.execute(
        f"{_GRANT_SELECT} WHERE revoked_at IS NULL AND grant_mode = 'once' ORDER BY issued_at DESC, grant_id DESC"
    ).fetchall()
    for row in rows:
        grant = _row_to_grant(row)
        if grant["session_id"] is not None and grant["session_id"] != session_id:
            continue
        if grant["bound_scope"] is not None and grant["bound_scope"] != bound:
            continue
        if parse_iso_utc(grant["expires_at"]) <= current:
            continue
        if not scope_within(target, grant["target_scope"]):
            continue
        if _grant_is_exhausted(grant):
            return grant
    return None


def find_expired_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Return a matching grant that expired or was revoked (for audit reason clarity)."""
    ensure_scope_schema(db)
    target = canonicalize_scope(target_scope)
    if not target or target == "unknown":
        return None
    bound = canonicalize_scope(bound_scope) if bound_scope is not None else None
    current = utc_now() if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    rows = db.execute(f"{_GRANT_SELECT} ORDER BY expires_at DESC, grant_id DESC").fetchall()
    for row in rows:
        grant = _row_to_grant(row)
        if grant["session_id"] is not None and grant["session_id"] != session_id:
            continue
        if grant["bound_scope"] is not None and grant["bound_scope"] != bound:
            continue
        if not scope_within(target, grant["target_scope"]):
            continue
        if grant["revoked_at"] is not None or parse_iso_utc(grant["expires_at"]) <= current:
            return grant
    return None


def record_scope_audit(
    db: sqlite3.Connection,
    *,
    tool_name: str,
    bound_scope: str,
    decision: str,
    reason: str,
    session_id: str | None = None,
    requested_scope: str | None = None,
    requested_identifier: str | None = None,
    resolved_target_scope: str | None = None,
    grant_id: str | None = None,
    grant_mode: str | None = None,
    remaining_uses: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Append an immutable audit record for a cross-scope access attempt (A2AB-18)."""
    ensure_scope_schema(db)
    if decision not in {"denied", "allowed_via_grant"}:
        raise ValueError("Invalid audit decision")
    stamp = iso_utc(utc_now() if now is None else now)
    with db:
        cursor = db.execute(
            """INSERT INTO scope_audit_log(
                timestamp, session_id, tool_name, bound_scope, requested_scope,
                requested_identifier, resolved_target_scope, decision, grant_id,
                grant_mode, remaining_uses, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                stamp,
                session_id,
                str(tool_name),
                str(bound_scope),
                str(requested_scope) if requested_scope is not None else None,
                str(requested_identifier) if requested_identifier is not None else None,
                str(resolved_target_scope) if resolved_target_scope is not None else None,
                decision,
                grant_id,
                grant_mode,
                remaining_uses,
                str(reason),
            ),
        )
    return {
        "id": cursor.lastrowid,
        "timestamp": stamp,
        "session_id": session_id,
        "tool_name": str(tool_name),
        "bound_scope": str(bound_scope),
        "requested_scope": requested_scope,
        "requested_identifier": requested_identifier,
        "resolved_target_scope": resolved_target_scope,
        "decision": decision,
        "grant_id": grant_id,
        "grant_mode": grant_mode,
        "remaining_uses": remaining_uses,
        "reason": str(reason),
    }


def read_scope_audit(
    db: sqlite3.Connection,
    *,
    limit: int = 100,
    decision: str | None = None,
    bound_scope: str | None = None,
) -> list[dict]:
    ensure_scope_schema(db)
    clauses = []
    params: list = []
    if decision is not None:
        clauses.append("decision = ?")
        params.append(decision)
    if bound_scope is not None:
        clauses.append("bound_scope = ?")
        params.append(canonicalize_scope(bound_scope) or bound_scope)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(1000, int(limit))))
    rows = db.execute(
        f"""SELECT id, timestamp, session_id, tool_name, bound_scope, requested_scope,
                   requested_identifier, resolved_target_scope, decision, grant_id,
                   grant_mode, remaining_uses, reason
            FROM scope_audit_log{where} ORDER BY id DESC LIMIT ?""",
        params,
    ).fetchall()
    return [
        {
            "id": r[0],
            "timestamp": r[1],
            "session_id": r[2],
            "tool_name": r[3],
            "bound_scope": r[4],
            "requested_scope": r[5],
            "requested_identifier": r[6],
            "resolved_target_scope": r[7],
            "decision": r[8],
            "grant_id": r[9],
            "grant_mode": r[10],
            "remaining_uses": r[11],
            "reason": r[12],
        }
        for r in rows
    ]


def build_history_hint(
    *,
    total: int,
    scope_filtered: int,
    lifecycle_filtered: int,
    bound_scope: str | None = None,
    include_history: bool = False,
) -> str | None:
    """Build M6-compliant guidance that never nudges include_history=true to bypass scope."""
    scope_label = bound_scope or "current scope"
    if total == 0:
        if scope_filtered > 0 and (lifecycle_filtered == 0 or include_history):
            return (
                f"No matching records in current scope ({scope_label}). "
                f"{scope_filtered} out-of-scope note(s) were hidden; reading outside this scope "
                "requires an explicit user grant (memory_cli.py scope-grant)."
            )
        if scope_filtered > 0 and lifecycle_filtered > 0 and not include_history:
            return (
                f"No current records in scope ({scope_label}). "
                f"{scope_filtered} out-of-scope note(s) were hidden and require an explicit user grant; "
                f"{lifecycle_filtered} in-scope historical record(s) exist "
                "(use include_history=true for in-scope history only)."
            )
        if lifecycle_filtered > 0 and not include_history:
            return (
                f"No current records in scope; {lifecycle_filtered} in-scope historical record(s) were filtered. "
                "Use include_history=true to search in-scope historical source records."
            )
        return None
    if lifecycle_filtered > 0 and not include_history:
        hint = "Use include_history=true to search in-scope historical source records."
        if scope_filtered > 0:
            hint += (
                f" ({scope_filtered} out-of-scope note(s) hidden; "
                "cross-scope access requires an explicit user grant.)"
            )
        return hint
    if scope_filtered > 0:
        return (
            f"{scope_filtered} out-of-scope note(s) were hidden; "
            "cross-scope access requires an explicit user grant."
        )
    return None


def out_of_scope_payload(
    *,
    bound_scope: str,
    tool_name: str,
    requested_scope: str | None = None,
    requested_identifier: str | None = None,
    scope_filtered: int = 1,
    reason: str = "out_of_scope",
    extra: dict | None = None,
) -> dict:
    """Construct a structured out_of_scope denial payload without leaking note bodies or foreign paths."""
    grant_hint = (
        "Ask the user to issue a temporary scope grant via CLI: "
        'memory_cli.py scope-grant --target <scope> --mode once|multi --minutes 30 --reason "<reason>"'
    )
    prefix = (
        f"Access denied: one-time cross-scope grant for '{bound_scope}' was already consumed (grant_exhausted). "
        if reason == "grant_exhausted"
        else f"Access denied: request is outside bound session scope '{bound_scope}'. "
    )
    payload = {
        "error": "out_of_scope",
        "error_code": "out_of_scope",
        "out_of_scope": True,
        "tool": tool_name,
        "bound_scope": bound_scope,
        "scope_filtered": max(0, int(scope_filtered)),
        "reason": reason,
        "grant_required": True,
        "grant_hint": grant_hint,
        "message": prefix + grant_hint,
        "history_hint": build_history_hint(
            total=0,
            scope_filtered=max(1, int(scope_filtered)),
            lifecycle_filtered=0,
            bound_scope=bound_scope,
            include_history=False,
        ),
    }
    if requested_scope is not None:
        payload["requested_scope"] = requested_scope
    if requested_identifier is not None:
        payload["requested_identifier"] = requested_identifier
    if extra:
        payload.update(extra)
    return payload


def annotate_record(
    row: dict,
    *,
    scope: str,
    bound_scope: str | None,
    is_current: bool,
    grant_id: str | None = None,
) -> dict:
    """Attach M5 metadata (`scope`, `in_session_scope`, `temporal_state`) to a returned record."""
    annotated = dict(row)
    resolved = canonicalize_scope(scope) or "unknown"
    in_session = True if bound_scope is None else note_in_scope(resolved, bound_scope)
    annotated["scope"] = resolved
    annotated["in_session_scope"] = in_session
    annotated["temporal_state"] = "current" if is_current else "historical"
    if grant_id and not in_session:
        annotated["grant_id"] = grant_id
    return annotated


@dataclass(frozen=True)
class ScopeDecision:
    allowed: bool
    bound_scope: str | None
    effective_scope: str | None
    grant_id: str | None = None
    reason: str = "in_scope"
    grant_mode: str | None = None
    remaining_uses: int | None = None
    grant_target_scope: str | None = None


class SessionScopeGate:
    """Deterministic server-side scope enforcement coordinator for a session."""

    def __init__(self, memory, *, session_scope: str | None = None, session_id: str | None = None, clock=None):
        self.memory = memory
        self._raw_bound_scope = canonicalize_scope(session_scope, strict=True) if session_scope is not None else None
        self.session_id = session_id
        self.clock = clock
        ensure_scope_schema(self.memory.db)

    @property
    def raw_bound_scope(self) -> str | None:
        return self._raw_bound_scope

    def bound_scope(self) -> str | None:
        if self._raw_bound_scope is None:
            return None
        resolved = self.memory.resolve_scope(self._raw_bound_scope)
        return canonicalize_scope(resolved) or self._raw_bound_scope

    def bind_from_roots(self, roots: list[str]) -> str | None:
        """Bind session scope from MCP roots; never widens an existing bound scope."""
        if not roots:
            return self._raw_bound_scope
        candidate = canonicalize_scope(roots[0])
        if not candidate or candidate == "unknown":
            return self._raw_bound_scope
        if self._raw_bound_scope is None:
            self._raw_bound_scope = candidate
            return self._raw_bound_scope
        current = self.bound_scope()
        resolved_candidate = canonicalize_scope(self.memory.resolve_scope(candidate))
        if resolved_candidate and current and scope_within(resolved_candidate, current):
            self._raw_bound_scope = candidate
        return self._raw_bound_scope

    def evaluate_query(self, tool_name: str, requested_scope=None) -> ScopeDecision:
        """Evaluate a query/list/search scope request with monotonic narrowing + grant check."""
        bound = self.bound_scope()
        if bound is None:
            if requested_scope is None:
                return ScopeDecision(True, None, None, None, "unbound_admin")
            if has_invalid_scope_syntax(requested_scope):
                raise ValueError(f"Invalid scope value: {requested_scope!r}")
            eff = canonicalize_scope(self.memory.resolve_scope(requested_scope))
            return ScopeDecision(True, None, eff, None, "unbound_scoped")

        if requested_scope is None:
            return ScopeDecision(True, bound, bound, None, "session_default")

        if has_invalid_scope_syntax(requested_scope):
            record_scope_audit(
                self.memory.db,
                tool_name=tool_name,
                bound_scope=bound,
                decision="denied",
                reason="invalid_scope_syntax",
                session_id=self.session_id,
                requested_scope=str(requested_scope),
                now=utc_now(self.clock),
            )
            return ScopeDecision(False, bound, None, None, "invalid_scope_syntax")

        resolved_req = canonicalize_scope(self.memory.resolve_scope(requested_scope))
        if not resolved_req or resolved_req == "unknown":
            record_scope_audit(
                self.memory.db,
                tool_name=tool_name,
                bound_scope=bound,
                decision="denied",
                reason="invalid_scope_syntax",
                session_id=self.session_id,
                requested_scope=str(requested_scope),
                now=utc_now(self.clock),
            )
            return ScopeDecision(False, bound, None, None, "invalid_scope_syntax")

        if scope_within(resolved_req, bound):
            return ScopeDecision(True, bound, resolved_req, None, "monotonic_narrow")

        now = utc_now(self.clock)
        grant = consume_scope_grant(
            self.memory.db,
            resolved_req,
            session_id=self.session_id,
            bound_scope=bound,
            now=now,
        )
        if grant is not None:
            record_scope_audit(
                self.memory.db,
                tool_name=tool_name,
                bound_scope=bound,
                decision="allowed_via_grant",
                reason="active_grant",
                session_id=self.session_id,
                requested_scope=str(requested_scope),
                resolved_target_scope=resolved_req,
                grant_id=grant["grant_id"],
                grant_mode=grant["grant_mode"],
                remaining_uses=grant["uses_remaining"],
                now=now,
            )
            return ScopeDecision(
                True,
                bound,
                resolved_req,
                grant["grant_id"],
                "allowed_via_grant",
                grant_mode=grant["grant_mode"],
                remaining_uses=grant["uses_remaining"],
                grant_target_scope=grant["target_scope"],
            )

        exhausted = find_exhausted_grant(
            self.memory.db,
            resolved_req,
            session_id=self.session_id,
            bound_scope=bound,
            now=now,
        )
        if exhausted is not None:
            record_scope_audit(
                self.memory.db,
                tool_name=tool_name,
                bound_scope=bound,
                decision="denied",
                reason="grant_exhausted",
                session_id=self.session_id,
                requested_scope=str(requested_scope),
                resolved_target_scope=resolved_req,
                grant_mode=exhausted["grant_mode"],
                remaining_uses=0,
                now=now,
            )
            return ScopeDecision(
                False,
                bound,
                None,
                None,
                "grant_exhausted",
                grant_mode=exhausted["grant_mode"],
                remaining_uses=0,
            )

        expired = find_expired_grant(
            self.memory.db,
            resolved_req,
            session_id=self.session_id,
            bound_scope=bound,
            now=now,
        )
        reason = "grant_expired" if expired is not None else "scope_widening_denied"
        record_scope_audit(
            self.memory.db,
            tool_name=tool_name,
            bound_scope=bound,
            decision="denied",
            reason=reason,
            session_id=self.session_id,
            requested_scope=str(requested_scope),
            resolved_target_scope=resolved_req,
            grant_mode=expired["grant_mode"] if expired is not None else None,
            remaining_uses=expired["uses_remaining"] if expired is not None else None,
            now=now,
        )
        return ScopeDecision(False, bound, None, None, reason)

    def evaluate_note(
        self,
        tool_name: str,
        note_scope: str | None,
        *,
        identifier: str | None = None,
        audit: bool = True,
        consume: bool | None = None,
    ) -> ScopeDecision:
        """Evaluate direct access to a specific note (e.g., bm_read, bm_context target)."""
        bound = self.bound_scope()
        resolved_note = canonicalize_scope(self.memory.resolve_scope(note_scope)) if note_scope else "unknown"
        if bound is None:
            return ScopeDecision(True, None, resolved_note, None, "unbound_admin")

        if note_in_scope(resolved_note, bound):
            return ScopeDecision(True, bound, resolved_note, None, "in_session_scope")

        should_consume = audit if consume is None else consume
        now = utc_now(self.clock)
        grant = None
        if resolved_note and resolved_note != "unknown":
            if should_consume:
                grant = consume_scope_grant(
                    self.memory.db,
                    resolved_note,
                    session_id=self.session_id,
                    bound_scope=bound,
                    now=now,
                )
            else:
                grant = find_active_grant(
                    self.memory.db,
                    resolved_note,
                    session_id=self.session_id,
                    bound_scope=bound,
                    now=now,
                )
        if grant is not None:
            if audit:
                record_scope_audit(
                    self.memory.db,
                    tool_name=tool_name,
                    bound_scope=bound,
                    decision="allowed_via_grant",
                    reason="active_grant",
                    session_id=self.session_id,
                    requested_identifier=identifier,
                    resolved_target_scope=resolved_note,
                    grant_id=grant["grant_id"],
                    grant_mode=grant["grant_mode"],
                    remaining_uses=grant["uses_remaining"],
                    now=now,
                )
            return ScopeDecision(
                True,
                bound,
                resolved_note,
                grant["grant_id"],
                "allowed_via_grant",
                grant_mode=grant["grant_mode"],
                remaining_uses=grant["uses_remaining"],
                grant_target_scope=grant["target_scope"],
            )

        exhausted = (
            find_exhausted_grant(
                self.memory.db,
                resolved_note,
                session_id=self.session_id,
                bound_scope=bound,
                now=now,
            )
            if resolved_note and resolved_note != "unknown"
            else None
        )
        if exhausted is not None:
            if audit:
                record_scope_audit(
                    self.memory.db,
                    tool_name=tool_name,
                    bound_scope=bound,
                    decision="denied",
                    reason="grant_exhausted",
                    session_id=self.session_id,
                    requested_identifier=identifier,
                    resolved_target_scope=resolved_note,
                    grant_mode=exhausted["grant_mode"],
                    remaining_uses=0,
                    now=now,
                )
            return ScopeDecision(
                False,
                bound,
                resolved_note,
                None,
                "grant_exhausted",
                grant_mode=exhausted["grant_mode"],
                remaining_uses=0,
            )

        expired = (
            find_expired_grant(
                self.memory.db,
                resolved_note,
                session_id=self.session_id,
                bound_scope=bound,
                now=now,
            )
            if resolved_note and resolved_note != "unknown"
            else None
        )
        reason = "grant_expired" if expired is not None else "out_of_scope"
        if audit:
            record_scope_audit(
                self.memory.db,
                tool_name=tool_name,
                bound_scope=bound,
                decision="denied",
                reason=reason,
                session_id=self.session_id,
                requested_identifier=identifier,
                resolved_target_scope=resolved_note,
                grant_mode=expired["grant_mode"] if expired is not None else None,
                remaining_uses=expired["uses_remaining"] if expired is not None else None,
                now=now,
            )
        return ScopeDecision(False, bound, resolved_note, None, reason)
