"""Organization grant ownership, workbench permissions and CoEvo completion."""

from contextlib import closing
import http.client
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread

import pytest

import org_coevo
import org_memory_runtime
import org_model_budget
from org_web import make_server
from session_scope import issue_scope_grant, record_scope_audit


ISSUE = "scope_grant_issue"
REVOKE = "scope_grant_revoke"
LIST = "scope_grants_list"
REQUEST = {"target_scope": "d:/reports", "reason": "review report sources"}
BOUND = {**REQUEST, "session_id": "session-1"}


class WorkbenchClient:
    def __init__(self, server):
        self.server = server
        self.registry = server.registry
        self.tokens = {
            (team, member): self.registry.enroll(team, member, role)["token"]
            for team, member, role in (
                ("A", "alice", "reviewer"),
                ("A", "bob", "reviewer"),
                ("A", "member", "member"),
                ("B", "alice", "reviewer"),
                ("B", "member", "member"),
            )
        }

    def post(self, action, data=None, *, team="A", member="alice", direct=False, headers=None):
        host, port = self.server.server_address
        auth = {"Content-Type": "application/json", "Origin": f"http://{host}:{port}"}
        if direct:
            auth["X-Bridge-Actor"] = next(
                a["selection"] for a in self.registry.list_local_actors()
                if (a["team"], a["member"]) == (team, member)
            )
        else:
            auth["Authorization"] = "Bearer " + self.tokens[team, member]
        auth.update(headers or {})
        with closing(http.client.HTTPConnection(host, port, timeout=5)) as conn:
            conn.request("POST", "/api", json.dumps({"action": action, "data": data or {}}), auth)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def ok(self, *args, **kwargs):
        status, result = self.post(*args, **kwargs)
        assert status == 200, result
        return result


@pytest.fixture
def client():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with make_server(
            root / "org.db", 0, direct=True, scope_db_path=root / "shared.db",
            scope_admins={("B", "alice"), ("A", "member")},
        ) as server:
            api = WorkbenchClient(server)
            server.next_collection = float("inf")  # No background catalog work in these HTTP tests.
            worker = Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                yield api
            finally:
                server.shutdown()
                worker.join()


def test_two_teams_grant_lifecycle_and_audit(client):
    grant = client.ok(ISSUE, BOUND)
    gid = grant["grant_id"]
    outsider = {"team": "B", "member": "member"}
    listing = client.ok(LIST, **outsider)
    assert listing["grants"] == []
    assert listing["audit"] == []
    assert listing["total_count"] == listing["active_count"] == listing["audit_count"] == 0
    assert client.post(REVOKE, {"grant_id": gid}, **outsider)[0] == 403

    own = client.ok(LIST, {"active_only": True}, direct=True)
    assert [(g["grant_id"], g["active"]) for g in own["grants"]] == [(gid, True)]
    assert (grant["tenant_id"], grant["principal_id"]) == ("A", "alice")
    assert grant["issued_by"] == "org_workbench:A/alice"
    assert client.ok(REVOKE, {"grant_id": gid}, direct=True)["revoked"]
    assert client.post(REVOKE, {"grant_id": gid})[0] == 404
    after = client.ok(LIST, {"active_only": True})
    assert after["grants"] == [] and after["active_count"] == 0
    assert [e["decision"] for e in after["audit"]] == ["grant_revoked", "grant_issued"]
    for event in after["audit"]:
        assert (event["tenant_id"], event["principal_id"], event["grant_id"]) == ("A", "alice", gid)
        assert event["actor"] == grant["issued_by"]
    assert client.ok(LIST, {"decision": "grant_revoked"})["audit"] == after["audit"][:1]
    assert client.ok(LIST, **outsider)["audit"] == []


@pytest.mark.parametrize("team,member", [("B", "alice"), ("A", "bob")])
def test_other_reviewers_cannot_read_or_revoke_even_with_known_id(client, team, member):
    gid = client.ok(ISSUE, BOUND)["grant_id"]
    other = {"team": team, "member": member}
    assert client.post(REVOKE, {"grant_id": gid}, **other)[0] == 404
    assert client.ok(LIST, **other)["grants"] == []
    assert client.ok(LIST, **other)["audit"] == []
    assert client.ok(LIST)["grants"][0]["active"]


@pytest.mark.parametrize("direct", [False, True])
def test_member_is_read_only_even_with_spoofed_role(client, direct):
    gid = client.ok(ISSUE, BOUND)["grant_id"]
    actor = {"member": "member", "direct": direct, "headers": {"X-Caller-Role": "reviewer"}}
    assert client.post(ISSUE, BOUND, **actor)[0] == 403
    assert client.post(REVOKE, {"grant_id": gid}, **actor)[0] == 403
    assert not client.ok(LIST, **actor)["can_manage"]
    assert [g["grant_id"] for g in client.ok(LIST, {"active_only": True})["grants"]] == [gid]


def test_binding_required_and_request_cannot_set_identity_or_bypass_policy(client):
    assert client.post(ISSUE, REQUEST, headers={"X-Caller-Role": "org_admin"})[0] in (400, 403)
    for extra in ({"issued_by": "trusted"}, {"tenant_id": "B"}, {"principal_id": "bob"},
                  {"admin_override": True}, {"require_bound_context": False},
                  {"allow_unowned_admin": True}):
        assert client.post(ISSUE, {**BOUND, **extra})[0] == 400
    for binding in ({"session_id": " "}, {"session_id": 9}, {"bound_scope": "d:/../outside"}):
        assert client.post(ISSUE, {**REQUEST, **binding})[0] == 400
    assert client.ok(LIST)["audit"] == []
    grant = client.ok(ISSUE, {**REQUEST, "bound_scope": "D:/Source", "grant_mode": "multi"}, direct=True)
    assert grant["bound_scope"] == "d:/source" and grant["session_id"] is None
    assert client.ok(LIST)["multi_count"] == 1


def test_explicit_admin_exception_is_bound_to_team_and_reviewer(client):
    grant = client.ok(ISSUE, REQUEST, team="B")
    assert grant["session_id"] is None and grant["bound_scope"] is None
    assert not client.ok(LIST, team="B")["require_bound_context"]
    assert client.post(ISSUE, REQUEST)[0] in (400, 403)
    assert client.post(ISSUE, REQUEST, member="member")[0] == 403


@pytest.mark.parametrize("project,target", [
    ("d:/reports", "D:/Reports/"),
    ("D:/Reports", "d:/reports"),
    ("d:/reports/private", "d:/reports"),
    ("d:/reports", "d:/reports/private"),
])
def test_reviewer_needs_review_permission_for_registered_target(client, project, target):
    client.registry.access_admin("project", team="A", scope=project)
    request = {**BOUND, "target_scope": target}
    assert client.post(ISSUE, request)[0] == 403
    assert client.ok(LIST)["audit"] == []
    client.registry.access_admin("grant", team="A", scope=project, subject_type="member",
                                 subject="alice", level="review")
    assert client.ok(ISSUE, request)["target_scope"] == target.lower().rstrip("/")


def test_filtered_audit_and_counts_exclude_other_owners_and_legacy_rows(client):
    with closing(sqlite3.connect(client.server.scope_db_path)) as db:
        legacy = issue_scope_grant(db, **REQUEST, duration_minutes=5)
        for team, member, session, decision in (
            ("A", "alice", "session-1", "denied"),
            ("A", "alice", "session-1", "allowed_via_grant"),
            ("A", "alice", "session-2", "denied"),
            ("B", "alice", "session-1", "denied"),
            ("A", "bob", "session-1", "allowed_via_grant"),
            (None, None, "session-1", "allowed_via_grant"),
        ):
            record_scope_audit(db, tenant_id=team, principal_id=member, session_id=session,
                               tool_name="search", decision=decision, bound_scope="d:/source", reason="test")
    listing = client.ok(LIST, {"session_id": "session-1", "decision": "denied"})
    assert listing["grants"] == []
    assert listing["allowed_count"] == listing["denied_count"] == listing["audit_count"] == 1
    assert listing["audit"][0]["session_id"] == "session-1"
    assert client.post(REVOKE, {"grant_id": legacy["grant_id"]})[0] == 404
    assert client.post(REVOKE, {"grant_id": legacy["grant_id"]}, team="B")[0] == 404


@pytest.mark.parametrize("shared", [True, False])
def test_workbench_reports_effective_store_and_authenticated_owner(client, shared):
    if not shared:
        client.server.scope_db_path = None
    database = client.server.scope_db_path or client.registry.path
    grant = client.ok(ISSUE, BOUND)
    listing = client.ok(LIST)
    assert listing["scope_db_path"] == str(database.resolve())
    assert listing["scope_db_mode"] == ("shared" if shared else "workbench")
    assert (listing["tenant_id"], listing["principal_id"]) == ("A", "alice")
    assert listing["can_manage"] and listing["require_bound_context"]
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT grant_id, tenant_id, principal_id FROM scope_grants").fetchall() == [
            (grant["grant_id"], "A", "alice")
        ]


@pytest.mark.parametrize("delegated", [False, True])
def test_memory_phase_finishes_once_and_respects_delegated_budget(monkeypatch, delegated):
    from contextrail import coevo_runtime

    monkeypatch.delenv("BRIDGE_MEMORY_MODEL_URL", raising=False)
    monkeypatch.delenv("CONTEXTRAIL_COEVO_MODEL_URL", raising=False)
    refreshes = []
    refresh = coevo_runtime.refresh

    def observe_refresh(graph, repairs):
        refreshes.append((list(graph["nodes"]), repairs))
        return refresh(graph, repairs)

    monkeypatch.setattr(coevo_runtime, "refresh", observe_refresh)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(org_memory_runtime.SCHEMA)
        corpus = org_memory_runtime.Corpus(db, "A", "reports")
        corpus.put("raw", "step-0001", {
            "step": "step-0001", "task_case": {"outcome": "success"}, "turns": [],
            "result": "report reconciled", "outcome": "success",
        })
        org_coevo.run(corpus, "coevo_begin", {"event": "review", "query": "report"})
        finish = {"event": "review", "step": "step-0001", "reward": 1, "success": True, "repairs": {}}
        token = "lease.test" if delegated else "person"
        with org_model_budget.task(None, token, "reports", "coevo_finish"):
            result = org_coevo.run(corpus, "coevo_finish", finish)
            assert result["phase"] == "memory"
            assert org_coevo.run(corpus, "coevo_finish", finish) == result
        assert refreshes == ([] if delegated else [(["step-0001"], {})])
        assert len(corpus.all("coevo_state")) == 1
        recall = org_coevo.run(corpus, "coevo_recall", {"query": "report"})
        assert [hit["step"] for hit in recall["entries"]] == ["step-0001"]
