"""Behavior-driven TDD tests for Batch 3 Workstream 4 (Bridge M4-Workbench + S7-Bridge + P7-Bridge + E5-Bridge).

Security baseline: A2ABreak v2.0 (experimental, pending project validation):
- M4-Workbench: A2AB-06 (Approval/Origin/CSRF Binding), A2AB-08 (Non-Agent Grant Issuance), A2AB-18 (Audit Read)
- S7-Bridge: A2AB-06 & A2AB-18 (DPAPI-Backed Bundle/Receipt HMAC Integrity)
- P7-Bridge: Bounded Idle FTS5 Optimize & Warmup (Zero Hook Deadline Contention)
- E5-Bridge: Bi-Temporal Alignment (`valid_from`, `valid_to`, `invalidated_by`)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from starlette.testclient import TestClient

from admission_fixture import admit_note
from memory_integration import dispatch
from memory_runtime import MemoryRuntime, markdown, parse_note
from otari_mcp import create_mcp_app
from otari_workbench import create_app
from otari_workflow import ResearchWorkflow
from session_scope import SessionScopeGate


class M4WorkbenchScopeGrantsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-m4-wb-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.now = [datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)]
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
        self.app = create_app(self.workflow, clock=self.clock)
        self.auth_token = self.app.state.workbench_token
        self.csrf_token = self.app.state.csrf_token

    def human_headers(self, *, include_csrf=True, origin="http://localhost"):
        headers = {"X-Workbench-Auth": self.auth_token}
        if include_csrf:
            headers["X-Workbench-CSRF"] = self.csrf_token
        if origin is not None:
            headers["Origin"] = origin
        return headers

    def test_m4_scope_endpoints_enforce_auth_csrf_loopback_and_block_mcp_or_agent_callers(self):
        payload = {
            "target_scope": "d:/other-repo",
            "grant_mode": "once",
            "ttl_seconds": 600,
            "session_id": "sess-1",
            "bound_scope": "d:/sandbox",
            "reason": "Inspect sibling repo config",
        }
        with TestClient(self.app, base_url="http://localhost") as client:
            # Missing auth token -> 401
            self.assertEqual(client.get("/api/scope-grants").status_code, 401)
            self.assertEqual(client.get("/api/scope-audit").status_code, 401)
            self.assertEqual(client.post("/api/scope-grants", json=payload).status_code, 401)
            self.assertEqual(client.delete("/api/scope-grants/grant_missing").status_code, 401)

            # Wrong auth token -> 401
            self.assertEqual(
                client.get("/api/scope-grants", headers={"X-Workbench-Auth": "wrong-token"}).status_code,
                401,
            )

            # Valid auth but missing CSRF on mutating POST/DELETE -> 403
            self.assertEqual(
                client.post("/api/scope-grants", json=payload, headers=self.human_headers(include_csrf=False)).status_code,
                403,
            )
            self.assertEqual(
                client.delete("/api/scope-grants/grant_1", headers=self.human_headers(include_csrf=False)).status_code,
                403,
            )

            # Non-loopback Host or cross-origin Origin -> 403
            self.assertEqual(
                client.post(
                    "/api/scope-grants",
                    json=payload,
                    headers={**self.human_headers(origin="https://evil.example")},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.get(
                    "/api/scope-grants",
                    headers={**self.human_headers(), "Host": "evil.example"},
                ).status_code,
                403,
            )

            # MCP / Agent callers MUST be rejected even if they somehow supply tokens or headers.
            mcp_hdrs = {**self.human_headers(), "MCP-Protocol-Version": "2025-11-25"}
            self.assertEqual(client.post("/api/scope-grants", json=payload, headers=mcp_hdrs).status_code, 403)
            agent_hdrs = {**self.human_headers(), "X-Caller-Role": "agent"}
            self.assertEqual(client.post("/api/scope-grants", json=payload, headers=agent_hdrs).status_code, 403)
            agent_id_hdrs = {**self.human_headers(), "X-Agent-Id": "codex-worker-1"}
            self.assertEqual(client.post("/api/scope-grants", json=payload, headers=agent_id_hdrs).status_code, 403)
            # Agent issuer in body rejected -> 403
            self.assertEqual(
                client.post(
                    "/api/scope-grants",
                    json={**payload, "issued_by": "mcp:assistant"},
                    headers=self.human_headers(),
                ).status_code,
                403,
            )
            # MCP Bearer token cannot authenticate to workbench -> 401
            self.assertEqual(
                client.post(
                    "/api/scope-grants",
                    json=payload,
                    headers={"Authorization": "Bearer mcp-fixture-secret"},
                ).status_code,
                401,
            )

            # Verify zero grants were created by any rejected attempt.
            listed = client.get("/api/scope-grants", headers=self.human_headers())
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(listed.json()["grants"], [])

        # Confirm published MCP app does not expose /api/scope-grants.
        mcp_cfg = {
            "remote_mcp": {
                "scope": "global",
                "permalinks": [],
                "token_env": "BRIDGE_MCP_TOKEN",
                "allowed_hosts": ["localhost"],
            }
        }
        with patch.dict(os.environ, {"BRIDGE_MCP_TOKEN": "mcp-fixture-secret"}):
            with TestClient(create_mcp_app(self.memory, mcp_cfg), base_url="http://localhost") as mcp_client:
                resp = mcp_client.post(
                    "/api/scope-grants",
                    json=payload,
                    headers={"Authorization": "Bearer mcp-fixture-secret"},
                )
                self.assertEqual(resp.status_code, 404)

    def test_m4_authenticated_grant_crud_persists_enforces_once_and_exposes_audit(self):
        with TestClient(self.app, base_url="http://localhost") as client:
            # Issue a once grant via authenticated HTTP POST.
            created = client.post(
                "/api/scope-grants",
                json={
                    "target_scope": "d:/other-repo",
                    "grant_mode": "once",
                    "ttl_seconds": 900,
                    "session_id": "sess-42",
                    "bound_scope": "d:/sandbox",
                    "reason": "One-time audit inspection",
                },
                headers=self.human_headers(),
            )
            self.assertEqual(created.status_code, 201, created.text)
            grant = created.json()
            self.assertTrue(grant["grant_id"].startswith("grant_"))
            self.assertEqual(grant["grant_mode"], "once")
            self.assertEqual(grant["uses_remaining"], 1)
            self.assertEqual(grant["session_id"], "sess-42")
            self.assertEqual(grant["bound_scope"], "d:/sandbox")
            self.assertEqual(grant["principal_id"], "workbench:user")

            # List grants via GET /api/scope-grants.
            listed = client.get("/api/scope-grants?active_only=true", headers=self.human_headers())
            self.assertEqual(listed.status_code, 200)
            self.assertEqual([g["grant_id"] for g in listed.json()["grants"]], [grant["grant_id"]])

            # A matching workspace and session alone cannot consume another principal's grant.
            unowned = SessionScopeGate(
                self.memory, session_scope="d:/sandbox", session_id="sess-42", clock=self.clock
            )
            self.assertFalse(unowned.evaluate_query("bm_search", "d:/other-repo").allowed)

            # Gate consumes single-use grant once, denies second attempt, and logs both to audit.
            gate = SessionScopeGate(
                self.memory, session_scope="d:/sandbox", session_id="sess-42", clock=self.clock,
                principal_id=grant["principal_id"], strict_binding=True,
            )
            first = gate.evaluate_query("bm_search", "d:/other-repo")
            self.assertTrue(first.allowed)
            self.assertEqual(first.grant_id, grant["grant_id"])
            second = gate.evaluate_query("bm_search", "d:/other-repo")
            self.assertFalse(second.allowed)
            self.assertEqual(second.reason, "grant_exhausted")

            # Audit endpoint exposes both decisions.
            audit = client.get("/api/scope-audit?limit=10", headers=self.human_headers())
            self.assertEqual(audit.status_code, 200)
            decisions = [(e["decision"], e["reason"]) for e in audit.json()["entries"]]
            self.assertIn(("allowed_via_grant", "active_grant"), decisions)
            self.assertIn(("denied", "grant_exhausted"), decisions)

            # Issue a multi grant and revoke via DELETE /api/scope-grants/{grant_id}.
            multi = client.post(
                "/api/scope-grants",
                json={
                    "target_scope": "d:/shared-lib",
                    "grant_mode": "multi",
                    "ttl_seconds": 1800,
                    "session_id": "sess-42",
                    "bound_scope": "d:/sandbox",
                    "reason": "Multi-step comparison",
                },
                headers=self.human_headers(),
            )
            self.assertEqual(multi.status_code, 201)
            mid = multi.json()["grant_id"]

            revoked = client.delete(f"/api/scope-grants/{mid}", headers=self.human_headers())
            self.assertEqual(revoked.status_code, 200)
            self.assertTrue(revoked.json()["revoked"])

            # Deleting an already-revoked grant returns 404.
            again = client.delete(f"/api/scope-grants/{mid}", headers=self.human_headers())
            self.assertEqual(again.status_code, 404)

            active_after = client.get("/api/scope-grants?active_only=true", headers=self.human_headers()).json()["grants"]
            self.assertEqual(active_after, [])


class S7BridgeBundleIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-s7-hmac-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def make_bundle(self, name: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        quote = "Preserve deterministic HMAC integrity across bundles."
        (folder / "START.md").write_text("# Start\n" + quote + "\n", encoding="utf-8")
        (folder / "STATE.md").write_text("# State\nActive\n", encoding="utf-8")
        (folder / "INDEX.md").write_text("# Index\n- START.md\n", encoding="utf-8")
        ledger = {
            "schema": 1,
            "task_id": "s7-handoff",
            "snapshot_id": "s7-handoff/rev-1",
            "requirements": [
                {
                    "id": "R001",
                    "revision": 1,
                    "status": "active",
                    "kind": "goal",
                    "scope": "impl",
                    "always_load": True,
                    "statement": quote,
                    "source": {"path": "START.md", "quote": quote, "locator": "START.md:2"},
                    "acceptance": "HMAC verifies",
                    "progress": "pending",
                    "evidence": ["STATE.md"],
                }
            ],
        }
        (folder / "requirements.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
        return folder

    def test_s7_bridge_module_dpapi_and_hmac_tamper_detection(self):
        from bundle_integrity import IntegrityError, dpapi_protect, dpapi_unprotect, load_or_create_hmac_key, sign_bundle, verify_bundle

        key_path = self.root / "bridge.hmac.key"
        key = load_or_create_hmac_key(key_path)
        self.assertEqual(len(key), 32)
        self.assertEqual(load_or_create_hmac_key(key_path), key)
        if os.name == "nt":
            self.assertNotIn(key, key_path.read_bytes())
            ct = dpapi_protect(b"bridge-secret-32-bytes-012345678")
            self.assertEqual(dpapi_unprotect(ct), b"bridge-secret-32-bytes-012345678")

        manifest = b'{"schema":1,"files":{}}'
        receipt = b'{"status":"aligned"}'
        sig = sign_bundle(manifest, receipt, key=key, epoch=4, task_id="t1", snapshot_id="t1/rev-1")
        self.assertTrue(verify_bundle(manifest, sig, receipt, key=key, expected_epoch=4, expected_task_id="t1", expected_snapshot_id="t1/rev-1")["verified"])
        with self.assertRaises(IntegrityError):
            verify_bundle(manifest + b" ", sig, receipt, key=key, expected_epoch=4)
        with self.assertRaises(IntegrityError):
            verify_bundle(manifest, sig, receipt, key=key, expected_epoch=5)

    def test_s7_both_bundle_scripts_support_legacy_and_opt_in_hmac_sign_verify(self):
        scripts = [
            ROOT / "context-bridge/scripts/bundle.py",
            ROOT / "context-bridge/modules/bridge/scripts/bundle.py",
        ]
        key_file = self.root / "hmac-key.json"
        receipt_file = self.root / "receipt.json"
        receipt_file.write_text('{"schema":1,"status":"aligned"}\n', encoding="utf-8")

        for idx, script in enumerate(scripts):
            with self.subTest(script=str(script)):
                # 1. Legacy unsigned flow stays 100% compatible.
                legacy_dir = self.make_bundle(f"legacy-{idx}")
                s_leg = subprocess.run([sys.executable, str(script), "seal", str(legacy_dir)], capture_output=True, text=True, timeout=30)
                self.assertEqual(s_leg.returncode, 0, s_leg.stderr)
                self.assertFalse((legacy_dir / "manifest.hmac.json").exists())
                v_leg = subprocess.run([sys.executable, str(script), "verify", str(legacy_dir)], capture_output=True, text=True, timeout=30)
                self.assertEqual(v_leg.returncode, 0, v_leg.stderr)
                self.assertEqual(json.loads(v_leg.stdout)["status"], "verified")

                # 2. Opt-in --sign / --verify-hmac with epoch + receipt binding.
                signed_dir = self.make_bundle(f"signed-{idx}")
                s_hmac = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "seal",
                        str(signed_dir),
                        "--sign",
                        "--key-file",
                        str(key_file),
                        "--epoch",
                        "3",
                        "--receipt",
                        str(receipt_file),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(s_hmac.returncode, 0, s_hmac.stderr)
                seal_out = json.loads(s_hmac.stdout)
                self.assertTrue(seal_out["hmac_signed"])
                self.assertTrue((signed_dir / "manifest.hmac.json").is_file())

                v_hmac = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "verify",
                        str(signed_dir),
                        "--verify-hmac",
                        "--key-file",
                        str(key_file),
                        "--epoch",
                        "3",
                        "--receipt",
                        str(receipt_file),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(v_hmac.returncode, 0, v_hmac.stderr)
                self.assertTrue(json.loads(v_hmac.stdout)["hmac_verified"])

                # Wrong epoch fails!
                v_bad_epoch = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "verify",
                        str(signed_dir),
                        "--verify-hmac",
                        "--key-file",
                        str(key_file),
                        "--epoch",
                        "4",
                        "--receipt",
                        str(receipt_file),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(v_bad_epoch.returncode, 0)

                # Tampered receipt fails!
                tampered_receipt = self.root / f"tampered-receipt-{idx}.json"
                tampered_receipt.write_text('{"schema":1,"status":"tampered"}\n', encoding="utf-8")
                v_bad_rcpt = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "verify",
                        str(signed_dir),
                        "--verify-hmac",
                        "--key-file",
                        str(key_file),
                        "--epoch",
                        "3",
                        "--receipt",
                        str(tampered_receipt),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(v_bad_rcpt.returncode, 0)

                # Tampered manifest.json fails!
                (signed_dir / "manifest.json").write_bytes((signed_dir / "manifest.json").read_bytes() + b" ")
                v_tamper = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "verify",
                        str(signed_dir),
                        "--verify-hmac",
                        "--key-file",
                        str(key_file),
                        "--epoch",
                        "3",
                        "--receipt",
                        str(receipt_file),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(v_tamper.returncode, 0)


class P7IdlePrecomputeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-p7-idle-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = {
            "vault": str(self.vault),
            "sources": [],
            "memory_models": False,
            "reconcile_seconds": 60,
        }
        from listener import Service

        self.service = Service(self.home, self.config)
        self.addCleanup(self.service.memory.close)
        self.addCleanup(self.service.store.db.close)

        # Populate vault with a note and a checkpoint note.
        note_path = self.vault / "rule.md"
        note_path.write_text(
            markdown({"title": "Idle Rule", "permalink": "main/rule", "scope": "d:/ws", "status": "accepted", "type": "decision"}, "Optimize FTS5 during idle."),
            encoding="utf-8",
        )
        cp_path = self.vault / "checkpoint-1.md"
        cp_path.write_text(
            markdown({"title": "Checkpoint 1", "permalink": "main/checkpoint-1", "scope": "d:/ws", "status": "accepted", "type": "checkpoint"}, "Checkpoint state summary."),
            encoding="utf-8",
        )
        self.service.memory.catalog_reconcile()

    def test_p7_idle_precompute_runs_fts_optimize_and_warmup_when_idle(self):
        res = self.service.run_idle_precompute(max_seconds=1.5)
        self.assertTrue(res["ran"], res)
        self.assertTrue(res["fts_optimized"])
        self.assertGreaterEqual(res["warmed_checkpoints"], 1)
        self.assertLessEqual(res["elapsed_ms"], 1500.0)
        # Summary recorded in meta without mutating vault notes.
        row = self.service.store.db.execute("SELECT value FROM meta WHERE key='idle_precompute_summary'").fetchone()
        self.assertIsNotNone(row)
        summary = json.loads(row[0])
        self.assertTrue(summary["fts_optimized"])
        self.assertEqual(summary["checkpoints"], 1)

    def test_p7_idle_precompute_never_blocks_foreground_hooks_or_active_queue(self):
        class BusyBroker:
            active_method = "prepare_hook"
            foreground_waiters = 0

        res_fg = self.service.run_idle_precompute(broker=BusyBroker())
        self.assertFalse(res_fg["ran"])
        self.assertEqual(res_fg["skipped_reason"], "busy_foreground")

        class WaitingBroker:
            active_method = None
            foreground_waiters = 2

        res_wait = self.service.run_idle_precompute(broker=WaitingBroker())
        self.assertFalse(res_wait["ran"])
        self.assertEqual(res_wait["skipped_reason"], "busy_foreground")

        # Active queued job -> skips!
        with self.service.store.db:
            self.service.store.db.execute(
                "INSERT INTO jobs(id,source,payload,state,created,available,attempts) VALUES(?,?,?,?,?,?,?)",
                ("job-1", "codex", "{}", "queued", 0.0, 0.0, 0),
            )
        res_q = self.service.run_idle_precompute()
        self.assertFalse(res_q["ran"])
        self.assertEqual(res_q["skipped_reason"], "queue_not_idle")
        with self.service.store.db:
            self.service.store.db.execute("DELETE FROM jobs WHERE id='job-1'")

        # Contended catalog lock -> non-blocking immediate yield!
        held = threading.Event()
        release = threading.Event()

        def hold_lock():
            with self.service.memory.lock:
                held.set()
                release.wait(5)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        self.assertTrue(held.wait(2))
        try:
            res_lock = self.service.run_idle_precompute(max_seconds=0.5)
            self.assertFalse(res_lock["ran"])
            self.assertEqual(res_lock["skipped_reason"], "catalog_busy")
        finally:
            release.set()
            t.join(timeout=2)


class E5BiTemporalAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-e5-bitemp-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.vault = root / "vault"
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, root / "state.sqlite", use_models=False)
        self.addCleanup(self.memory.close)
        self.scope = "D:/bitemp"
        self.now = datetime.now(timezone.utc)
        self.t1 = (self.now - timedelta(days=5)).isoformat()
        self.t2 = (self.now - timedelta(days=3)).isoformat()
        self.t3 = (self.now - timedelta(days=1)).isoformat()

    def write_doc(self, name, value, *, date, valid_from=None, valid_to=None, invalidated_by=None):
        path = self.vault / (name + ".md")
        quote = f"Retention policy is {value}."
        meta = {
            "title": name,
            "permalink": "main/" + name,
            "scope": self.scope,
            "date": date,
            "fact_key": "retention",
            "value": value,
            "subject": "retention",
            "predicate": "policy",
            "type": "decision",
            "status": "accepted",
        }
        if valid_from is not None:
            meta["valid_from"] = valid_from
        if valid_to is not None:
            meta["valid_to"] = valid_to
        if invalidated_by is not None:
            meta["invalidated_by"] = invalidated_by
        path.write_text(markdown(meta, quote), encoding="utf-8")
        admit_note(self.memory, path)
        return meta["permalink"], quote

    def ask(self, query="retention", **options):
        return dispatch(self.memory, "memory_reflect", dict(query=query, scope=self.scope, **options))[
            "structuredContent"
        ]["result"]

    def test_e5_documents_with_valid_from_valid_to_and_invalidated_by(self):
        v1 = self.write_doc(
            "policy-v1",
            "30 days",
            date=self.t1,
            valid_from=self.t1,
            valid_to=self.t3,
            invalidated_by="main/policy-v2",
        )
        v2 = self.write_doc(
            "policy-v2",
            "90 days",
            date=self.t3,
            valid_from=self.t3,
        )

        # Current query excludes superseded v1 and returns only v2.
        current = self.ask()
        self.assertEqual(current["citations"], [v2[0]])
        self.assertNotIn("30 days", current["answer"])
        self.assertIn("90 days", current["answer"])

        # Earlier as_of=t2 retrieves v1 (and not v2).
        earlier = self.ask(as_of=self.t2)
        self.assertEqual(earlier["citations"], [v1[0]])
        self.assertIn("30 days", earlier["answer"])
        self.assertNotIn("90 days", earlier["answer"])

        # include_history / history=True returns both with explicit bi-temporal metadata.
        hist = self.ask(history=True)
        self.assertEqual(hist["status"], "historical_evidence")
        self.assertEqual(hist["citations"], [v1[0], v2[0]])
        by_src = {r["source"]: r for r in hist["timeline"]}
        self.assertEqual(by_src[v1[0]]["state"], "superseded")
        self.assertEqual(by_src[v1[0]]["valid_from"], self.t1)
        self.assertEqual(by_src[v1[0]]["valid_to"], self.t3)
        self.assertEqual(by_src[v1[0]]["invalidated_by"], v2[0])
        self.assertEqual(by_src[v2[0]]["state"], "current")
        self.assertEqual(by_src[v2[0]]["valid_from"], self.t3)

    def test_e5_invalidated_by_without_valid_to_excludes_from_current_and_preserves_as_of(self):
        # Note v1 has invalidated_by pointing to v2, WITHOUT valid_to and WITHOUT supersedes on v2.
        v1 = self.write_doc(
            "legacy-v1",
            "legacy mode",
            date=self.t1,
            valid_from=self.t1,
            invalidated_by="main/modern-v2",
        )
        v2 = self.write_doc(
            "modern-v2",
            "modern mode",
            date=self.t3,
            valid_from=self.t3,
        )

        # Current query MUST NOT treat v1+v2 as conflicting; it must exclude invalidated v1!
        current = self.ask()
        self.assertNotEqual(current["status"], "conflicting_evidence")
        self.assertEqual(current["citations"], [v2[0]])
        self.assertNotIn("legacy mode", current["answer"])

        # At t2 (before v2 took effect at t3), v1 is still retrievable!
        earlier = self.ask(as_of=self.t2)
        self.assertEqual(earlier["citations"], [v1[0]])
        self.assertIn("legacy mode", earlier["answer"])

        # With history=True, both are returned and v1 is marked superseded with invalidated_by.
        hist = self.ask(history=True)
        self.assertEqual(hist["citations"], [v1[0], v2[0]])
        row_v1 = next(r for r in hist["timeline"] if r["source"] == v1[0])
        self.assertEqual(row_v1["state"], "superseded")
        self.assertEqual(row_v1["invalidated_by"], v2[0])

    def test_e5_retained_observations_support_valid_from_valid_to_invalidated_by(self):
        q1 = "The recorded quota rule is 100 req/min."
        r1 = self.memory.retain(
            "evt-quota-1",
            [
                {
                    "subject": "quota",
                    "predicate": "rule",
                    "value": "100 req/min",
                    "quote": q1,
                    "source": "user",
                    "scope": self.scope,
                    "kind": "fact",
                    "authority": True,
                    "verified_at": self.t1,
                    "valid_from": self.t1,
                    "valid_to": self.t3,
                    "invalidated_by": "evt-quota-2",
                }
            ],
            {"user": q1},
            self.t1,
        )
        admit_note(self.memory, Path(r1["source"]))
        src1 = parse_note(Path(r1["source"]), self.vault)["permalink"]

        q2 = "The recorded quota rule is 500 req/min."
        r2 = self.memory.retain(
            "evt-quota-2",
            [
                {
                    "subject": "quota",
                    "predicate": "rule",
                    "value": "500 req/min",
                    "quote": q2,
                    "source": "user",
                    "scope": self.scope,
                    "kind": "fact",
                    "authority": True,
                    "verified_at": self.t3,
                    "valid_from": self.t3,
                }
            ],
            {"user": q2},
            self.t3,
        )
        admit_note(self.memory, Path(r2["source"]))
        src2 = parse_note(Path(r2["source"]), self.vault)["permalink"]

        # Current excludes invalidated v1.
        current = self.ask("quota")
        self.assertEqual(current["citations"], [src2])
        self.assertNotIn("100 req/min", current["answer"])

        # Earlier as_of=t2 retrieves v1!
        earlier = self.ask("quota", as_of=self.t2)
        self.assertEqual(earlier["citations"], [src1])
        self.assertIn("100 req/min", earlier["answer"])

        # history=True returns both with valid_from / valid_to / invalidated_by!
        hist = self.ask("quota", history=True)
        self.assertEqual(hist["citations"], [src1, src2])
        row1 = next(r for r in hist["timeline"] if r["source"] == src1)
        self.assertEqual(row1["state"], "superseded")
        self.assertEqual(row1["valid_from"], self.t1)
        self.assertEqual(row1["valid_to"], self.t3)
        self.assertEqual(row1["invalidated_by"], "evt-quota-2")


if __name__ == "__main__":
    unittest.main()
