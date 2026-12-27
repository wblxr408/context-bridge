"""Behavior of the owner reconciliation pass on a private vault and archive."""
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from admission import review
from memory_runtime import MemoryRuntime, markdown, parse_note
from project_lifecycle import complete_project, project_status, reconcile_project_methods


class Distill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.vault = self.home / "vault"
        self.vault.mkdir()
        self.archive = self.home / "archive-classification.json"
        self.memory = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False, catalog_events=True)
        self.addCleanup(self.memory.close)
        self.memory.catalog_reconcile()

    def save(self, name, scope, *, when="退款入账时。", action="按凭证流水号去重。",
             avoid="禁止复用过期凭证。", check="核对入账次数。", test=None, **meta):
        parts = [when, action, avoid, check]
        path = self.vault / (name + ".md")
        path.write_text(markdown(dict(scope=scope, type="procedure", status="verified", **meta),
                                 "\n\n".join(parts)), encoding="utf8")
        case = parse_note(path, self.vault)
        proof = dict(review_method="scoped_consumer_evidence", current_spans=parts,
                     verification={"tests": [name if test is None else test]}, rule_roles=["when", "action", "avoid", "verify"],
                     effective_metadata=dict(status="verified", verified_at=datetime.now(timezone.utc).isoformat()))
        review(self.memory.db, case, "accepted", scope, "consumer evidence", proof)
        self.memory.catalog_changed(path)
        return path

    def mark(self, path, key="project:cash", **overrides):
        stat = path.stat()
        entry = dict(archived=True, archive_kind="stage", memory_scope="project", project_key=key,
                     size=stat.st_size, mtime_ns=stat.st_mtime_ns, display_content="不能把预览当证据")
        self.archive.write_text(json.dumps(dict(version=1, vault=str(self.vault),
            entries={path.name: dict(entry, **overrides)}), ensure_ascii=False), encoding="utf8")

    def cards(self):
        return [n for n in self.memory.notes() if n["meta"].get("type") == "reusable_method"]

    def portable(self,name="first",scope="project:cash",**overrides):
        data=dict(when="并发重试退款时。",action="按凭证流水号去重。",avoid="不同流水号的付款不得合并。",
                  check="复测同一流水重放三次只入账一次，不同流水各自入账。",test=name+"-private-case")
        return self.save(name,scope,**{**data,**overrides})

    def test_one_verified_method_does_not_wait_for_closure_or_another_project(self):
        from knowledge_index import browse, reuse
        source=self.portable()
        result=reconcile_project_methods(self.memory)
        self.assertEqual(len(result['created']),1)
        card,=self.cards()
        self.assertEqual(card["_admission"]["decision"],"reference")
        self.assertFalse(card["meta"]["auto_inject"])
        self.assertEqual(len(card["_admission"]["evidence"]["source_reviews"]),1)
        self.assertIn("不同流水号的付款不得合并",card["content"])
        self.assertIn("重放三次只入账一次",card["content"])
        self.assertNotIn("private-case",card["content"])
        self.assertFalse(self.memory.recall("流水号",scope="project:other",mode="text")["results"])
        methods=browse(self.memory,None,library=True)["methods"]
        self.assertEqual(len(methods),1)
        self.assertIsNone(reuse(self.memory,methods[0]["id"],"project:other"))
        self.mark(source)
        self.assertFalse(reconcile_project_methods(self.memory)["created"])
        self.assertEqual(self.cards()[0]["path"],card["path"])

    def test_archived_method_gains_and_loses_support_without_losing_the_first_valid_proof(self):
        first=self.portable()
        self.mark(first)
        self.portable("copy")
        reconcile_project_methods(self.memory)
        self.assertEqual(len(self.cards()),1)
        single=self.cards()[0]
        self.assertEqual(len(single["_admission"]["evidence"]["source_reviews"]),1)
        other=self.portable("other","project:shop",action="使用凭证流水号进行去重。")
        self.assertEqual(reconcile_project_methods(self.memory)["updated"],[single["path"]])
        self.assertEqual(len(self.cards()[0]["_admission"]["evidence"]["source_reviews"]),2)
        review(self.memory.db,parse_note(other,self.vault),"rejected","project:shop","withdrawn",{"owner":True})
        self.assertEqual(reconcile_project_methods(self.memory)["updated"],[single["path"]])
        self.assertEqual(len(self.cards()[0]["_admission"]["evidence"]["source_reviews"]),1)
        for path in (first,self.vault/"copy.md"):
            review(self.memory.db,parse_note(path,self.vault),"rejected","project:cash","withdrawn",{"owner":True})
        self.assertEqual(reconcile_project_methods(self.memory)["withdrawn"],[single["path"]])

    def test_one_finished_project_can_supply_a_portable_method_with_boundaries(self):
        complete_project(self.memory.db,"project:cash",reason="done")
        self.portable(version="v3",exceptions="人工登记除外")
        self.assertEqual(len(reconcile_project_methods(self.memory)["created"]),1)
        card,=self.cards()
        self.assertIn("v3",card["content"])
        self.assertIn("人工登记除外",card["content"])
        self.assertFalse(reconcile_project_methods(self.memory)["updated"])
        self.portable("incompatible","project:shop",action="禁止按凭证流水号去重。",version="v3",exceptions="人工登记除外")
        self.assertEqual(reconcile_project_methods(self.memory)["withdrawn"],[card["path"]])

    def test_single_project_red_flags_are_not_evidence_of_transferability(self):
        from knowledge_index import browse
        complete_project(self.memory.db,"project:cash",reason="done")
        for fields in (dict(check="全部测试通过。"),dict(check="实测通过。"),dict(check="验证了，正常。"),
                       dict(check="用相同输入执行，核对返回的总数。"),
                       dict(check="等待复测，预期只入账一次。"),
                       dict(action="仅限本项目的台账使用。"),dict(action="向 cash 服务提交。"),
                       dict(conditions="只在此仓库适用"),dict(check="实测 /tmp/log 只记录一次。"),
                       dict(conditions="当前项目专用"),dict(acceptance_fixture=True),
                       dict(action="调用 ledger_store.internal_write()。"),dict(test="")):
            with self.subTest(fields=fields):
                self.portable(**fields)
                reconcile_project_methods(self.memory)
                self.assertFalse(self.cards())
                self.assertFalse(browse(self.memory,None,library=True)["methods"])

    def test_a_generic_verified_check_is_enough_without_specific_chinese_preamble(self):
        self.portable(when="When retrying a payment",action="Deduplicate by receipt number.",
                      avoid="Keep distinct receipts separate.",check="Replaying a receipt produced exactly one debit.")
        self.assertEqual(len(reconcile_project_methods(self.memory)["created"]),1)
        self.assertEqual(self.cards()[0]["content"].count("one debit"),1)

    def test_listener_qualification_preserves_later_updates_and_withdrawal(self):
        import review_work
        from listener import Store
        store=Store(self.home)
        self.addCleanup(store.db.close)
        source=self.portable()
        path,=reconcile_project_methods(self.memory)["created"]
        review_work.enroll(self.memory,store)
        review_work.step(self.memory,store)
        other=self.portable("other","project:shop")
        self.assertEqual(reconcile_project_methods(self.memory)["updated"],[path])
        review_work.enroll(self.memory,store)
        review_work.step(self.memory,store)
        for src in (source,other):
            src.unlink()
            self.memory.catalog_changed(src)
        self.assertEqual(reconcile_project_methods(self.memory)["withdrawn"],[path])

    def test_old_qualification_only_repairs_an_exact_unmodified_owned_projection(self):
        import review_work
        self.portable()
        path,=reconcile_project_methods(self.memory)["created"]
        prior,=self.cards()
        decision,scope,proof=review_work.qualify(self.memory,prior,prior["_admission"]["review_id"])
        review(self.memory.db,prior,decision,scope,"Automatic source qualification: "+"; ".join(proof["checks"]),proof)
        self.assertEqual(reconcile_project_methods(self.memory)["updated"],[path])
        self.assertFalse(reconcile_project_methods(self.memory)["updated"])
        fixed,=self.cards()
        review(self.memory.db,fixed,"reference","global","Human review",{"reviewed":True})
        self.assertEqual(reconcile_project_methods(self.memory)["blocked"],[path])

    def test_queued_source_qualification_cannot_overwrite_a_newer_review(self):
        import review_work
        from listener import Store
        store=Store(self.home)
        self.addCleanup(store.db.close)
        source=self.portable()
        note=parse_note(source,self.vault)
        review(self.memory.db,note,"candidate","project:cash","check",{"prior":True})
        self.assertEqual(review_work.enroll(self.memory,store),1)
        self.portable()
        self.assertEqual(review_work.step(self.memory,store),1)
        self.assertEqual(len(reconcile_project_methods(self.memory)["created"]),1)

    def test_structured_observation_must_be_an_exact_reviewed_result(self):
        check="A→B→C，回滚后 A→C。"
        path=self.portable(when="移除有序队列里的组件时。",action="按标识删除对应元素。",
                           avoid="不重排其他组件。",check=check)
        note=parse_note(path,self.vault)
        approved=next(n for n in self.memory.notes() if n["path"]==path.name)
        evidence=approved["_admission"]["evidence"]
        for observed,count in [("未引用的成功记录",0),(check,1)]:
            evidence["verification"]["observed"]=observed
            review(self.memory.db,note,"accepted","project:cash","consumer proof",evidence)
            reconcile_project_methods(self.memory)
            self.assertEqual(len(self.cards()),count)
        self.assertNotIn("未引用",self.cards()[0]["content"])

    def test_receipt_identifiers_are_private_not_part_of_the_method(self):
        test_id="tests.shop_installation.TestLifecycle.test_upgrade_preserves_all_existing_hooks_in_order"
        self.portable(when="升级受管插件时。",action="按安装回执识别旧条目，在原位置替换。",
                      avoid="删除后追加会改变调用顺序。",check="升级和移除后其余插件继续执行。",
                      test=test_id)
        self.assertEqual(len(reconcile_project_methods(self.memory)["created"]),1)
        card,=self.cards()
        self.assertNotIn(test_id,json.dumps(card))
        self.assertIn("其余插件继续执行",card["content"])

    def test_single_source_does_not_require_specific_validation_words(self):
        self.portable(when="从长列表跳转录屏时。",action="先将详情页标题滚入视口。",
                      avoid="控件树可见并不代表画面可见。",check="成片逐帧回看，原先的空白区已出现标题和正文。")
        self.assertEqual(len(reconcile_project_methods(self.memory)["created"]),1)

    def test_single_method_does_not_disappear_when_a_corresponding_project_is_active(self):
        self.portable()
        reconcile_project_methods(self.memory)
        self.assertEqual(len(self.cards()),1)
        before=self.cards()[0]
        self.portable("other","project:shop",action="依据凭证流水号去重。")
        self.assertEqual(reconcile_project_methods(self.memory)["updated"],[before["path"]])
        self.assertEqual(len(self.cards()[0]["_admission"]["evidence"]["source_reviews"]),2)

    def test_a_checked_result_and_its_restrictions_survive_library_selection(self):
        from knowledge_index import browse,reuse
        self.portable(limitations="仅处理单币种收款")
        reconcile_project_methods(self.memory)
        self.assertIn("仅处理单币种收款",self.cards()[0]["content"])
        method,=browse(self.memory,None,library=True)["methods"]
        self.assertTrue(reuse(self.memory,method["id"],"project:cash"))
        self.portable("other","project:other",limitations="包括多币种收款")
        self.assertIsNone(reuse(self.memory,method["id"],"project:other"))

    def test_two_copies_cannot_override_an_explicit_project_boundary(self):
        self.mark(self.portable(conditions="当前项目专用"))
        self.portable("copy","project:shop",conditions="当前项目专用")
        self.assertFalse(reconcile_project_methods(self.memory)["created"])
        self.assertFalse(self.cards())

    def test_stage_or_snapshot_can_support_a_method_without_closing_a_project(self):
        first = self.save("first", "project:cash")
        self.mark(first)
        self.save("second", "project:shop", when="当退款入账时，", action="使用凭证流水号进行去重。",
                  check="检查入账次数。")
        reconcile_project_methods(self.memory)
        self.assertEqual(len(self.cards()), 1)
        card = self.cards()[0]
        self.assertEqual(card["_admission"]["decision"], "reference")
        self.assertNotIn("不能把预览当证据", card["content"])
        self.assertIn("核对入账次数", card["content"])
        self.assertEqual(project_status(self.memory.db, "project:cash")["state"], "active")
        self.assertFalse(self.memory.recall("流水号", scope="project:other", mode="text")["results"])
        self.mark(first, archive_kind="snapshot")
        self.assertFalse(reconcile_project_methods(self.memory)["created"])
        self.assertEqual(self.cards()[0]["path"], card["path"])
        self.mark(first, archived=False)
        self.assertEqual(reconcile_project_methods(self.memory)["withdrawn"], [card["path"]])
        self.assertFalse(self.cards())

    def test_reordered_subject_and_synonyms_keep_one_card_with_distinct_evidence(self):
        complete_project(self.memory.db, "project:cash", reason="done")
        self.save("first", "project:cash", action="按订单号对回执去重。")
        self.save("copy", "project:cash", action="对回执按订单号去重。")
        reconcile_project_methods(self.memory)
        self.assertFalse(self.cards())
        self.save("new", "project:sales", action="对回执依据订单号进行去重。")
        reconcile_project_methods(self.memory)
        self.assertEqual(len(self.cards()), 1)
        before = self.cards()[0]
        self.assertEqual(len(before["_admission"]["evidence"]["source_reviews"]), 2)
        self.save("check", "project:billing", action="根据订单号对回执去重。")
        self.assertEqual(reconcile_project_methods(self.memory)["updated"], [before["path"]])
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(len(self.cards()[0]["_admission"]["evidence"]["source_reviews"]), 3)

    def test_applied_to_one_record_not_unrelated_material_in_the_same_project(self):
        unrelated = self.save("prior", "project:cash", when="批量导入时。")
        self.save("first", "project:cash")
        self.save("second", "project:shop")
        self.mark(unrelated)
        result = reconcile_project_methods(self.memory)
        self.assertEqual(result.get("local_candidates"), 1)
        self.assertFalse(self.cards())

    def test_method_library_groups_variants_and_reuses_only_the_destination_check(self):
        from knowledge_index import browse, reuse
        self.save("one","project:cash",check="核对收据。")
        self.save("two","project:shop",when="当退款入账时，",action="使用凭证流水号进行去重。",check="核对账单。")
        home=browse(self.memory,None,library=True)
        self.assertEqual(home.get("method_count"),1)
        identity=home["methods"][0]["id"]
        self.assertEqual(reuse(self.memory,identity,"project:shop")["rule"]["verify"],["核对账单。"])
        self.assertIsNone(reuse(self.memory,identity,"project:third"))
        self.save("two","project:shop",check="核对至少 3 次。")
        self.assertEqual(browse(self.memory,None,library=True).get("method_count"),0)

    def test_existing_authored_method_is_not_republished_in_other_words(self):
        complete_project(self.memory.db, "project:cash", reason="end")
        self.save("first", "project:cash")
        self.save("second", "project:shop")
        folder = self.vault / "engineering" / "cross-project-methods"
        folder.mkdir(parents=True)
        path = folder / "reviewed.md"
        text = "当退款入账时，依据凭证流水号去重。禁止复用过期凭证。"
        path.write_text(markdown(dict(type="note", scope="global", status="reference"), text), encoding="utf8")
        review(self.memory.db, parse_note(path, self.vault), "reference", "global", "curated", {"reviewed": True})
        self.memory.catalog_changed(path)
        reconcile_project_methods(self.memory)
        self.assertEqual(self.cards(), [])

    def test_stale_tampered_or_foreign_archive_never_authorizes_publication(self):
        first = self.save("first", "project:cash")
        self.save("second", "project:sales")
        for bad in [dict(key="project:sales"), dict(size=0), dict(mtime_ns=0), dict(archived=1),
                    dict(catalog_version="missing"), dict(review=0), dict(memory_scope="unknown")]:
            with self.subTest(bad=bad):
                self.mark(first, **bad)
                reconcile_project_methods(self.memory)
                self.assertFalse(self.cards())
        self.mark(first)
        document = json.loads(self.archive.read_bytes())
        document["vault"] = str(self.home)
        self.archive.write_text(json.dumps(document))
        reconcile_project_methods(self.memory)
        self.assertFalse(self.cards())
        self.mark(first)
        self.assertEqual(len(reconcile_project_methods(self.memory)["created"]), 1)
        first.write_text("unapproved", encoding="utf8")
        reconcile_project_methods(self.memory)
        self.assertFalse(self.cards())

    def test_constraints_polarity_versions_numbers_and_sequence_are_not_equivalent(self):
        complete_project(self.memory.db, "project:cash", reason="done")
        for left, right in [
            ({}, {"when": "退款入账后。"}), ({}, {"avoid": "允许复用过期凭证。"}),
            ({"conditions": "需要人工授权"}, {"conditions": "免人工授权"}),
            ({"version": "v1"}, {"version": "v2"}), ({"exceptions": "另签"}, {"exceptions": "免签"}),
            ({"action": "最多重试 3 次。"}, {"action": "最多重试 5 次。"}),
            ({"action": "先校验后写入。"}, {"action": "先写入后校验。"}),
            ({"action": "禁止重试。"}, {"action": "可以重试。"}),
            ({"action": "对结果进行核对。"}, {"action": "对结果不进行核对。"}),
            ({"check": "结果必须为 3 条。"}, {"check": "结果必须为 4 条。"}),
            ({"check": "确认产生退款。"}, {"check": "确认不产生退款。"}),
            ({"check": "先核对金额再写入。"}, {"check": "先写入再核对金额。"}),
        ]:
            with self.subTest(left=left, right=right):
                self.save("first", "project:cash", **left)
                self.save("second", "project:sales", **right)
                reconcile_project_methods(self.memory)
                self.assertFalse(self.cards())

    def test_project_key_requires_the_actual_workspace_and_review_even_if_the_title_matches(self):
        first = self.save("first", "project:cash", cwd="D:/other")
        self.save("second", "project:shop")
        self.mark(first, scope_label="cash")
        reconcile_project_methods(self.memory)
        self.assertFalse(self.cards())
        with self.memory.db:
            self.memory.db.execute("INSERT INTO admission_scope_aliases VALUES(?,?,?)",
                                   ("D:/other", "project:cash", "owner"))
        self.mark(first, key="D:/other")
        reconcile_project_methods(self.memory)
        self.assertEqual(len(self.cards()), 1)

    def test_same_global_conditions_and_parallel_checks_are_merged_across_folders(self):
        first = self.save("first", "project:cash", when="导出课件时。", action="核对页码和备注。")
        self.mark(first)
        self.save("second", "project:shop", when="当导出课件时，", action="检查备注与页码。")
        reconcile_project_methods(self.memory)
        self.assertEqual(len(self.cards()), 1)
        path = self.vault / "other-guide.md"
        body = "导出课件时，核查备注与页码。禁止复用过期凭证。"
        path.write_text(markdown(dict(scope="global", type="procedure"), body), encoding="utf8")
        review(self.memory.db, parse_note(path, self.vault), "reference", "global", "owner", {"reviewed": True})
        self.memory.catalog_changed(path)
        reconcile_project_methods(self.memory)
        self.assertFalse(self.cards())
