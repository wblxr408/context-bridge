"""Regression tests for BRIDGE-AUD-02/03/04/06/08/16 at the SQLite and gate boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

import admission
import session_scope as scope


HOME = "d:/contextrail"
TARGET = "d:/other"
OWNER = {"tenant_id": "red", "principal_id": "alice"}
CONTEXT = {"session_id": "s1", "bound_scope": HOME}
NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        yield conn


def issue(conn, **options):
    return scope.issue_scope_grant(conn, TARGET, duration_minutes=1, reason="inspect", **options)


def gate(conn, **options):
    memory = SimpleNamespace(db=conn, resolve_scope=lambda value: value)
    return scope.SessionScopeGate(memory, session_scope=HOME, session_id="s1", **options)


def test_management_events_are_append_only_and_attributed(db):
    assert scope.read_scope_audit(db) == []
    grant = issue(db, issued_by="user:ops", **CONTEXT)
    issued, = scope.read_scope_audit(db)
    assert issued["decision"] == "grant_issued"
    assert issued["actor"] == "user:ops"
    assert issued["reason"] == "inspect"
    assert issued["timestamp"] == grant["issued_at"]
    assert issued["operation_id"] == grant["operation_id"] != ""
    assert issued["bound_scope"] == HOME and issued["session_id"] == "s1"
    result = scope.revoke_scope_grant(
        db, grant["grant_id"], revoked_by="user:bob", reason="finished", operation_id="close"
    )
    assert result["revoked"]
    assert not scope.revoke_scope_grant(db, grant["grant_id"])["revoked"]
    revoked, original = scope.read_scope_audit(db)
    assert original == issued
    assert revoked["decision"] == "grant_revoked"
    assert revoked["actor"] == "user:bob" and revoked["reason"] == "finished"
    assert revoked["timestamp"] == result["revoked_at"]
    assert revoked["operation_id"] == "close"
    for sql in ("DELETE FROM scope_audit_log", "UPDATE scope_audit_log SET reason='changed'"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)
        db.rollback()
    assert scope.read_scope_audit(db) == [revoked, issued]


@pytest.mark.parametrize("other", [
    {"tenant_id": "blue", "principal_id": "alice"},
    {"tenant_id": "red", "principal_id": "bob"},
    {"tenant_id": "red' OR 1=1 --", "principal_id": "alice"},
])
def test_owner_partition_applies_before_limit_lookup_mutation_and_denial(db, other):
    grant = issue(db, operation_id="open", **OWNER, **CONTEXT)
    gid = grant["grant_id"]
    assert scope.list_scope_grants(db, **other) == []
    assert scope.read_scope_audit(db, **other) == []
    assert not scope.revoke_scope_grant(db, gid, **other)["revoked"]
    assert scope.find_active_grant(db, TARGET, **CONTEXT, **other) is None
    assert scope.consume_scope_grant(db, TARGET, **CONTEXT, **other) is None
    denied = gate(db, **other).evaluate_query("search", TARGET, operation_id="foreign")
    assert not denied.allowed and denied.reason == "scope_widening_denied"
    assert scope.read_scope_audit(db, **other, limit=1)[0]["operation_id"] == "foreign"
    assert scope.read_scope_audit(db, **OWNER, limit=1)[0]["operation_id"] == "open"
    assert scope.list_scope_grants(db, **OWNER)[0]["uses_remaining"] == 1
    assert scope.consume_scope_grant(db, TARGET, **CONTEXT, **OWNER)["grant_id"] == gid
    assert scope.find_exhausted_grant(db, TARGET, **CONTEXT, **other) is None
    assert scope.revoke_scope_grant(db, gid, **OWNER)["revoked"]
    assert scope.find_expired_grant(db, TARGET, **CONTEXT, **other) is None
    second = issue(db, **other)
    assert [g["grant_id"] for g in scope.list_scope_grants(db, **other)] == [second["grant_id"]]
    events = scope.read_scope_audit(db, **OWNER)
    assert [e["decision"] for e in events] == ["grant_revoked", "allowed_via_grant", "grant_issued"]
    assert all(e["grant_id"] == gid and e["tenant_id"] == "red" and e["principal_id"] == "alice"
               for e in events)


def test_legacy_migration_preserves_data_and_requires_explicit_unowned_access(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE scope_grants(
            grant_id TEXT PRIMARY KEY, target_scope TEXT, issued_by TEXT, reason TEXT,
            issued_at TEXT, expires_at TEXT, revoked_at TEXT)""")
        conn.execute("""INSERT INTO scope_grants VALUES
            ('old','d:/other','user','reason','2026-12-26T11:00:00+00:00','2026-12-26T13:00:00+00:00',NULL)""")
        conn.execute("""CREATE TABLE scope_audit_log(
            id INTEGER PRIMARY KEY, timestamp TEXT, tool_name TEXT, requested_scope TEXT,
            requested_identifier TEXT, resolved_target_scope TEXT,
            decision TEXT CHECK(decision IN ('denied','allowed_via_grant')), grant_id TEXT, reason TEXT)""")
        conn.execute("""INSERT INTO scope_audit_log VALUES
            (17,'2026-12-26T11:00:00+00:00','read',NULL,'doc',NULL,'denied',NULL,'original')""")
        conn.commit()
        scope.ensure_scope_schema(conn)
        assert scope.list_scope_grants(conn, **OWNER) == []
        assert scope.read_scope_audit(conn, **OWNER) == []
        assert not scope.revoke_scope_grant(conn, "old", **OWNER)["revoked"]
        assert scope.consume_scope_grant(conn, TARGET, now=NOW, **OWNER) is None
        issue(conn, tenant_id="other", now=NOW)
    with closing(sqlite3.connect(path)) as conn:
        scope.ensure_scope_schema(conn)
        admin = dict(OWNER, allow_unowned_admin=True)
        old, = scope.list_scope_grants(conn, now=NOW, **admin)
        assert old["grant_id"] == "old" and old["grant_mode"] == "multi" and old["active"]
        original, = scope.read_scope_audit(conn, **admin)
        assert original["id"] == 17 and original["reason"] == "original"
        assert scope.consume_scope_grant(conn, TARGET, now=NOW, **admin)["grant_id"] == "old"
        assert scope.revoke_scope_grant(conn, "old", now=NOW, **admin)["revoked"]
        assert scope.read_scope_audit(conn, **admin)[0]["decision"] == "grant_revoked"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM scope_audit_log WHERE id=17")


@pytest.mark.parametrize("strict", [{"strict_binding": True}, {"require_bound_context": True}])
def test_strict_issue_and_global_grant_policy(db, strict):
    with pytest.raises(ValueError):
        issue(db, **strict)
    with pytest.raises(ValueError):
        issue(db, session_id="   ", **strict)
    global_grant = issue(db, admin_override=True, **strict)
    for policy in ({"allow_global_grants": False}, {"reject_unscoped_grants": True}, {"strict_binding": True}):
        assert scope.find_active_grant(db, TARGET, **CONTEXT, **policy) is None
        assert scope.consume_scope_grant(db, TARGET, **CONTEXT, **policy) is None
        assert not gate(db, **policy).evaluate_note("read", TARGET).allowed
    assert scope.consume_scope_grant(db, TARGET)["grant_id"] == global_grant["grant_id"]
    for binding in ({"session_id": "s1"}, {"bound_scope": HOME}):
        grant = issue(db, **binding, **strict)
        assert scope.consume_scope_grant(db, TARGET, allow_global_grants=False, **CONTEXT)["grant_id"] == grant["grant_id"]


def test_exact_session_and_workspace_are_required_even_without_strict_flags(db):
    grant = issue(db, **CONTEXT)
    for context in ({}, {"session_id": "s1"}, {"bound_scope": HOME},
                    dict(CONTEXT, session_id="s2"), dict(CONTEXT, bound_scope=HOME + "/sub"),
                    dict(CONTEXT, bound_scope="file://host/D:/ContextRail")):
        assert scope.find_active_grant(db, TARGET, **context) is None
        assert scope.consume_scope_grant(db, TARGET, **context) is None
    assert scope.consume_scope_grant(db, TARGET + "2", **CONTEXT) is None
    allowed = scope.consume_scope_grant(db, TARGET + "/sub", **CONTEXT)
    assert allowed["grant_id"] == grant["grant_id"] and allowed["used_count"] == 1


@pytest.mark.parametrize("mode", ["once", "multi"])
@pytest.mark.parametrize("through_gate", [False, True])
def test_250ms_grant_expires_behind_450ms_writer(tmp_path, mode, through_gate):
    path = tmp_path / "lock.sqlite"
    ready = threading.Event()
    start = threading.Event()
    entered = threading.Event()

    def worker():
        with closing(sqlite3.connect(path, timeout=3)) as conn:
            g = gate(conn)
            ready.set()
            assert start.wait(5)
            entered.set()
            if through_gate:
                return g.evaluate_query("search", TARGET).allowed
            return scope.consume_scope_grant(conn, TARGET) is not None

    with closing(sqlite3.connect(path)) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        scope.ensure_scope_schema(writer)
        result = pool.submit(worker)
        assert ready.wait(5)
        grant = scope.issue_scope_grant(
            writer, TARGET, duration_minutes=0.25 / 60, grant_mode=mode, reason="short window"
        )
        writer.execute("BEGIN IMMEDIATE")
        try:
            start.set()
            assert entered.wait(2)
            assert scope.parse_iso_utc(grant["expires_at"]) > datetime.now(timezone.utc)
            time.sleep(0.45)
        finally:
            writer.commit()
        assert not result.result(timeout=5)
        assert scope.list_scope_grants(writer)[0]["used_count"] == 0
        assert not scope.read_scope_audit(writer, decision="allowed_via_grant")


@pytest.mark.parametrize("mode", ["once", "multi"])
@pytest.mark.parametrize("route", ["direct", "query", "note"])
def test_receipt_binds_delivery_to_consumed_operation_without_spending_twice(db, mode, route):
    grant = issue(db, grant_mode=mode, now=NOW, **OWNER, **CONTEXT)
    target = TARGET + "/doc"
    if route == "direct":
        result = scope.consume_scope_grant(db, target, operation_id="read-1", now=NOW, **OWNER, **CONTEXT)
        receipt = result["receipt"]
    else:
        g = gate(db, clock=lambda: NOW, **OWNER)
        if route == "query":
            result = g.evaluate_query("search", target, operation_id="read-1")
        else:
            result = g.evaluate_note("read", target, identifier="doc", operation_id="read-1")
        assert result.allowed
        receipt = result.receipt
    assert receipt.operation_id == "read-1" and receipt.target_scope == target
    assert receipt.grant_id == grant["grant_id"] and receipt.expires_at == grant["expires_at"]
    assert scope.revalidate_authorization(db, receipt, now=NOW)
    assert scope.revalidate_authorization(db, receipt, now=NOW + timedelta(seconds=59))
    for field, value in (("operation_id", "read-2"), ("target_scope", TARGET), ("session_id", "s2"),
                         ("bound_scope", HOME + "/sub"), ("tenant_id", "blue"), ("principal_id", "bob")):
        assert not scope.revalidate_authorization(db, replace(receipt, **{field: value}), now=NOW)
    assert not scope.revalidate_authorization(db, receipt, now=NOW + timedelta(minutes=1))
    consumed, = scope.list_scope_grants(db, **OWNER)
    assert consumed["used_count"] == 1
    assert consumed["uses_remaining"] == (0 if mode == "once" else None)
    event, = scope.read_scope_audit(db, operation_id="read-1", **OWNER)
    assert event["decision"] == "allowed_via_grant" and event["resolved_target_scope"] == target
    if route == "note":
        assert event["requested_identifier"] == "doc"
    scope.revoke_scope_grant(db, grant["grant_id"], now=NOW, **OWNER)
    assert not scope.revalidate_authorization(db, receipt, now=NOW)


@pytest.mark.parametrize("warm", [False, True])
def test_scope_reads_and_writes_preserve_callers_transaction_and_rollback(db, warm):
    db.execute("CREATE TABLE unrelated(value INTEGER)")
    if warm:
        scope.ensure_scope_schema(db)
    db.execute("INSERT INTO unrelated VALUES (1)")
    assert scope.read_scope_audit(db) == []
    assert db.in_transaction
    issue(db)
    assert scope.consume_scope_grant(db, TARGET)
    db.rollback()
    assert db.execute("SELECT * FROM unrelated").fetchall() == []
    assert scope.list_scope_grants(db) == []
    assert scope.read_scope_audit(db) == []


@pytest.mark.parametrize("action", ["issue", "revoke", "query", "direct"])
def test_audit_failure_rolls_back_grant_mutation(db, action):
    scope.ensure_scope_schema(db)
    if action != "issue":
        grant = issue(db)
    db.execute("""CREATE TRIGGER fail_audit BEFORE INSERT ON scope_audit_log
                  BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        if action == "issue":
            issue(db)
        elif action == "revoke":
            scope.revoke_scope_grant(db, grant["grant_id"])
        elif action == "direct":
            scope.consume_scope_grant(db, TARGET)
        else:
            gate(db).evaluate_query("search", TARGET)
    if action == "issue":
        assert not scope.list_scope_grants(db)
    else:
        original, = scope.list_scope_grants(db, active_only=True)
        assert original["uses_remaining"] == 1 and original["used_count"] == 0
        assert original["revoked_at"] is None


@pytest.mark.parametrize("shared", [False, True])
def test_eight_threads_no_lost_access_or_audit_rows(tmp_path, shared):
    path = tmp_path / "race.sqlite"
    barrier = threading.Barrier(8, timeout=10)
    with closing(sqlite3.connect(path, check_same_thread=False, timeout=0.01)) as main:
        def run(i):
            resource = nullcontext(main) if shared else closing(sqlite3.connect(path, timeout=0.01))
            with resource as conn:
                barrier.wait()
                g = gate(conn)
                scope.record_scope_audit(conn, tool_name="read", bound_scope=HOME, decision="denied",
                                         reason="no_access", requested_identifier=str(i))
                barrier.wait()
                if i == 0:
                    issue(conn, grant_mode="multi")
                    scope.issue_scope_grant(conn, "d:/once", duration_minutes=1, reason="race")
                barrier.wait()
                once = g.evaluate_query("once", "d:/once")
                for _ in range(5):
                    assert g.evaluate_note("read", TARGET, identifier=str(i)).allowed
                return once.allowed

        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sum(pool.map(run, range(8))) == 1
        events = scope.read_scope_audit(main)
        assert len(events) == 8 + 2 + 8 + 40
        assert len({e["operation_id"] for e in events}) == len(events)
        assert sum(e["decision"] == "allowed_via_grant" for e in events) == 41
        assert sum(e["reason"] == "grant_exhausted" for e in events) == 7
        grants = {g["target_scope"]: g for g in scope.list_scope_grants(main)}
        assert grants[TARGET]["used_count"] == 40
        assert grants["d:/once"]["uses_remaining"] == 0


@pytest.mark.parametrize("bad", [
    "file://host/D:/ContextRail", "file://host/share", "file://localhost:123/D:/ContextRail",
    "file:////host/share", "file:///D:/ContextRail/%2e%2e/else", "file:///D:/ContextRail?x",
    "file:///D:ContextRail", "./ContextRail", r".\ContextRail", "../foo", "D:ContextRail",
    "D:", "D:/ContextRail/../sibling", "D:/ContextRail/../../escape", "D:/ContextRail/*",
])
def test_invalid_workspace_cannot_bind_narrow_or_issue(db, bad):
    assert admission.canonical_scope(bad) == "unknown"
    assert scope.has_invalid_scope_syntax(bad)
    assert scope.canonicalize_scope(bad) == "unknown"
    assert not scope.scope_within(bad, HOME)
    assert not scope.note_in_scope(bad, HOME)
    assert scope.extract_mcp_roots({"roots": [{"uri": bad}]}) == []
    with pytest.raises(ValueError):
        scope.resolve_startup_session_scope(explicit_scope=bad)
    with pytest.raises(ValueError):
        scope.issue_scope_grant(db, bad, duration_minutes=1, reason="bad input")
    assert not gate(db).evaluate_query("search", bad).allowed


@pytest.mark.parametrize(("raw", "expected"), [
    ("D:/ContextRail/./sub", HOME + "/sub"), (r"D:\ContextRail\.\sub", HOME + "/sub"),
    ("file:///D:/ContextRail", HOME), ("file://LOCALHOST/D:/ContextRail/a%20b", HOME + "/a b"),
    ("file:///srv/project/./src", "/srv/project/src"), ("global", "global"),
    ("project:ContextRail", "project:contextrail"),
])
def test_canonicalization_is_consistent_and_idempotent(raw, expected):
    assert admission.canonical_scope(raw) == scope.canonicalize_scope(raw, strict=True) == expected
    assert scope.canonicalize_scope(expected, strict=True) == expected
    assert scope.scope_within("D:/ContextRail/./sub", HOME)
    assert not scope.scope_within("D:/ContextRail2", HOME)
    assert not scope.note_in_scope("D:/ContextRail2", HOME)


@pytest.mark.parametrize(("total", "history", "include"), [(0, 0, False), (0, 2, False),
                                                            (0, 2, True), (3, 0, False), (3, 2, False)])
def test_guidance_does_not_reveal_the_existence_or_size_of_other_workspaces(total, history, include):
    args = dict(total=total, lifecycle_filtered=history, include_history=include, bound_scope=HOME)
    hint = scope.build_history_hint(scope_filtered=82317, **args)
    assert hint == scope.build_history_hint(scope_filtered=0, **args)
    assert "82317" not in (hint or "")
    if total == 0:
        assert "grant" in hint and "history" in hint.lower()
    if history and not include:
        assert "include_history=true" in hint
    diagnostic = scope.build_history_hint(scope_filtered=82317, include_diagnostic_counts=True, **args)
    assert "82317" in diagnostic


def test_denial_payload_hides_corpus_size_unless_diagnostics_enabled():
    args = dict(bound_scope=HOME, tool_name="list")
    assert scope.out_of_scope_payload(**args, scope_filtered=37) == scope.out_of_scope_payload(**args)
    assert scope.out_of_scope_payload(**args, scope_filtered=37, include_diagnostic_counts=True)["scope_filtered"] == 37
    assert scope.out_of_scope_payload(**args, scope_filtered=37, extra={"scope_filtered": 37}) == (
        scope.out_of_scope_payload(**args)
    )
    assert scope.out_of_scope_payload(**args, scope_filtered=37, include_diagnostic_counts="false") == (
        scope.out_of_scope_payload(**args)
    )


def test_admission_review_does_not_commit_the_callers_transaction(db):
    note = {"meta": {}, "content": "source", "path": "example.md"}
    db.execute("CREATE TABLE unrelated(value INTEGER)")
    db.execute("INSERT INTO unrelated VALUES (42)")
    assert admission.review(db, note, "accepted", HOME, "reviewed", ["source"])
    assert db.in_transaction
    db.rollback()
    assert db.execute("SELECT * FROM unrelated").fetchall() == []
    assert admission.review(db, note, "accepted", HOME, "reviewed", ["source"])
    assert not admission.review(db, note, "accepted", HOME, "reviewed", ["source"])


def test_delivery_uses_current_revocation_even_in_an_older_wal_snapshot(tmp_path):
    path = tmp_path / "delivery.sqlite"
    with closing(sqlite3.connect(path)) as reader, closing(sqlite3.connect(path)) as operator:
        reader.execute("PRAGMA journal_mode=WAL")
        grant = issue(reader, **OWNER, **CONTEXT)
        receipt = scope.authorize_scope_access(reader, TARGET, **OWNER, **CONTEXT)["receipt"]
        reader.execute("BEGIN")
        assert scope.revalidate_authorization(reader, receipt, **OWNER, **CONTEXT)
        assert scope.revoke_scope_grant(operator, grant["grant_id"], **OWNER)["revoked"]
        assert not scope.revalidate_authorization(reader, receipt)
        assert reader.in_transaction


def test_preview_events_cannot_be_reused_as_consumption_receipts(db):
    issue(db, **OWNER, **CONTEXT)
    g = gate(db, **OWNER)
    preview = g.evaluate_note("read", TARGET, consume=False, operation_id="preview")
    assert preview.allowed and preview.receipt is None
    event, = scope.query_scope_audit(db, operation_id="preview", **OWNER)
    real = g.evaluate_note("read", TARGET, operation_id="deliver")
    assert scope.revalidate_authorization(db, real.receipt, operation_id="deliver", target_scope=TARGET)
    assert not scope.revalidate_authorization(db, real.receipt, operation_id="different")
    fake = replace(real.receipt, operation_id="preview", audit_id=event["id"])
    assert not scope.revalidate_authorization(db, fake)


def test_unowned_admin_operations_are_audited_in_the_callers_tenant(db):
    grant = issue(db)
    admin = dict(OWNER, allow_unowned_admin=True)
    receipt = scope.consume_scope_grant(db, TARGET, **admin)["receipt"]
    assert scope.revalidate_authorization(db, receipt, **OWNER)
    assert scope.revoke_scope_grant(db, grant["grant_id"], **admin)["revoked"]
    events = scope.list_scope_audit(db, **OWNER)
    assert [e["decision"] for e in events] == ["grant_revoked", "allowed_via_grant"]
    assert all(e["tenant_id"] == "red" and e["principal_id"] == "alice" for e in events)
    assert not scope.read_scope_audit(db, tenant_id="blue")


def test_silently_ignored_audit_insert_never_spends_the_grant(db):
    issue(db)
    db.execute("""CREATE TRIGGER ignore_audit BEFORE INSERT ON scope_audit_log
                  BEGIN SELECT RAISE(IGNORE); END""")
    with pytest.raises(sqlite3.IntegrityError):
        scope.consume_scope_grant(db, TARGET)
    grant, = scope.list_scope_grants(db)
    assert grant["uses_remaining"] == 1 and grant["used_count"] == 0


def test_strict_binding_applies_even_with_a_legacy_empty_string_binding(db):
    grant = issue(db)
    with db:
        db.execute("UPDATE scope_grants SET session_id='', bound_scope='' WHERE grant_id=?", (grant["grant_id"],))
    assert scope.consume_scope_grant(db, TARGET, **CONTEXT, allow_global_grants=False) is None
    assert scope.consume_scope_grant(db, TARGET, **CONTEXT, strict_binding=True) is None
    assert scope.consume_scope_grant(db, TARGET, **CONTEXT, reject_unscoped_grants=True) is None
    assert scope.consume_scope_grant(db, TARGET, **CONTEXT)["grant_id"] == grant["grant_id"]


def test_prepared_database_serves_new_connections_without_ddl(tmp_path):
    path = tmp_path / "prepared.sqlite"
    note = {"meta": {}, "content": "source", "path": "example.md"}
    with closing(sqlite3.connect(path)) as setup:
        scope.ensure_scope_schema(setup)
        assert admission.review(setup, note, "accepted", HOME, "reviewed", ["source"])

    def forbid_schema_changes(action, *unused):
        if action in {sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_ALTER_TABLE,
                      sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_TABLE}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(path)) as worker:
        worker.set_authorizer(forbid_schema_changes)
        g = scope.create_scope_grant(worker, TARGET, duration_minutes=1, reason="inspect", tenant_id="red")
        assert not scope.list_scope_grants(worker, tenant_id="blue")
        assert not scope.list_scope_grants(worker)
        assert scope.consume_scope_grant(worker, TARGET) is None
        assert scope.consume_scope_grant(worker, TARGET, tenant_id="red")["grant_id"] == g["grant_id"]
        assert scope.revoke_scope_grant(worker, g["grant_id"], tenant_id="red")["revoked"]
        assert len(scope.read_scope_audit(worker, tenant_id="red")) == 3
        assert admission.review(worker, note, "candidate", HOME, "revisit", ["source"])
