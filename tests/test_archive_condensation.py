"""Observable owner maintenance, retention and withdrawal in a temporary service."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import admission
import project_lifecycle as projects
from memory_runtime import MemoryRuntime, markdown, parse_note
from knowledge_index import browse


class Archive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.vault = self.home / "vault"
        self.vault.mkdir()
        self.open()
        self.now = time.time()
        self.parts = ["并发重试退款时。", "按凭证流水号去重。", "不同流水号不得合并。", "实测同一凭证重放三次只入账一次。"]
        self.trace = "临时排查记录 cobalt-92815"

    def open(self):
        self.m = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False)
        self.addCleanup(self.m.close)

    def cli(self, *args):
        (self.home / "config.json").write_text(json.dumps({"vault": str(self.vault)}), encoding="utf8")
        script = Path(__file__).resolve().parents[1] / "app" / "memory_cli.py"
        cmd = [sys.executable, str(script), *args, "--home", str(self.home)]
        result = subprocess.run(cmd, capture_output=True, encoding="utf8")
        self.assertEqual(result.returncode, 0, result.stderr[-450:])
        return json.loads(result.stdout)

    def save(self, name="first", scope="cash", authorized=True, extra="", **meta):
        path = self.vault / (name + ".md")
        fields = dict(scope=scope, type="procedure", status="verified", managed_by="engineering-memory",
                      constraints="仅适用于单调递增的流水号。")
        fields.update(meta)
        if fields["status"] is None:
            del fields["status"]
        body = "\n\n".join(self.parts + [self.trace]) + extra
        path.write_text(markdown(fields, body), encoding="utf8")
        note = parse_note(path, self.vault)
        proof = dict(review_method="scoped_consumer_evidence", current_spans=self.parts,
                     verification={"tests": [name + "-private-check"]},
                     rule_roles=["when", "action", "avoid", "verify"],
                     effective_metadata=dict(status="verified", verified_at=datetime.now(timezone.utc).isoformat()))
        if authorized:
            proof["archive_discard_spans"] = [self.trace]
        admission.review(self.m.db, note, "accepted", scope, "consumer verification", proof)
        return admission.attach(self.m.db, [note])[0]["_admission"]["review_id"]

    def cards(self):
        return [n for n in self.m.notes() if n["meta"].get("type") == "reusable_method"]

    def tick(self, days=0):
        result = projects.reconcile_projects(self.m, now=self.now + days * 86400)
        projects.reconcile_project_methods(self.m)
        return result

    def close_project(self):
        projects.close_project(self.m, "cash", retire=False, reason="released")
        self.assertEqual(len(self.cards()), 1)

    def test_keep_a_reusable_method_through_restart_and_expiry_then_revoke(self):
        review = self.save()
        self.tick()
        self.assertTrue((self.vault / "first.md").exists())
        self.close_project()
        before, = self.cards()
        self.tick()
        self.assertFalse((self.vault / "first.md").exists(), "covered trace still in project history")
        self.assertFalse(self.tick(29)["purged"])
        self.assertEqual(self.tick(31)["purged"], 1)
        self.m.close()
        self.open()
        self.tick(32)
        card, = self.cards()
        self.assertEqual(card["path"], before["path"])
        self.assertIn("单调递增", card["content"])
        self.assertIn("三次只入账一次", card["content"])
        self.assertFalse(card["meta"]["auto_inject"])
        self.assertFalse(self.m.recall("凭证流水号", scope="other", mode="text")["results"])
        self.assertTrue(all(self.trace not in n["content"] for n in self.m.notes()))
        self.assertFalse(self.m.recall("cobalt", scope="cash", mode="text", include_history=True)["results"])
        method, = browse(self.m, None, library=True)["methods"]
        self.assertEqual([v["review"] for v in method["evidence"]], [review])
        for row in self.m.db.execute("SELECT document,evidence FROM admission_reviews"):
            self.assertNotIn(self.trace, str(tuple(row)))
        projects.revoke_compact(self.m, "cash", review)
        self.tick(33)
        self.assertFalse(self.cards())
        self.assertFalse(browse(self.m, None, library=True)["methods"])
        self.assertFalse([n for n in self.m.notes() if n["meta"]["type"] == "project_retrospective"])

    def test_partial_coverage_or_untrusted_permission_never_disposes_of_originals(self):
        self.save("manual", managed_by="other")
        self.save("unexpected", extra="\n\n延期的新限制")
        self.save("pinned", pinned=True)
        self.save("unapproved", authorized=False, archive_discard_spans=[self.trace])
        self.close_project()
        self.tick()
        self.assertEqual({n["path"] for n in self.m.notes() if n["scope"] == "cash"
                          and n["meta"]["type"] == "procedure"},
                         {"manual.md", "unexpected.md", "pinned.md", "unapproved.md"})

    def test_lost_summary_blocks_purge_and_restoration_prevents_automatic_reisolation(self):
        self.save()
        self.close_project()
        self.tick()
        self.assertFalse((self.vault / "first.md").exists())
        summary, = [n for n in self.m.notes() if n["meta"]["type"] == "project_retrospective"]
        (self.vault / summary["path"]).write_text("Owner edit", encoding="utf8")
        result = self.tick(33)
        self.assertEqual((result["blocked"], result["purged"]), (1, 0))
        projects.restore_quarantined(self.m, "main/first")
        self.tick(34)
        self.assertIn(self.trace, (self.vault / "first.md").read_text(encoding="utf8"))
        self.assertEqual(len(self.cards()), 1)

    def test_revoking_one_source_keeps_an_independent_method(self):
        original = self.save()
        second = self.save("second", "shop")
        self.close_project()
        self.tick()
        self.assertEqual(self.tick(31)["purged"], 1)
        projects.revoke_compact(self.m, "cash", original)
        self.tick(32)
        card, = self.cards()
        self.assertEqual(card["_admission"]["evidence"]["source_reviews"], [second])
        self.assertNotIn(self.trace, card["content"])

    def test_maintenance_reports_coverage_without_releasing_unreviewed_sources(self):
        from archive_classification import ArchiveIndex
        self.save(authorized=False)
        self.close_project()
        ArchiveIndex(self.home).refresh(self.m, reconcile=True)
        result = self.tick()
        self.assertTrue(result.get("coverage", {}).get("available"))
        self.assertEqual(result["condensed"], 0)
        self.assertIn(self.trace, (self.vault / "first.md").read_text(encoding="utf8"))

    def test_new_reader_in_a_closed_project_blocks_disposal(self):
        self.save()
        self.close_project()
        self.tick()
        self.assertFalse((self.vault / "first.md").exists())
        self.save("other", depends_on=["main/first"])
        result = self.tick(31)
        self.assertEqual(result["purged"], 0)
        self.assertEqual(result["blocked"], 1)

    def test_opt_in_applies_only_to_the_review_that_listed_its_discarded_text(self):
        self.save()
        self.save("unapproved", authorized=False, extra="\n\n人工备注")
        self.close_project()
        self.tick()
        self.assertFalse((self.vault / "first.md").exists())
        self.assertTrue((self.vault / "unapproved.md").exists())

    def test_review_specific_cli_preview_apply_and_withdrawal(self):
        review = self.save(authorized=False)
        self.close_project()
        args = ("--scope", "cash", "--review-id", str(review))
        self.assertFalse(self.cli("project-condense", *args, "--discard-paragraphs", "4")["eligible"])
        preview = self.cli("project-condense", *args, "--discard-paragraphs", "5")
        self.assertEqual(preview["eligible"], ["first.md"])
        self.assertIn(self.trace, (self.vault / "first.md").read_text(encoding="utf8"))
        confirmed = self.cli("project-condense", *args, "--discard-paragraphs", "5", "--apply")
        self.assertEqual(len(confirmed["quarantined"]), 1)
        self.assertEqual(self.tick(31)["purged"], 1)
        self.assertEqual(len(self.cards()), 1)
        self.assertTrue(self.cli("project-revoke-evidence", *args)["revoked"])
        self.assertTrue(self.cli("project-revoke-evidence", *args)["revoked"])
        self.assertFalse(self.cards())

    def test_unchanged_maintenance_does_not_republish_or_retriage(self):
        self.save()
        self.close_project()
        self.tick()
        self.tick(1)
        self.assertEqual(self.tick(2)["retrospectives"], {})

    def conflict(self):
        self.parts[1] = "按受理日期合并同类申请。"
        self.save("alternative", "market")

    def test_conflict_just_before_purge_keeps_the_last_recoverable_copy(self):
        self.save()
        self.close_project()
        self.tick()
        self.conflict()
        result = self.tick(31)
        self.assertEqual((result["blocked"], result["purged"]), (1, 0))
        self.assertFalse(self.cards())
        projects.restore_quarantined(self.m, "main/first")
        self.assertIn(self.trace, (self.vault / "first.md").read_text(encoding="utf8"))

    def test_conflict_hides_the_library_method_even_with_two_prior_sources(self):
        self.save()
        self.save("second", "shop")
        self.assertEqual(len(browse(self.m, None, library=True)["methods"]), 1)
        self.conflict()
        self.tick()
        self.assertFalse(self.cards())
        self.assertFalse(browse(self.m, None, library=True)["methods"])

    def test_damaged_quarantine_does_not_prevent_evidence_withdrawal(self):
        review = self.save()
        self.close_project()
        self.tick()
        path, = self.m.db.execute("SELECT quarantine_path FROM knowledge_quarantine_records").fetchone()
        Path(path).write_text("changed", encoding="utf8")
        self.assertTrue(projects.revoke_compact(self.m, "cash", review)["revoked"])
        self.tick()
        self.assertFalse(self.cards())
        self.assertEqual(self.tick(31)["blocked"], 1)

    def test_missing_receipt_is_not_permission_to_purge_an_ordinary_source(self):
        self.save()
        self.close_project()
        self.tick()
        with self.m.db:
            self.m.db.execute("DELETE FROM knowledge_compact_methods")
        report = projects.purge_expired(self.m, now=self.now + 31 * 86400)
        self.assertFalse(report["purged"])
        projects.restore_quarantined(self.m, "main/first")
        self.assertIn(self.trace, (self.vault / "first.md").read_text(encoding="utf8"))

    def test_closing_preserves_owner_discovery_before_condensation_and_keeps_the_project_cold(self):
        self.save(authorized=False)
        self.close_project()
        self.assertEqual(len(browse(self.m, None, library=True)["methods"]), 1)
        self.assertFalse(self.m.recall("凭证流水号", scope="cash", mode="text")["results"])

    def test_reopen_during_grace_period_never_deletes_the_original(self):
        self.save()
        self.close_project()
        self.tick()
        projects.reopen_project(self.m.db, "cash", reason="next release")
        self.assertEqual(self.tick(31)["blocked"], 1)
        projects.restore_quarantined(self.m, "main/first")
        self.assertIn(self.trace, (self.vault / "first.md").read_text(encoding="utf8"))

    def test_other_document_reusing_the_permalink_blocks_expiry_even_in_another_folder(self):
        self.save()
        self.close_project()
        self.tick()
        other = self.vault / "replacement.md"
        other.write_text(markdown(dict(permalink="main/first", type="decision", scope="shop"),
                                  "另一份独立文档"), encoding="utf8")
        self.assertEqual(self.tick(31)["blocked"], 1)
        self.assertIn("独立文档", other.read_text(encoding="utf8"))

    def test_explicit_review_works_without_a_status_in_the_markdown(self):
        self.save(status=None)
        self.close_project()
        self.tick()
        self.assertEqual(self.tick(31)["purged"], 1)
        self.assertEqual(len(self.cards()), 1)

    def test_owner_coverage_cli_includes_each_archived_source_once_no_text(self):
        from archive_classification import ArchiveIndex
        self.save()
        for day in (1, 2):
            path = self.vault / f"snap-{day}.md"
            meta = dict(type="codex_session", scope="cash", cwd="D:/cash", session_id="event",
                        agent="codex", started=f"2026-10-0{day}T09:00:00Z")
            path.write_text(markdown(meta, self.trace), encoding="utf8")
        self.m.catalog_reconcile()
        ArchiveIndex(self.home).refresh(self.m, reconcile=True)
        result = self.cli("project-coverage", "--detail")
        self.assertTrue(result["available"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["path"], "snap-1.md")
        self.assertEqual(result["total"], len(result["items"]))
        self.assertNotIn(self.trace, str(result))
