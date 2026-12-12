import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry, RegistryError


class MemoryConvergence(unittest.TestCase):
    def test_dirty_native_bank_and_graph_payload_expire_but_reward_and_feedback_remain(
        self,
    ):
        import json, time
        from org_memory_freshness import mark, publish_record, collect, QUIET_SECONDS
        from org_memory_runtime import Corpus

        self.task("step-0001")
        self.call("feedback", event="e", query="invoice", relevant=["step-0001"])
        with self.reg.transaction() as db:
            for kind, body in (
                ("native_bank_ledger", {"snapshot": "stored derived material"}),
                ("coevo_state", {"graph": {"nodes": {"step-0001": {"q": 0.8}}}}),
                (
                    "coevo_close",
                    {
                        "input": {
                            "op": "coevo_finish",
                            "event": "closed",
                            "step": "step-0001",
                            "reward": 0.8,
                            "success": True,
                        }
                    },
                ),
            ):
                publish_record(db, ("team", "ops", kind, "1", json.dumps(body)))
            now = time.time()
            mark(db, ("team", "ops"), {"step-0001"}, "source revision", now)
            c = Corpus(db, "team", "ops")
            self.assertEqual(
                (c.all("coevo_state"), c.all("native_bank_ledger")), ([], [])
            )
            self.assertEqual(collect(db, now + QUIET_SECONDS - 1)["deleted"], 0)
            self.assertEqual(collect(db, now + QUIET_SECONDS + 1)["deleted"], 3)
            self.assertEqual(c.get("task_audit", "1")["reward"], 0.8)
            self.assertEqual(c.get("feedback", "e")["relevant"], ["step-0001"])
            self.assertEqual(c.get("raw", "step-0001")["outcome"], "failure")

    def test_irrelevant_semantic_shortlist_produces_no_recommendation(self):
        self.task("step-0001")
        self.compile("step-0001")
        from unittest.mock import Mock

        broker = Mock()
        broker.rpc.return_value = {
            "result": {
                "structuredContent": {"result": {"dense": [0.05], "reranker": [-8.0]}}
            }
        }
        with patch("org_fused_recall.host_module", return_value=broker):
            self.assertEqual(self.call("recall", query="botany")["recommended"], [])

    def test_compile_a_terminal_task_without_a_model_uses_exact_result_or_abstains(
        self,
    ):
        import os

        with patch.dict(
            os.environ, {"BRIDGE_MEMORY_MODEL_URL": "", "BRIDGE_MEMORY_MODEL": ""}
        ):
            for i, result in enumerate(
                (
                    "Amount missing from invoice.",
                    "This was probably a network problem.",
                ),
                1,
            ):
                step = f"step-{i:04d}"
                self.call(
                    "record",
                    step=step,
                    task="Invoice",
                    outcome="failure",
                    result=result,
                    turns=[{"role": "tool", "content": "Amount missing from invoice."}],
                )
                compiled = self.call("compile", step=step)
                self.assertEqual(
                    [x["quote"] for x in compiled["insights"]],
                    ["Amount missing from invoice."] if i == 1 else [],
                )

    def test_native_feedback_and_graph_credit_can_improve_a_held_out_ranking(self):
        import json

        for step in ("step-0001", "step-0002"):
            self.task(step)
            self.compile(step)
        for i, query in enumerate(
            (
                "invoice missing",
                "invoice amount",
                "invoice reporting",
                "invoice payment",
            )
        ):
            self.call("feedback", event=f"e{i}", query=query, relevant=["step-0002"])
        with self.reg.transaction() as db:
            native = {
                "evaluation_events": ["e0", "e1"],
                "finalists": [
                    {
                        "quality": 1,
                        "tokens": 20,
                        "elapsed": 1,
                        "details": [
                            {"event": "e0", "resolved": ["step-0002"]},
                            {"event": "e1", "resolved": ["step-0002"]},
                        ],
                    }
                ],
            }
            graph = {
                "graph": {"nodes": {"step-0001": {"q": 0.0}, "step-0002": {"q": 0.9}}}
            }
            for kind, doc in (("native_generation", native), ("coevo_state", graph)):
                db.execute(
                    "INSERT INTO kn_memory_records VALUES('team','ops',?,'1',?)",
                    (kind, json.dumps(doc)),
                )
        with patch("org_fused_recall.numeric", return_value=({}, "lexical_fallback")):
            before = self.call("recall", query="invoice payment", limit=1)
            self.assertEqual(before["recommended"][0]["step"], "step-0001")
            promoted = self.call("evolve", seed=3, generation=0)["fusion"]
            self.assertTrue(promoted["promoted"])
            self.assertGreater(promoted["challenger"], promoted["baseline"])
            self.assertTrue(promoted["native_examples"])
            self.assertEqual(promoted["graph_utilities"]["step-0002"], 0.9)
            proposed = self.call("recall", query="invoice payment", limit=1)
            self.assertEqual(proposed["policy_generation"], 0)
            self.assertEqual(proposed["recommended"][0]["step"], "step-0001")

            def review(transition):
                return self.reg.execute(self.reviewer, "generation-review", dict(
                    scope="ops", kind="generation", generation=1, transition=transition))

            review("validate")
            self.call("feedback", event="after", query="invoice routing", relevant=["step-0002"])
            self.assertEqual(review("shadow")["active"], 0)
            self.assertEqual(review("activate")["active"], 1)
            self.assertEqual(
                self.call("recall", query="invoice payment", limit=1)["recommended"][0][
                    "step"
                ],
                "step-0002",
            )

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reg = OrgRegistry(Path(folder.name) / "org.db")
        self.reg.enable_rehearsal_scope(
            "team", "ops", reason="isolated test of rule withdrawal"
        )
        self.writer = self.reg.enroll("team", "author")["token"]
        self.reviewer = self.reg.enroll("team", "reviewer", "reviewer")["token"]

    def call(self, op, **data):
        return self.reg.execute(
            self.writer, "knowledge_memory", dict(op=op, scope="ops", **data)
        )

    def task(self, step, **extras):
        return self.call(
            "record",
            step=step,
            task="invoice matching",
            outcome="failure",
            turns=[
                {
                    "role": "tool",
                    "content": "The invoice amount is missing.\n\nRetry only after receiving the original.",
                }
            ],
            result="Original invoice missing.",
            **extras,
        )

    def test_organization_and_personal_model_use_share_a_hard_limit(self):
        import json
        import os
        import sqlite3
        import io
        from org_memory_runtime import completion

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "config.json").write_text(
                json.dumps(
                    dict(
                        max_calls_per_hour=2,
                        max_calls_per_day=4,
                        max_tokens_per_day=20000,
                        reserve_tokens_per_call=80,
                    )
                ),
                encoding="utf-8",
            )
            with closing(sqlite3.connect(home / "state.sqlite")) as db, db:
                import time

                db.execute(
                    "CREATE TABLE calls(id INTEGER PRIMARY KEY,started REAL,tokens INTEGER)"
                )
                db.execute(
                    "INSERT INTO calls(started,tokens) VALUES(?,?)", (time.time(), 300)
                )
            response = {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }
            with (
                patch.dict(
                    os.environ,
                    {
                        "ENGINEERING_MEMORY_HOME": directory,
                        "BRIDGE_MEMORY_MODEL_URL": "http://example.invalid",
                        "BRIDGE_MEMORY_MODEL": "test",
                    },
                ),
                patch(
                    "urllib.request.urlopen",
                    side_effect=lambda *a, **kw: io.BytesIO(
                        json.dumps(response).encode()
                    ),
                ) as transport,
            ):
                self.assertEqual(
                    completion([{"role": "user", "content": "input"}])[0], "ok"
                )
                with self.assertRaises(RegistryError) as denied:
                    completion([{"role": "user", "content": "second"}])
                self.assertEqual(denied.exception.status, 429)
                self.assertEqual(transport.call_count, 1)
            with closing(sqlite3.connect(home / "state.sqlite")) as db:
                self.assertEqual(
                    db.execute("SELECT tokens FROM calls ORDER BY id").fetchall(),
                    [(300,), (5,)],
                )

    def test_coevo_uses_the_same_scoped_model_account_as_compilation(self):
        import os
        from org_rules import RegistryError

        denied = RegistryError(429, "Shared inference budget exhausted")
        with (
            patch.dict(
                os.environ,
                {
                    "BRIDGE_MEMORY_MODEL": "shared",
                    "BRIDGE_MEMORY_MODEL_URL": "http://example.invalid",
                },
            ),
            patch("org_memory_runtime.chat", side_effect=denied) as model,
        ):
            with self.assertRaises(RegistryError) as result:
                self.call("coevo_recall", query="invoice")
            self.assertEqual(result.exception.status, 429)
            model.assert_called_once()

    def compile(self, step):
        return self.call(
            "compile",
            step=step,
            compilation={
                "analysis": [{"claim": "The invoice amount is missing.", "turn": 1}],
                "insights": [
                    {
                        "title": "Verify the amount",
                        "guideline": "Request the original invoice.",
                        "applicability": "Missing data",
                        "turn": 1,
                        "quote": "The invoice amount is missing.",
                    }
                ],
            },
        )

    def test_invented_or_truncated_evidence_cannot_become_an_insight(self):
        self.task("step-0001")
        for evidence in (
            {},
            {"quote": "amount is missing."},
            {"quote": "The amount is correct."},
        ):
            with self.subTest(evidence=evidence), self.assertRaises(RegistryError):
                self.call(
                    "compile",
                    step="step-0001",
                    compilation={
                        "analysis": [
                            {"claim": "The invoice amount is missing.", "turn": 1}
                        ],
                        "insights": [
                            dict(
                                title="example",
                                guideline="invented guidance",
                                applicability="limited",
                                turn=1,
                                **evidence,
                            )
                        ],
                    },
                )
        result = self.compile("step-0001")
        self.assertEqual(
            result["insights"][0]["quote"], "The invoice amount is missing."
        )
        self.assertEqual(result["insights"][0]["authority"], "derived_candidate")
        visible = self.call("recall", query="invoice")["insights"][0]
        self.assertEqual(visible["guideline"], "The invoice amount is missing.")
        self.assertEqual(visible["authority"], "source_excerpt")

    def test_default_recall_returns_grounded_recommendations_and_learns_one_lineage(
        self,
    ):
        cases = [
            ("invoice", "invoice original missing"),
            ("release", "release package signed"),
            ("water", "water sensor offline"),
            ("ticket", "ticket owner missing"),
        ]
        for n, (topic, paragraph) in enumerate(cases, 1):
            step = f"step-{n:04d}"
            self.call(
                "record",
                step=step,
                task=topic,
                outcome="failure" if n % 2 else "success",
                result=paragraph,
                turns=[{"role": "tool", "content": paragraph}],
            )
            self.call(
                "compile",
                step=step,
                compilation={
                    "analysis": [{"turn": 1, "claim": paragraph}],
                    "insights": [
                        {
                            "turn": 1,
                            "quote": paragraph,
                            "title": topic,
                            "guideline": paragraph,
                            "applicability": topic,
                        }
                    ],
                },
            )
            self.call(
                "feedback", event="feedback-" + topic, query=topic, relevant=[step]
            )
        result = self.call("recall", query="water", limit=1)
        self.assertEqual([i["step"] for i in result["insights"]], ["step-0003"])
        self.assertEqual(result["mode"], "unified")
        self.assertEqual(result["insights"][0]["quote"], cases[2][1])
        evolved = self.call("evolve", generation=0, seed=3)
        self.assertIn("validation_events", evolved["fusion"])
        self.assertTrue(
            set(evolved["fusion"]["validation_events"]).isdisjoint(
                evolved["fusion"]["training_events"]
            )
        )
        self.assertEqual(
            self.call("recall", query="ticket", limit=1)["policy_generation"], 1
        )

    def test_withdrawal_stops_recall_and_only_expired_derived_payload_is_removed(self):
        key = {"rule": "invoice", "version": 1}
        self.reg.execute(
            self.writer,
            "propose",
            dict(
                rule="invoice",
                scope="ops",
                base=0,
                text="require original",
                source="guide",
            ),
        )
        self.reg.execute(self.reviewer, "publish", key)
        self.task("step-0001", source_bindings=[key])
        self.task("step-0002")
        for step in ("step-0001", "step-0002"):
            self.compile(step)
        self.call(
            "cite",
            task="closing",
            references=[{"step": "step-0001", "layer": "raw", "turn": 1}],
        )
        self.reg.execute(
            self.reviewer, "withdraw", {**key, "reason": "version withdrawn"}
        )
        packet = self.call("recall", query="invoice")
        self.assertEqual({i["step"] for i in packet["insights"]}, {"step-0002"})
        with self.assertRaises(RegistryError):
            self.call("read", layer="compilation", step="step-0001")
        self.assertEqual(
            self.call("read", layer="raw", step="step-0001")["outcome"], "failure"
        )
        with self.reg.transaction() as db:
            self.assertIsNotNone(
                db.execute(
                    "SELECT body FROM kn_memory_records WHERE kind='compilation' AND id='step-0001'"
                ).fetchone()
            )
        from org_memory_freshness import collect, QUIET_SECONDS
        import time

        with self.reg.transaction() as db:
            self.assertEqual(collect(db, time.time())["deleted"], 0)
            self.assertGreater(
                collect(db, time.time() + QUIET_SECONDS + 1)["deleted"], 0
            )
            self.assertIsNone(
                db.execute(
                    "SELECT body FROM kn_memory_records WHERE kind='compilation' AND id='step-0001'"
                ).fetchone()
            )
        self.assertEqual(self.call("history")["citations"][0]["task"], "closing")
        self.assertEqual(
            self.call("read", layer="raw", step="step-0001")["turns"][0]["role"], "tool"
        )
        with self.assertRaises(RegistryError):
            self.compile("step-0001")

    def test_edited_markdown_stops_recall_before_collection_or_manual_sync(self):
        root = self.reg.path.parent
        note = root / "guide.md"
        note.write_text("Keep the original invoice.", encoding="utf-8")
        with self.reg.transaction() as db:
            from org_memory_freshness import register_original

            register_original(db, "team", "ops", "main/guide", root, "guide.md")
        self.task("step-0001", note_sources=["main/guide"])
        self.compile("step-0001")
        note.write_text(
            "Use the approved electronic receipt instead.", encoding="utf-8"
        )
        self.assertEqual(self.call("recall", query="invoice")["recommended"], [])
        self.assertEqual(
            self.call("read", layer="raw", step="step-0001")["result"],
            "Original invoice missing.",
        )
        from org_memory_freshness import collect, recheck, QUIET_SECONDS

        with self.reg.transaction() as db:
            first = db.execute(
                "SELECT marked FROM kn_derived_retirement WHERE kind='compilation'"
            ).fetchone()[0]
            note.write_text("Updated receipt policy again.", encoding="utf-8")
            with patch("org_memory_freshness.time.time", return_value=first + 3600):
                recheck(db, ("team", "ops"))
            self.assertEqual(collect(db, first + QUIET_SECONDS + 1)["deleted"], 0)
            self.assertGreater(
                collect(db, first + 3600 + QUIET_SECONDS + 1)["deleted"], 0
            )

    def test_personal_failed_task_enters_same_scope_once_with_its_original_quote(self):
        import sqlite3
        from org_personal_runtime import host_module

        personal = host_module("task_experience")
        with closing(sqlite3.connect(":memory:")) as bank:
            q = "The original invoice was missing during validation."
            raw = {
                "cwd": str(self.reg.path.parent),
                "user": "Check invoice",
                "final": q,
                "task_case": {
                    "id": "incident",
                    "outcome": "failure",
                    "outcome_source": "native_task_status",
                },
            }
            personal.retain_turn(bank, "codex", "session", "event-1", raw)
            personal.retain_claim(
                bank,
                "event-1",
                {
                    "title": "invoice",
                    "limitations": "Original needed",
                    "value": q,
                    "evidence": [{"source": "final", "quote": q}],
                },
                "main/personal-invoice",
            )
            from org_task_bridge import ingest_cases

            with self.reg.transaction() as db:
                for _ in range(2):
                    ingest_cases(db, "team", bank, {str(self.reg.path.parent): "ops"})
            found = self.call("recall", query="invoice", limit=3)
            self.assertEqual(
                [(i["quote"], i["outcome"]) for i in found["insights"]],
                [(q, "failure")],
            )
            original = self.call("read", layer="raw", step=found["insights"][0]["step"])
            self.assertEqual(original["turns"][1]["event"], "event-1")
