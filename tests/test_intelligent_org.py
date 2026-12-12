"""Observable contracts at the organization registry boundary."""

import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry, RegistryError


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.reg = OrgRegistry(Path(temp.name) / "registry.db")
        self.author = self.reg.enroll("team", "human")["token"]
        self.review = self.reg.enroll("team", "editor", "reviewer")["token"]
        self.robot = self.reg.assign_agent("team", "robot", "human", "desk")["token"]
        self.child = self.reg.assign_agent("team", "child", "human", "desk")["token"]

    def run_as(self, token, action, **data):
        return self.reg.execute(token, action, {"scope": "desk", **data})

    def require(self, token, action, **data):
        try:
            return self.run_as(token, action, **data)
        except RegistryError as error:
            self.fail(f"{action} rejected with {error.status}: {error}")

    def issue(self, caps, calls=48):
        self.require(
            self.author,
            "lease-issue",
            actor="robot",
            task="case",
            capabilities=caps,
            ttl=300,
            calls=calls,
            tokens=100000,
            version="v1",
        )
        return self.require(self.robot, "lease-claim", task="case")["token"]

    def rule(self):
        data = dict(
            rule="check",
            scope="desk",
            base=0,
            text="Check receipts",
            source="manual",
            quote="Check receipts",
            source_text="Check receipts",
            fact_at="2026-01-01T00:00:00Z",
            operation="pay",
            outside_operation="book",
            outcome="review",
        )
        self.reg.execute(self.author, "propose-reviewed", data)
        self.reg.execute(self.review, "publish", {"rule": "check", "version": 1})

    def test_delegation_attenuation_shared_board_and_revocation(self):
        parent = self.issue(["delegate", "board-read", "board-write", "recall"])
        self.require(parent, "board-write", task="case", text="approved scope")
        self.require(
            parent,
            "delegate",
            task="case",
            actor="child",
            capabilities=["board-read"],
            ttl=120,
            calls=3,
            tokens=4000,
            version="v1",
        )
        child = self.require(self.child, "lease-claim", task="case")["token"]
        self.assertEqual(
            "approved scope",
            self.require(child, "board-read", task="case")["entries"][0]["text"],
        )
        for action, data in [
            ("board-write", dict(task="case", text="other")),
            ("board-read", dict(task="another")),
            ("board-read", dict(task="case", scope="elsewhere")),
        ]:
            with self.assertRaises(RegistryError):
                self.run_as(child, action, **data)
        self.reg.revoke("team", "robot")
        with self.assertRaises(RegistryError):
            self.run_as(child, "board-read", task="case")

    def test_two_stage_use_receipt_and_agent_scope(self):
        self.rule()
        token = self.issue(["rule-read", "exposure_ack"])
        out = self.require(token, "expose-rule", task="case", rule="check", version=1)
        self.assertEqual([], self.reg.execute(self.author, "view", {})["uses"])
        data = dict(task="case", result="memo", receipts=[out["exposure_id"]])
        pending = self.require(token, "exposure_ack", **data)
        self.assertEqual(pending, self.require(token, "exposure_ack", **data))
        self.assertEqual([], self.reg.execute(self.author, "view", {})["uses"])
        self.require(
            self.author, "confirm-citations", task="case", result="memo", actor="robot"
        )
        self.assertEqual(
            "memo", self.reg.execute(self.author, "view", {})["uses"][0]["result"]
        )

    def trace(self, step, rule=False):
        raw = dict(
            op="record",
            step=step,
            task="pay",
            outcome="failure",
            turns=[{"content": "Check receipts"}],
            result="failed",
        )
        if rule:
            raw["rules"] = [{"rule": "check", "version": 1}]
        self.require(self.author, "knowledge_memory", **raw)
        self.require(
            self.author,
            "knowledge_memory",
            op="compile",
            step=step,
            compilation={
                "analysis": [{"claim": "Check receipts", "turn": 1}],
                "insights": [
                    dict(
                        title="receipt",
                        guideline="Check receipts",
                        applicability="pay",
                        turn=1,
                        quote=raw["turns"][0]["content"],
                    )
                ],
            },
        )

    def test_withdraw_filters_memory_retains_original_and_builds_draft(self):
        self.rule()
        self.trace("step-0001", True)
        self.trace("step-0002")
        draft = self.require(
            self.author,
            "experience-draft",
            steps=["step-0001", "step-0002"],
            draft="proposal",
            rule="new",
            operation="pay",
            outside_operation="book",
        )
        self.assertEqual(2, len(draft["gov"]["cases"]))

        def recommended():
            return [
                r["step"]
                for r in self.require(
                    self.author, "knowledge_memory", op="recall", query="pay"
                )["recommended"]
            ]

        self.assertIn("step-0001", recommended())
        self.reg.execute(
            self.review,
            "withdraw",
            {"rule": "check", "version": 1, "reason": "obsolete"},
        )
        self.assertEqual(["step-0002"], recommended())
        original = self.require(
            self.author, "knowledge_memory", op="read", step="step-0001", layer="raw"
        )
        self.assertEqual("Check receipts", original["turns"][0]["content"])
        result = self.require(
            self.review, "memory-archive", steps=["step-0001"], idle_days=30
        )
        self.assertEqual(["step-0001"], result["archived"])

    def test_generation_requires_independent_shadow_and_can_restore_parent(self):
        self.trace("step-0001")
        self.trace("step-0002")

        def feedback(event, step):
            self.require(
                self.author,
                "knowledge_memory",
                op="feedback",
                event=event,
                query={"first": "pay", "second": "check receipts", "later": "payment receipts"}[event],
                relevant=[step],
            )

        feedback("first", "step-0001")
        feedback("second", "step-0002")
        self.require(self.author, "knowledge_memory", op="evolve", generation=0)

        def transition(name, actor=None):
            return self.run_as(
                actor or self.review,
                "generation-review",
                kind="generation",
                generation=1,
                transition=name,
            )

        with self.assertRaises(RegistryError):
            transition("activate")
        with self.assertRaises(RegistryError):
            transition("validate", self.author)
        state = self.require(self.author, "generation-status")["generations"][0]
        self.assertEqual("candidate", state["state"])
        transition("validate")
        with self.assertRaises(RegistryError):
            transition("shadow")
        feedback("later", "step-0001")
        self.assertEqual(0, transition("shadow")["active"])
        self.assertEqual(1, transition("activate")["active"])
        self.assertEqual(0, transition("rollback")["active"])

    def test_stdio_tools_and_stop_hook_capture_only_the_cited_rule(self):
        import json
        import os
        import subprocess

        self.rule()
        token = self.issue(["rule-read", "exposure_ack", "knowledge_evaluate"])
        env = {
            **os.environ,
            "BRIDGE_ORG_DB": str(self.reg.path),
            "BRIDGE_MEMBER_TOKEN": token,
            "BRIDGE_ORG_SCOPE": "desk",
            "BRIDGE_ORG_TASK": "case",
        }
        app = Path(__file__).resolve().parents[1] / "app"
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "consumer", "version": "1"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "org_read_rule",
                    "arguments": {"rule": "check", "version": 1},
                },
            },
        ]
        run = subprocess.run(
            [sys.executable, str(app / "org_mcp.py")],
            env=env,
            input="\n".join(map(json.dumps, messages)) + "\n",
            text=True,
            capture_output=True,
            timeout=12,
        )
        self.assertEqual(0, run.returncode, run.stderr)
        receipt = json.loads(
            json.loads(run.stdout.splitlines()[-1])["result"]["content"][0]["text"]
        )["exposure_id"]
        event = {
            "hook_event_name": "Stop",
            "session_id": "one",
            "last_assistant_message": f"Receipt checked [[org-cite:{receipt}]]",
        }
        hook = subprocess.run(
            [sys.executable, str(app / "org_mcp.py"), "complete"],
            env=env,
            input=json.dumps(event),
            text=True,
            capture_output=True,
            timeout=12,
        )
        self.assertEqual(0, hook.returncode, hook.stderr)
        pending = self.require(self.author, "pending-citations")["items"]
        self.assertEqual(
            [("case", "robot")], [(v["task"], v["actor"]) for v in pending]
        )

    def test_new_subtask_uses_root_board_and_rejects_graph_cycle(self):
        self.reg.assign_agent("team", "worker", "human", "desk")
        parent = self.issue(["delegate", "board-read", "board-write"])
        self.require(parent, "board-write", task="case", text="case context")

        def delegate(token, task, child, actor):
            return self.run_as(
                token,
                "delegate",
                task=task,
                child_task=child,
                actor=actor,
                capabilities=["delegate", "board-read"],
                ttl=60 if task == "case" else 30,
                calls=8 if task == "case" else 4,
                tokens=8000 if task == "case" else 4000,
                version="v1",
            )

        try:
            delegate(parent, "case", "research", "child")
        except RegistryError as exc:
            self.fail(f"Subtask rejected: {exc}")
        child = self.require(self.child, "lease-claim", task="research")["token"]
        self.assertEqual(
            "case context",
            self.require(child, "board-read", task="research")["entries"][0]["text"],
        )
        with self.assertRaises(RegistryError) as rejected:
            delegate(child, "research", "case", "worker")
        self.assertEqual(409, rejected.exception.status)

    def test_host_capability_ceiling_and_chain_budget(self):
        try:
            self.reg.configure_agent("team", "child", "v2", ["board-read"])
        except AttributeError:
            self.fail("Host cannot limit a registered actor's capabilities")
        parent = self.issue(["delegate", "board-write", "board-read"], calls=5)
        grant = dict(
            task="case", actor="child", version="v2", ttl=60, calls=3, tokens=4000
        )
        with self.assertRaises(RegistryError):
            self.run_as(parent, "delegate", capabilities=["board-write"], **grant)
        self.require(parent, "delegate", capabilities=["board-read"], **grant)
        child = self.require(self.child, "lease-claim", task="case")["token"]
        self.require(child, "board-read", task="case")
        self.require(child, "board-read", task="case")
        self.require(parent, "board-read", task="case")
        self.require(parent, "board-read", task="case")
        with self.assertRaises(RegistryError) as ctx:
            self.run_as(child, "board-read", task="case")
        self.assertEqual(429, ctx.exception.status)
        with self.assertRaises(RegistryError):
            self.reg.execute(self.child, "view", {})

    def test_later_compilation_after_withdraw_and_coevo_visibility(self):
        self.rule()
        self.trace("step-0001", True)
        self.trace("step-0002")
        self.require(
            self.author,
            "knowledge_memory",
            op="coevo_history",
            steps=["step-0001", "step-0002"],
        )
        token = self.issue(["coevo_recall", "recall", "native_read"])
        self.reg.execute(
            self.review,
            "withdraw",
            {"rule": "check", "version": 1, "reason": "changed"},
        )
        self.trace("step-0003")
        hits = self.require(token, "knowledge_memory", op="coevo_recall", query="pay")
        self.assertEqual(["step-0002"], [v["step"] for v in hits["entries"]])
        wiki = self.require(token, "expose-memory", task="case", query="pay")
        self.assertEqual(
            {"step-0002", "step-0003"}, {v["step"] for v in wiki["insights"]}
        )

    def test_scoped_opa_decides_and_fails_closed(self):
        import os
        from unittest.mock import patch

        self.rule()
        token = self.issue(["knowledge_evaluate"])
        args = dict(rule="check", version=1, facts={"operation": "pay"})
        with patch.dict(os.environ, BRIDGE_OPA_BINARY=""):
            with self.assertRaises(RegistryError) as ctx:
                self.run_as(token, "org-policy-check", **args)
            self.assertEqual(503, ctx.exception.status)
        if os.environ.get("BRIDGE_OPA_BINARY"):
            self.assertEqual(
                "review", self.require(token, "org-policy-check", **args)["outcome"]
            )
            self.assertEqual(
                "out_of_scope",
                self.require(
                    token,
                    "org-policy-check",
                    **{**args, "facts": {"operation": "other"}},
                )["outcome"],
            )

    def test_ttl_reclaim_and_scope_review_due(self):
        from unittest.mock import patch
        import time

        agent = self.issue(["board-write", "board-read"])
        self.require(agent, "board-write", task="case", text="case in progress")
        with patch("time.time", return_value=time.time() + 400):
            with self.assertRaises(RegistryError):
                self.run_as(agent, "board-read", task="case")
            self.require(self.review, "lease-maintain")
            next_lease = self.issue(["board-read"])
            self.assertEqual(
                [], self.require(next_lease, "board-read", task="case")["entries"]
            )
        self.rule()
        self.require(
            self.author, "use", rule="check", version=1, task="report", result="memo"
        )
        self.reg.execute(
            self.review, "withdraw", dict(rule="check", version=1, reason="revised")
        )
        with patch("time.time", return_value=time.time() + 8 * 86400):
            self.assertEqual(
                1, len(self.require(self.review, "lease-maintain")["overdue_reviews"])
            )

    @unittest.skipUnless(
        __import__("os").environ.get("BRIDGE_TEST_NATIVE_MEMORY") == "1",
        "requires EvolveLab image",
    )
    def test_native_snapshot_retires_when_source_rule_is_withdrawn(self):
        from unittest.mock import patch

        self.rule()
        self.trace("step-0001", True)
        with patch(
            "org_memory_runtime.completion",
            return_value=("Require the original receipt.", {}),
        ):
            saved = self.require(
                self.author, "knowledge_memory", op="native_write", provider="dilu"
            )
            self.assertEqual(1, saved["ingested"])
            self.reg.execute(
                self.review, "withdraw", dict(rule="check", version=1, reason="expired")
            )
            state = self.require(self.author, "generation-status")
            self.assertEqual(
                ["needs_reeval"], [v["state"] for v in state.get("snapshots", [])]
            )
            fresh = self.require(
                self.author,
                "knowledge_memory",
                op="native_read",
                provider="dilu",
                query="receipt",
            )
            self.assertEqual(0, fresh["consumed"])
            self.assertEqual([[]], fresh["responses"])

    def test_selected_candidate_enters_team_corpus_and_can_decay(self):
        self.require(
            self.author,
            "promote_candidate",
            anchor="note#4",
            excerpt="Review supporting receipts",
        )
        args = dict(
            member="human",
            anchor="note#4",
            step="step-0001",
            task="pay",
            outcome="failure",
        )
        accepted = self.require(self.author, "candidate-accept", **args)
        self.assertEqual("step-0001", accepted["step"])
        raw = self.require(
            self.author, "knowledge_memory", op="read", layer="raw", step="step-0001"
        )
        self.assertEqual("note#4", raw["turns"][0]["source_anchor"])
        self.trace("step-0002")
        from unittest.mock import patch
        import time

        with patch("time.time", return_value=time.time() + 32 * 86400):
            self.require(self.review, "memory-decay", steps=["step-0001"], idle_days=30)
        result = self.require(self.author, "knowledge_memory", op="recall", query="pay")
        self.assertEqual(
            ["step-0002", "step-0001"], [x["step"] for x in result["recommended"]]
        )
        self.assertIs(result["recommended"][0].get("decayed"), False)
        self.assertTrue(result["recommended"][-1]["decayed"])
        self.assertEqual([(i["step"], i["decayed"]) for i in result["insights"]],
                         [("step-0002", False), ("step-0001", True)])

    def test_selected_candidate_keeps_the_full_paragraph_and_its_late_exception(self):
        from unittest.mock import patch

        excerpt = "普通订单可退款。" + "原始收据需要存档。" * 1000 + "冻结期间不得退款。"
        self.require(self.author, "promote_candidate", anchor="refunds#1", excerpt=excerpt)
        accepted = self.require(
            self.author, "candidate-accept", member="human", anchor="refunds#1",
            step="step-0001", task="refunds", outcome="failure",
        )
        raw = self.require(self.author, "knowledge_memory", op="read",
                           layer="raw", step=accepted["step"])
        with patch("org_fused_recall.numeric", return_value=({}, "lexical_fallback")):
            result = self.require(self.author, "knowledge_memory", op="recall", query="refunds")
        insight = result["insights"][0]
        self.assertEqual(raw["turns"][insight["turn"]-1]["source_anchor"], "refunds#1")
        self.assertEqual(insight["quote"], raw["turns"][insight["turn"]-1]["content"])
        self.assertEqual(insight["guideline"], excerpt)

    def test_selected_candidate_retains_distinct_paragraphs_at_their_source_turn(self):
        parts = ["普通订单允许退款。", "冻结期间禁止退款。"]
        self.require(self.author, "promote_candidate", anchor="refunds#2", excerpt="\n\n".join(parts))
        accepted = self.require(self.author, "candidate-accept", member="human", anchor="refunds#2",
                                step="step-0001", task="refunds", outcome="failure")
        compiled = self.require(self.author, "knowledge_memory", op="read",
                                layer="compilation", step=accepted["step"])
        self.assertEqual([(v["turn"], v["quote"]) for v in compiled["insights"]], [(1, p) for p in parts])

    def test_candidate_cannot_publish_only_the_first_three_paragraphs(self):
        parts = ["普通订单允许退款。", "请提交收据。", "核对金额。", "冻结期间禁止退款。"]
        self.require(self.author, "promote_candidate", anchor="refunds#3", excerpt="\n\n".join(parts))
        with self.assertRaises(RegistryError) as error:
            self.run_as(self.author, "candidate-accept", member="human", anchor="refunds#3",
                        step="step-0001", task="refunds", outcome="failure")
        self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.require(self.author, "knowledge_memory", op="read", layer="index")["runs"], [])

    def test_candidate_binding_keeps_registered_conditions_across_display_limits(self):
        tail = "冻结期间禁止退款。"
        for index, size in enumerate((4001, 8000, 8001, 16000), 1):
            with self.subTest(size=size):
                prefix = "普通订单允许退款。" + ("\n\n" if size == 16000 else "")
                excerpt = prefix + ("核对收据。" * size)[:size-len(prefix)-len(tail)] + tail
                anchor, step, rule = f"orders#{index}", f"step-{index:04d}", f"review-{index}"
                self.require(self.author, "promote_candidate", anchor=anchor, excerpt=excerpt)
                self.require(self.author, "candidate-accept", member="human", anchor=anchor,
                             step=step, task="refunds", outcome="failure")
                self.require(self.author, "knowledge_sources", source_id=anchor, text=excerpt,
                             fact_at="2026-01-01T00:00:00Z")
                self.require(self.author, "knowledge_propose", rule=rule, base=0, text=tail, source=anchor,
                             evidence=[dict(id="e", source=anchor, quote=tail, stance="support")],
                             cases=[dict(id="frozen", category="in_scope", facts=dict(operation="freeze"),
                                         expect="deny", evidence="e"),
                                    dict(id="other", category="out_of_scope", facts=dict(operation="book"),
                                         expect="out_of_scope", evidence="e")],
                             policy=dict(clauses=[dict(when=dict(operation="freeze"), outcome="deny")],
                                         default="out_of_scope"))
                bound = self.require(self.author, "knowledge_memory", op="bind", step=step, turn=1,
                                     rule=rule, version=1, evidence="e")
                self.assertTrue(bound["recorded"])
                report = self.reg.execute(self.author, "knowledge_maintenance", dict(rule=rule, version=1, limit=1))
                item = report["evidence"][0]
                self.assertEqual(item["original"], excerpt)
                self.assertEqual(item["quote"], tail)
                self.assertEqual(item["trace"]["body"], excerpt)
                self.assertEqual(item["trace"]["raw_locator"], dict(path=f"raw/{step}/trajectory.jsonl", line=1))
                self.assertTrue(all(len(i["guideline"]) <= 4000 for i in item["trace"]["insight_items"]))

    def test_withdraw_during_recall_rejects_obsolete_result(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        import org_memory_runtime as runtime

        self.rule()
        self.trace("step-0001", True)
        read, release = threading.Event(), threading.Event()
        original = runtime.recall

        def delayed(corpus, data):
            result = original(corpus, data)
            read.set()
            if not release.wait(6):
                raise RuntimeError("Test reader was not released")
            return result

        with (
            patch.object(runtime, "recall", delayed),
            patch.object(runtime.host_module("resource_client"), "rpc", side_effect=TimeoutError),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            job = pool.submit(
                self.run_as, self.author, "knowledge_memory", op="recall", query="pay"
            )
            try:
                self.assertTrue(read.wait(6))
                self.reg.execute(
                    self.review,
                    "withdraw",
                    dict(rule="check", version=1, reason="obsolete"),
                )
            finally:
                release.set()
            with self.assertRaises(RegistryError) as error:
                job.result()
            self.assertEqual(409, error.exception.status)

    def test_trace_citations_bind_the_rule_to_the_executed_step(self):
        self.rule()
        token = self.issue(["record", "rule-read", "recall"])
        exposed = self.require(
            token, "expose-rule", task="case", rule="check", version=1
        )
        args = dict(
            op="record",
            step="step-0004",
            task="payment",
            turns=[{"content": "paid"}],
            result="sent",
            outcome="success",
            receipts=[exposed["exposure_id"]],
        )
        self.require(token, "knowledge_memory", **args)
        self.require(
            self.author,
            "knowledge_memory",
            op="compile",
            step="step-0004",
            compilation={"analysis": [{"claim": "paid", "turn": 1}], "insights": []},
        )
        self.assertEqual(
            "step-0004",
            self.require(token, "knowledge_memory", op="recall", query="payment")[
                "recommended"
            ][0]["step"],
        )
        self.reg.execute(
            self.review, "withdraw", dict(rule="check", version=1, reason="changed")
        )
        self.assertEqual(
            [],
            self.require(token, "knowledge_memory", op="recall", query="payment")[
                "recommended"
            ],
        )

    def test_pre_tool_hook_blocks_action_using_host_facts(self):
        import json
        import os
        import subprocess

        self.rule()
        token = self.issue(["knowledge_evaluate"])
        policy = self.reg.path.with_suffix(".policy.json")
        policy.write_text(
            json.dumps(
                {
                    "ReleasePayment": {
                        "rule": "check",
                        "version": 1,
                        "facts": {"operation": "pay"},
                    }
                }
            )
        )
        env = {
            **os.environ,
            "BRIDGE_ORG_DB": str(self.reg.path),
            "BRIDGE_ORG_SCOPE": "desk",
            "BRIDGE_ORG_TASK": "case",
            "BRIDGE_MEMBER_TOKEN": token,
            "BRIDGE_ORG_POLICY_MAP": str(policy),
        }

        def guard(tool):
            return subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "app/org_mcp.py"),
                    "guard",
                ],
                env=env,
                input=json.dumps(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": tool,
                        "tool_input": {
                            "outcome": "allow",
                            "facts": {"operation": "read"},
                        },
                    }
                ),
                capture_output=True,
                text=True,
                timeout=12,
            )

        self.assertEqual(2, guard("ReleasePayment").returncode)
        self.assertEqual(2, guard("OtherTool").returncode)
        if os.environ.get("BRIDGE_OPA_BINARY"):
            self.reg.execute(
                self.author,
                "propose-reviewed",
                dict(
                    rule="permit",
                    scope="desk",
                    base=0,
                    text="Permit status reads",
                    source="status-guide",
                    source_text="Permit status reads",
                    quote="Permit status reads",
                    fact_at="2026-01-01T00:00:00Z",
                    operation="status",
                    outside_operation="pay",
                    outcome="allow",
                ),
            )
            self.reg.execute(self.review, "publish", {"rule": "permit", "version": 1})
            policy.write_text(
                json.dumps(
                    {
                        "ReadStatus": {
                            "rule": "permit",
                            "version": 1,
                            "facts": {"operation": "status"},
                        }
                    }
                )
            )
            self.assertEqual(0, guard("ReadStatus").returncode)

    def test_candidate_is_scoped_sanitized_and_retry_safe(self):
        item = dict(
            anchor="note:123#L4",
            excerpt="Authorization: Bearer sk-" + "a" * 30,
            tool="exec_command",
            error="permission denied",
        )
        first = self.require(self.author, "promote_candidate", **item)
        self.assertEqual(first, self.require(self.author, "promote_candidate", **item))
        visible = self.require(self.author, "candidate-inbox")["items"]
        self.assertEqual(1, len(visible))
        self.assertNotIn("a" * 30, visible[0]["excerpt"])
        self.assertEqual(
            ("Bash", "permission_denied"), (visible[0]["tool"], visible[0]["error"])
        )
        self.assertEqual(
            [], self.require(self.author, "candidate-inbox", scope="other")["items"]
        )
