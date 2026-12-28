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
