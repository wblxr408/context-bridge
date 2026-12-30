"""Exercise the owner's command with real archives and controlled similarities."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch
import test_archive_coverage as coverage
import memory_cli


class Learning(unittest.TestCase):
    setUp = coverage.Coverage.setUp
    save = coverage.Coverage.save
    render = coverage.Coverage.render

    def add(self, day, rule, folder="cash", checks="重放两次只扣了一笔。", **extra):
        body = (f"## Observations\n- [decision] {rule}\n- [next_step] 临时目标是改配色。\n"
                f"- [blocker] 仍有未完成要求。\n\n## Verification\n{checks}")
        self.save(f"{folder}-{day}.md", day, body, cwd="D:/" + folder, session_id=folder, **extra)

    def run_owner(self, *args, embed=False):
        self.render()
        stream = io.StringIO()
        config = dict(vault=str(self.vault), memory_models=embed, memory_embedding_path="controlled")
        (self.home / "config.json").write_text(json.dumps(config), encoding="utf8")
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(io.StringIO()):
            try:
                memory_cli._project_cli(["project-learning", "--home", str(self.home), *args])
            except SystemExit:
                self.fail("Owner command unavailable")
        return json.loads(stream.getvalue())

    def test_keeps_independent_verification_pointers_for_one_method(self):
        self.add(1, "按凭证流水号去重。")
        self.add(2, "将凭证流水号作为去重键。")
        self.add(3, "最新点不处理。")
        result = self.run_owner("--detail")
        self.assertEqual(result.get("snapshots"), 2)
        item, = result["proposals"]
        self.assertEqual({s["path"] for s in item["sources"]}, {"cash-1.md", "cash-2.md"})
        self.assertTrue(all(s["verification_lines"] == [7] for s in item["sources"]))
        self.assertNotIn("临时目标", str(result))
        self.assertEqual(len(self.memory.notes()), 3)
        self.assertFalse(self.memory.recall("凭证", scope="D:/other", mode="text")["results"])
        self.assertNotIn("cash", str(self.run_owner()))

    def test_keeps_different_numbers_opposite_polarity_and_scopes_separate(self):
        for day, claim in enumerate(("失败后重试 2 次。", "失败后重试 3 次。", "失败后不得重试 2 次。", "finish"), 1):
            self.add(day, claim)
        self.add(1, "失败后重试 2 次。", "other")
        self.add(2, "finish", "other")
        with patch("memory_runtime.LocalModels.embed", side_effect=lambda ts: [[1.,0.]] * len(ts)):
            result = self.run_owner("--detail", embed=True)
        self.assertEqual(result.get("snapshots"), 4)
        self.assertEqual(len(result["proposals"]), 4)
        self.assertFalse(result["matches"])

    def test_semantic_neighbors_keep_their_own_meaning_and_never_authorize_deletion(self):
        self.add(1, "付款回调重发时依据交易凭据排除重复扣款。")
        self.add(2, "重复接收付款通知时用交易编号避免多次扣款。")
        self.add(3, "最新点不处理。")
        with patch("memory_runtime.LocalModels.embed", side_effect=lambda ts: [[1.,0.]] * len(ts)):
            result = self.run_owner("--detail", embed=True)
        self.assertEqual(len(result.get("matches", [])), 1)
        self.assertEqual(len(result["proposals"]), 2)
        self.assertEqual(len(self.memory.notes()), 3)

    def test_does_not_promote_secrets_unverified_work_or_fenced_examples(self):
        self.add(1, "客户名：某某。原始目录 D:/private/session/owner 。")
        self.add(2, "这次改完之后拟验证合并结果。", checks="尚未验证。")
        self.add(3, "~~~text\n- [decision] 切换到完全不同的队列。\n~~~", checks="")
        self.add(4, "finish")
        brief = self.run_owner("--detail")
        self.assertEqual(brief.get("snapshots"), 3)
        self.assertFalse(brief["proposals"])

    def test_procedure_with_a_pending_state_is_distinct_from_unfinished_tests(self):
        self.add(1, "Keep items pending until references have been checked.",
                 checks="Two expected failures reproduced. After the fix both cases passed.")
        self.add(2, "Use independent verification for imported items.", checks="No tests run.")
        self.add(3, "Only accept a payment when its receipt matches.", checks="Expected to pass tomorrow.")
        self.add(4, "finish")
        findings = self.run_owner("--detail")
        self.assertEqual([i["sources"][0]["path"] for i in findings["proposals"]], ["cash-1.md"])

    def test_unsupported_verification_never_generates_candidates(self):
        checks = ("Not verified.", "未实测。", "未通过。", "没测。", "N/A", "验证失败。",
                  "No verification performed.", "未完成验收。", "Tests have not passed.")
        for day, check in enumerate(checks, 1):
            self.add(day, "按凭证流水号去重。", checks=check)
        self.add(len(checks)+1, "finish")
        found = self.run_owner("--detail")
        self.assertEqual(found["snapshots"], len(checks))
        self.assertEqual(found["proposals"], [])

    def test_explanations_of_missing_checks_are_not_verification(self):
        for day, check in enumerate(("未运行测试，仅做源码阅读。", "No tests run, as requested.",
                                     "Tests skipped.", "未验。", "None."), 1):
            self.add(day, "按凭证流水号去重。", checks=check)
        self.add(6, "finish")
        self.assertEqual(self.run_owner("--detail")["proposals"], [])

    def test_manual_evidence_is_independent_of_unperformed_software_checks(self):
        self.add(1, "按原始论文署名判断通讯作者。", checks="已实际核对 50 份原文。没有运行软件测试。")
        self.add(2, "最终入账按一次业务效果判断。", checks="重放两次只入账一笔。最终部署复验未完成。")
        self.add(3, "Measure distinct source rows.", checks="Manual source review confirmed 17 entries. No tests run.")
        self.add(4, "finish")
        found = self.run_owner("--detail")
        self.assertEqual(sorted(s["path"] for p in found["proposals"] for s in p["sources"]),
                         ["cash-1.md", "cash-2.md", "cash-3.md"])
        self.assertTrue(all(p["sources"][0]["limited_lines"] for p in found["proposals"]))

    def test_commentary_and_scheduled_checks_cannot_stand_in_for_an_observation(self):
        for day, check in enumerate(("No tests run.\nSee deployment notes.", "Tests failed.",
                                     "No tests. The expected filenames were listed.",
                                     "明天再测。", "Verification will be confirmed later.",
                                     "未运行测试。\n## Notes\n付款已经完成。"), 1):
            self.add(day, "按凭证流水号去重。", checks=check)
        self.add(7, "finish")
        self.assertEqual(self.run_owner("--detail")["proposals"], [])

    def test_expected_behavior_and_conjunctions_do_not_mark_work_as_untested(self):
        self.add(1, "Compare original and normalized fields.", checks=(
            "Record counts matched. The answer and reference controls opened as expected."))
        self.add(2, "Check both sources and dates.", checks=(
            "Dates matched. Export and deployment not verified."))
        self.add(3, "Record duplicate origins once.", checks=(
            "Observed the expected failure when the duplicate was not yet recorded, then passed after the fix."))
        self.add(4, "按署名时的任职区间判断。", checks="确认身份队列当前 39 项及状态分布。未运行构建测试。")
        self.add(5, "finish")
        result = self.run_owner("--detail")
        self.assertEqual(sorted(p["sources"][0]["path"] for p in result["proposals"]),
                         [f"cash-{day}.md" for day in range(1, 5)])

    def test_partial_verification_does_not_support_the_other_decision(self):
        self.save("cash.md", 1, "## Observations\n- [decision] 付款回调按流水号去重。\n"
                  "- [decision] 跨区退款按流水号去重。\n## Verification\n"
                  "付款回调重放两次只扣一笔，跨区退款未实测。")
        self.save("later.md", 2)
        found = self.run_owner("--detail")
        self.assertEqual([item["text"] for item in found["proposals"]], ["付款回调按流水号去重。"])
        pointer = found["proposals"][0]["sources"][0]
        self.assertEqual(pointer["verification_lines"], [5])
        self.assertEqual(pointer["limited_lines"], [5])

    def test_checked_work_does_not_validate_an_unrelated_pending_claim(self):
        self.add(1, "批量退款按回执金额核对。", checks="登录验证通过。\n批量退款未实测。")
        self.add(2, "Keep retries idempotent.", checks="Login passed. Retries not verified.")
        self.add(3, "finish")
        self.assertEqual(self.run_owner("--detail")["proposals"], [])

    def test_lost_sources_and_disabled_models_cannot_reuse_a_retired_embedding(self):
        from snapshot_learning import learn
        cfg = dict(memory_models=True, memory_embedding_path="controlled")
        first, second = "付款时按原始流水号核对金额。", "退款时按原始流水号核对金额。"
        def restore():
            self.add(1, first)
            self.add(2, second)
            self.add(3, "finish")
            self.render()
        for remove in (2, 1, 0):
            with self.subTest(remove=remove):
                restore()
                cache = {}
                with patch("memory_runtime.LocalModels.embed", side_effect=lambda ts: [[1., 0.]] * len(ts)):
                    self.assertEqual(learn(self.memory, cfg, cache=cache)["matched_pairs"], 1)
                    for day in range(1, remove+1):
                        file = self.vault / f"cash-{day}.md"
                        file.unlink()
                        self.memory.catalog_changed(file)
                    self.render()
                    interim = learn(self.memory, dict(cfg, memory_models=bool(remove)), cache=cache, detail=True)
                    self.assertEqual(interim["candidates"], 2-remove)
                    if remove:
                        self.assertNotIn(first, [p["text"] for p in interim["proposals"]])
                    self.assertNotIn(first, str(cache))
                restore()
                with patch("memory_runtime.LocalModels.embed",
                           side_effect=lambda ts: [[0., 1.] if t == first else [1., 0.] for t in ts]):
                    self.assertEqual(learn(self.memory, cfg, cache=cache)["matched_pairs"], 0)

    def test_compare_against_current_global_guides_without_publishing_or_reusing_other_projects(self):
        from admission import review
        from memory_runtime import parse_note
        self.add(1, "重复通知按原始凭证号去重。")
        self.add(2, "finish")
        base = "engineering/cross-project-methods/"
        def guide(name, body, scope="global", decision="accepted"):
            self.save(base+name, 3, body, type="guide", status="accepted", scope=scope,
                      cwd=scope, tags=["跨项目经验"])
            note = parse_note(self.vault / (base+name), self.vault)
            review(self.memory.db, note, decision, scope, "owner", {"current_spans": [body]})
        guide("reuse.md", "回调去重采用原始流水号。")
        guide("other.md", "他处付款采用临时流水号。", scope="D:/other")
        guide("withdrawn.md", "废止的旧付款规则。", decision="rejected")
        guide("amount.md", "按原凭证号最多核验 3 次。")
        with patch("memory_runtime.LocalModels.embed", side_effect=lambda ts: [[1., 0.]] * len(ts)) as enc:
            result = self.run_owner("--detail", embed=True)
            self.assertEqual(result.get("guide_matches"), [
                {"candidate": 0, "path": base+"reuse.md", "similarity": 1.0}])
            self.assertNotIn("他处付款", str(enc.call_args_list))
            self.assertNotIn("废止的旧", str(enc.call_args_list))
            self.assertEqual(result["matches"], [])
            brief = self.run_owner(embed=True)
            self.assertEqual(brief["related_guides"], 1)
            self.assertNotIn("reuse.md", str(brief))
            guide("reuse.md", "回调去重采用原始流水号。", decision="rejected")
            self.assertFalse(self.run_owner("--detail", embed=True)["guide_matches"])

    def test_condensed_paraphrase_is_related_but_a_topical_overlap_is_not(self):
        from admission import review
        from memory_runtime import parse_note
        self.add(1, "上传、读取、校对和发布进度分别记录。")
        self.add(2, "发表统计按单篇记录核对。")
        self.add(3, "finish")
        path = "engineering/cross-project-methods/stages.md"
        text = "统计采集进度时区分取得原件、读取和交付。"
        self.save(path, 3, text, type="guide", status="accepted", scope="global", cwd="global")
        guide = parse_note(self.vault/path, self.vault)
        review(self.memory.db, guide, "accepted", "global", "owner", {"current_spans": [text]})
        def encode(values):
            import math
            scores = [1. if t == text else .78 if "上传" in t else .68 for t in values]
            return [[s, math.sqrt(1. - s*s)] for s in scores]
        with patch("memory_runtime.LocalModels.embed", side_effect=encode):
            results = self.run_owner("--detail", embed=True)
        self.assertEqual(results["guide_matches"], [{"path": path, "candidate": 0, "similarity": .78}])
        self.assertEqual(results["prior_use"], {})

    def test_prior_use_is_bound_to_the_original_review_not_a_claim_of_whole_snapshot_coverage(self):
        from admission import review, attach
        from memory_runtime import parse_note
        self.add(1, "独立核对多种付款途径的入账凭证。")
        self.add(2, "finish")
        self.render()
        def original():
            return attach(self.memory.db, [parse_note(self.vault/"cash-1.md", self.vault)])[0]
        review(self.memory.db, original(), "history", "D:/cash", "original", {"reason":"source"})
        prior = original()["_admission"]["review_id"]
        path = "engineering/cross-project-methods/first.md"
        text = "付款入账先核对凭证。"
        self.save(path, 3, text, type="guide", status="accepted", scope="global", cwd="global")
        guide = parse_note(self.vault/path, self.vault)
        review(self.memory.db, guide, "accepted", "global", "owner",
               {"review_method":"owner_conclusion_synthesis", "current_spans":[text], "source_reviews":[prior]})
        result = self.run_owner("--detail")
        self.assertEqual(result.get("prior_use"), {"cash-1.md": [path]})
        self.assertEqual(result["candidates"], 1)
        self.assertEqual(self.run_owner()["sources_used"], 1)
        review(self.memory.db, original(), "history", "D:/cash", "reassessed", {"reason":"changed review"})
        self.assertEqual(self.run_owner("--detail")["prior_use"], {})

    def test_repeated_maintenance_uses_only_changed_local_inputs(self):
        from snapshot_learning import learn
        self.add(1, "重放请求时按原始流水号核对账目。")
        self.add(2, "合并重复请求时按原始流水号核对账目。")
        self.add(3, "finish")
        self.render()
        cfg = dict(memory_models=True, memory_embedding_path="controlled")
        seen = []
        def encode(batch):
            seen.extend(batch)
            return [[1., 0.]] * len(batch)
        cache = {}
        with patch("memory_runtime.LocalModels.embed", side_effect=encode):
            first = learn(self.memory, cfg, cache=cache, limit=1)
            self.assertEqual(first["pending"], 1)
            learn(self.memory, cfg, cache=cache, limit=1)
            learn(self.memory, cfg, cache=cache, limit=1)
            self.assertEqual(len(seen), 2)
            self.add(1, "改用独立凭据逐条核对付款记录。")
            self.render()
            learn(self.memory, cfg, cache=cache, limit=1)
            self.assertEqual(len(seen), 3)
            self.assertNotIn("重放请求", str(cache))

    def test_maintenance_emits_only_aggregate_learning_results(self):
        from project_lifecycle import reconcile_projects
        self.add(1, "退款回调需要根据原始流水号去重。")
        self.add(2, "finish")
        self.render()
        result = reconcile_projects(self.memory)
        self.assertEqual(result.get("learning", {}).get("candidates"), 1)
        self.assertNotIn("退款", str(result["learning"]))

    def test_maintenance_yields_to_foreground_then_reuses_worker_results(self):
        from project_lifecycle import reconcile_projects
        from resource_broker import ResourceBroker

        self.add(1, "付款回调重发时依据交易凭据排除重复扣款。")
        self.add(2, "重复接收付款通知时用交易编号避免多次扣款。")
        self.add(3, "finish")
        self.render()
        cfg = dict(memory_models=True, memory_embedding_path="controlled")
        broker = ResourceBroker(self.home, cfg)
        self.addCleanup(broker.close)
        cache = {}

        def reconcile():
            return reconcile_projects(self.memory, learning_config=cfg, learning_cache=cache,
                                      learning_embed=broker.snapshot_embed)["learning"]

        # The owner must never wait behind the shared model or start its own.
        with patch("memory_runtime.LocalModels.embed", return_value=[[1., 0.], [1., 0.]]) as local:
            with broker.execution:
                self.assertEqual(reconcile()["pending"], 2)
            self.assertFalse(cache)
            with patch.object(broker, "_start_worker"), patch.object(
                broker, "_exchange", return_value={"result": [[1., 0.], [1., 0.]]}
            ) as dispatch:
                self.assertEqual(reconcile()["matched_pairs"], 1)
                self.assertEqual(reconcile()["matched_pairs"], 1)
                self.assertEqual(dispatch.call_count, 1)
                # A client cannot use the private maintenance channel.
                with self.assertRaises(ValueError):
                    broker.execute(dispatch.call_args.args[0])
                self.assertEqual(dispatch.call_count, 1)
            self.assertTrue(broker.discovery_ready.is_set())
            self.assertNotIn("付款", str(reconcile()))
            local.assert_not_called()

    def test_snapshot_timeout_releases_worker_for_the_next_request(self):
        from resource_broker import ResourceBroker
        broker = ResourceBroker(self.home, {"resource_manager": {"queue_seconds": 1}})
        self.addCleanup(broker.close)
        with patch.object(broker, "_start_worker"), patch.object(
            broker, "_exchange", side_effect=[TimeoutError("inference"), {"result": [[1., 0.]]}]
        ) as dispatch:
            with self.assertRaises(TimeoutError):
                broker.snapshot_embed(["first input"], "path", "name")
            self.assertLessEqual(dispatch.call_args.args[1] - broker.active_started, .5)
            self.assertEqual(broker.snapshot_embed(["next input"], "path", "name"), [[1., 0.]])

    def test_mixed_verification_keeps_the_observed_clause_and_flags_its_limits(self):
        self.add(1, "核对每笔支付的已入账金额。", checks="重放两次只入账一笔，实测通过。尚未运行跨区验证。")
        self.add(2, "finish")
        result = self.run_owner("--detail")
        self.assertEqual(result["candidates"], 1)
        pointer = result["proposals"][0]["sources"][0]
        self.assertEqual(pointer["limited_lines"], [7])

    def test_history_summary_inherits_its_reviewed_archive_group_not_parent_directory(self):
        self.save("engineering/checkpoint-history/example.md", 1, "## 摘要\n换行和时区都已核对。",
                  type="checkpoint_history", historical=True, auto_inject=False, scope="D:/parent",
                  cwd="D:/parent", checkpoint_group='["codex","sid","d:/parent"]',
                  archive_project_key="project:child", archive_project_label="Child")
        item = self.render()["entries"]["engineering/checkpoint-history/example.md"]
        self.assertTrue(item.get("archived"))
        self.assertEqual((item["archive_kind"], item["project_key"]), ("snapshot", "project:child"))
        self.assertIn("换行和时区都已核对", item["display_content"])
