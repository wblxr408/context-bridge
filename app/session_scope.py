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

from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Literal
from weakref import WeakValueDictionary

from admission import canonical_scope, scope_from_uri as scope_from_uri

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
    tenant_id: str = ""
    principal_id: str = ""
    operation_id: str = ""


@dataclass(frozen=True)
class AuthorizationReceipt:
    """Evidence of one committed use, for rechecking the same delivery only."""

    grant_id: str
    operation_id: str
    target_scope: str
    expires_at: str | None
    tenant_id: str
    principal_id: str
    session_id: str | None
    bound_scope: str | None
    audit_id: int


_GRANTS_DDL = """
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
    last_used_at TEXT,
    tenant_id TEXT DEFAULT '',
    principal_id TEXT DEFAULT '',
    operation_id TEXT DEFAULT ''
)"""

_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS scope_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    session_id TEXT,
    tool_name TEXT NOT NULL,
    bound_scope TEXT NOT NULL DEFAULT '',
    requested_scope TEXT,
    requested_identifier TEXT,
    resolved_target_scope TEXT,
    decision TEXT NOT NULL CHECK(decision IN ('denied', 'allowed_via_grant', 'grant_issued', 'grant_revoked')),
    grant_id TEXT,
    grant_mode TEXT,
    remaining_uses INTEGER,
    reason TEXT NOT NULL,
    tenant_id TEXT DEFAULT '',
    principal_id TEXT DEFAULT '',
    operation_id TEXT DEFAULT '',
    actor TEXT,
    consumed INTEGER NOT NULL DEFAULT 0
)"""

_SCOPE_INDEXES_AND_TRIGGERS = (
    "CREATE INDEX IF NOT EXISTS scope_grants_target ON scope_grants(target_scope, expires_at)",
    "CREATE INDEX IF NOT EXISTS scope_grants_session ON scope_grants(session_id, expires_at)",
    "CREATE INDEX IF NOT EXISTS scope_grants_owner ON scope_grants(tenant_id, principal_id, expires_at)",
    "CREATE INDEX IF NOT EXISTS scope_audit_time ON scope_audit_log(timestamp, id)",
    """CREATE TRIGGER IF NOT EXISTS scope_audit_no_update BEFORE UPDATE ON scope_audit_log
       BEGIN SELECT RAISE(ABORT, 'scope_audit_log is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS scope_audit_no_delete BEFORE DELETE ON scope_audit_log
       BEGIN SELECT RAISE(ABORT, 'scope_audit_log is append-only'); END""",
    "CREATE INDEX IF NOT EXISTS scope_audit_owner ON scope_audit_log(tenant_id, principal_id, id)",
    "CREATE INDEX IF NOT EXISTS scope_audit_operation_v2 ON scope_audit_log(operation_id, grant_id)",
)
SCOPE_SCHEMA = ";\n".join((_GRANTS_DDL, _AUDIT_DDL, *_SCOPE_INDEXES_AND_TRIGGERS)) + ";"

_SCHEMA_LOCK = threading.Lock()
_LOCK_REGISTRY_GUARD = threading.Lock()
_CONNECTION_LOCKS = WeakValueDictionary()


def _connection_lock(db):
    # sqlite3.Connection cannot be weak-referenced. Retain only locks in actual use.
    with _LOCK_REGISTRY_GUARD:
        lock = _CONNECTION_LOCKS.get(id(db))
        if lock is None:
            lock = _CONNECTION_LOCKS[id(db)] = threading.RLock()
        return lock


def _execute(db, sql, params=()):
    """Bound contention for short-timeout connections without changing the caller's busy handler."""
    deadline = time.monotonic() + 5
    delay = 0.002
    while True:
        try:
            return db.execute(sql, params)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


@contextmanager
def _transaction(db):
    """Own the writer transaction or isolate just this change in a caller transaction."""
    nested = db.in_transaction
    _execute(db, "SAVEPOINT scope_change" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        _execute(db, "RELEASE scope_change" if nested else "COMMIT")
    except BaseException:
        if db.in_transaction:
            if nested:
                db.execute("ROLLBACK TO scope_change")
                db.execute("RELEASE scope_change")
            else:
                db.execute("ROLLBACK")
        raise


def _schema_ready(db):
    # The last index is a database-local migration marker. It follows rollback,
    # file replacement, and separate :memory: databases without a stale path cache.
    return _execute(db, """SELECT 1 FROM main.sqlite_schema WHERE type='index'
                           AND tbl_name='scope_audit_log' AND name='scope_audit_operation_v2'""").fetchone()


def _migrate_scope_schema(db):
    db.execute(_GRANTS_DDL)
    columns = {row[1] for row in db.execute("PRAGMA table_info(scope_grants)")}
    for name, definition in (
        ("session_id", "TEXT"), ("bound_scope", "TEXT"), ("tenant_id", "TEXT DEFAULT ''"),
        ("principal_id", "TEXT DEFAULT ''"), ("operation_id", "TEXT DEFAULT ''"),
        # Batch-1 grants were time-limited, multi-use grants.
        ("grant_mode", "TEXT NOT NULL DEFAULT 'multi'"), ("uses_remaining", "INTEGER"),
        ("used_count", "INTEGER NOT NULL DEFAULT 0"), ("last_used_at", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE scope_grants ADD COLUMN {name} {definition}")

    # SQLite cannot widen the old decision CHECK in place. Copy explicit columns
    # (including audit ids) before replacing the table within this transaction.
    legacy = [row[1] for row in db.execute("PRAGMA table_info(scope_audit_log)")]
    if legacy:
        objects = db.execute("""SELECT sql FROM sqlite_schema WHERE tbl_name='scope_audit_log'
                                AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
        db.execute(_AUDIT_DDL.replace("IF NOT EXISTS scope_audit_log", "scope_audit_upgrade"))
        known = {row[1] for row in db.execute("PRAGMA table_info(scope_audit_upgrade)")}
        if not known.issuperset(legacy):
            raise ValueError("Unrecognized audit columns, refusing to discard data")
        names = ", ".join(legacy)
        db.execute(f"INSERT INTO scope_audit_upgrade ({names}) SELECT {names} FROM scope_audit_log")
        db.execute("DROP TABLE scope_audit_log")
        db.execute("ALTER TABLE scope_audit_upgrade RENAME TO scope_audit_log")
        for (sql,) in objects:
            db.execute(sql)
    else:
        db.execute(_AUDIT_DDL)
    for statement in _SCOPE_INDEXES_AND_TRIGGERS:
        db.execute(statement)


def ensure_scope_schema(db: sqlite3.Connection) -> None:
    """Initialize once per database, never committing a caller's transaction."""
    with _connection_lock(db):
        if _schema_ready(db):
            return
        with _SCHEMA_LOCK:
            if not _schema_ready(db):
                with _transaction(db):
                    if not _schema_ready(db):  # Another process may have acquired the writer first.
                        _migrate_scope_schema(db)


@contextmanager
def _scope_db(db, *, write=False):
    with _connection_lock(db):
        ensure_scope_schema(db)
        with _transaction(db) if write else nullcontext():
            yield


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


def has_invalid_scope_syntax(value) -> bool:
    return not isinstance(value, str) or canonical_scope(value) == "unknown"


def canonicalize_scope(value, *, strict: bool = False) -> str | None:
    if value is None:
        return None
    result = canonical_scope(value) if isinstance(value, str) else "unknown"
    if strict and result == "unknown":
        raise ValueError(f"Invalid scope value: {value!r}")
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
    return child_k == parent_k or child_k.startswith(parent_k.rstrip("/") + "/")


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
    if note_k == eff_k or note_k.startswith(eff_k.rstrip("/") + "/"):
        return True
    if allow_parent_inheritance and eff_k.startswith(note_k.rstrip("/") + "/"):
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


def _identifier(value: str | None, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _operation_id(value: str | None) -> str:
    return _identifier(value, "operation_id") or "op_" + secrets.token_hex(12)


def _partition(tenant_id, principal_id, allow_unowned_admin, *, listing=False):
    """Bind every read and mutation. Legacy callers cannot use newly owned grants."""
    tenant = _identifier(tenant_id, "tenant_id")
    principal = _identifier(principal_id, "principal_id")
    clauses, params = [], []
    if tenant:
        clauses.append("tenant_id = ?")
        params.append(tenant)
    else:
        clauses.append("COALESCE(tenant_id, '') = ''")
    if principal:
        clauses.append("principal_id = ?")
        params.append(principal)
    elif not (listing and tenant):
        clauses.append("COALESCE(principal_id, '') = ''")
    condition = " AND ".join(clauses)
    if allow_unowned_admin is True:
        condition = f"({condition}) OR (COALESCE(tenant_id, '') = '' AND COALESCE(principal_id, '') = '')"
    return f"({condition})", params


def _current(now=None, clock=None) -> datetime:
    if now is None:
        now = clock() if clock is not None else time.time()
    if isinstance(now, (float, int)):
        return datetime.fromtimestamp(now, timezone.utc)
    return utc_now(lambda: now)


def _append_audit(db, *, tool_name, bound_scope, decision, reason, session_id=None,
                  requested_scope=None, requested_identifier=None, resolved_target_scope=None,
                  grant_id=None, grant_mode=None, remaining_uses=None, tenant_id="", principal_id="",
                  operation_id, actor=None, timestamp, consumed=False):
    event = dict(
        timestamp=timestamp, session_id=session_id, tool_name=tool_name, bound_scope=bound_scope or "",
        requested_scope=requested_scope, requested_identifier=requested_identifier,
        resolved_target_scope=resolved_target_scope, decision=decision, grant_id=grant_id,
        grant_mode=grant_mode, remaining_uses=remaining_uses, reason=reason, tenant_id=tenant_id,
        principal_id=principal_id, operation_id=operation_id, actor=actor, consumed=int(consumed),
    )
    cursor = db.execute(
        f"INSERT INTO scope_audit_log ({', '.join(event)}) VALUES ({', '.join('?' for _ in event)})",
        tuple(event.values()),
    )
    if cursor.rowcount != 1:
        raise sqlite3.IntegrityError("Audit event was not recorded")
    return {"id": cursor.lastrowid, **event}


def _grant_event(db, grant, decision, actor, reason, stamp, operation):
    _append_audit(
        db, tool_name=decision, decision=decision, actor=actor, reason=reason, timestamp=stamp,
        operation_id=operation, session_id=grant["session_id"], bound_scope=grant["bound_scope"],
        resolved_target_scope=grant["target_scope"], grant_id=grant["grant_id"],
        grant_mode=grant["grant_mode"], remaining_uses=grant["uses_remaining"],
        tenant_id=grant["tenant_id"], principal_id=grant["principal_id"],
    )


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
    tenant_id: str | None = None,
    principal_id: str | None = None,
    operation_id: str | None = None,
    require_bound_context: bool = False,
    strict_binding: bool = False,
    admin_override: bool = False,
    now: datetime | None = None,
) -> dict:
    """Issue a bounded time-limited cross-scope read grant (human/CLI only).

    `grant_mode` defaults to `'once'` (single-use cross-scope crossing) unless
    the user explicitly specifies `'multi'` (persistent until expiry/revocation).
    """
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
    tenant = _identifier(tenant_id, "tenant_id")
    principal = _identifier(principal_id, "principal_id")
    operation = _operation_id(operation_id)
    _identifier(session_id, "session_id")
    if (require_bound_context or strict_binding) and admin_override is not True and not (session_id or bound):
        raise ValueError("Grant requires a session_id or bound_scope")
    current = _current(now)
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

    grant = asdict(ScopeGrant(
        grant_id="grant_" + secrets.token_hex(12), session_id=session_id, bound_scope=bound,
        target_scope=target, issued_by=issuer_clean, reason=reason.strip(), issued_at=iso_utc(current),
        expires_at=iso_utc(expiry), grant_mode=grant_mode, uses_remaining=1 if grant_mode == "once" else None,
        tenant_id=tenant, principal_id=principal, operation_id=operation,
    ))
    with _scope_db(db, write=True):
        inserted = db.execute(
            f"INSERT INTO scope_grants ({', '.join(grant)}) VALUES ({', '.join('?' for _ in grant)})",
            tuple(grant.values()),
        )
        if inserted.rowcount != 1:
            raise sqlite3.IntegrityError("Grant was not recorded")
        _grant_event(db, grant, "grant_issued", issuer_clean, grant["reason"], grant["issued_at"], operation)
    return grant


create_scope_grant = grant_scope = issue_scope_grant


def revoke_scope_grant(
    db: sqlite3.Connection,
    grant_id: str,
    *,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    allow_unowned_admin: bool = False,
    revoked_by: str = "user",
    reason: str = "user_revoked",
    operation_id: str | None = None,
    now: datetime | None = None,
) -> dict:
    owner, args = _partition(tenant_id, principal_id, allow_unowned_admin)
    operation = _operation_id(operation_id)
    if not _identifier(revoked_by, "revoked_by") or not _identifier(reason, "reason"):
        raise ValueError("Revocation requires an actor and reason")
    with _scope_db(db, write=True):
        stamp = iso_utc(_current(now))
        cursor = db.execute(
            f"""UPDATE scope_grants SET revoked_at = ?
                WHERE grant_id = ? AND revoked_at IS NULL AND {owner} RETURNING *""",
            (stamp, grant_id, *args),
        )
        row = cursor.fetchone()
        if row is not None:
            grant = dict(zip((c[0] for c in cursor.description), row))
            # Admin access to a pre-partition row belongs in the acting tenant's log.
            grant.update(tenant_id=tenant_id or "", principal_id=principal_id or "")
            _grant_event(db, grant, "grant_revoked", revoked_by, reason, stamp, operation)
    return {"grant_id": grant_id, "revoked": row is not None, "revoked_at": stamp if row else None,
            "operation_id": operation}


def _rows(cursor):
    columns = [c[0] for c in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _grant_state(grant, current):
    expiry = grant["expires_at"]
    if grant["revoked_at"] is not None or (expiry is not None and parse_iso_utc(expiry) <= current):
        return "expired"
    remaining = grant["uses_remaining"]
    if (remaining is not None and remaining <= 0) or (grant["grant_mode"] == "once" and remaining is None):
        return "exhausted"
    return "active"


def list_scope_grants(
    db: sqlite3.Connection,
    *,
    active_only: bool = False,
    session_id: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    allow_unowned_admin: bool = False,
    now: datetime | None = None,
) -> list[dict]:
    owner, args = _partition(tenant_id, principal_id, allow_unowned_admin, listing=True)
    if session_id is not None:
        owner += " AND (session_id IS NULL OR session_id = ?)"
        args.append(session_id)
    with _scope_db(db):
        rows = _rows(_execute(db, f"SELECT * FROM scope_grants WHERE {owner} ORDER BY issued_at DESC, grant_id DESC", args))
    current = _current(now)
    grants = []
    for item in rows:
        state = _grant_state(item, current)
        if active_only and state != "active":
            continue
        item["active"] = state == "active"
        item["exhausted"] = state == "exhausted"
        grants.append(item)
    return grants


@dataclass(frozen=True)
class _GrantContext:
    session_id: str | None
    bound_scope: str | None
    tenant_id: str | None
    principal_id: str | None
    allow_unowned_admin: bool
    reject_unscoped_grants: bool
    allow_global_grants: bool
    strict_binding: bool

    def predicate(self):
        owner, args = _partition(self.tenant_id, self.principal_id, self.allow_unowned_admin)
        clauses = [owner]
        for field, value in (("session_id", self.session_id), ("bound_scope", self.bound_scope)):
            if self.strict_binding and value:
                clauses.append(f"{field} = ?")
            else:
                clauses.append(f"(NULLIF({field}, '') IS NULL OR {field} = ?)")
            args.append(value)
        if self.strict_binding or self.reject_unscoped_grants or not self.allow_global_grants:
            clauses.append("(NULLIF(TRIM(session_id), '') IS NOT NULL OR NULLIF(TRIM(bound_scope), '') IS NOT NULL)")
        return " AND ".join(clauses), args


def _matching_grant(db, target, context, current, state):
    if not target or target == "unknown" or context.bound_scope == "unknown":
        return None
    predicate, args = context.predicate()
    order = "issued_at" if state == "exhausted" else "expires_at"
    rows = _rows(_execute(db, f"""SELECT * FROM scope_grants WHERE {predicate}
                                  ORDER BY {order} DESC, grant_id DESC""", args))
    for grant in rows:
        if _grant_state(grant, current) == state and scope_within(target, grant["target_scope"]):
            return grant
    return None


def find_active_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    allow_unowned_admin: bool = False,
    reject_unscoped_grants: bool = False,
    allow_global_grants: bool = True,
    strict_binding: bool = False,
    now: datetime | None = None,
) -> dict | None:
    context = _GrantContext(
        session_id, canonicalize_scope(bound_scope), tenant_id, principal_id,
        allow_unowned_admin, reject_unscoped_grants, allow_global_grants, strict_binding,
    )
    with _scope_db(db):
        return _matching_grant(db, canonicalize_scope(target_scope), context, _current(now), "active")


def find_exhausted_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    allow_unowned_admin: bool = False,
    reject_unscoped_grants: bool = False,
    allow_global_grants: bool = True,
    strict_binding: bool = False,
    now: datetime | None = None,
) -> dict | None:
    context = _GrantContext(
        session_id, canonicalize_scope(bound_scope), tenant_id, principal_id,
        allow_unowned_admin, reject_unscoped_grants, allow_global_grants, strict_binding,
    )
    with _scope_db(db):
        return _matching_grant(db, canonicalize_scope(target_scope), context, _current(now), "exhausted")


def find_expired_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    allow_unowned_admin: bool = False,
    reject_unscoped_grants: bool = False,
    allow_global_grants: bool = True,
    strict_binding: bool = False,
    now: datetime | None = None,
) -> dict | None:
    context = _GrantContext(
        session_id, canonicalize_scope(bound_scope), tenant_id, principal_id,
        allow_unowned_admin, reject_unscoped_grants, allow_global_grants, strict_binding,
    )
    with _scope_db(db):
        return _matching_grant(db, canonicalize_scope(target_scope), context, _current(now), "expired")


def consume_scope_grant(
    db: sqlite3.Connection,
    target_scope: str,
    *,
    session_id: str | None = None,
    bound_scope: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    allow_unowned_admin: bool = False,
    reject_unscoped_grants: bool = False,
    allow_global_grants: bool = True,
    strict_binding: bool = False,
    operation_id: str | None = None,
    tool_name: str = "consume_scope_grant",
    requested_scope: str | None = None,
    requested_identifier: str | None = None,
    now: datetime | None = None,
    clock=None,
) -> dict | None:
    """Consume and audit one use. A supplied clock is evaluated only after the writer lock."""
    target = canonicalize_scope(target_scope)
    context = _GrantContext(
        session_id, canonicalize_scope(bound_scope), tenant_id, principal_id,
        allow_unowned_admin, reject_unscoped_grants, allow_global_grants, strict_binding,
    )
    operation = _operation_id(operation_id)
    predicate, args = context.predicate()
    with _scope_db(db):
        nested = db.in_transaction
        with _transaction(db):
            if nested:
                # A caller may have begun a DEFERRED transaction. Reserve the writer
                # before sampling time even when BEGIN IMMEDIATE cannot be nested.
                _execute(db, f"UPDATE scope_grants SET used_count = used_count WHERE 0 AND {predicate}", args)
            current = _current(now, clock)
            grant = _matching_grant(db, target, context, current, "active")
            if grant is None:
                return None
            stamp = iso_utc(current)
            changed = db.execute(
                f"""UPDATE scope_grants
                    SET uses_remaining = uses_remaining - 1, used_count = used_count + 1, last_used_at = ?
                    WHERE grant_id = ? AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?)
                      AND (uses_remaining IS NULL OR uses_remaining > 0)
                      AND {predicate}""",
                (stamp, grant["grant_id"], stamp, *args),
            ).rowcount
            if changed != 1:
                return None
            if grant["uses_remaining"] is not None:
                grant["uses_remaining"] -= 1
            grant["used_count"] += 1
            grant["last_used_at"] = stamp
            grant["operation_id"] = operation
            event = _append_audit(
                db, tool_name=tool_name, decision="allowed_via_grant", reason="active_grant",
                session_id=session_id, bound_scope=context.bound_scope, requested_scope=requested_scope,
                requested_identifier=requested_identifier, resolved_target_scope=target,
                grant_id=grant["grant_id"], grant_mode=grant["grant_mode"], remaining_uses=grant["uses_remaining"],
                tenant_id=tenant_id or "", principal_id=principal_id or "",
                operation_id=operation, actor=principal_id, timestamp=stamp, consumed=True,
            )
            grant["receipt"] = AuthorizationReceipt(
                grant_id=grant["grant_id"], operation_id=operation, target_scope=target,
                expires_at=grant["expires_at"], tenant_id=event["tenant_id"], principal_id=event["principal_id"],
                session_id=session_id, bound_scope=context.bound_scope, audit_id=event["id"],
            )
            return grant


authorize_scope_access = consume_scope_grant


def _receipt_matches(db, receipt):
    row = _execute(db, """
        SELECT g.target_scope, g.expires_at
        FROM scope_grants g JOIN scope_audit_log a ON a.grant_id = g.grant_id
        WHERE g.grant_id = ? AND g.revoked_at IS NULL AND a.id = ?
          AND a.decision = 'allowed_via_grant' AND a.consumed = 1 AND a.operation_id = ?
          AND a.resolved_target_scope = ? AND a.session_id IS ? AND a.bound_scope = ?
          AND a.tenant_id = ? AND a.principal_id = ?
          AND ((COALESCE(g.tenant_id, '') = a.tenant_id AND COALESCE(g.principal_id, '') = a.principal_id)
               OR (COALESCE(g.tenant_id, '') = '' AND COALESCE(g.principal_id, '') = ''))
          AND (NULLIF(g.session_id, '') IS NULL OR g.session_id = a.session_id)
          AND (NULLIF(g.bound_scope, '') IS NULL OR g.bound_scope = a.bound_scope)
        """, (receipt.grant_id, receipt.audit_id, receipt.operation_id, receipt.target_scope,
              receipt.session_id, receipt.bound_scope or "", receipt.tenant_id, receipt.principal_id)).fetchone()
    return bool(row and row[1] == receipt.expires_at and scope_within(receipt.target_scope, row[0]))


def revalidate_authorization(
    db: sqlite3.Connection,
    receipt: AuthorizationReceipt,
    *,
    now: datetime | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    session_id: str | None = None,
    bound_scope: str | None = None,
    operation_id: str | None = None,
    target_scope: str | None = None,
) -> bool:
    """Verify the original use against its immutable event and live grant, even when exhausted."""
    if not isinstance(receipt, AuthorizationReceipt):
        return False
    for expected, actual in (
        (tenant_id, receipt.tenant_id), (principal_id, receipt.principal_id),
        (session_id, receipt.session_id), (operation_id, receipt.operation_id),
        (canonicalize_scope(bound_scope), receipt.bound_scope),
        (canonicalize_scope(target_scope), receipt.target_scope),
    ):
        if expected is not None and expected != actual:
            return False
    with _scope_db(db):
        if not _receipt_matches(db, receipt):
            return False
        # An explicit transaction or unfinished SELECT can hold an older WAL
        # snapshot. Also require the committed view, without ending caller work.
        path = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        if path and (db.in_transaction or db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"):
            try:
                with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as fresh:
                    if not _receipt_matches(fresh, receipt):
                        return False
            except sqlite3.Error:
                return False  # No proof of a committed, still-authorized use.
        return receipt.expires_at is None or parse_iso_utc(receipt.expires_at) > _current(now)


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
    tenant_id: str | None = None,
    principal_id: str | None = None,
    operation_id: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Append an access decision. Management events are internal to issue/revoke."""
    if decision not in {"denied", "allowed_via_grant"}:
        raise ValueError("Invalid audit decision")
    with _scope_db(db, write=True):
        return _append_audit(
            db, tool_name=str(tool_name), bound_scope=canonicalize_scope(bound_scope),
            decision=decision, reason=str(reason), session_id=session_id,
            requested_scope=requested_scope, requested_identifier=requested_identifier,
            resolved_target_scope=resolved_target_scope, grant_id=grant_id, grant_mode=grant_mode,
            remaining_uses=remaining_uses, tenant_id=_identifier(tenant_id, "tenant_id"),
            principal_id=_identifier(principal_id, "principal_id"), operation_id=_operation_id(operation_id),
            actor=principal_id, timestamp=iso_utc(_current(now)),
        )


def read_scope_audit(
    db: sqlite3.Connection,
    *,
    limit: int = 100,
    decision: str | None = None,
    bound_scope: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
    session_id: str | None = None,
    operation_id: str | None = None,
    allow_unowned_admin: bool = False,
) -> list[dict]:
    owner, params = _partition(tenant_id, principal_id, allow_unowned_admin, listing=True)
    clauses = [owner]
    for column, value in (("decision", decision), ("bound_scope", canonicalize_scope(bound_scope)),
                          ("session_id", session_id), ("operation_id", operation_id)):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    params.append(max(1, min(1000, int(limit))))
    with _scope_db(db):
        return _rows(_execute(db, f"""SELECT * FROM scope_audit_log WHERE {' AND '.join(clauses)}
                                      ORDER BY id DESC LIMIT ?""", params))


list_scope_audit = query_scope_audit = read_scope_audit


def build_history_hint(
    *,
    total: int,
    scope_filtered: int,
    lifecycle_filtered: int,
    bound_scope: str | None = None,
    include_history: bool = False,
    include_diagnostic_counts: bool = False,
) -> str | None:
    """Ordinary guidance is independent of the existence or volume of other workspaces."""
    parts = []
    if total == 0:
        label = f" ({bound_scope})" if bound_scope else ""
        parts.append(f"No matching records in current scope{label}. "
                     "History stays within this scope. Cross-scope access requires an explicit user grant.")
    if lifecycle_filtered > 0 and not include_history:
        parts.append("Use include_history=true to search in-scope historical source records.")
    if include_diagnostic_counts is True and scope_filtered > 0:
        parts.append(f"{scope_filtered} out-of-scope note(s) were hidden.")
    return " ".join(parts) or None


build_zero_result_guidance = build_history_hint


def out_of_scope_payload(
    *,
    bound_scope: str,
    tool_name: str,
    requested_scope: str | None = None,
    requested_identifier: str | None = None,
    scope_filtered: int = 1,
    reason: str = "out_of_scope",
    extra: dict | None = None,
    include_diagnostic_counts: bool = False,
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
        **(extra or {}),
        "error": "out_of_scope",
        "error_code": "out_of_scope",
        "out_of_scope": True,
        "tool": tool_name,
        "bound_scope": bound_scope,
        # One denied request, irrespective of how many documents were inspected.
        "scope_filtered": max(0, int(scope_filtered)) if include_diagnostic_counts is True else 1,
        "reason": reason,
        "grant_required": True,
        "grant_hint": grant_hint,
        "message": prefix + grant_hint,
        "history_hint": build_history_hint(
            total=0,
            scope_filtered=scope_filtered,
            lifecycle_filtered=0,
            bound_scope=bound_scope,
            include_history=False,
            include_diagnostic_counts=include_diagnostic_counts,
        ),
    }
    if requested_scope is not None:
        payload["requested_scope"] = requested_scope
    if requested_identifier is not None:
        payload["requested_identifier"] = requested_identifier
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
    receipt: AuthorizationReceipt | None = None


class SessionScopeGate:
    """Deterministic server-side scope enforcement coordinator for a session."""

    def __init__(
        self, memory, *, session_scope: str | None = None, session_id: str | None = None,
        clock=None, tenant_id: str | None = None, principal_id: str | None = None,
        allow_unowned_admin: bool = False, reject_unscoped_grants: bool = False,
        allow_global_grants: bool = True, strict_binding: bool = False,
    ):
        self.memory = memory
        self._raw_bound_scope = canonicalize_scope(session_scope, strict=True) if session_scope is not None else None
        self.session_id = session_id
        self.clock = clock
        self.tenant_id = tenant_id
        self.principal_id = principal_id
        self._grant_policy = dict(
            allow_unowned_admin=allow_unowned_admin, reject_unscoped_grants=reject_unscoped_grants,
            allow_global_grants=allow_global_grants, strict_binding=strict_binding,
        )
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

    def evaluate_query(
        self, tool_name: str, requested_scope=None, *, operation_id: str | None = None,
    ) -> ScopeDecision:
        """Evaluate a query, allowing narrowing or one audited cross-scope operation."""
        bound = self.bound_scope()
        if requested_scope is None:
            return ScopeDecision(True, bound, bound, reason="session_default" if bound else "unbound_admin")
        target = None
        if not has_invalid_scope_syntax(requested_scope):
            target = canonicalize_scope(self.memory.resolve_scope(requested_scope))
        if not target or target == "unknown":
            if bound is None:
                raise ValueError(f"Invalid scope value: {requested_scope!r}")
            record_scope_audit(
                self.memory.db, tool_name=tool_name, bound_scope=bound, decision="denied",
                reason="invalid_scope_syntax", session_id=self.session_id, requested_scope=str(requested_scope),
                tenant_id=self.tenant_id, principal_id=self.principal_id, operation_id=operation_id,
                now=utc_now(self.clock),
            )
            return ScopeDecision(False, bound, None, reason="invalid_scope_syntax")
        if bound is None:
            return ScopeDecision(True, None, target, reason="unbound_scoped")
        if scope_within(target, bound):
            return ScopeDecision(True, bound, target, reason="monotonic_narrow")
        return self._cross_scope(tool_name, bound, target, operation_id, requested_scope=str(requested_scope))

    def evaluate_note(
        self,
        tool_name: str,
        note_scope: str | None,
        *,
        identifier: str | None = None,
        audit: bool = True,
        consume: bool | None = None,
        operation_id: str | None = None,
    ) -> ScopeDecision:
        """A preview can check eligibility but only a consumption returns a receipt."""
        bound = self.bound_scope()
        target = "unknown" if has_invalid_scope_syntax(note_scope) else canonicalize_scope(
            self.memory.resolve_scope(note_scope)
        )
        if bound is None:
            return ScopeDecision(True, None, target, reason="unbound_admin")
        if note_in_scope(target, bound):
            return ScopeDecision(True, bound, target, reason="in_session_scope")
        return self._cross_scope(
            tool_name, bound, target, operation_id, identifier=identifier, audit=audit,
            consume=audit if consume is None else consume,
        )

    def _cross_scope(self, tool_name, bound, target, operation_id, *, requested_scope=None,
                     identifier=None, audit=True, consume=True):
        db = self.memory.db
        context = dict(session_id=self.session_id, bound_scope=bound, tenant_id=self.tenant_id,
                       principal_id=self.principal_id)
        request = dict(tool_name=tool_name, operation_id=operation_id, requested_scope=requested_scope,
                       requested_identifier=identifier)
        if consume:
            # Do not take a clock snapshot before waiting for the writer.
            grant = consume_scope_grant(db, target, **context, **self._grant_policy, **request, clock=self.clock)
        else:
            grant = find_active_grant(db, target, **context, **self._grant_policy, now=utc_now(self.clock))
        if grant is not None:
            if audit and not consume:
                record_scope_audit(
                    db, **context, **request, decision="allowed_via_grant", reason="active_grant",
                    resolved_target_scope=target, grant_id=grant["grant_id"], grant_mode=grant["grant_mode"],
                    remaining_uses=grant["uses_remaining"], now=utc_now(self.clock),
                )
            return ScopeDecision(
                True, bound, target, grant["grant_id"], "allowed_via_grant",
                grant_mode=grant["grant_mode"], remaining_uses=grant["uses_remaining"],
                grant_target_scope=grant["target_scope"], receipt=grant.get("receipt"),
            )

        now = utc_now(self.clock)
        match = find_exhausted_grant(db, target, **context, **self._grant_policy, now=now)
        if match:
            reason = "grant_exhausted"
        else:
            match = find_expired_grant(db, target, **context, **self._grant_policy, now=now)
            reason = "scope_widening_denied" if requested_scope is not None else "out_of_scope"
            if match:
                reason = "grant_expired"
        mode = match["grant_mode"] if match else None
        remaining = match["uses_remaining"] if match else None
        if audit:
            record_scope_audit(
                db, **context, **request, decision="denied", reason=reason,
                resolved_target_scope=target, grant_mode=mode, remaining_uses=remaining, now=now,
            )
        return ScopeDecision(
            False, bound, None if requested_scope is not None else target, reason=reason,
            grant_mode=mode, remaining_uses=remaining,
        )
