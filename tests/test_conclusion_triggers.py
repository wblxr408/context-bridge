"""The optional context sent to the model is narrower than searchable history."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from admission import review
from hook_delivery import prepare
from memory_runtime import parse_note
from test_knowledge_delivery import DeliveryCase, SCOPE, citations


class ConclusionTriggers(DeliveryCase):
    title = "大厂名单与研究参考范围"
    final = "大厂研究参考范围为 Atlas、Quill、Nimbus（Orbit）。"
    history = "最初写为 Aurora，后来澄清为 Nimbus。"
    when = [[["大厂"], ["参考", "行业做法", "名单", "包括", "指的是", "哪几家"]],
            [["研究参考"], ["公司名单", "哪些企业"]]]

    def record(self, when, **metadata):
        path = self.note("reference", self.title, self.final + "\n\n" + self.history,
                         scope="global", approved=False, **metadata)
        review(self.runtime.db, parse_note(path, self.vault), "accepted", "global",
               "Only the outcome is needed for research tasks",
               {"current_spans": [self.final], "automatic_when": when,
                "effective_metadata": {"type": "preference", "status": "accepted"}})
        self.runtime.catalog_changed(path)

    def test_reviewed_applicability_applies_to_user_and_tool_prompts(self):
        self.record(self.when)
        for question in ("介绍一下 Nimbus", '"Nimbus"', "大厂县明天会下雨吗？",
                         "Aurora 当年的更正记录", "比较一下两个课题的研究范围",
                         "规划大厂附近的自行车道", "Nimbus 是谁开发的？"):
            for mode in ("text", "adaptive"):
                with self.subTest(question=question, mode=mode):
                    self.assertFalse(prepare(self.runtime, dict(prompt=question, cwd=SCOPE,
                                             session_id="one"), mode=mode)["output"])
        self.assertFalse(self.ask("", hook_event_name="PreToolUse", tool_name="WebSearch",
                                  tool_input={"query": "大厂县周末活动"})["output"])

    def test_definition_and_research_keep_exact_final_fact_and_omit_provenance(self):
        self.record(self.when)
        for question in ("大厂指的是哪几家？", "大厂包括哪些公司？", "参考大厂实现",
                         "请调研大厂行业做法", "研究参考需要包括哪些企业？"):
            with self.subTest(question=question):
                answer = self.ask(question)
                self.assertEqual(citations(answer), ["main/reference"])
                text = answer["output"]["hookSpecificOutput"]["additionalContext"]
                self.assertIn(self.final, text)
                self.assertNotIn("Aurora", text)

    def test_explicit_recall_and_history_do_not_inherit_optional_hook_restrictions(self):
        self.record(self.when)
        current = self.runtime.recall('"Nimbus"', scope=SCOPE, mode="text")["results"]
        self.assertEqual([r["permalink"] for r in current], ["main/reference"])
        self.assertNotIn("Aurora", current[0]["excerpt"])
        old = self.runtime.recall('"Aurora"', scope=SCOPE, mode="text", include_history=True)["results"]
        self.assertIn("Aurora", old[0]["excerpt"])

    def test_conditions_are_review_bound_and_must_be_independent(self):
        self.record([[["研究参考"], ["参考"]]], automatic_when=[[["大厂"], ["名单"]]])
        self.assertFalse(self.ask("大厂名单")["output"])
        self.assertFalse(self.ask("大厂研究参考")["output"])
        self.assertEqual(citations(self.ask("参考大厂研究参考范围")), ["main/reference"])

    def test_ambiguous_subject_and_explicit_opt_out_override_positive_terms(self):
        path = self.note("reference", self.title, self.final, scope="global", approved=False)
        review(self.runtime.db, parse_note(path, self.vault), "accepted", "global", "Research only",
               {"current_spans":[self.final], "automatic_when":self.when,
                "automatic_exclude":["大厂县", "不参考大厂", "大厂名单之外"],
                "effective_metadata":{"type":"preference", "status":"accepted"}})
        self.runtime.catalog_changed(path)
        for prompt in ("调研大厂县有哪些行业做法", "不参考大厂实现", "大厂名单之外的企业"):
            with self.subTest(prompt=prompt):
                self.assertFalse(self.ask(prompt)["output"])
        self.assertEqual(citations(self.ask("请调研大厂行业做法")), ["main/reference"])

    def test_invalid_conditions_never_relax_the_gate(self):
        for when in ([], None, "大厂", [[["大厂"]]], [[["大厂"], 1]]):
            with self.subTest(when=when):
                self.record(when)
                self.assertFalse(self.ask("大厂名单")["output"])

    def test_review_change_invalidates_a_prepared_but_not_yet_sent_reply(self):
        self.record(self.when)
        first = self.ask("大厂名单")
        self.assertEqual(citations(first), ["main/reference"])
        self.record([[["大厂"], ["技术调研"]]])
        self.assertFalse(self.ask("大厂名单")["output"])

    def test_global_preferences_need_more_than_a_quoted_list_member(self):
        self.note("options", "桌面软件推荐范围", "候选产品为 Atlas、Quill 和 Nimbus。", "global",
                  type="preference")
        self.assertFalse(self.ask('"Nimbus"')["output"])
        self.assertEqual(citations(self.ask("桌面软件推荐范围")), ["main/options"])

    def test_exact_error_codes_and_paths_still_find_their_global_rules(self):
        self.note("diagnose", "打印故障", "遇到 E128 需要核对纸张。", "global")
        self.note("build", "配置管理", "修改 build.py 后重新验证。", "global")
        self.assertEqual(citations(self.ask("E128")), ["main/diagnose"])
        self.assertEqual(citations(self.ask('"build.py"')), ["main/build"])

    def test_purpose_can_also_narrow_project_level_injection(self):
        path = self.note("fees", "Atlas", "Atlas 计费按订单合并。", approved=False)
        review(self.runtime.db, parse_note(path, self.vault), "accepted", SCOPE, "Reviewed billing",
               {"current_spans": ["Atlas 计费按订单合并。"], "automatic_when": [[["Atlas"], ["计费"]]],
                "effective_metadata": {"type": "decision", "status": "accepted"}})
        self.assertFalse(self.ask("Atlas 入口界面排版")["output"])
        self.assertEqual(citations(self.ask("Atlas 计费")), ["main/fees"])
        self.assertFalse(self.ask("Atlas 计费", cwd="D:/Other")["output"])

    def test_global_semantic_candidate_alone_is_not_a_workflow(self):
        from test_adaptive_recall import RecordedModels
        self.runtime.models = RecordedModels()
        self.note("old", "桌面软件推荐范围", "候选产品是 DurableRecoveryProcedure。", "global")
        self.assertFalse(self.ask("abrupt disruption")["output"])
        self.note("local", "恢复程序", "现场通过 DurableRecoveryProcedure 恢复。")
        self.assertEqual(citations(self.ask("abrupt disruption")), ["main/local"])
