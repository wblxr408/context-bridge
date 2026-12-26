"""Behavior-driven TDD tests for Batch 5 Bridge UIs (Otari Research Workbench + Org Rules Workbench).

Security baseline: A2ABreak v2.0 (experimental, pending project validation)
- A2AB-03: Context Attribution & Cross-Tenant Isolation
- A2AB-06: Approval/Origin/CSRF Binding & Cryptographic Bundle Integrity
- A2AB-08: Human-Only Non-Agent Cross-Scope Grant Issuance (`once` / `multi`)
- A2AB-16: Runtime Policy Interception & Safe UI Rendering (No XSS / No Token Leak)
- A2AB-18: Append-Only Causal Audit & Machine Receipt Verification (E1)
"""

from __future__ import annotations

from datetime import datetime, timezone
import contextlib
import http.client
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from starlette.testclient import TestClient

from bundle_integrity import load_or_create_hmac_key, sign_bundle
from memory_runtime import MemoryRuntime
from org_rules import OrgRegistry
from org_web import make_server
from otari_workbench import create_app
from otari_workflow import ResearchWorkflow
from receipt_verifier import make_nli_predictor
from session_scope import SessionScopeGate, ensure_scope_schema, record_scope_audit


def _sample_ledger(stmt: str, *, rid: str = "R001", scope: str = "global", task_id: str = "e1-ui", snap: str = "e1-ui/rev-1") -> dict:
    return {
        "schema": 1,
        "task_id": task_id,
        "snapshot_id": snap,
        "requirements": [
            {
                "id": rid,
                "revision": 1,
                "status": "active",
                "kind": "constraint",
                "scope": scope,
                "always_load": True,
                "statement": stmt,
                "source": {"path": "evidence/user.md", "quote": stmt, "locator": "turn 1"},
                "acceptance": stmt,
                "progress": "pending",
                "evidence": [],
            }
        ],
    }


def _sample_receipt(interp: str, next_action: str, *, rid: str = "R001", scope: str = "global", task_id: str = "e1-ui", snap: str = "e1-ui/rev-1") -> dict:
    return {
        "task_id": task_id,
        "snapshot_id": snap,
        "scope": scope,
        "checks": [
            {
                "id": rid,
                "revision": 1,
                "result": "aligned",
                "interpretation": interp,
                "next_action": next_action,
            }
        ],
    }


def _stub_nli_infer(_directory, claim: str, premises: list[str]) -> list[dict[str, float]]:
    out = []
    for premise in premises:
        p = premise.lower()
        c = claim.lower()
        if "30s" in p and ("30s" in c or "30 seconds" in c):
            out.append({"entailment": 0.91, "neutral": 0.06, "contradiction": 0.03})
        elif "30 seconds" in p and ("30s" in c or "30 seconds" in c):
            out.append({"entailment": 0.91, "neutral": 0.06, "contradiction": 0.03})
        else:
            out.append({"entailment": 0.15, "neutral": 0.80, "contradiction": 0.05})
    return out


class OtariWorkbenchBatch5UITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-b5-otari-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.now = [datetime(2026, 12, 25, 14, 0, 0, tzinfo=timezone.utc)]
        self.clock = lambda: self.now[0]
        self.memory = MemoryRuntime(
            self.vault,
            self.root / "state.sqlite",
            use_models=False,
            catalog_events=True,
        )
        self.addCleanup(self.memory.close)
        self.config = {"vault": str(self.vault), "research": {"official_domains": [], "mcp_server_ids": []}}
        self.workflow = ResearchWorkflow(self.memory, self.config)
        self.hmac_key_path = self.root / "bundle-hmac.key.json"
        self.hmac_key = load_or_create_hmac_key(self.hmac_key_path)
        self.predictor = make_nli_predictor(self.memory, infer_fn=_stub_nli_infer)
        self.app = create_app(
            self.workflow,
            clock=self.clock,
            bundle_hmac_key_path=self.hmac_key_path,
            receipt_predictor=self.predictor,
        )

    def _bootstrap_browser(self, client: TestClient) -> dict[str, str]:
        state = client.app.state
        origin = "http://localhost"
        public = client.get("/")
        self.assertEqual(public.status_code, 200)
        self.assertNotIn("cb_wb_session=", public.headers.get("set-cookie", ""))
        self.assertNotIn(state.workbench_token, public.text)
        self.assertNotIn(state.csrf_token, public.text)
        self.assertEqual(client.get("/api/settings").status_code, 401)

        login = client.post("/api/session", headers={"X-Workbench-Auth": state.workbench_token, "Origin": origin})
        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.json()["authenticated"])
        set_cookie = login.headers.get("set-cookie", "")
        self.assertIn("cb_wb_session=", set_cookie)
        self.assertIn("httponly", set_cookie.lower())
        self.assertIn("samesite=strict", set_cookie.lower())

        resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertNotIn(state.workbench_token, html)
        match = re.search(r'<meta\s+name="bridge-csrf-token"\s+content="([^"]+)"', html)
        self.assertIsNotNone(match, "Missing CSRF meta tag in rendered / HTML")
        self.assertEqual(match.group(1), login.json()["csrf_token"])
        headers = {"X-Workbench-CSRF": match.group(1), "Origin": origin}
        settings = client.get("/api/settings", headers=headers)
        self.assertEqual(settings.status_code, 200)
        self.assertNotIn(state.workbench_token, settings.text)
        self.assertNotIn(state.csrf_token, settings.text)
        return headers

    def test_assets_preserve_existing_ids_add_new_panels_and_forbid_innerhtml(self):
        with TestClient(self.app, base_url="http://localhost") as client:
            html = client.get("/").text
            # Existing DOM IDs preserved 100%
            for existing_id in (
                "research-form", "question", "source-policy", "task-list",
                "sources-tab", "events-tab", "sources-panel", "events-panel",
                "credential-status", "model-status", "mcp-status",
            ):
                self.assertIn(f'id="{existing_id}"', html)
            # New Batch 5 DOM IDs present
            for new_id in (
                "scope-governance-panel", "scope-grant-form", "grant-target-scope",
                "grant-mode", "grant-duration", "grant-reason", "scope-grants-list",
                "scope-audit-list", "receipt-tab", "receipt-panel", "receipt-verify-form",
                "receipt-requirements-input", "receipt-payload-input", "receipt-verify-result",
            ):
                self.assertIn(f'id="{new_id}"', html)

            # Static /assets/index.html must NOT embed CSRF token
            static_html = client.get("/assets/index.html")
            self.assertEqual(static_html.status_code, 200)
            self.assertNotIn(self.app.state.csrf_token, static_html.text)

            # CSS & JS assets served and XSS-safe (zero innerHTML)
            css = client.get("/assets/app.css")
            js = client.get("/assets/app.js")
            self.assertEqual(css.status_code, 200)
            self.assertEqual(js.status_code, 200)
            self.assertIn(".governance-panel", css.text)
            self.assertIn("/api/governance-status", js.text)
            self.assertIn("/api/verify-receipt", js.text)
            self.assertNotIn("innerHTML", js.text)
            self.assertNotIn("outerHTML", js.text)
            self.assertNotIn("insertAdjacentHTML", js.text)

            # Root page rejects MCP / agent / cross-origin callers
            self.assertEqual(client.get("/", headers={"MCP-Protocol-Version": "2025-11-25"}).status_code, 403)
            self.assertEqual(client.get("/", headers={"X-Agent-Id": "agent-1"}).status_code, 403)
            self.assertEqual(client.get("/", headers={"X-Caller-Role": "agent"}).status_code, 403)
            self.assertEqual(client.get("/", headers={"Origin": "https://evil.example"}).status_code, 403)
            self.assertEqual(client.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

    def test_browser_ui_session_m4_grant_lifecycle_and_security_rejections(self):
        with TestClient(self.app, base_url="http://localhost") as client:
            ui_headers = self._bootstrap_browser(client)

            # Cookie WITHOUT CSRF header MUST be rejected on both GET and POST!
            self.assertEqual(client.get("/api/scope-grants").status_code, 403)
            self.assertEqual(client.get("/api/scope-audit").status_code, 403)
            self.assertEqual(
                client.post(
                    "/api/scope-grants",
                    json={"target_scope": "d:/other", "grant_mode": "once", "ttl_seconds": 300, "reason": "No CSRF"},
                    headers={"Origin": "http://localhost"},
                ).status_code,
                403,
            )

            # Explicit wrong auth header STILL fails with 401 even when cookie is present!
            self.assertEqual(
                client.get("/api/scope-grants", headers={**ui_headers, "X-Workbench-Auth": "wrong-token"}).status_code,
                401,
            )

            grant_body = {"target_scope": "d:/other", "grant_mode": "once", "ttl_seconds": 600, "reason": "Audit check"}
            self.assertEqual(client.post("/api/scope-grants", json=grant_body, headers=ui_headers).status_code, 400)
            binding = {"session_id": "s-ui", "bound_scope": "d:/sandbox"}
            grant_body.update(binding)

            # Agent / MCP / cross-origin / cross-site headers rejected even with valid cookie + CSRF!
            self.assertEqual(
                client.post("/api/scope-grants", json=grant_body, headers={**ui_headers, "MCP-Protocol-Version": "2025-11-25"}).status_code,
                403,
            )
            self.assertEqual(
                client.post("/api/scope-grants", json=grant_body, headers={**ui_headers, "X-Agent-Id": "worker-9"}).status_code,
                403,
            )
            self.assertEqual(
                client.post("/api/scope-grants", json=grant_body, headers={**ui_headers, "Origin": "https://evil.example"}).status_code,
                403,
            )
            self.assertEqual(
                client.post("/api/scope-grants", json=grant_body, headers={**ui_headers, "Sec-Fetch-Site": "cross-site"}).status_code,
                403,
            )

            # Same-origin human browser flow: issue `once` grant -> consume via gate -> verify audit & governance status!
            created = client.post("/api/scope-grants", json=grant_body, headers=ui_headers)
            self.assertEqual(created.status_code, 201, created.text)
            gid = created.json()["grant_id"]
            self.assertEqual(created.json()["grant_mode"], "once")
            self.assertEqual(created.json()["uses_remaining"], 1)
            self.assertEqual(created.json()["principal_id"], "workbench:user")
            self.assertEqual(created.json()["session_id"], binding["session_id"])
            self.assertEqual(created.json()["bound_scope"], binding["bound_scope"])

            listed = client.get("/api/scope-grants?active_only=true", headers=ui_headers)
            self.assertEqual(listed.status_code, 200)
            self.assertEqual([g["grant_id"] for g in listed.json()["grants"]], [gid])

            gate = SessionScopeGate(
                self.memory, session_scope="d:/sandbox", session_id="s-ui", clock=self.clock,
                principal_id=created.json()["principal_id"], strict_binding=True,
            )
            self.assertTrue(gate.evaluate_query("bm_search", "d:/other").allowed)
            second = gate.evaluate_query("bm_search", "d:/other")
            self.assertFalse(second.allowed)
            self.assertEqual(second.reason, "grant_exhausted")

            audit = client.get("/api/scope-audit?limit=10", headers=ui_headers)
            self.assertEqual(audit.status_code, 200)
            pairs = [(e["decision"], e["reason"]) for e in audit.json()["entries"]]
            self.assertIn(("allowed_via_grant", "active_grant"), pairs)
            self.assertIn(("denied", "grant_exhausted"), pairs)

            # Issue `multi` grant, inspect governance-status, then revoke via DELETE!
            multi = client.post(
                "/api/scope-grants",
                json={**binding, "target_scope": "d:/shared", "grant_mode": "multi", "ttl_seconds": 1800, "reason": "Compare specs"},
                headers=ui_headers,
            )
            self.assertEqual(multi.status_code, 201)
            mid = multi.json()["grant_id"]

            status = client.get("/api/governance-status", headers=ui_headers)
            self.assertEqual(status.status_code, 200)
            sdata = status.json()
            self.assertEqual(sdata["active_grants_count"], 1)
            self.assertEqual(sdata["active_once_grants_count"], 0)
            self.assertEqual(sdata["active_multi_grants_count"], 1)
            self.assertEqual(sdata["recent_audit_allowed_count"], 1)
            self.assertEqual(sdata["recent_audit_denied_count"], 1)
            self.assertEqual(sdata["a2abreak_baseline"], "v2.0 (experimental)")
            self.assertTrue(sdata["capabilities"]["bundle_integrity"])
            self.assertTrue(sdata["capabilities"]["scope_governance"])
            self.assertIsInstance(sdata["nli_memo_cache_entries"], int)

            revoked = client.delete(f"/api/scope-grants/{mid}", headers=ui_headers)
            self.assertEqual(revoked.status_code, 200)
            self.assertTrue(revoked.json()["revoked"])
            self.assertEqual(client.get("/api/governance-status", headers=ui_headers).json()["active_grants_count"], 0)

    def test_governance_status_preserves_unknown_as_null_never_coerced_to_zero(self):
        # Drop nli_memo_cache table in isolated DB -> must report null, not 0!
        with self.memory.lock:
            self.memory.db.execute("DROP TABLE IF EXISTS nli_memo_cache")
            self.memory.db.commit()
        with TestClient(self.app, base_url="http://localhost") as client:
            ui_headers = self._bootstrap_browser(client)
            data = client.get("/api/governance-status", headers=ui_headers).json()
            self.assertIsNone(data["nli_memo_cache_entries"])

        # Workflow without SQLite DB -> all DB-backed counts must be null!
        fake_flow = SimpleNamespace(
            config={"research": {"official_domains": [], "mcp_server_ids": []}},
            memory=SimpleNamespace(lock=threading.RLock()),
        )
        with TestClient(create_app(fake_flow), base_url="http://localhost") as client2:
            ui_headers = self._bootstrap_browser(client2)
            data2 = client2.get("/api/governance-status", headers=ui_headers).json()
            self.assertIsNone(data2["active_grants_count"])
            self.assertIsNone(data2["recent_audit_denied_count"])
            self.assertIsNone(data2["nli_memo_cache_entries"])
            self.assertFalse(data2["capabilities"]["scope_governance"])

    def test_verify_receipt_endpoint_offline_guards_and_local_nli_with_auth_boundaries(self):
        ledger_num = _sample_ledger("Set timeout to 30s.")
        receipt_bad_num = _sample_receipt("Configure timeout to 300s.", "Apply 300s timeout.")
        receipt_good_num = _sample_receipt("Set timeout to 30 seconds.", "Configure 30s timeout.")

        with TestClient(self.app, base_url="http://localhost") as client:
            # Unauthenticated -> 401
            self.assertEqual(
                client.post("/api/verify-receipt", json={"requirements": ledger_num, "receipt": receipt_bad_num}).status_code,
                401,
            )
            ui_headers = self._bootstrap_browser(client)

            # Missing CSRF -> 403; Agent caller -> 403
            self.assertEqual(
                client.post("/api/verify-receipt", json={"requirements": ledger_num, "receipt": receipt_bad_num},
                            headers={"Origin": "http://localhost"}).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/verify-receipt",
                    json={"requirements": ledger_num, "receipt": receipt_bad_num},
                    headers={**ui_headers, "X-Agent-Id": "bot-1"},
                ).status_code,
                403,
            )

            # Default offline=True catches deterministic numeric contradiction!
            bad_res = client.post(
                "/api/verify-receipt",
                json={"requirements": ledger_num, "receipt": receipt_bad_num},
                headers=ui_headers,
            )
            self.assertEqual(bad_res.status_code, 200, bad_res.text)
            bdata = bad_res.json()
            self.assertTrue(bdata["offline"])
            self.assertEqual(bdata["status"], "machine_contradicted")
            self.assertFalse(bdata["auto_activate_allowed"])
            self.assertEqual(bdata["verification"]["requirements"][0]["verdict"], "contradicted")
            self.assertEqual(bdata["verification"]["requirements"][0]["guards"][0]["kind"], "numeric_mismatch")

            # Offline=True with semantically valid paraphrase degrades safely to machine_unsupported (no model download!)
            off_res = client.post(
                "/api/verify-receipt",
                json={"requirements": ledger_num, "receipt": receipt_good_num, "offline": True},
                headers=ui_headers,
            )
            self.assertEqual(off_res.status_code, 200, off_res.text)
            self.assertEqual(off_res.json()["status"], "machine_unsupported")
            self.assertFalse(off_res.json()["auto_activate_allowed"])

            # offline=False uses injected local NLI predictor (zero download) + populates P4 NLI memo cache!
            nli_res = client.post(
                "/api/verify-receipt",
                json={"requirements": ledger_num, "receipt": receipt_good_num, "offline": False},
                headers=ui_headers,
            )
            self.assertEqual(nli_res.status_code, 200, nli_res.text)
            ndata = nli_res.json()
            self.assertFalse(ndata["offline"])
            self.assertEqual(ndata["status"], "machine_verified")
            self.assertFalse(ndata["auto_activate_allowed"])
            self.assertFalse(ndata["verification"]["auto_activate_allowed"])
            self.assertEqual(ndata["verification"]["requirements"][0]["verdict"], "verified")
            self.assertGreater(client.get("/api/governance-status", headers=ui_headers).json()["nli_memo_cache_entries"], 0)

    def test_verify_bundle_hmac_endpoint_verifies_valid_and_detects_tamper(self):
        manifest = '{"schema":1,"files":{"START.md":"abc"}}\n'
        receipt = '{"task_id":"t1","status":"aligned"}\n'
        sig = sign_bundle(
            manifest.encode("utf-8"),
            receipt.encode("utf-8"),
            key=self.hmac_key,
            epoch=2,
            task_id="t1",
            snapshot_id="t1/rev-1",
        )
        payload = {
            "manifest": manifest,
            "receipt": receipt,
            "signature": sig,
            "expected_epoch": 2,
            "expected_task_id": "t1",
            "expected_snapshot_id": "t1/rev-1",
        }
        with TestClient(self.app, base_url="http://localhost") as client:
            self.assertEqual(client.post("/api/verify-bundle-hmac", json=payload).status_code, 401)
            ui_headers = self._bootstrap_browser(client)

            self.assertEqual(client.post("/api/verify-bundle-hmac", json=payload, headers={"Origin": "http://localhost"}).status_code, 403)
            self.assertEqual(
                client.post("/api/verify-bundle-hmac", json=payload, headers={**ui_headers, "MCP-Protocol-Version": "2025-11-25"}).status_code,
                403,
            )

            ok = client.post("/api/verify-bundle-hmac", json=payload, headers=ui_headers)
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertTrue(ok.json()["verified"])
            self.assertEqual(ok.json()["epoch"], 2)

            tampered_manifest = client.post(
                "/api/verify-bundle-hmac",
                json={**payload, "manifest": manifest + " "},
                headers=ui_headers,
            )
            self.assertEqual(tampered_manifest.status_code, 200)
            self.assertFalse(tampered_manifest.json()["verified"])

            wrong_epoch = client.post(
                "/api/verify-bundle-hmac",
                json={**payload, "expected_epoch": 3},
                headers=ui_headers,
            )
            self.assertEqual(wrong_epoch.status_code, 200)
            self.assertFalse(wrong_epoch.json()["verified"])


class OrgWebBatch5ScopeUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-b5-org-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "org.sqlite"
        self.scope_db = self.root / "service_state.sqlite"
        self.registry = OrgRegistry(self.db)
        self.reviewer_tok = self.registry.enroll("研发部", "审核甲", "reviewer")["token"]
        self.member_tok = self.registry.enroll("研发部", "成员乙", "member")["token"]
        self.agent_tok = self.registry.assign_agent("研发部", "代理丙", "审核甲", "核心仓")["token"]
        self.server = make_server(self.db, 0, direct=True, scope_db_path=self.scope_db)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _post(self, action: str, data: dict | None = None, *, token: str | None = None, actor: str | None = None, extra_headers: dict | None = None, origin: str | None = None):
        host, port = self.server.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        headers = {
            "Content-Type": "application/json",
            "Origin": origin or f"http://{host}:{port}",
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        if actor:
            headers["X-Bridge-Actor"] = actor
        if extra_headers:
            headers.update(extra_headers)
        try:
            conn.request("POST", "/api", json.dumps({"action": action, "data": data or {}}), headers)
            resp = conn.getresponse()
            raw = resp.read()
            body = json.loads(raw) if "application/json" in resp.getheader("Content-Type", "") else {}
            return resp.status, body
        finally:
            conn.close()

    def test_org_ui_html_serves_tab_08_and_inlines_xss_safe_scope_js_with_strict_csp(self):
        host, port = self.server.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/", headers={"Host": f"{host}:{port}"})
            resp = conn.getresponse()
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("default-src 'none'", resp.getheader("Content-Security-Policy", ""))
            self.assertNotIn("{{SCOPE_JS}}", html)
            self.assertNotIn("{{NONCE}}", html)
            # Preserves existing tabs 01-07 and adds tab 08
            for tab_name in ("rules", "reviews", "results", "uses", "knowledge", "workflow", "events", "scope-grants"):
                self.assertIn(f'data-tab="{tab_name}"', html)
            self.assertIn("作用域授权", html)
            self.assertIn("mountOrgScopeGrants", html)
            self.assertIn("panel-scope-grants", html)
            # Verify org_scope_ui.js file itself has zero innerHTML
            scope_js = (ROOT / "app/org_scope_ui.js").read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", scope_js)
            self.assertNotIn("outerHTML", scope_js)
            self.assertNotIn("insertAdjacentHTML", scope_js)
        finally:
            conn.close()

    def test_human_grant_crud_and_audit_via_token_and_direct_mode(self):
        # Unauthenticated without actor -> 401 (or 409 in direct mode when no actor header)
        st_unauth, _ = self._post("scope_grants_list", {})
        self.assertIn(st_unauth, (401, 409))
        # Foreign origin -> 403
        st_origin, _ = self._post("scope_grants_list", {}, token=self.reviewer_tok, origin="https://evil.example")
        self.assertEqual(st_origin, 403)

        # Issue default `once` grant as human reviewer
        binding = {"session_id": "s-org", "bound_scope": "d:/main-repo"}
        once_data = {"target_scope": "d:/sibling-project", "reason": "核对跨仓依赖接口", "duration_minutes": 15}
        st_unbound, _ = self._post("scope_grant_issue", once_data, token=self.reviewer_tok)
        self.assertEqual(st_unbound, 400)
        st_issue, issued = self._post(
            "scope_grant_issue",
            {**binding, **once_data},
            token=self.reviewer_tok,
        )
        self.assertEqual(st_issue, 200, issued)
        self.assertEqual(issued["grant_mode"], "once")
        self.assertEqual(issued["uses_remaining"], 1)
        self.assertEqual(issued["issued_by"], "org_workbench:研发部/审核甲")
        self.assertEqual((issued["tenant_id"], issued["principal_id"]), ("研发部", "审核甲"))
        self.assertEqual(issued["session_id"], binding["session_id"])
        self.assertEqual(issued["bound_scope"], binding["bound_scope"])
        gid_once = issued["grant_id"]

        # Direct mode also requires a reviewer. Only the owner can list and revoke the grant.
        actors = {a["member"]: a["selection"] for a in self.registry.list_local_actors()}
        multi_data = {**binding, "target_scope": "d:/shared-specs", "grant_mode": "multi",
                      "duration_minutes": 45, "reason": "持续跨仓对照"}
        st_member, _ = self._post("scope_grant_issue", multi_data, actor=actors["成员乙"])
        self.assertEqual(st_member, 403)
        st_multi, multi = self._post("scope_grant_issue", multi_data, actor=actors["审核甲"])
        self.assertEqual(st_multi, 200, multi)
        self.assertEqual(multi["grant_mode"], "multi")
        self.assertIsNone(multi["uses_remaining"])
        self.assertEqual(multi["issued_by"], "org_workbench:研发部/审核甲")
        gid_multi = multi["grant_id"]

        # Record an audit event in the shared scope DB and verify list returns both grants & audit
        with contextlib.closing(sqlite3.connect(self.scope_db)) as sdb:
            ensure_scope_schema(sdb)
            audit_context = {**binding, "tenant_id": issued["tenant_id"], "principal_id": issued["principal_id"]}
            record_scope_audit(
                sdb,
                **audit_context,
                tool_name="bm_search",
                requested_scope="d:/sibling-project",
                decision="allowed_via_grant",
                grant_id=gid_once,
                grant_mode="once",
                remaining_uses=0,
                reason="active_grant",
            )
            record_scope_audit(
                sdb,
                **audit_context,
                tool_name="bm_search",
                requested_scope="d:/sibling-project",
                decision="denied",
                grant_id=gid_once,
                grant_mode="once",
                remaining_uses=0,
                reason="grant_exhausted",
            )

        st_list, listed = self._post("scope_grants_list", {"active_only": True, "limit": 50}, token=self.reviewer_tok)
        self.assertEqual(st_list, 200, listed)
        self.assertEqual(listed["active_count"], 2)
        self.assertEqual(listed["once_count"], 1)
        self.assertEqual(listed["multi_count"], 1)
        self.assertEqual(listed["allowed_count"], 1)
        self.assertEqual(listed["denied_count"], 1)
        self.assertEqual(listed["a2abreak_baseline"], "v2.0 (experimental)")
        self.assertEqual({g["grant_id"] for g in listed["grants"]}, {gid_once, gid_multi})

        st_other, other = self._post("scope_grants_list", token=self.member_tok)
        self.assertEqual(st_other, 200)
        self.assertEqual(other["grants"], [])
        self.assertEqual(other["audit"], [])
        st_forbidden, _ = self._post("scope_grant_revoke", {"grant_id": gid_multi}, token=self.member_tok)
        self.assertEqual(st_forbidden, 403)

        # Revoke `multi` grant
        st_rev, rev = self._post("scope_grant_revoke", {"grant_id": gid_multi}, token=self.reviewer_tok)
        self.assertEqual(st_rev, 200, rev)
        self.assertTrue(rev["revoked"])
        # Second revoke returns 404
        st_rev2, _ = self._post("scope_grant_revoke", {"grant_id": gid_multi}, token=self.reviewer_tok)
        self.assertEqual(st_rev2, 404)

    def test_agent_and_mcp_callers_strictly_rejected_with_403_across_all_scope_actions(self):
        # Also issue a lease token for the agent (by its sponsor 审核甲) to ensure lease.* credentials are rejected too!
        self.registry.execute(
            self.reviewer_tok,
            "lease-issue",
            {"scope": "核心仓", "actor": "代理丙", "task": "t-lease", "capabilities": ["rule-read"], "ttl": 300, "calls": 5, "tokens": 1000, "version": "v1"},
        )
        lease_tok = self.registry.execute(self.agent_tok, "lease-claim", {"scope": "核心仓", "task": "t-lease"})["token"]
        actors = {a["member"]: a["selection"] for a in self.registry.list_local_actors()}

        issue_data = {"target_scope": "d:/secret-repo", "grant_mode": "multi", "duration_minutes": 60,
                      "reason": "Escalation attempt", "session_id": "s-org", "bound_scope": "d:/main-repo"}
        for action, payload in (
            ("scope_grants_list", {}),
            ("scope_grant_issue", issue_data),
            ("scope_grant_revoke", {"grant_id": "grant_fake"}),
        ):
            # 1. Agent bearer token -> 403
            st1, _ = self._post(action, payload, token=self.agent_tok)
            self.assertEqual(st1, 403, (action, "agent bearer"))
            # 2. Agent lease token -> 403
            st2, _ = self._post(action, payload, token=lease_tok)
            self.assertEqual(st2, 403, (action, "agent lease"))
            # 3. Direct-mode agent actor -> 403
            st3, _ = self._post(action, payload, actor=actors["代理丙"])
            self.assertEqual(st3, 403, (action, "direct agent"))
            # 4. Human token carrying MCP / Agent headers -> 403
            st4, _ = self._post(action, payload, token=self.reviewer_tok, extra_headers={"MCP-Protocol-Version": "2025-11-25"})
            self.assertEqual(st4, 403, (action, "mcp header"))
            st5, _ = self._post(action, payload, token=self.reviewer_tok, extra_headers={"X-Agent-Id": "codex-agent"})
            self.assertEqual(st5, 403, (action, "x-agent-id"))
            st6, _ = self._post(action, payload, token=self.reviewer_tok, extra_headers={"X-Caller-Role": "agent"})
            self.assertEqual(st6, 403, (action, "x-caller-role"))

        # Confirm zero grants were created by any rejected attempt
        st_check, listed = self._post("scope_grants_list", {}, token=self.reviewer_tok)
        self.assertEqual(st_check, 200)
        self.assertEqual(listed["grants"], [])

    def test_org_web_defaults_to_workbench_db_when_scope_db_path_omitted(self):
        default_db = self.root / "default_org.sqlite"
        reg = OrgRegistry(default_db)
        tok = reg.enroll("研发部", "审核丁", "reviewer")["token"]
        srv = make_server(default_db, 0)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        host, port = srv.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        headers = {
            "Content-Type": "application/json",
            "Origin": f"http://{host}:{port}",
            "Authorization": "Bearer " + tok,
        }
        try:
            conn.request(
                "POST",
                "/api",
                json.dumps({
                    "action": "scope_grant_issue",
                    "data": {"target_scope": "d:/other-default", "reason": "Default DB persistence check",
                             "session_id": "s-default", "bound_scope": "d:/main-repo"},
                }),
                headers,
            )
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            self.assertEqual(body["grant_mode"], "once")
            with contextlib.closing(sqlite3.connect(default_db)) as db:
                self.assertEqual(db.execute(
                    "SELECT session_id, bound_scope FROM scope_grants WHERE grant_id = ?", (body["grant_id"],)
                ).fetchone(), ("s-default", "d:/main-repo"))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
