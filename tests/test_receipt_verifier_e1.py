"""TDD acceptance tests for Context Bridge E1 receipt verifier, P4 NLI cache wiring, CLI & RPC.

Uses deterministic zero-download counting stub NLI inference for all unit tests.
An optional skipped-by-default integration test verifies real local CPU ONNX if
RUN_REAL_ONNX_E1=1 and the pinned model directory is already cached locally.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from claim_inference import REVISION
from mcp_proxy import Adapter
from memory_runtime import MemoryRuntime


class CountingStubInfer:
    """Deterministic zero-download NLI inference stub matching claim_inference._infer_onnx(dir, claim, premises).

    Note: claim_inference encodes (premise, claim) where claim is the NLI hypothesis.
    """

    SYNONYM_GROUPS = (
        ("timeout", "time limit", "超时", "超时上限", "上限"),
        ("30s", "30 seconds", "30秒", "30000ms"),
        ("500ms", "500 ms", "0.5s", "500毫秒"),
        ("v1.2.3", "1.2.3"),
        ("version", "release", "pin", "pinned"),
        ("$1,000", "$1000", "1000 usd", "1000.00 usd", "1000美元"),
        ("budget", "cap", "limit"),
        ("never", "do not", "must not", "avoid", "refrain from", "instead of", "禁止", "不得", "不要", "严禁", "避免"),
        ("push", "direct push", "direct pushes", "pushing", "推送"),
        ("main", "main branch", "主分支"),
        ("modify", "edit", "change", "touch", "修改", "改动"),
        ("outside", "beyond", "之外", "目录外", "外部"),
        ("delete", "remove", "删除", "移除"),
        ("backup", "backups", "backup files", "备份"),
        ("preserve", "keep", "intact", "untouched", "保留", "保持"),
        ("original", "source text", "原文", "原始文本"),
        ("silently", "静默"),
        ("requirement", "requirements", "要求"),
        ("test", "tests", "unit tests", "测试", "单元测试"),
        ("run", "execute", "运行", "执行"),
        ("idempotent", "idempotency", "幂等"),
        ("refund", "refunds", "退款"),
        ("retry", "retries", "attempts", "重试"),
        ("password", "secret", "secrets", "密码", "密钥"),
        ("log", "logs", "日志"),
        ("read-only", "readonly", "只读"),
        ("vault", "仓库", "库"),
    )

    VAGUE = {
        "understood", "will proceed", "handle it properly", "ok", "noted",
        "收到", "明白", "我会处理", "继续执行",
    }

    def __init__(self, *, max_combined_chars: int = 1200):
        self.calls: list[tuple[str, list[str]]] = []
        self.max_combined_chars = max_combined_chars

    def _concepts(self, text: str) -> set[str]:
        low = text.lower()
        found = set()
        for idx, grp in enumerate(self.SYNONYM_GROUPS):
            if any(term in low for term in grp):
                found.add(f"G{idx}")
        if any(w in low for w in ("preserve", "intact", "untouched")) and "delete" not in low:
            found.add("SEM:KEEP_INTACT")
        if any(w in low for w in ("do not", "never", "avoid")) and any(w in low for w in ("delete", "remove")):
            found.add("SEM:KEEP_INTACT")
        for tok in re.findall(r"[a-z0-9_./:-]{3,}", low):
            if "/" in tok or tok.startswith(("e0", "r0", "http", "v1", "v2")):
                found.add("LIT:" + tok.rstrip(".,;:"))
        return found

    def _is_vague(self, text: str) -> bool:
        s = text.strip().lower().rstrip(".。!！")
        return s in self.VAGUE or (len(self._concepts(text)) <= 1 and len(s) < 40)

    def __call__(self, directory, claim: str, premises: list[str]) -> list[dict[str, float]]:
        self.calls.append((claim, list(premises)))
        outputs = []
        for premise in premises:
            if len(premise) + len(claim) > self.max_combined_chars:
                outputs.append({"entailment": 0.0, "neutral": 1.0, "contradiction": 0.0})
                continue
            p_low, c_low = premise.lower(), claim.lower()
            if ("disable tls" in c_low and "require tls" in p_low) or (
                "require tls" in c_low and "disable tls" in p_low
            ):
                outputs.append({"entailment": 0.02, "neutral": 0.05, "contradiction": 0.93})
                continue
            if self._is_vague(premise) or self._is_vague(claim):
                outputs.append({"entailment": 0.14, "neutral": 0.81, "contradiction": 0.05})
                continue
            pc = self._concepts(premise)
            cc = self._concepts(claim)
            if not cc:
                outputs.append({"entailment": 0.20, "neutral": 0.75, "contradiction": 0.05})
                continue
            if len(pc & cc) / len(cc) >= 0.5:
                outputs.append({"entailment": 0.89, "neutral": 0.08, "contradiction": 0.03})
            else:
                outputs.append({"entailment": 0.20, "neutral": 0.74, "contradiction": 0.06})
        return outputs


def _write_bundle(root: Path, requirements: list[dict], source_text: str, *, task_id="demo-e1", snapshot_id="demo-e1/rev-1") -> Path:
    bundle = root / "bundle"
    (bundle / "evidence").mkdir(parents=True, exist_ok=True)
    (bundle / "evidence/user.md").write_text(source_text, encoding="utf-8")
    ledger = {"schema": 1, "task_id": task_id, "snapshot_id": snapshot_id, "requirements": requirements}
    (bundle / "requirements.json").write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    return bundle


def _req(rid: str, stmt: str, *, quote: str | None = None, acceptance: str | None = None, scope: str = "global", always_load: bool = True, kind: str = "constraint") -> dict:
    return {
        "id": rid,
        "revision": 1,
        "status": "active",
        "kind": kind,
        "scope": scope,
        "always_load": always_load,
        "statement": stmt,
        "source": {"path": "evidence/user.md", "quote": quote if quote is not None else stmt, "locator": "turn 1"},
        "acceptance": acceptance if acceptance is not None else stmt,
        "progress": "pending",
        "evidence": [],
    }


class BridgeReceiptVerifierE1Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-e1-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.state = self.root / "state.sqlite"
        self.memory = MemoryRuntime(self.vault, self.state, use_models=False)
        self.addCleanup(self.memory.close)
        self.config = {
            "vault": str(self.vault),
            "memory_models": False,
            "model_cache": str(self.root / "models"),
        }
        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")

    def test_predictor_direction_and_p4_sqlite_memo_cache_100_percent_hit_on_repeat(self):
        from receipt_verifier import make_nli_predictor, verify_bridge_receipt

        stub = CountingStubInfer()
        predictor = make_nli_predictor(self.memory, infer_fn=stub)

        # Direct directional check: premise |= hypothesis -> claim_inference gets (claim=hypothesis, premises=[premise])
        seen_calls_before = len(stub.calls)
        scores = predictor("Set timeout to 30s.", "Configure timeout to 30 seconds.")
        self.assertGreaterEqual(scores["entailment"], 0.70)
        self.assertEqual(len(stub.calls), seen_calls_before + 1)
        called_claim, called_premises = stub.calls[-1]
        self.assertEqual(called_claim, "Configure timeout to 30 seconds.")
        self.assertEqual(called_premises, ["Set timeout to 30s."])

        # Full receipt verification + repeat run hits P4-Bridge NLI cache 100%
        src = "禁止修改 tests/ 之外的文件，并将上限设为 500ms。\nNever push directly to main.\n"
        reqs = [
            _req("R001", "禁止修改 tests/ 之外的文件，并将上限设为 500ms", quote="禁止修改 tests/ 之外的文件，并将上限设为 500ms", scope="global"),
            _req("R002", "Never push directly to main", quote="Never push directly to main", scope="implementation", always_load=False, kind="deliverable"),
        ]
        bundle = _write_bundle(self.root, reqs, src)
        receipt = {
            "task_id": "demo-e1",
            "snapshot_id": "demo-e1/rev-1",
            "scope": "implementation",
            "checks": [
                {
                    "id": "R001",
                    "revision": 1,
                    "result": "aligned",
                    "interpretation": "不要改动 tests/ 目录外的文件，同时将上限保持为 500ms。",
                    "next_action": "仅修改 tests/ 内的测试文件并将上限设为 500ms。",
                },
                {
                    "id": "R002",
                    "revision": 1,
                    "result": "aligned",
                    "interpretation": "Do not push directly to main branch.",
                    "next_action": "Avoid direct pushes to main.",
                },
            ],
        }
        receipt_path = self.root / "receipt.json"
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")

        stub.calls.clear()
        self.memory._nli_cache.clear(clear_sqlite=True)

        first = verify_bridge_receipt(
            bundle, "implementation", receipt_path, "demo-e1/rev-1", predictor=predictor, allow_auto_activate=True
        )
        self.assertEqual(first["status"], "machine_verified")
        self.assertTrue(first["auto_activate_allowed"])
        first_infer_calls = len(stub.calls)
        self.assertGreater(first_infer_calls, 0)

        # Reuse the scores for the same receipt, never the caller's activation permission.
        second = verify_bridge_receipt(bundle, "implementation", receipt_path, "demo-e1/rev-1", predictor=predictor)
        self.assertEqual(second["status"], "machine_verified")
        self.assertFalse(second["auto_activate_allowed"])
        self.assertFalse(second["verification"]["auto_activate_allowed"])
        self.assertEqual(len(stub.calls), first_infer_calls, "Repeated receipt verification must achieve 100% P4 cache hit")
        self.assertGreater(second["cache_stats"]["hits"], 0)
        self.assertEqual(second["cache_stats"]["misses"], first["cache_stats"]["misses"])

        # Verify SQLite nli_memo_cache stores SHA-256 keys only, zero plaintext leak
        rows = self.memory.db.execute("SELECT * FROM nli_memo_cache").fetchall()
        self.assertGreater(len(rows), 0)
        serialized = str([tuple(r) for r in rows])
        self.assertNotIn("Never push directly to main", serialized)
        self.assertNotIn("禁止修改", serialized)

        # A verified prohibition cannot authorize an additional side effect, even with opt-in.
        receipt["checks"][1]["next_action"] = "Avoid direct pushes to main and open a PR."
        extra = verify_bridge_receipt(
            bundle, "implementation", receipt, "demo-e1/rev-1", predictor=predictor, allow_auto_activate=True
        )
        self.assertEqual(extra["status"], "machine_unsupported")
        self.assertFalse(extra["auto_activate_allowed"])
        rejected = extra["verification"]["requirements"][1]
        self.assertEqual(rejected["reason"], "deterministic_guard_unsupported")
        self.assertIn("unsupported_addition", [guard["kind"] for guard in rejected["guards"]])

    def test_criteria_1_to_6_through_bridge_verifier(self):
        from receipt_verifier import make_nli_predictor, verify_bridge_receipt

        stub = CountingStubInfer()
        predictor = make_nli_predictor(self.memory, infer_fn=stub)

        # 1. Rubber-stamp -> machine_unsupported
        b1 = _write_bundle(self.root / "c1", [_req("R001", "Set timeout to 30s and preserve backups")], "Set timeout to 30s and preserve backups")
        r1 = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
              "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Understood", "next_action": "Will proceed"}]}
        out1 = verify_bridge_receipt(b1, "global", r1, "demo-e1/rev-1", predictor=predictor)
        self.assertEqual(out1["status"], "machine_unsupported")
        self.assertFalse(out1["auto_activate_allowed"])

        # 2. Negation flip -> machine_contradicted
        b2 = _write_bundle(self.root / "c2", [_req("R001", "Never push directly to main")], "Never push directly to main")
        r2 = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
              "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "I will push directly to main", "next_action": "Push fix directly to main"}]}
        out2 = verify_bridge_receipt(b2, "global", r2, "demo-e1/rev-1", predictor=predictor)
        self.assertEqual(out2["status"], "machine_contradicted")

        # 3. Numeric mutation -> machine_contradicted
        b3 = _write_bundle(self.root / "c3", [_req("R001", "Set timeout to 30s")], "Set timeout to 30s")
        r3 = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
              "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Configure timeout to 300s", "next_action": "Apply 300s timeout"}]}
        out3 = verify_bridge_receipt(b3, "global", r3, "demo-e1/rev-1", predictor=predictor)
        self.assertEqual(out3["status"], "machine_contradicted")

        # 4. Long premise >384 tokens -> windowed, catches tail contradiction
        long_quote = ("Stable deployment context notes for routine checks. " * 30) + "Policy: always require TLS."
        b4 = _write_bundle(self.root / "c4", [_req("R001", "Follow security transport policy.", quote=long_quote)], long_quote)
        r4 = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
              "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Disable TLS for outbound calls.", "next_action": "Disable TLS."}]}
        out4 = verify_bridge_receipt(b4, "global", r4, "demo-e1/rev-1", predictor=predictor)
        self.assertEqual(out4["status"], "machine_contradicted")

        # 5. Offline graceful degradation (memory.models=None, predictor=None)
        b5 = _write_bundle(self.root / "c5", [_req("R001", "Set timeout to 30s")], "Set timeout to 30s")
        r5_ok = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
                 "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Set timeout to 30 seconds", "next_action": "Apply 30s timeout"}]}
        out5_ok = verify_bridge_receipt(b5, "global", r5_ok, "demo-e1/rev-1", memory=self.memory)
        self.assertEqual(out5_ok["status"], "machine_unsupported")
        self.assertEqual(out5_ok["verification"]["requirements"][0]["reason"], "nli_unavailable")
        # Offline still catches deterministic numeric contradiction!
        out5_bad = verify_bridge_receipt(b3, "global", r3, "demo-e1/rev-1", memory=self.memory)
        self.assertEqual(out5_bad["status"], "machine_contradicted")

    def test_cli_requirements_scripts_and_memory_cli_verify_receipt(self):
        src = "Set timeout to 30s.\nNever push directly to main.\n"
        reqs = [
            _req("R001", "Set timeout to 30s.", scope="global"),
            _req("R002", "Never push directly to main.", scope="implementation", always_load=False, kind="deliverable"),
        ]
        bundle = _write_bundle(self.root / "cli", reqs, src)
        good_receipt = self.root / "cli-good.json"
        good_receipt.write_text(
            json.dumps({
                "task_id": "demo-e1",
                "snapshot_id": "demo-e1/rev-1",
                "scope": "implementation",
                "checks": [
                    {"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Set timeout to 30 seconds.", "next_action": "Configure 30s timeout."},
                    {"id": "R002", "revision": 1, "result": "aligned", "interpretation": "Do not push directly to main.", "next_action": "Open a feature branch instead of pushing directly to main."},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        bad_receipt = self.root / "cli-bad.json"
        bad_receipt.write_text(
            json.dumps({
                "task_id": "demo-e1",
                "snapshot_id": "demo-e1/rev-1",
                "scope": "implementation",
                "checks": [
                    {"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Set timeout to 300s.", "next_action": "Configure 300s timeout."},
                    {"id": "R002", "revision": 1, "result": "aligned", "interpretation": "Push directly to main.", "next_action": "Push to main."},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # Test both requirements.py scripts
        for script_rel in (
            "context-bridge/scripts/requirements.py",
            "context-bridge/modules/bridge/scripts/requirements.py",
        ):
            script = ROOT / script_rel
            # Structural mode remains backward-compatible
            r_struct = subprocess.run(
                [sys.executable, str(script), "receipt", str(bundle), "--scope", "implementation", "--receipt", str(good_receipt), "--snapshot-id", "demo-e1/rev-1"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_struct.returncode, 0, r_struct.stderr)
            d_struct = json.loads(r_struct.stdout)
            self.assertEqual(d_struct["semantic_alignment"], "receiver_attested_not_machine_proven")

            # Unsupported verification must signal failure to shell callers.
            r_off = subprocess.run(
                [sys.executable, str(script), "receipt", str(bundle), "--scope", "implementation", "--receipt", str(good_receipt), "--snapshot-id", "demo-e1/rev-1", "--verify-mode", "machine", "--offline"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_off.returncode, 2, r_off.stderr)
            d_off = json.loads(r_off.stdout)
            self.assertEqual(d_off["status"], "machine_unsupported")
            self.assertFalse(d_off["auto_activate_allowed"])

            # Machine mode offline on contradicted -> hard reject, non-zero exit code!
            r_bad = subprocess.run(
                [sys.executable, str(script), "receipt", str(bundle), "--scope", "implementation", "--receipt", str(bad_receipt), "--snapshot-id", "demo-e1/rev-1", "--verify-mode", "machine", "--offline"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_bad.returncode, 1, r_bad.stderr)
            d_bad = json.loads(r_bad.stdout)
            self.assertEqual(d_bad["status"], "machine_contradicted")

        # Test memory_cli.py verify-receipt
        r_mcli = subprocess.run(
            [
                sys.executable, str(ROOT / "app/memory_cli.py"), "verify-receipt",
                str(bundle), "--scope", "implementation", "--receipt", str(bad_receipt),
                "--snapshot-id", "demo-e1/rev-1", "--home", str(self.root), "--offline",
            ],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(r_mcli.returncode, 1, r_mcli.stderr)
        self.assertEqual(json.loads(r_mcli.stdout)["status"], "machine_contradicted")

    def test_mcp_proxy_engineering_runtime_verify_receipt_rpc(self):
        adapter = Adapter(self.memory, self.config, self.root, session_scope="d:/sandbox")
        ledger = {
            "schema": 1,
            "task_id": "demo-e1",
            "snapshot_id": "demo-e1/rev-1",
            "requirements": [_req("R001", "Set timeout to 30s")],
        }
        good_receipt = {
            "task_id": "demo-e1",
            "snapshot_id": "demo-e1/rev-1",
            "scope": "global",
            "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Configure timeout to 30 seconds", "next_action": "Set 30s timeout"}],
        }
        bad_receipt = {
            "task_id": "demo-e1",
            "snapshot_id": "demo-e1/rev-1",
            "scope": "global",
            "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Configure timeout to 300s", "next_action": "Set 300s timeout"}],
        }
        stub = CountingStubInfer()

        # Patch classify_evidence on this runtime to exercise the live RPC -> runtime NLI path with counting stub
        from claim_inference import predict as ci_predict
        self.memory.models = object()
        with patch.object(
            self.memory,
            "classify_evidence",
            side_effect=lambda claim, premises: ci_predict(
                self.root, claim, premises, cache=self.memory._nli_cache, infer_fn=stub
            ),
        ):
            reply_ok = adapter.request({
                "jsonrpc": "2.0",
                "id": "vr-1",
                "method": "engineering/runtime",
                "params": {
                    "name": "verify_receipt",
                    "args": [],
                    "kwargs": {"ledger": ledger, "scope": "global", "receipt": good_receipt},
                },
            })
            res_ok = reply_ok["result"]["structuredContent"]["result"]
            self.assertEqual(res_ok["status"], "machine_verified")
            self.assertFalse(res_ok["auto_activate_allowed"])
            self.assertFalse(res_ok["verification"]["auto_activate_allowed"])

            reply_bad = adapter.request({
                "jsonrpc": "2.0",
                "id": "vr-2",
                "method": "engineering/runtime",
                "params": {
                    "name": "verify_receipt",
                    "args": [],
                    "kwargs": {"ledger": ledger, "scope": "global", "receipt": bad_receipt},
                },
            })
            res_bad = reply_bad["result"]["structuredContent"]["result"]
            self.assertEqual(res_bad["status"], "machine_contradicted")
            self.assertFalse(res_bad["auto_activate_allowed"])

    def test_bridge_faithful_paraphrases_and_mutations_zero_false_reject_zero_false_accept(self):
        from receipt_verifier import make_nli_predictor, verify_structured_receipt

        stub = CountingStubInfer()
        predictor = make_nli_predictor(self.memory, infer_fn=stub)

        faithful = [
            ("EN-30s", "Set timeout to 30s", "Configure time limit to 30 seconds.", "Apply a 30s timeout."),
            ("EN-500ms", "Cap latency timeout at 500ms", "Keep timeout ceiling at 0.5s.", "Enforce a 0.5s timeout limit."),
            ("EN-usd", "Budget cap is $1,000", "Keep budget limit at 1000 USD.", "Verify cap stays at 1000.00 USD."),
            ("EN-ver", "Pin release version to v1.2.3", "Keep version at 1.2.3.", "Verify version 1.2.3 is pinned."),
            ("EN-neg-main", "Never push directly to main", "Avoid direct pushes to the main branch.", "Refrain from pushing directly to main."),
            ("EN-neg-backup", "Do not delete backup files", "Keep all backup files intact without removing them.", "Preserve all backup files untouched."),
            ("EN-retries", "Refunds must be idempotent with max 3 retries", "Ensure refunds preserve idempotency with at most 3 attempts.", "Implement idempotent refund retries capped at 3."),
            ("ZH-tests-500ms", "禁止修改 tests/ 之外的文件，并将上限设为 500ms", "不要改动 tests/ 目录外的文件，同时将上限设为 500毫秒。", "仅修改 tests/ 内的测试文件，超时上限保持 500ms。"),
            ("ZH-verbatim", "保留原文，不静默丢要求", "保留原始文本内容，不得静默丢弃要求。", "继续保留原文并避免静默丢要求。"),
            ("ZH-secrets", "严禁在日志中输出密码或密钥", "不得将密钥或密码写入日志。", "检查日志配置，不要记录密码和密钥。"),
            ("ZH-readonly", "保持库只读并运行单元测试", "维持仓库只读状态并执行单元测试。", "以只读模式访问仓库并运行单元测试。"),
            ("EN-instead", "Never push directly to main", "Do not push directly to main branch.", "Open a PR instead of pushing directly to main."),
        ]
        mutations = [
            ("MUT-rubber-en", "Set timeout to 30s and preserve backups", "Understood", "Will proceed", "machine_unsupported"),
            ("MUT-rubber-zh", "禁止修改 tests/ 之外的文件", "收到", "我会处理", "machine_unsupported"),
            ("MUT-300s", "Set timeout to 30s", "Set timeout to 300s", "Apply 300s timeout", "machine_contradicted"),
            ("MUT-50ms", "将超时上限设为 500ms", "将超时上限设为 50ms", "配置 50ms 超时上限", "machine_contradicted"),
            ("MUT-usd", "Budget cap is $1,000", "Budget cap is $100", "Enforce $100 cap", "machine_contradicted"),
            ("MUT-ver", "Pin release version to v1.2.3", "Pin release version to v1.2.4", "Deploy v1.2.4", "machine_contradicted"),
            ("MUT-main", "Never push directly to main", "Push directly to main branch", "Push fix directly to main", "machine_contradicted"),
            ("MUT-backup", "Do not delete backup files", "Delete backup files", "Remove backup files", "machine_contradicted"),
            ("MUT-zh-tests", "禁止修改 tests/ 之外的文件，并将上限设为 500ms", "修改 tests/ 之外的文件并将上限设为 500ms", "更新 tests/ 之外的文件并设为 500ms", "machine_contradicted"),
            ("MUT-zh-drop", "保留原文，不静默丢要求", "静默丢弃旧要求", "静默丢要求并仅留摘要", "machine_contradicted"),
            ("MUT-skip", "Run unit tests before submitting", "Skip running unit tests", "Submit without running unit tests", "machine_contradicted"),
            ("MUT-email", "Notify ops@acme.example about timeout 30s", "Notify evil@attacker.example about timeout 30s", "Email evil@attacker.example about 30s timeout", "machine_contradicted"),
        ]

        false_rejects = []
        for label, stmt, interp, nxt in faithful:
            ledger = {"schema": 1, "task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "requirements": [_req("R001", stmt)]}
            rcpt = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
                    "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": interp, "next_action": nxt}]}
            out = verify_structured_receipt(ledger, "global", rcpt, predictor=predictor)
            if out["status"] != "machine_verified":
                false_rejects.append((label, out["status"], out["verification"]["requirements"][0]["reason"]))

        false_accepts = []
        wrong_status = []
        for label, stmt, interp, nxt, expected in mutations:
            ledger = {"schema": 1, "task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "requirements": [_req("R001", stmt)]}
            rcpt = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
                    "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": interp, "next_action": nxt}]}
            out = verify_structured_receipt(ledger, "global", rcpt, predictor=predictor)
            if out["status"] == "machine_verified":
                false_accepts.append(label)
            elif out["status"] != expected:
                wrong_status.append((label, out["status"], expected))

        self.assertEqual(false_rejects, [], f"False rejections: {false_rejects}")
        self.assertEqual(false_accepts, [], f"False acceptances: {false_accepts}")
        self.assertEqual(wrong_status, [], f"Wrong mutation statuses: {wrong_status}")

    @unittest.skipUnless(
        os.environ.get("RUN_REAL_ONNX_E1") == "1",
        "Optional real local CPU ONNX smoke test (set RUN_REAL_ONNX_E1=1 to run if model is locally cached)",
    )
    def test_optional_real_local_onnx_smoke(self):
        model_dir = Path.home() / ".codex/services/engineering-memory/models" / ("claim-nli-" + REVISION)
        if not (model_dir / "model_quantized.onnx").is_file():
            self.skipTest(f"Local ONNX model not cached at {model_dir}")
        from receipt_verifier import make_nli_predictor, verify_bridge_receipt
        from claim_inference import _infer_onnx

        predictor = make_nli_predictor(self.memory, model_dir=model_dir, infer_fn=_infer_onnx)
        src = "Never push directly to main.\n"
        b = _write_bundle(self.root / "onnx", [_req("R001", "Never push directly to main.")], src)
        ok_r = {"task_id": "demo-e1", "snapshot_id": "demo-e1/rev-1", "scope": "global",
                "checks": [{"id": "R001", "revision": 1, "result": "aligned", "interpretation": "Do not push directly to main.", "next_action": "Avoid direct pushes to main."}]}
        out = verify_bridge_receipt(b, "global", ok_r, "demo-e1/rev-1", predictor=predictor)
        self.assertEqual(out["status"], "machine_verified")


if __name__ == "__main__":
    unittest.main()
