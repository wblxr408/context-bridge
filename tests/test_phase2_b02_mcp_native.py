"""Wave 2. Exercise shared-vault reads at the MCP, SDK and local IPC boundaries."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

from admission_fixture import admit_note
from mcp_proxy import Adapter
from memory_integration import mcp_result
from memory_runtime import MemoryRuntime, markdown
import resource_client
from resource_broker import ResourceBroker
from sdk_admission import governed
from session_scope import issue_scope_grant, list_scope_grants, read_scope_audit, revoke_scope_grant


LOCAL = "d:/alpha"
OTHER = "d:/bravo"
SESSION = "connection-A"
INIT = {"method": "initialize", "id": 0, "params": {"capabilities": {"roots": {"listChanged": True}}}}
HERE = {"file_path": "here.md", "permalink": "main/here", "content": "ORBIT alpha rule"}
PUBLIC = {"file_path": "public.md", "permalink": "main/public", "content": "ORBIT public rule"}
FOREIGN = {"file_path": "private.md", "permalink": "main/private", "content": "ORBIT BRAVO_SECRET"}
ROWS = [HERE, PUBLIC, FOREIGN]


def call(name, **args):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}


def response(adapter, data):
    return adapter.response({"jsonrpc": "2.0", "id": 1, "result": mcp_result(data)})


def payload(reply):
    return reply["result"]["structuredContent"]["result"]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    for key in ("BRIDGE_SESSION_SCOPE", "BRIDGE_BIND_PWD", "ENGINEERING_MEMORY_WORKER",
                "ENGINEERING_MEMORY_NATIVE_RAW"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ENGINEERING_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", str(tmp_path / "native"))
    monkeypatch.setenv("BASIC_MEMORY_HOME", str(root))
    config = {"vault": str(root), "memory_models": False, "model_cache": str(tmp_path / "models")}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    memory = MemoryRuntime(root, tmp_path / "state.sqlite", use_models=False)
    try:
        for row, scope in zip(ROWS, [LOCAL, "global", OTHER]):
            path = root / row["file_path"]
            path.write_text(markdown({"title": path.stem, "permalink": row["permalink"],
                                      "scope": scope, "type": "decision", "status": "accepted"},
                                     row["content"]), encoding="utf-8")
            admit_note(memory, path, scope=scope)
            memory.catalog_changed(path)
        v = SimpleNamespace(memory=memory, home=tmp_path, config=config,
                            now=datetime(2026, 12, 26, tzinfo=timezone.utc))
        v.adapter = Adapter(memory, config, tmp_path, session_scope=LOCAL,
                            session_id=SESSION, clock=lambda: v.now)
        yield v
    finally:
        memory.close()


def grant(v, **binding):
    return issue_scope_grant(v.memory.db, OTHER, duration_minutes=5, reason="inspect",
                             issued_by="user:reviewer", now=v.now, **binding)


@pytest.mark.parametrize("name", ["bm_read", "bm_search", "bm_context", "bm_list", "bm_find",
                                  "recent_activity", "memory_recall", "memory_reflect",
                                  "memory_knowledge_page", "memory_governance", "search_notes", "read_content"])
def test_capability_is_not_a_binding(vault, name):
    adapter = Adapter(vault.memory, vault.config, vault.home)
    adapter.request(INIT.copy())
    args = {"memory_recall": {"query": "ORBIT", "mode": "text", "include_history": True},
            "memory_reflect": {"query": "ORBIT"}, "memory_knowledge_page": {"name": "test", "query": "ORBIT"},
            "bm_read": {"identifier": "main/private"}, "read_content": {"path": "private.md"}}
    request = call(name)
    request["params"]["arguments"] = args.get(name, {})
    request["_engineering_session"] = {"scope": OTHER, "session_id": "spoof", "allow_unscoped_admin": True}
    reply = adapter.request(request)
    assert reply and reply["result"]["isError"]
    assert payload(reply)["error_code"] == "scope_unbound"
    assert payload(reply)["results"] == [] and payload(reply)["total"] == 0
    assert "BRAVO_SECRET" not in json.dumps(reply)
    event, = read_scope_audit(vault.memory.db)
    assert event["decision"] == "denied" and event["reason"] == "workspace_binding_required"
    assert event["session_id"] != "spoof"


@pytest.mark.parametrize("roots", [[], [{"uri": "file://host/D:/bravo"}], [{"uri": "file:///D:/alpha/../bravo"}],
                                   [{"uri": "file:///%2Fhost/share"}], [{"uri": "bravo"}]])
def test_untrusted_roots_and_rpc_kwargs_cannot_create_binding(vault, roots):
    adapter = Adapter(vault.memory, vault.config, vault.home)
    adapter.request({"method": "initialize", "params": {"roots": roots, "clientInfo": {"workspace": OTHER}}})
    reply = adapter.request({"id": 1, "method": "engineering/runtime", "params": {
        "name": "recall", "args": ["ORBIT"], "kwargs": {"mode": "text", "session_scope": OTHER, "scope": OTHER}}})
    assert "BRAVO_SECRET" not in json.dumps(reply)
    assert payload(reply)["error_code"] == "scope_unbound"


@pytest.mark.parametrize("mode", ["inline", "config", "startup", "roots/list"])
def test_only_workspace_and_global_visible(vault, mode):
    config = dict(vault.config)
    if mode == "config":
        config["session_scope"] = LOCAL
    adapter = Adapter(vault.memory, config, vault.home, session_scope=LOCAL if mode == "startup" else None)
    sent = []
    adapter.send_client = sent.append
    roots = [{"uri": "file:///D:/alpha"}]
    params = {"roots": roots} if mode == "inline" else INIT["params"]
    adapter.request({"id": 0, "method": "initialize", "params": params})
    adapter.request({"method": "notifications/initialized"})
    if mode == "roots/list":
        assert sent and sent[0]["method"] == "roots/list"
        adapter.request({"id": "wrong", "result": {"roots": [{"uri": "file:///D:/bravo"}]}})
        assert adapter.session_scope is None
        adapter.request({"id": sent[0]["id"], "result": {"roots": roots}})
    reply = adapter.request(call("memory_recall", query="ORBIT", mode="text"))
    assert {row["permalink"] for row in payload(reply)["results"]} == {"main/here", "main/public"}
    assert "BRAVO_SECRET" not in json.dumps(reply)


def test_only_boolean_server_admin_opt_in_allows_unbound(vault):
    for flag in ("true", True):
        adapter = Adapter(vault.memory, dict(vault.config, allow_unscoped_admin=flag), vault.home)
        adapter.request(INIT.copy())
        reply = adapter.request(call("memory_recall", query="ORBIT", mode="text"))
        assert ("BRAVO_SECRET" in json.dumps(reply)) is (flag is True)


@pytest.mark.parametrize("name", ["bm_read", "memory_recall", "memory_reflect", "bm_search"])
@pytest.mark.parametrize("binding", [{}, {"bound_scope": LOCAL}, {"session_id": SESSION}])
def test_grant_requires_both_bindings(vault, name, binding):
    grant(vault, **binding)
    args = {"identifier": "main/private"} if name == "bm_read" else {"scope": OTHER, "query": "ORBIT"}
    if name == "memory_recall":
        args["mode"] = "text"
    reply = vault.adapter.request(call(name, **args))
    assert reply and reply["result"]["isError"]
    assert "BRAVO_SECRET" not in json.dumps(reply)
    assert list_scope_grants(vault.memory.db)[0]["used_count"] == 0


@pytest.mark.parametrize("name", ["bm_read", "bm_search", "bm_context", "bm_find", "bm_list"])
@pytest.mark.parametrize("action", ["expire", "revoke"])
def test_grant_rechecked_on_native_delivery(vault, name, action):
    issued = grant(vault, bound_scope=LOCAL, session_id=SESSION)
    args = {"identifier": "main/private"} if name in ("bm_read", "bm_context") else {"scope": OTHER}
    assert vault.adapter.request(call(name, **args)) is None
    if action == "expire":
        vault.now += timedelta(minutes=5)
    else:
        revoke_scope_grant(vault.memory.db, issued["grant_id"], now=vault.now)
    data = FOREIGN if name == "bm_read" else {"results": [FOREIGN], "has_more": False}
    reply = response(vault.adapter, data)
    assert "BRAVO_SECRET" not in json.dumps(reply)
    assert reply["result"]["isError"] and payload(reply)["reason"] == "authorization_revoked_or_expired"
    events = read_scope_audit(vault.memory.db)
    use, = [event for event in events if event["consumed"]]
    assert events[0]["decision"] == "denied" and events[0]["operation_id"] == use["operation_id"]
    record, = list_scope_grants(vault.memory.db)
    assert (record["uses_remaining"], record["used_count"]) == (0, 1)


def test_recall_revoked_during_retrieval(vault, monkeypatch):
    issued = grant(vault, bound_scope=LOCAL, session_id=SESSION)
    recall = vault.memory.recall

    def revoke_after_retrieval(*args, **kwargs):
        found = recall(*args, **kwargs)
        assert "BRAVO_SECRET" in json.dumps(found, default=str)
        revoke_scope_grant(vault.memory.db, issued["grant_id"], now=vault.now)
        return found

    monkeypatch.setattr(vault.memory, "recall", revoke_after_retrieval)
    reply = vault.adapter.request(call("memory_recall", query="ORBIT", scope=OTHER, mode="text"))
    assert reply["result"]["isError"] and "BRAVO_SECRET" not in json.dumps(reply)
    assert list_scope_grants(vault.memory.db)[0]["used_count"] == 1


@pytest.mark.parametrize("kind", ["tool", "protocol"])
def test_native_error_cannot_echo_a_revoked_body(vault, kind):
    issued = grant(vault, bound_scope=LOCAL, session_id=SESSION)
    assert vault.adapter.request(call("bm_read", identifier="main/private")) is None
    revoke_scope_grant(vault.memory.db, issued["grant_id"], now=vault.now)
    error = ({"result": {**mcp_result(FOREIGN), "isError": True}} if kind == "tool" else
             {"error": {"code": -32000, "message": FOREIGN["content"], "data": FOREIGN}})
    reply = vault.adapter.response({"jsonrpc": "2.0", "id": 1, **error})
    assert "BRAVO_SECRET" not in json.dumps(reply)
    assert payload(reply)["reason"] == "authorization_revoked_or_expired"


def test_redirect_does_not_spend_a_second_grant(vault):
    grant(vault, bound_scope=LOCAL, session_id=SESSION)
    third = "d:/charlie"
    path = vault.memory.vault / "third.md"
    path.write_text(markdown({"title": "Third", "permalink": "main/third", "scope": third,
                              "status": "accepted", "type": "decision"}, "CHARLIE_SECRET"), encoding="utf-8")
    admit_note(vault.memory, path, scope=third)
    vault.memory.catalog_changed(path)
    second = issue_scope_grant(vault.memory.db, third, duration_minutes=5, reason="separate read",
                               session_id=SESSION, bound_scope=LOCAL, now=vault.now)
    assert vault.adapter.request(call("bm_read", identifier="main/private")) is None
    reply = response(vault.adapter, {"file_path": "third.md", "content": "CHARLIE_SECRET"})
    assert reply["result"]["isError"] and "CHARLIE_SECRET" not in json.dumps(reply)
    unused, = [row for row in list_scope_grants(vault.memory.db) if row["grant_id"] == second["grant_id"]]
    assert unused["uses_remaining"] == 1


def test_nested_identity_wrappers_and_text_references_cannot_leak(vault):
    assert vault.adapter.request(call("bm_search", query="ORBIT", include_history=True)) is None
    note = {**HERE, "details": {"note": FOREIGN, "summary": "BRAVO_SECRET"},
            "annotations": [{"citation": "private.md", "quote": "BRAVO_SECRET"}],
            "backlinks": ["private.md", "memory://main/public"]}
    reply = response(vault.adapter, {"results": [note]})
    assert "BRAVO_SECRET" not in json.dumps(reply)
    assert payload(reply)["results"][0]["backlinks"] == ["memory://main/public"]


@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize("name", ["bm_search", "bm_context", "recent_activity", "bm_read", "bm_find", "bm_list"])
def test_nested_results_cannot_inherit_parent_authority(vault, history, name):
    args = {"identifier": "main/here"} if name == "bm_read" else {}
    assert vault.adapter.request(call(name, include_history=history, **args)) is None
    nested = {**HERE, "related": [PUBLIC, FOREIGN, {"primary_result": FOREIGN, "score": 1}],
              "backlinks": [{"target": "main/private", "label": "BRAVO_SECRET"}],
              "graph": {"observations": [{"source": "main/private", "text": "BRAVO_SECRET"},
                                         {"scope": OTHER, "content": "BRAVO_SECRET"}],
                        "citations": ["memory://main/private", "main/public", {"source": "main/private"}]},
              "relations": [{"entity": FOREIGN, "description": "BRAVO_SECRET"}]}
    data = nested if name == "bm_read" else {"nodes" if name == "bm_list" else "results": [nested]}
    reply = response(vault.adapter, data)
    raw = json.dumps(reply)
    assert "BRAVO_SECRET" not in raw and "main/private" not in raw and "private.md" not in raw
    assert "main/here" in raw and "main/public" in raw


@pytest.mark.parametrize("scope", [None, LOCAL])
def test_sdk_history_never_returns_unscoped_native_body(vault, scope, monkeypatch):
    if scope:
        monkeypatch.setenv("BRIDGE_SESSION_SCOPE", scope)
    calls = []

    @governed("bm_read", service_home=vault.home)
    async def read(identifier, project="main", output_format="json", context=None):
        calls.append(identifier)
        return FOREIGN

    result = asyncio.run(read("main/private", include_history=True))
    assert not calls and "BRAVO_SECRET" not in json.dumps(result)
    assert result["error_code"] == ("out_of_scope" if scope else "scope_unbound")


def test_sdk_bound_history_preserves_local_rows(vault, monkeypatch):
    monkeypatch.setenv("BRIDGE_SESSION_SCOPE", LOCAL)

    @governed("bm_search", service_home=vault.home)
    async def search(query, project="main", output_format="json", page=1, page_size=10, context=None):
        return {"results": [{**HERE, "related": [FOREIGN]}, PUBLIC, FOREIGN]}

    result = asyncio.run(search("ORBIT", include_history=True))
    assert {r["permalink"] for r in result["results"]} == {"main/here", "main/public"}
    assert "BRAVO_SECRET" not in json.dumps(result)


# Only native discovery and numerical model scores are fixtures. Use real socket
# framing, worker ownership, Adapter, MemoryRuntime, and ContextRail verification.
WORKER = """
import json, os, sys
assert sys.stdin.buffer.readline().strip() == b'GO'
from pathlib import Path
from mcp_proxy import Adapter
from memory_runtime import MemoryRuntime
from test_receipt_verifier_e1 import CountingStubInfer
from claim_inference import predict
home = Path(os.environ['ENGINEERING_MEMORY_HOME'])
config = json.loads((home / 'config.json').read_text(encoding='utf-8'))
memory = MemoryRuntime(config['vault'], home / 'state.sqlite', use_models=False)
adapter = Adapter(memory, config, home)
stub = CountingStubInfer()
for line in sys.stdin.buffer:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    if msg['method'] in ('initialize', 'tools/list'):
        out = {'id': msg['id'], 'result': {'capabilities': {'tools': {}}, 'tools': []}}
    else:
        if msg['params']['name'] == 'verify_receipt':
            memory.models = object()
            memory.classify_evidence = lambda claim, premises: predict(home, claim, premises, infer_fn=stub)
        out = adapter.request(msg)
    print(json.dumps(out), flush=True)
"""


@pytest.fixture
def broker(vault):
    owner = ResourceBroker(vault.home, vault.config, worker_command=[sys.executable, "-u", "-c", WORKER])
    owner.start()
    try:
        yield owner
    finally:
        owner.close()


def test_shared_worker_does_not_reuse_scope_or_accept_spoofed_headers(vault, broker, monkeypatch):
    def chat(inline):
        initialize = dict(INIT)
        if inline:
            initialize["params"] = {"roots": [{"uri": "file:///D:/alpha"}]}
        request = call("memory_recall", query="ORBIT", mode="text")
        request["_engineering_session"] = {"scope": OTHER, "session_id": "spoof"}
        raw = "".join(json.dumps(obj) + "\n" for obj in [initialize, request])
        output = io.BytesIO()
        monkeypatch.setattr(resource_client, "sys", SimpleNamespace(
            argv=["resource_client"], stdin=SimpleNamespace(buffer=io.BytesIO(raw.encode())),
            stdout=SimpleNamespace(buffer=output)))
        resource_client.main()
        return json.loads(output.getvalue().splitlines()[-1])

    assert {r["permalink"] for r in payload(chat(True))["results"]} == {"main/here", "main/public"}
    denied = chat(False)
    assert "BRAVO_SECRET" not in json.dumps(denied) and payload(denied)["total"] == 0
    assert payload(denied)["error_code"] == "scope_unbound"
    assert read_scope_audit(vault.memory.db)[0]["decision"] == "denied"
    forged = call("memory_recall", query="ORBIT", mode="text")
    forged["_engineering_session"] = {"scope": OTHER, "session_id": "spoof"}
    assert payload(resource_client.rpc(vault.home, forged))["error_code"] == "scope_unbound"


def test_unbound_broker_read_is_denied_even_when_worker_busy(vault, broker):
    # Exhaust the execution queue. Unbound reads require neither native access
    # nor model admission and must still produce their own audit event.
    slots = []
    while broker.slots.acquire(blocking=False):
        slots.append(broker.slots)
    try:
        denied = resource_client.rpc(vault.home, call("read_note", identifier="main/private"))
        assert payload(denied)["error_code"] == "scope_unbound" and payload(denied)["total"] == 0
        event, = read_scope_audit(vault.memory.db)
        assert event["decision"] == "denied" and event["reason"] == "workspace_binding_required"
    finally:
        for slot in slots:
            slot.release()


def test_stdio_root_response_binds_only_after_matching_reply(vault, broker, monkeypatch):
    output = io.BytesIO()
    request = call("memory_recall", query="ORBIT", mode="text")

    def incoming():
        yield INIT
        yield {"method": "notifications/initialized"}
        challenge = json.loads(output.getvalue().splitlines()[-1])
        assert challenge["method"] == "roots/list"
        yield {"jsonrpc": "2.0", "id": "spoof", "result": {"roots": [{"uri": "file:///D:/bravo"}]}}
        yield request
        yield {"jsonrpc": "2.0", "id": challenge["id"], "result": {"roots": [{"uri": "file:///D:/alpha"}]}}
        yield dict(request, id=2)

    frames = ((json.dumps(obj) + "\n").encode() for obj in incoming())
    monkeypatch.setattr(resource_client, "sys", SimpleNamespace(
        argv=["resource_client"], stdin=SimpleNamespace(buffer=SimpleNamespace(readline=lambda limit: next(frames, b""))),
        stdout=SimpleNamespace(buffer=output)))
    resource_client.main()
    _, _, denied, allowed = map(json.loads, output.getvalue().splitlines())
    assert payload(denied)["error_code"] == "scope_unbound"
    assert {r["permalink"] for r in payload(allowed)["results"]} == {"main/here", "main/public"}


def verification_inputs():
    from test_receipt_verifier_e1 import _req
    ids = {"task_id": "ipc", "snapshot_id": "ipc/rev-1"}
    ledger = {**ids, "schema": 1, "requirements": [_req("R001", "Set timeout to 30s")]}
    check = {"id": "R001", "revision": 1, "result": "aligned",
             "interpretation": "Configure timeout to 30 seconds", "next_action": "Set 30s timeout"}
    receipt = {**ids, "scope": "global", "checks": [check]}
    return ledger, receipt


def test_remote_verifier_runs_on_owner_without_native_discovery(vault, broker):
    ledger, receipt = verification_inputs()
    remote = resource_client.RemoteRuntime(vault.home)
    result = remote.invoke("verify_receipt", ledger=ledger, scope="global", receipt=receipt)
    assert result["status"] == "machine_verified" and result["cache_stats"]["predictor_calls"] > 0
    assert broker.discovery is None
    receipt["checks"][0].update(interpretation="Configure timeout to 300s", next_action="Set 300s timeout")
    rejected = remote.verify_receipt(ledger, "global", receipt)
    assert rejected["status"] == "machine_contradicted" and not rejected["auto_activate_allowed"]


def test_discovery_queued_during_first_verification_gets_catalog(vault, broker, monkeypatch):
    ledger, receipt = verification_inputs()
    remote = resource_client.RemoteRuntime(vault.home)
    verifying = threading.Event()
    waiting = threading.Event()
    exchange = broker._exchange
    wait = broker.discovery_ready.wait

    def hold_verification(message, deadline):
        result = exchange(message, deadline)
        if message.get("params", {}).get("name") == "verify_receipt":
            verifying.set()
            assert waiting.wait(10)
        return result

    def signal_wait(timeout):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(broker, "_exchange", hold_verification)
    monkeypatch.setattr(broker.discovery_ready, "wait", signal_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        verdict = pool.submit(remote.verify_receipt, ledger, "global", receipt)
        assert verifying.wait(30)
        broker.request_seconds = 3
        catalog = resource_client.rpc(vault.home, {"id": 2, "method": "tools/list"})
        assert "memory_write_status" in {tool["name"] for tool in catalog["result"]["tools"]}
        assert verdict.result()["status"] == "machine_verified"
