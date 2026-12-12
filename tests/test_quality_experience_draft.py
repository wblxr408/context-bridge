"""Verify stored knowledge through scoped candidate, draft and proposal consumers."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_intelligent_org as fixtures
from org_rules import RegistryError


class ExperienceDraft(unittest.TestCase):
    run_as = fixtures.Workflow.run_as
    require = fixtures.Workflow.require

    def setUp(self):
        env = patch.dict(os.environ, ENGINEERING_MEMORY_APP=str(Path(__file__).resolve().parents[1] / "app"),
                         BRIDGE_MEMORY_EMBEDDING_MODEL="", BRIDGE_MEMORY_MODEL="")
        env.start()
        self.addCleanup(env.stop)
        fixtures.Workflow.setUp(self)

    def candidate(self, number, excerpt, task="refund"):
        step = f"step-{number:04d}"
        self.require(self.author, "promote_candidate", anchor=step, excerpt=excerpt)
        self.require(self.author, "candidate-accept", member="human", anchor=step,
                     step=step, task=task, outcome="failure")
        return step

    def trace(self, number, contents, quotes, *, analysis=False):
        step = f"step-{number:04d}"
        self.require(self.author, "knowledge_memory", op="record", step=step, task="refund",
                     turns=[{"content": v} for v in contents], result="failed", outcome="failure")
        compiled = {"analysis": [], "insights": []}
        for i, quote in enumerate(quotes, 1):
            if analysis:
                compiled["analysis"].append({"turn": i, "claim": "comment", "quote": quote})
            else:
                compiled["insights"].append({"turn": i, "quote": quote, "title": "ticket",
                                             "guideline": "partial suggestion", "applicability": "refund"})
        self.require(self.author, "knowledge_memory", op="compile", step=step, compilation=compiled)
        return step

    def draft(self, steps, **options):
        try:
            return self.run_as(self.author, "experience-draft", steps=steps, draft="case-a",
                               rule="approval", **options)
        except RegistryError:
            raise
        except Exception as exc:
            self.fail(f"The registry did not return a draft or a controlled rejection ({type(exc).__name__})")

    def view(self):
        return self.require(self.author, "knowledge_view")

    def rejected(self, steps, status=400, **options):
        prior = self.view()
        with self.assertRaises(RegistryError) as failed:
            self.draft(steps, **options)
        self.assertEqual(failed.exception.status, status)
        after = self.view()
        self.assertEqual(after["sources"], prior["sources"])
        self.assertEqual(after["bundles"], prior["bundles"])
        self.assertEqual(after["conflicts"], prior["conflicts"])

    def test_submitted_rule_and_evidence_preserve_long_and_multi_paragraph_turns(self):
        body = "A" * 1988 + " refund." + "\r\n\r\n" + "B" * 640 + " Cancelled orders excluded."
        second = "Keep the original receipt."
        steps = [self.candidate(1, body), self.candidate(2, second)]
        draft = self.draft(steps)
        frozen = self.reg.execute(self.author, "draft-submit", {"draft": draft["draft"], "revision": 1})
        self.reg.execute(self.review, "publish", {"rule": "approval", "version": frozen["version"]})
        view = self.view()
        proposal = view["bundles"][0]
        self.assertEqual(proposal["status"], "active")
        self.assertEqual(len(proposal["text"]), len(body + "\n\n" + second))
        self.assertEqual(proposal["text"], body + "\n\n" + second)
        sources = {v["source_id"]: v["text"] for v in view["sources"]}
        for step, expected in zip(steps, [body, second]):
            source = f"trace/{step}/turn/1"
            self.assertEqual(sources[source], expected)
            quotes = [e["quote"] for e in proposal["evidence"] if e["source"] == source]
            self.assertTrue(all(0 < len(q) <= 2000 for q in quotes))
            self.assertEqual("".join(quotes), expected)

    def test_same_text_has_two_independent_source_refs_without_doubling_the_rule(self):
        body = "R" * 3999 + "."
        draft = self.draft([self.candidate(1, body), self.candidate(2, body)])
        self.assertEqual(draft["text"], body)
        evidence = draft["gov"]["evidence"]
        self.assertEqual(len({q["source"] for q in evidence}), 2)
        self.assertEqual(sum(len(q["quote"]) for q in evidence), 2 * len(body))

    def test_distinct_cited_turns_keep_exact_paragraphs_and_skip_unquoted_neighbors(self):
        original = "Current condition."
        extra = "Reversals excluded."
        first = self.trace(1, ["Draft thought.\n\n" + original, extra], [original, extra])
        other = self.trace(2, ["One refund."], ["One refund."], analysis=True)
        draft = self.draft([first, other])
        self.assertEqual(draft["text"], "\n\n".join([original, extra, "One refund."]))
        self.assertEqual([e["quote"] for e in draft["gov"]["evidence"]], [original, extra, "One refund."])

    def test_unusable_compilation_is_rejected_without_new_sources(self):
        first = self.candidate(1, "Current condition.")
        second = self.trace(2, ["Context only."], [])
        self.rejected([first, second])

    def test_old_source_with_the_same_prefix_is_not_rebound_to_later_content(self):
        original = "A" * 2000
        steps = [self.candidate(1, "Refunds."), self.candidate(2, original + " Exception.")]
        self.require(self.author, "knowledge_sources", source_id=f"trace/{steps[1]}/turn/1",
                     text=original, fact_at="2026-01-01T00:00:00Z")
        self.rejected(steps, 409)

    def test_reuses_the_same_long_original_across_outer_whitespace_only(self):
        body = "A" * 1998 + "   exception applies."
        first = self.trace(1, [" \r\n" + body + "\r\n "], [body], analysis=True)
        other = self.candidate(2, "One refund.")
        self.require(self.author, "knowledge_sources", source_id=f"trace/{first}/turn/1",
                     text=body, fact_at="2026-01-01T00:00:00Z")
        draft = self.require(self.author, "experience-draft", steps=[first, other],
                             draft="case-a", rule="approval")
        again = self.require(self.author, "experience-draft", steps=[first, other],
                             draft="case-b", rule="approval")
        self.assertEqual(again["text"], body + "\n\nOne refund.")
        self.assertEqual(draft["gov"]["evidence"], again["gov"]["evidence"])
        self.assertEqual({r["text"] for r in self.view()["sources"]}, {body, "One refund."})

    def test_full_candidate_over_rule_limit_is_recoverable_and_not_submitted_as_a_label(self):
        body = "R" * 15999 + "!"
        steps = [self.candidate(1, body), self.candidate(2, "Refunds.")]
        self.rejected(steps)
        raw = self.require(self.author, "knowledge_memory", op="read", layer="raw", step=steps[0])
        self.assertEqual(raw["turns"][0]["content"], body)

    def test_distinct_sources_exceeding_evidence_limit_leave_no_partial_draft(self):
        entries = [f"Condition {n}." for n in range(33)]
        steps = [self.trace(1, entries, entries, analysis=True), self.candidate(2, "Refunds.")]
        self.rejected(steps)

    def test_governance_byte_limit_and_agents_cannot_create_sources(self):
        steps = [self.candidate(n, "字" * 1300) for n in range(1, 12)]
        self.rejected(steps)
        with self.assertRaises(RegistryError) as denied:
            self.run_as(self.robot, "experience-draft", steps=steps[:2], draft="agent", rule="approval")
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(self.view()["sources"], [])

    def test_truncated_task_cannot_become_a_different_policy_operation(self):
        task = "A" * 89 + "-trial"
        steps = [self.candidate(1, "Limit.", task), self.candidate(2, "Boundary.", task)]
        self.rejected(steps)
        draft = self.draft(steps, operation="trial", outside_operation="live")
        self.assertEqual(draft["gov"]["policy"]["clauses"][0]["when"], {"operation": "trial"})

    def test_late_draft_conflict_rolls_back_every_new_original(self):
        first = self.draft([self.candidate(1, "Refund."), self.candidate(2, "Keep receipt.")])
        self.rejected([self.candidate(3, "Replacement."), self.candidate(4, "Archive.")], 409)
        self.assertEqual(self.reg.execute(self.author, "draft-submit",
                         {"draft": first["draft"], "revision": 1})["version"], 1)
