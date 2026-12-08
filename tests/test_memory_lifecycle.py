import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry, RegistryError


class MemoryLifecycle(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.registry = OrgRegistry(Path(home.name) / "org.db")
        self.writer = self.registry.enroll("T", "writer")["token"]

    def call(self, op, **fields):
        try:
            return self.registry.execute(
                self.writer, "knowledge_memory", {"scope": "ops", "op": op, **fields}
            )
        except RegistryError as exc:
            if str(exc) == "Unknown operation or unexpected/missing fields":
                self.fail("The member cannot open the scoped memory workflow")
            raise

    def test_upstream_compiler_output_can_be_injected_and_followed_to_the_source(self):
        from unittest.mock import patch

        self.call(
            "record",
            step="step-0017",
            task="check invoice",
            outcome="success",
            turns=[{"role": "tool", "content": "amount confirmed"}],
            result="confirmed",
        )
        output = {
            "title": "Check invoice",
            "description": "Matched amount",
            "key_decisions": [
                {"decision": "Compare the amount", "support": "amount confirmed"}
            ],
            "candidate_insights": [
                {
                    "title": "Check amount",
                    "guideline": "Compare invoice amount",
                    "applicability": "invoice review",
                }
            ],
        }
        with patch(
            "org_memory_runtime.chat",
            side_effect=[output, {"analysis": [1], "insights": [1]}],
        ):
            self.call("compile", step="step-0017")
        wiki = self.call("recall", query="invoice", render=True)["wiki"]
        self.assertIn("Compare invoice amount", wiki["injected"])
        self.assertIn("/work/corpus/raw/step-0017/", wiki["documents"]["insight-0001"])
        self.assertEqual(
            self.call("read", layer="raw", step="step-0017")["turns"][0]["content"],
            "amount confirmed",
        )

    def test_broken_descendant_can_be_repaired_and_selected_without_changing_parent(
        self,
    ):
        from unittest.mock import patch
        import memory_evolution as programs

        for i in range(2):
            self.call(
                "feedback", event=str(i), query="invoice", expected_answers=["refund"]
            )
        broken = {
            "provider": "learner",
            "configuration": {
                "provider_code": {
                    "class_name": "Learner",
                    "module_name": "learner",
                    "code": "broken",
                }
            },
        }

        def compare(candidate, rows, cases):
            if candidate == broken:
                raise RegistryError(422, "Provider rejected a stored trajectory")
            return {
                "id": programs.ident(candidate),
                "quality": float(candidate["provider"] == "learner"),
                "tokens": 1,
                "elapsed": 1,
            }

        with (
            patch("org_native_evolution.diagnose", return_value={}),
            patch("org_native_evolution.generate", return_value=[broken]),
            patch("org_native_evolution.score", side_effect=compare),
            patch(
                "org_memory_runtime.chat",
                return_value={"source": "class Learner: pass"},
            ),
        ):
            result = self.call("native_evolve", generation=0, candidates=1)
        self.assertEqual(result["program"]["provider"], "learner")
        self.assertEqual(result["failures"][0]["repaired_as"], result["winner"])
        self.assertEqual(broken["configuration"]["provider_code"]["code"], "broken")

    def test_team_can_use_failed_trajectory_in_next_task_and_freeze_graph(self):
        self.call(
            "record",
            step="step-0008",
            task="invoice",
            outcome="failure",
            turns=[{"role": "assistant", "content": "invoice was missing"}],
            result="refund denied",
        )
        self.call("coevo_begin", event="close", query="invoice", k=2)
        result = self.call(
            "coevo_finish", event="close", step="step-0008", reward=0, success=False
        )
        self.assertEqual(result["phase"], "memory")
        self.assertEqual(self.call("coevo_advance")["phase"], "router")
        self.call("coevo_begin", event="retry", query="invoice")
        self.call(
            "coevo_finish", event="retry", step="step-0008", reward=1, success=True
        )
        recalled = self.call("coevo_recall", query="invoice")
        self.assertEqual([m["step"] for m in recalled["entries"]], ["step-0008"])
        self.assertEqual(recalled["entries"][0]["outcome"], "failure")

    def test_trace_to_citation_and_two_successive_provider_generations(self):
        for i, outcome in enumerate(["success", "failure"]):
            step = "step-%04d" % i
            task = ["invoice routing", "supplier refund"][i]
            turns = [
                {"role": "assistant", "content": "inspect ledger"},
                {"role": "tool", "content": task},
            ]
            self.call(
                "record",
                step=step,
                task=task,
                outcome=outcome,
                turns=turns,
                result=task,
            )
            self.call(
                "compile",
                step=step,
                compilation={
                    "analysis": [{"claim": task, "turn": 2}],
                    "insights": [
                        {
                            "title": task,
                            "guideline": "inspect ledger",
                            "applicability": task,
                            "turn": 1,
                        }
                    ],
                },
            )
        packet = self.call("recall", query="supplier refund", mode="wikitrace")
        self.assertEqual(packet["recommended"][0]["step"], "step-0001")
        self.assertEqual(len(packet["insights"]), 2)
        raw = self.call("read", layer="raw", step="step-0001", start=2, end=2)
        self.assertEqual(raw["turns"], [{"role": "tool", "content": "supplier refund"}])
        self.call(
            "cite",
            task="daily close",
            references=[{"layer": "raw", "step": "step-0001", "turn": 2}],
        )
        for i in range(4):
            self.call(
                "feedback",
                event="case" + str(i),
                query="refund",
                relevant=["step-0001"],
            )
        first = self.call("evolve", generation=0, seed=42)
        again = self.call("evolve", generation=1, seed=43)
        self.assertEqual(again["parent"], first["winner"])
        self.assertEqual(again["generation"], 2)
        self.assertGreater(len({c["id"] for c in again["candidates"]}), 1)
        self.assertEqual(
            self.call("recall", query="refund", mode="provider")["provider"],
            again["winner"],
        )
