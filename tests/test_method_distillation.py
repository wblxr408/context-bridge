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
                     verification={"tests": [test or name]}, rule_roles=["when", "action", "avoid", "verify"],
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
