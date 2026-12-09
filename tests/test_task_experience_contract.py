import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from admission import durable_note


class TaskExperienceContract(unittest.TestCase):
    def test_each_lane_keeps_one_hourly_slot_while_unused_shared_slots_are_available(
        self,
    ):
        import sqlite3
        from model_synthesis import reserve_call, BudgetExceeded

        db = sqlite3.connect(":memory:")
        limits = dict(
            max_calls_per_hour=4,
            max_calls_per_day=16,
            max_tokens_per_day=120000,
            reserve_tokens_per_call=10,
            guaranteed_hourly_calls_per_lane=1,
        )
        for _ in range(3):
            reserve_call(db, limits, owner="org_completion")
        with self.assertRaises(BudgetExceeded):
            reserve_call(db, limits, owner="org_embedding")
        self.assertGreater(reserve_call(db, limits, owner="reflection"), 0)
        db.close()

    def test_personal_page_observes_a_withdrawn_organization_rule_even_if_markdown_did_not_change(
        self,
    ):
        import json, sqlite3, tempfile
        from contextlib import closing
        from derived_pages import rule_inputs

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "state.sqlite"
            registry = Path(temp) / "org.db"
            (source.parent / "config.json").write_text(
                json.dumps(
                    {"org_rule_ledgers": [{"database": str(registry), "team": "team"}]}
                ),
                encoding="utf-8",
            )
            with closing(sqlite3.connect(registry)) as db, db:
                db.execute("CREATE TABLE rules(team,scope,rule,source,version,status)")
                db.execute(
                    "INSERT INTO rules VALUES('team','ops','invoice','main/guide',1,'active')"
                )
            current = rule_inputs(source, ["main/guide"])
            with closing(sqlite3.connect(registry)) as db, db:
                db.execute("UPDATE rules SET status='withdrawn'")
            retired = rule_inputs(source, ["main/guide"])
            self.assertNotEqual(current, retired)
            self.assertTrue(retired["blocked"])

    def test_two_turns_close_one_task_and_unconfirmed_turn_is_only_evidence(self):
        import sqlite3
        from task_experience import retain_turn, closed_cases, task_payload,retain_claim

        db = sqlite3.connect(":memory:")
        payload = {
            "cwd": "project",
            "user": "Find the failure",
            "final": "Investigating the issue.",
            "task_case": {
                "id": "incident",
                "outcome": "unknown",
                "outcome_source": "unconfirmed",
            },
        }
        retain_turn(db, "codex", "session-A", "turn1", payload)
        self.assertEqual(list(closed_cases(db)), [])
        final = {
            **payload,
            "final": "The original amount was missing.",
            "task_case": {
                "id": "incident",
                "outcome": "failure",
                "outcome_source": "native_task_status",
            },
        }
        for _ in range(2):
            retain_turn(db, "codex", "session-A", "turn2", final)
        cases = list(closed_cases(db))
        self.assertEqual(len(cases), 1)
        self.assertEqual((cases[0]["outcome"], len(cases[0]["turns"])), ("failure", 4))
        projected=task_payload(db,"turn2",final)
        self.assertIn("Investigating the issue.",projected["final"])
        original="Investigating the issue."
        retain_claim(db,"turn2",{"title":"history","value":original,"limitations":"initial investigation",
            "evidence":[{"source":"final","quote":original}]},"main/investigation")
        self.assertEqual(list(closed_cases(db))[0]["insights"][0]["turn"],2)
        db.close()

    def test_scope_filtered_passages_share_the_existing_inference_owner(self):
        from memory_runtime import MemoryRuntime
        from unittest.mock import Mock

        runtime = object.__new__(MemoryRuntime)
        runtime.models = Mock()
        runtime.models.embed.return_value = [[1, 0], [0, 1], [2, 0]]
        runtime.models.rerank.return_value = [-1, 4]
        scores = runtime.rank_task_passages("invoice", ["garden", "billing"])
        self.assertGreater(scores["dense"][1], scores["dense"][0])
        self.assertGreater(scores["reranker"][1], scores["reranker"][0])
        runtime.models.rerank.assert_called_once_with("invoice", ["garden", "billing"])

    def test_partial_or_self_reported_outcome_cannot_promote_a_failure_lesson(self):
        payload = {
            "kind": "codex",
            "user": "Investigate invoice failure.",
            "final": "This is one paragraph. A failed validation needs the original invoice.",
        }
        truncated = "A failed validation needs the original invoice."
        note = {
            "title": "Invoice check",
            "kind": "pitfall",
            "value": truncated,
            "evidence": [{"source": "final", "quote": truncated}],
            "durability": "clarified_failure",
            "durability_quote": truncated,
        }
        with self.assertRaises(ValueError):
            durable_note(note, payload)
        full = payload["final"]
        note.update(
            value=full,
            durability_quote=full,
            evidence=[{"source": "final", "quote": full}],
        )
        with self.assertRaises(ValueError):
            durable_note(note, payload)
        payload["task_case"] = {
            "id": "invoice-7",
            "outcome": "failure",
            "outcome_source": "native_task_status",
        }
        self.assertEqual(durable_note(note, payload)["value"], full)
