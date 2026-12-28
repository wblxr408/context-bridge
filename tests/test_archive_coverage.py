"""The owner's archive audit can explain retention but cannot approve deletion."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from archive_classification import ArchiveIndex
from memory_runtime import MemoryRuntime, markdown

from archive_coverage import report


class Coverage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.index = ArchiveIndex(self.home)
        self.vault = self.home / "vault"
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False)
        self.addCleanup(self.memory.close)

    def save(self, name, day, body="private content", **extra):
        file = self.vault / name
        file.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(title=file.stem, agent="codex", session_id="sid", cwd="D:/acme",
                    type="codex_session", started=f"2026-02-{day:02d}T01:00:00Z")
        meta.update(extra)
        file.write_text(markdown(meta, body), encoding="utf8")
        self.memory.catalog_changed(file)

    def render(self):
        self.index.refresh(self.memory, reconcile=True)
        return json.loads(self.index.path.read_bytes())

    def test_exact_coverage_is_not_authorization_and_summary_is_private(self):
        self.save("history/old.md", 1)
        self.save("history/distinct.md", 2, "new requirement")
        self.save("history/current.md", 3, "private content\n\nnow complete")
        self.render()
        self.memory.db.execute("PRAGMA query_only=ON")
        brief = report(self.memory)
        self.assertEqual(brief.get("reasons"), {"reader_review_required": 1, "not_covered": 1})
        self.assertEqual((brief["total"], brief["covered"], brief["groups"]), (2, 1, 1))
        for secret in ("history", "acme", "old.md", "private content", "sid"):
            self.assertNotIn(secret, json.dumps(brief))
        full = report(self.memory, detail=True)
        self.assertNotIn("private content", json.dumps(full))
        self.assertEqual(full["folders"], [dict(project_key="d:/acme", folder="history",
                         archive_kind="snapshot", total=2, reasons=brief["reasons"])])
        self.assertEqual({i["path"]: i["covered_by"] for i in full["items"]},
                         {"history/old.md": "history/current.md", "history/distinct.md": None})
        self.assertEqual(brief, report(self.memory))

    def test_withdrawn_snapshot_cannot_supply_coverage_or_a_lesson(self):
        from admission import review
        from memory_runtime import parse_note
        from snapshot_learning import learn
        body = "## Observations\n- [decision] 按业务编号处理重复投递。\n## Verification\n实测只执行了一次。"
        self.save("first.md", 1, body)
        self.save("withdrawn.md", 2, body)
        self.save("current.md", 3, "independent recovery point")
        self.render()
        note = parse_note(self.vault / "withdrawn.md", self.vault)
        review(self.memory.db, note, "rejected", "D:/acme", "撤销错误来源", {"reviewer": "owner"})
        self.render()
        result = learn(self.memory, {}, detail=True)
        self.assertEqual(result["inspected"], ["first.md"])
        self.assertEqual([r["path"] for r in result["proposals"][0]["sources"]], ["first.md"])
        first = next(r for r in report(self.memory, detail=True)["items"] if r["path"] == "first.md")
        self.assertIsNone(first["covered_by"])

    def test_protected_dependencies_and_unrelated_sources(self):
        self.save("one.md", 1, pinned=True)
        self.save("two.md", 2)
        self.save("three.md", 3, active_session=True)
        self.save("four.md", 4, "changed", agent="")
        self.save("five.md", 5, "changed", agent="claude")
        self.save("six.md", 6, "critical")
        self.save("later.md", 7, "not critical\nprivate content")
        self.save("unrelated.md", 8, "critical", cwd="D:/other")
        self.save("other.md", 9, "critical", session_id="else")
        self.save("decision.md", 10, depends_on=["main/two"], type="decision")
        self.render()
        actual = {i["path"]: i["reason"] for i in report(self.memory, detail=True)["items"]}
        self.assertEqual(actual, {"one.md": "protected", "two.md": "dependency",
                                  "three.md": "active_session", "four.md": "unknown_identity",
                                  "five.md": "latest_recovery", "six.md": "not_covered"})

    def test_manifest_must_belong_to_this_vault_and_contain_only_relative_note_paths(self):
        self.save("old.md", 1)
        self.save("new.md", 2)
        data = self.render()
        for bad in (dict(data, vault=str(self.home / "other")), dict(data, version=True),
                    dict(data, entries={"../escape.md": data["entries"]["old.md"]}),
                    dict(data, entries={"C:/foreign.md": data["entries"]["old.md"]})):
            self.index.path.write_text(json.dumps(bad), encoding="utf8")
            self.assertFalse(report(self.memory, detail=True)["available"])

    def test_owner_only_and_existing_lease_prevents_positive_reader_review(self):
        self.save("a.md", 1)
        self.save("b.md", 2)
        self.render()
        state = self.home / "checkpoint-lifecycle.json"
        state.write_text(json.dumps(dict(schema=1, records={}, pinned=[], active_sessions=[],
                                         session_leases={"sid": {"job": {"expires": 2**36}}})), encoding="utf8")
        self.assertEqual(report(self.memory)["reasons"], {"active_session": 1})
        self.memory.session_scope = "d:/acme"
        with self.assertRaises(PermissionError):
            report(self.memory, detail=True)

    def test_invalid_checkpoint_identity_cannot_establish_coverage(self):
        self.save("one.md", 1, cwd="relative", scope="project:acme")
        self.save("two.md", 2, cwd="relative", scope="project:acme")
        self.save("active.md", 3, cwd="relative", scope="project:acme")
        self.render()
        result = report(self.memory)
        self.assertEqual(result["reasons"], {"unknown_identity": 2})
        self.assertEqual(result["covered"], 0)

    def test_stale_versions_and_non_session_kinds_do_not_count_as_copies(self):
        self.save("snap.md", 1)
        self.save("last.md", 2)
        self.save("stage.md", 3, type="checkpoint", status="completed")
        self.save("summary.md", 4, type="checkpoint_history", status="superseded")
        self.save("retired.md", 5, type="decision")
        data = self.render()
        entries = data["entries"]
        entries["retired.md"].update(archived=True, archive_kind="project")
        entries["page.md"] = dict(archived=True, archive_kind="snapshot", managed_page=True)
        entries["fact.md"] = dict(archived=True, archive_kind="snapshot", managed_observation=True)
        entries["prior.md"] = dict(archived=True, archive_kind="snapshot", merged_into="retired.md")
        self.index.path.write_text(json.dumps(data), encoding="utf8")
        self.save("last.md", 2, "other")
        result = report(self.memory, detail=True)
        # The later summary also archived last.md, whose catalog version then changed.
        self.assertEqual(result["kinds"], {"merged": 1, "project": 1, "snapshot": 5, "stage": 1})
        self.assertEqual(result["reasons"], {"latest_recovery": 1, "stage_review": 1,
                         "project_review": 1, "checkpoint_history": 1, "derived_page": 1,
                         "catalog_unverified": 1, "merge_source": 1, "derived_observation": 1})
        self.assertEqual(result["covered"], 0)

    def test_section_review_reports_position_without_exposing_text_or_approving_a_move(self):
        self.save("a.md", 1, "# First\n\n## Results\n\nprivate proof\n\n## Limits\nOnly 4")
        self.save("b.md", 2, "# Later\n## Results\nprivate proof\n\n## Limits\nOnly 5")
        self.save("c.md", 3, "## Other\nprivate proof\n\n## Limits\nNot only 4")
        self.save("d.md", 4, "# Empty\n\n## Results\n\n---\n")
        self.save("e.md", 5, "# Today\n## Results\nprivate proof\n\nAdded\n## Limits\n\nOnly 4")
        self.render()
        result = report(self.memory, detail=True)
        self.assertEqual(result.get("metrics"), dict(full=1, partial=1, missing=1, empty=1,
                                                     paragraphs=6, matched=3, unmatched=3))
        self.assertEqual(result["metrics"], report(self.memory)["metrics"])
        self.assertEqual(result["covered"], 0)
        self.assertEqual(result["reasons"], {"not_covered": 4})
        for text in ("Only 4", "private proof", "Results", "Limits"):
            self.assertNotIn(text, json.dumps(result))
        reviews = {item["path"]: item["review"] for item in result["items"]}
        self.assertEqual(reviews["a.md"], dict(status="full", compared_to="e.md",
                                              matched_lines=[5, 8], missing_lines=[]))
        self.assertEqual(reviews["b.md"]["missing_lines"], [6])
        self.assertEqual(reviews["c.md"]["missing_lines"], [2, 5])

    def test_no_stitching_duplicates_reordered_actions_or_foreign_evidence(self):
        original = "## Plan\nOne\n\nTwo\n\nTwo"
        self.save("source.md", 1, original)
        self.save("reverse.md", 2, "## Plan\nTwo\n\nTwo\n\nOne")
        self.save("subset.md", 3, "## Plan\nOne\n\nTwo")
        self.save("other.md", 4, original)
        data = self.render()
        data["entries"]["other.md"]["project_key"] = "project:foreign"
        self.index.path.write_text(json.dumps(data), encoding="utf8")
        result = report(self.memory, detail=True)
        row, = [item for item in result["items"] if item["path"] == "source.md"]
        self.assertEqual(row.get("review", {}).get("status"), "partial")
        self.assertEqual(row["review"]["compared_to"], "subset.md")
        self.assertEqual(row["review"]["missing_lines"], [6])
        self.assertIsNone(row["covered_by"])

    def test_fenced_code_and_nested_headings_do_not_launder_a_changed_scope(self):
        code = "~~~\n## Public\n\nUse 3\n~~~"
        self.save("old.md", 1, "## Private\n### Limits\nValue A\n\n" + code)
        self.save("new.md", 2, "## Public\n### Limits\nValue A\n\n" + code)
        self.render()
        row, = report(self.memory, detail=True)["items"]
        self.assertEqual(row.get("review", {}).get("missing_lines"), [3, 5])

    def test_repeated_sections_keep_named_ancestry_when_layout_changes(self):
        self.save("old.md", 1, "# Before\n## Progress\n\nFirst\n\nSecond", pinned=True)
        self.save("first.md", 2, "## Progress\nFirst")
        self.save("second.md", 3, "## Progress\nSecond")
        self.render()
        before = report(self.memory, detail=True)
        original, = [i for i in before["items"] if i["path"] == "old.md"]
        self.assertEqual(original["review"]["status"], "partial")
        self.save("final.md", 4, "# After\n### Progress\nFirst\n\nOther\n\nSecond")
        self.render()
        after = report(self.memory, detail=True)
        original, = [i for i in after["items"] if i["path"] == "old.md"]
        self.assertEqual(original["review"]["status"], "full")
        self.assertEqual(original["reason"], "protected")
        self.assertEqual(original["review"]["matched_lines"], [4, 6])
