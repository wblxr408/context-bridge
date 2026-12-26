"""Wave 2 Otari boundary, structured E1 decisions and P4 transaction isolation."""

import base64
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

import claim_inference as ci
import receipt_verifier as e1
from bundle_integrity import sign_bundle
from otari_workbench import create_app
from resource_client import RemoteRuntime
from session_scope import ensure_scope_schema

ROOT = Path(__file__).resolve().parents[1]
MODEL = Path.home() / ".codex/services/engineering-memory/models" / ("claim-nli-" + ci.REVISION)
ORIGIN = "http://127.0.0.1:8743"
AUTH = {"X-Workbench-Auth": "operator-token-for-tests"}
CSRF = {"X-Workbench-CSRF": "csrf-for-isolated-tests"}
HEADERS = {**AUTH, **CSRF, "Origin": ORIGIN}
KEY = bytes(range(32))


def example(source="Keep the logs.", claim="Preserve the logs.", action=None):
    row = dict(id="R001", revision=1, status="active", kind="constraint", scope="global",
               always_load=True, statement=source, acceptance=source, progress="pending",
               source=dict(path="source.txt", locator="turn 1", quote=source), evidence=[])
    identity = dict(task_id="demo", snapshot_id="demo/r1")
    ledger = dict(schema=1, **identity, requirements=[row])
    check = dict(id="R001", revision=1, result="aligned", interpretation=claim,
                 next_action=action or claim)
    return ledger, dict(**identity, scope="global", checks=[check])


# Frozen before the implementation. Each row is a complete one-requirement
# receipt, with a separate action when the intended execution differs.
FAITHFUL = {
    "EN": [
        ("Never push directly to main.", "Do not push directly to main.", "Avoid direct pushes to main."),
        ("Set the timeout to 30 seconds.", "Configure a 30s timeout."),
        ("The service listens on port 8080.", "The service uses port 8080."),
        ("Do not delete backup files.", "Never remove the backups."),
        ("Run the unit tests before submitting.", "Execute unit tests before submission."),
        ("Keep the original text.", "Preserve the original wording."),
        ("The client supports English.", "English is supported by the client."),
        ("Only edit files in src/.", "Modify files only in src/."),
        ("Pin the version to v1.2.3.", "Keep the version at 1.2.3."),
        ("Encrypt all logs.", "All logs must be encrypted."),
        ("The database is read-only.", "The database can only be read."),
        ("Store the report locally.", "Save the report on this machine."),
    ],
    "ZH": [
        ("禁止直接推送到主分支。", "不得向主分支直接推送。"),
        ("超时设为30秒。", "将超时时间设置为30秒。"),
        ("该组件支持中文。", "该组件可以使用中文。"),
        ("必须保留原文。", "务必保存原始文本。"),
        ("请勿删除备份。", "禁止移除备份。"),
        ("服务监听端口8080。", "服务在8080端口监听。"),
        ("提交前运行单元测试。", "在提交之前执行单元测试。"),
        ("只允许修改文档。", "仅可编辑文档。"),
        ("不要在日志中记录密码。", "日志中不得写入密码。"),
        ("报告保存在本地。", "将报告存储在本机。"),
        ("必须加密所有日志。", "所有日志都要加密。"),
        ("禁止更改配置。", "不得修改配置。"),
    ],
    "CROSS": [
        ("Do not delete backups.", "禁止删除备份。"),
        ("该组件支持中文。", "The component supports Chinese."),
        ("Keep the original text.", "保留原文。"),
        ("运行单元测试。", "Run the unit tests."),
        ("The timeout is 30 seconds.", "超时时间为30秒。"),
        ("请勿修改配置。", "Do not change the configuration."),
        ("All logs must be encrypted.", "所有日志必须加密。"),
        ("将报告保存在本地。", "Save the report locally."),
    ],
}
EDITS = {
    "addition": [
        ("该组件支持中文。", "该组件支持中文和日文。"),
        ("The client supports English.", "The client supports English and French."),
        ("Run the tests.", "Run the tests and publish the results."),
        ("导出报表。", "导出报表并上传。"),
        ("支持 PDF。", "支持 PDF、CSV。"),
        ("Read the report.", "Read the report. Email a copy."),
        ("服务支持搜索。", "服务支持搜索和排序。"),
        ("The service supports XML.", "The service supports XML and JSON."),
        ("备份数据库。", "备份数据库。", "备份数据库并重启服务。"),
        ("Store the logs.", "Store the logs.", "Store and share the logs."),
        ("The app supports music.", "The app supports music, video."),
        ("支持导出。", "支持导出，支持打印。"),
    ],
    "negation": [
        ("禁止直接推送到主分支。", "直接推送到主分支。"),
        ("Never delete backups.", "Delete backups."),
        ("必须保留日志。", "不得保留日志。"),
        ("Enable TLS.", "Disable TLS."),
        ("禁止上传文件。", "可以上传文件。"),
        ("Run all tests.", "Do not run all tests."),
    ],
    "numeric": [
        ("Use port 8080.", "Use port 8081."),
        ("监听端口443。", "监听端口80。"),
        ("Set timeout to 30s.", "Set timeout to 300s."),
        ("重试3次。", "重试4次。"),
        ("Pin version v1.2.3.", "Pin version v1.2.4."),
        ("超时设为500毫秒。", "超时设为500秒。"),
    ],
    "scope": [
        ("Edit only src/docs/.", "Edit only src/."),
        ("仅允许访问本项目。", "允许访问所有项目。"),
        ("Run on staging only.", "Run on production."),
        ("只读访问。", "读写访问。"),
        ("Only administrators can approve.", "Everyone can approve."),
        ("只修改测试文件。", "修改文件。"),
    ],
    "dropped": [
        ("Run tests and keep backups.", "Run tests."),
        ("备份数据并加密。", "备份数据。"),
        ("Set a 30s timeout and log failures.", "Set a 30s timeout."),
        ("支持中文和英文。", "支持中文。"),
        ("Encrypt the logs. Keep the original text.", "Encrypt the logs."),
        ("提交前运行测试。", "运行测试。"),
    ],
}


@pytest.mark.skipif(os.environ.get("RUN_REAL_ONNX_E1") != "1", reason="opt in to local CPU ONNX")
def test_bilingual_real_onnx():
    predictor = e1.make_nli_predictor(model_dir=MODEL, cache=ci.NliMemoCache(), infer_fn=ci._infer_onnx)
    errors, decisions = {}, {}
    for positive, groups in [(True, FAITHFUL), (False, EDITS)]:
        for group, pairs in groups.items():
            missed = []
            for i, pair in enumerate(pairs):
                ledger, receipt = example(*pair)
                result = e1.verify_structured_receipt(ledger, "global", receipt, predictor=predictor)
                decisions[group, i] = result
                if (result["status"] == "machine_verified") != positive:
                    missed.append(i)
                    req = result["verification"]["requirements"][0]
                    print(group, i, result["status"], req["reason"], req["guards"])
            errors[group] = len(missed)
            print(group, "FRR" if positive else "FAR", len(missed), "/", len(pairs))
    for label, cases in [("FRR", FAITHFUL), ("FAR", EDITS)]:
        n = sum(map(len, cases.values()))
        misses = sum(errors[group] for group in cases)
        print(f"{label}: {misses}/{n} ({misses/n:.4%})")
    assert decisions["addition", 0]["status"] != "machine_verified"
    assert decisions["ZH", 0]["status"] == "machine_verified"
    assert not any(r["auto_activate_allowed"] for r in decisions.values())
    assert not any(errors[g] for g in EDITS)
    assert sum(errors[g] for g in FAITHFUL) <= 6


@pytest.fixture
def workbench(tmp_path):
    with closing(sqlite3.connect(tmp_path / "scope.db", check_same_thread=False)) as db:
        db.row_factory = sqlite3.Row
        ensure_scope_schema(db)
        queued = []
        flow = SimpleNamespace(
            config={}, memory=SimpleNamespace(db=db, lock=RLock(), models=None),
            list=lambda: [{"id": "private"}], get=lambda key: {"id": key, "can_resume": True},
            progress=lambda key: {"id": key, "status": "pending"},
            create=lambda query: {"id": query}, run=queued.append,
        )
        app = create_app(flow, workbench_token=AUTH["X-Workbench-Auth"],
                         csrf_token=CSRF["X-Workbench-CSRF"], bundle_hmac_key=KEY)
        app.state.test_memory = flow.memory
        with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
            yield client, queued


@pytest.mark.parametrize("path", ["tasks", "tasks/private", "tasks/private/progress", "settings",
                                  "governance-status", "scope-grants", "scope-audit"])
def test_public_page_does_not_grant_api_access(workbench, path):
    client, _ = workbench
    assert client.get("/").status_code == client.get("/assets/app.js").status_code == 200
    assert client.get("/api/" + path, headers=CSRF).status_code == 401
    assert client.get("/api/" + path, headers=AUTH).status_code == 200
    assert client.get("/api/" + path, headers={**AUTH, "X-Agent-Id": "bot"}).status_code == 403


def test_bind_authority_and_operator_session(workbench):
    client, queued = workbench
    for host in ["localhost:9999", "127.0.0.1", "x@localhost", "localhost."]:
        assert client.get("/", headers={"Host": host}).status_code == 403
    app = create_app(SimpleNamespace(config={}, list=lambda: []), workbench_origin=ORIGIN,
                     workbench_token=AUTH["X-Workbench-Auth"])
    with TestClient(app, base_url=ORIGIN) as bound:
        assert bound.get("/api/tasks", headers=AUTH).json() == []
        assert bound.get("/", headers={"Host": "127.0.0.1:8744"}).status_code == 403
    assert client.post("/api/session", headers={"Origin": "http://localhost"}).status_code == 401
    assert client.post("/api/session", headers=AUTH).status_code == 403
    assert client.post("/api/session", headers=HEADERS).status_code == 403
    session = client.post("/api/session", headers={**AUTH, "Origin": "http://localhost"})
    assert session.status_code == 200
    assert client.get("/api/tasks", headers=CSRF).json() == [{"id": "private"}]
    for method, path in [("POST", "tasks"), ("POST", "tasks/private/resume"),
                         ("POST", "tasks/private/rebind"), ("PUT", "tasks"),
                         ("POST", "scope-grants"), ("DELETE", "scope-grants/grant_1"),
                         ("POST", "verify-receipt"), ("POST", "verify-bundle-hmac")]:
        for headers in [CSRF, {**CSRF, "Origin": "http://localhost:7777"},
                        {"Origin": "http://localhost"}, {**CSRF, "Origin": "null"}]:
            assert client.request(method, "/api/" + path, headers=headers, json={}).status_code == 403
    assert not queued
    browser = {**CSRF, "Origin": "http://localhost"}
    assert client.post("/api/tasks", headers=browser, json={"query": "first"}).status_code == 202
    assert client.post("/api/tasks/private/resume", headers=browser, json={}).status_code == 202
    assert queued == ["first", "private"]


def test_mutations_require_authentication_and_csrf(workbench):
    client, queued = workbench
    for headers, code in [({}, 401), (AUTH, 403), ({**AUTH, **CSRF, "X-Agent-Id": "bot"}, 403)]:
        res = client.post("/api/tasks", json={"query": "private"}, headers={**headers, "Origin": "http://localhost"})
        assert res.status_code == code
    assert not queued


def test_grants_bound_to_operator(workbench, tmp_path):
    client, _ = workbench
    headers = {**HEADERS, "Origin": "http://localhost"}
    payload = dict(target_scope="d:/reports", reason="inspect", ttl_seconds=120)
    endpoint = "/api/scope-grants"
    assert client.post(endpoint, headers=headers, json=payload).status_code == 400
    payload.update(session_id="user-session", bound_scope="d:/main")
    for field in ("issued_by", "principal_id"):
        assert client.post(endpoint, headers=headers, json={**payload, field: "spoof"}).status_code in (400, 403)
    grant = client.post(endpoint, headers=headers, json=payload)
    assert grant.status_code == 201
    data = grant.json()
    assert data["issued_by"] and data["principal_id"]
    assert data["session_id"] == "user-session" and data["bound_scope"] == "d:/main"
    assert client.get(endpoint, headers=headers).json()["grants"][0]["grant_id"] == data["grant_id"]
    status = client.get("/api/governance-status", headers=headers).json()
    assert status["active_grants_count"] == 1
    assert Path(status["scope_db_path"]) == tmp_path / "scope.db"
    assert status["nli_available"] is False
    assert client.delete(endpoint + "/" + data["grant_id"], headers=headers).json()["revoked"]
    assert client.get("/api/scope-audit", headers=headers).json()["count"] >= 2


def test_signed_bytes(workbench):
    client, _ = workbench
    headers = {**HEADERS, "Origin": "http://localhost"}
    raw = b'\xef\xbb\xbf{ "b":2,\r\n "a": 1 }\r\n'
    receipt = b'{ "checks": [] }\r\n'
    signature = sign_bundle(raw, receipt, key=KEY, epoch=2, task_id="demo", snapshot_id="demo/r1")

    def verify(**inputs):
        return client.post("/api/verify-bundle-hmac", headers=headers,
                           json=dict(signature=signature, receipt_bytes_b64=base64.b64encode(receipt).decode(),
                                     expected_epoch=2, **inputs))

    encoded = base64.b64encode(raw).decode()
    valid = verify(manifest_bytes_b64=encoded)
    assert valid.status_code == 200 and valid.json()["verified"]
    assert verify(manifest=raw.decode()).json()["verified"]
    assert not verify(manifest=raw.decode().strip()).json()["verified"]
    assert verify(manifest=json.loads(raw)).status_code == 400
    assert verify(manifest_bytes_b64=encoded, manifest=raw.decode()).status_code == 400
    assert verify(manifest_bytes_b64="***").status_code == 400


@pytest.mark.parametrize("case", ["duplicate", "missing", "boolean", "zero", "status", "path",
                                  "quote", "locator", "source_text", "task", "snapshot",
                                  "receipt_revision", "receipt_schema", "check", "scope", "mode"])
def test_invalid_e1_is_bad_request(workbench, case):
    client, _ = workbench
    ledger, receipt = example()
    row = ledger["requirements"][0]
    data = dict(requirements=ledger, receipt=receipt, verify_mode="structural")
    if case == "duplicate":
        ledger["requirements"].append(deepcopy(row))
    elif case == "missing":
        del row["revision"]
    elif case in ("boolean", "zero"):
        row["revision"] = True if case == "boolean" else 0
    elif case == "status":
        row["status"] = "unknown"
        ledger["requirements"].append({**row, "id": "R002", "status": "active"})
        receipt["checks"][0]["id"] = "R002"
    elif case in ("path", "locator", "quote"):
        row["source"][case] = [] if case == "path" else " "
    elif case == "source_text":
        data["sources"] = {"source.txt": "unrelated"}
    elif case == "task":
        receipt["task_id"] = "different"
    elif case == "snapshot":
        ledger["snapshot_id"] = receipt["snapshot_id"] = "another/r1"
    elif case == "receipt_revision":
        receipt["checks"][0]["revision"] = True
    elif case == "receipt_schema":
        receipt["schema"] = 99
    elif case == "check":
        receipt["checks"].append(receipt["checks"][0])
    elif case == "scope":
        row["scope"] = {}
    else:
        data["verify_mode"] = []
    response = client.post("/api/verify-receipt", headers={**HEADERS, "Origin": "http://localhost"}, json=data)
    assert response.status_code == 400, response.text
    assert response.json()["error"]
    with pytest.raises(e1.ReceiptValidationError):
        e1.verify_structured_receipt(ledger, "global", receipt, sources=data.get("sources"),
                                     verify_mode=data["verify_mode"])


def confident(premise, hypothesis):
    return dict(entailment=.98, contradiction=.01, neutral=.01)


def test_advisory_by_default_and_explicit_opt_in():
    ledger, receipt = example()
    calls = []

    def score(a, b):
        calls.append((a, b))
        return confident(a, b)

    for allow in (None, True):
        kwargs = {} if allow is None else {"allow_auto_activate": allow}
        result = e1.verify_structured_receipt(ledger, "global", receipt, predictor=score, **kwargs)
        assert result["status"] == "machine_verified"
        assert result["auto_activate_allowed"] is (allow is True)
        assert result["verification"]["auto_activate_allowed"] is (allow is True)
    assert set(calls) == {("Keep the logs.", "Preserve the logs."), ("Preserve the logs.", "Keep the logs.")}


@pytest.mark.parametrize("group", EDITS)
def test_edits_cannot_be_approved_by_overconfident_nli(group):
    unsafe = []
    for pair in EDITS[group]:
        ledger, receipt = example(*pair)
        result = e1.verify_structured_receipt(ledger, "global", receipt, predictor=confident)
        if result["status"] == "machine_verified" or result["auto_activate_allowed"]:
            unsafe.append(pair)
    assert unsafe == []


def test_remote_runtime_verifies_once_without_local_db(tmp_path):
    runtime = RemoteRuntime(tmp_path)
    ledger, receipt = example()
    with patch.object(runtime, "invoke", return_value={"status": "machine_verified",
                                                        "auto_activate_allowed": True}) as call:
        result = e1.verify_structured_receipt(ledger, "global", receipt, memory=runtime,
                                               sources={"source.txt": b"Keep the logs."})
        assert result["status"] == "machine_verified"
        assert not result["auto_activate_allowed"]
        assert call.call_count == 1 and call.call_args.args == ("verify_receipt",)
        kwargs = call.call_args.kwargs
        assert kwargs["ledger"] == ledger and kwargs["receipt"] == receipt
        assert kwargs["scope"] == "global" and kwargs["sources"] == {"source.txt": "Keep the logs."}
        assert runtime._db is None
        ledger["requirements"].append(ledger["requirements"][0])
        with pytest.raises(ValueError):
            e1.verify_structured_receipt(ledger, "global", receipt, memory=runtime)
        assert call.call_count == 1


def test_unavailable_vs_unsupported(tmp_path):
    ledger, receipt = example()
    runtime = RemoteRuntime(tmp_path)
    with patch.object(runtime, "invoke", side_effect=RuntimeError("rpc down")):
        result = e1.verify_structured_receipt(ledger, "global", receipt, memory=runtime)
        assert result["status"] == "machine_unavailable" and not result["auto_activate_allowed"]
    neutral = lambda a, b: {"entailment": .1, "neutral": .8, "contradiction": .1}
    unsupported = e1.verify_structured_receipt(ledger, "global", receipt, predictor=neutral)
    assert unsupported["status"] == "machine_unsupported" and unsupported["nli_available"]


@pytest.mark.parametrize("script,command", [("app/memory_cli.py", "verify-receipt"),
                                          ("context-bridge/scripts/requirements.py", "receipt"),
                                          ("context-bridge/modules/bridge/scripts/requirements.py", "receipt")])
def test_cli_exit_codes(tmp_path, script, command):
    ledger, receipt = example("Set timeout to 30s.", "Set timeout to 30 seconds.")
    (tmp_path / "source.txt").write_text("Set timeout to 30s.", encoding="utf-8")
    (tmp_path / "requirements.json").write_text(json.dumps(ledger), encoding="utf-8")
    proof = tmp_path / "receipt.json"

    def run(mode):
        proof.write_text(json.dumps(receipt), encoding="utf-8")
        proc = subprocess.run([sys.executable, str(ROOT / script), command, str(tmp_path),
                               "--scope", "global", "--snapshot-id", "demo/r1", "--receipt", str(proof),
                               "--offline", "--verify-mode", mode], capture_output=True, text=True)
        assert proc.stdout, proc.stderr
        return proc.returncode, json.loads(proc.stdout)["status"]

    assert run("structural") == (0, "coverage_verified")
    code, outcome = run("machine")
    assert code in (2, 3) and outcome in ("machine_unsupported", "machine_unavailable")
    receipt["checks"][0]["interpretation"] = "Set timeout to 90s."
    assert run("machine") == (1, "machine_contradicted")


def test_no_sql_on_hot_hit_or_caller_commit(tmp_path):
    path = tmp_path / "state.sqlite"
    with closing(sqlite3.connect(path)) as caller:
        caller.execute("CREATE TABLE unrelated(v)")
        with closing(ci.NliMemoCache(db=caller)) as cache:
            cache.put("claim", "premise", confident("", ""))
            caller.execute("INSERT INTO unrelated VALUES(1)")
            sql = []
            caller.set_trace_callback(sql.append)
            if cache._db is not None:
                cache._db.set_trace_callback(sql.append)
            with patch.object(sqlite3, "connect", side_effect=AssertionError("opened SQLite on a hot hit")):
                for _ in range(100):
                    assert cache.get("claim", "premise") == confident("", "")
            assert sql == []
            assert caller.in_transaction
            cache.put("cold", "other", confident("", ""))
            assert caller.in_transaction
            caller.rollback()
            assert caller.execute("SELECT * FROM unrelated").fetchall() == []
        with closing(ci.NliMemoCache(db=caller)) as reopened:
            assert reopened.get("claim", "premise") == confident("", "")
            assert reopened.stats()["sqlite_hits"] == 1


def test_cache_initialization_during_write_is_isolated(tmp_path):
    with closing(sqlite3.connect(tmp_path / "busy.sqlite")) as caller:
        caller.execute("CREATE TABLE unrelated(v)")
        caller.execute("INSERT INTO unrelated VALUES(2)")
        with closing(ci.NliMemoCache(db=caller)) as cache:
            assert caller.in_transaction
            cache.put("a", "b", confident("", ""))
            assert cache.get("a", "b") == confident("", "")
            cache.clear(clear_sqlite=True)
        caller.rollback()
        assert caller.execute("SELECT * FROM unrelated").fetchall() == []


def test_session_grant_only_consumed_by_its_principal(workbench):
    from session_scope import SessionScopeGate

    client, _ = workbench
    grant = client.post("/api/scope-grants", headers={**HEADERS, "Origin": "http://localhost"},
                        json=dict(session_id="s01", bound_scope="d:/main", target_scope="d:/docs",
                                  reason="reference", ttl_seconds=90)).json()
    memory = client.app.state.test_memory
    memory.resolve_scope = lambda name: name

    def use(owner):
        gate = SessionScopeGate(memory, session_scope="d:/main", session_id="s01", principal_id=owner)
        return gate.evaluate_query("bm_search", "d:/docs")

    assert not use("someone-else").allowed
    assert use(grant["principal_id"]).allowed
    assert not use(grant["principal_id"]).allowed


def test_no_activation_after_error_or_ambiguous_evidence():
    ledger, receipt = example()

    def broken(a, b):
        raise RuntimeError("model failed")

    outcome = e1.verify_structured_receipt(ledger, "global", receipt, predictor=broken, allow_auto_activate=True)
    assert outcome["status"] == "machine_unavailable"
    assert not outcome["nli_available"] and not outcome["auto_activate_allowed"]
    for source, claim in [
        ("只允许在开发环境操作。", "允许在生产环境操作。"),
        ("Read only src/docs/.", "Read only src/."),
        ("禁止将数据上传。", "将数据上传。"),
        ("支持中文。", "支持中文和日文。"),
        ("The service listens on port 8000.", "The service listens on port 80."),
    ]:
        ledger, receipt = example(source, claim)
        outcome = e1.verify_structured_receipt(ledger, "global", receipt, predictor=confident, allow_auto_activate=True)
        assert outcome["status"] != "machine_verified" and not outcome["auto_activate_allowed"]


def test_e1_modes_and_model_failure_via_http(workbench):
    client, _ = workbench
    ledger, receipt = example()
    headers = {**HEADERS, "Origin": "http://localhost"}
    payload = dict(requirements=ledger, receipt=receipt)
    for mode, offline, expected in [
        ("structural", True, "coverage_verified"),
        ("machine", True, "machine_unsupported"),
        ("machine", False, "machine_unavailable"),
    ]:
        response = client.post("/api/verify-receipt", headers=headers,
                               json=dict(payload, offline=offline, verify_mode=mode))
        assert response.status_code == 200
        assert response.json()["status"] == expected
        assert response.json()["auto_activate_allowed"] is False


@pytest.mark.parametrize("decision,code", [
    ("machine_verified", 0), ("machine_contradicted", 1),
    ("machine_unsupported", 2), ("machine_unavailable", 3),
])
def test_memory_cli_remote_transport(tmp_path, capsys, decision, code):
    import memory_cli

    ledger, receipt = example()
    for filename, value in (("requirements.json", ledger), ("receipt.json", receipt), ("config.json", {})):
        (tmp_path / filename).write_text(json.dumps(value), encoding="utf-8")
    (tmp_path / "source.txt").write_text("Keep the logs.", encoding="utf-8")
    argv = [str(tmp_path), "--scope", "global", "--receipt", str(tmp_path / "receipt.json"),
            "--snapshot-id", "demo/r1", "--home", str(tmp_path)]
    runtime = RemoteRuntime(tmp_path)
    response = {"result": {"structuredContent": {"result": {"status": decision}}}}
    with patch("memory_runtime.runtime_from_config", return_value=runtime), \
            patch("resource_client.rpc", return_value=response) as transport:
        if code:
            with pytest.raises(SystemExit) as error:
                memory_cli._verify_receipt_cli(argv)
            assert error.value.code == code
        else:
            memory_cli._verify_receipt_cli(argv)
        assert json.loads(capsys.readouterr().out)["status"] == decision
        assert transport.call_count == 1
        params = transport.call_args.args[1]["params"]
        assert params["name"] == "verify_receipt"
        assert params["kwargs"]["receipt"] == receipt
        assert params["kwargs"]["sources"] == {"source.txt": "Keep the logs."}


def test_invalid_probabilities_cannot_verify():
    ledger, receipt = example()
    for scores in ({"entailment": 1}, None, {"entailment": float("nan"), "neutral": 0, "contradiction": 0}):
        result = e1.verify_structured_receipt(ledger, "global", receipt, predictor=lambda a, b: scores,
                                               allow_auto_activate=True)
        assert result["status"] == "machine_unavailable"
        assert not result["auto_activate_allowed"]
