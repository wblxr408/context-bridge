"""End-to-end owner maintenance in a private service home and vault."""

import json
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
# ruff: noqa: E402 -- app modules use the repository's direct-import convention.
from admission import review
from knowledge_lifecycle import build_view
from learning_origin import project_candidate
from memory_runtime import MemoryRuntime, markdown, parse_note

DAY = 86400
START = 1796083200


class Online(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "service"
        self.vault = Path(temp.name) / "vault"
        self.vault.mkdir()
        self.m = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False)
        self.addCleanup(self.m.close)
        self.db = self.m.db
        (self.home / "config.json").write_text(
            json.dumps(dict(vault=str(self.vault), memory_models=False, resource_manager={"enabled": True})),
            encoding="utf8",
        )

    def note(self, name, body="cobalt", scope="alpha", managed=True, proof=None, **fields):
        meta = dict(type="decision", status="accepted", scope=scope, permalink="main/" + name)
        if managed:
            meta["managed_by"] = "engineering-memory"
        meta.update(fields)
        path = self.vault / (name + ".md")
        path.write_text(markdown(meta, body), encoding="utf8")
        n = parse_note(path, self.vault)
        review(self.db, n, "accepted", scope, "owner evidence", proof or {"current_spans": [body]})
        return next(x for x in self.m.notes() if x["path"] == n["path"])

    def claim(self, name, value, **fields):
        return self.note(name, "timeout " + value, subject="api", predicate="timeout", value=value, **fields)

    def trivia(self, name="temp", **fields):
        return self.note(name, type="progress", ephemeral=True, **fields)

    def hits(self, history=False):
        return {
            x["permalink"]
            for x in self.m.recall("cobalt", scope="alpha", include_history=history, mode="text", limit=30)[
                "results"
            ]
        }

    def cli(self, *args):
        call = subprocess.run(
            [sys.executable, str(APP / "memory_cli.py"), *args, "--home", str(self.home)],
            capture_output=True,
            encoding="utf8",
        )
        self.assertEqual(call.returncode, 0, call.stderr)
        return json.loads(call.stdout)

    def test_interval_conflict_and_boundary(self):
        a = self.claim("a", "120s", valid_from="2026-12-01", valid_to="2026-12-15")
        b = self.claim("b", "180s", valid_from="2026-12-10")
        at = datetime(2026, 12, 12, tzinfo=timezone.utc)
        self.assertEqual({s["state"] for s in build_view([a, b], at).values()}, {"disputed"})
        a["meta"]["valid_to"] = "2026-12-10"
        view = build_view([a, b], at)
        self.assertEqual(view["a.md"]["state"], "expired")
        self.assertTrue(view["b.md"]["usable_as_current"])

    def test_origin(self):
        for kind in (
            "project_retrospective",
            "reusable_method",
            "reusable_method_candidate",
            "project_lifecycle_event",
            "quarantine_manifest",
            "retention_tombstone",
            "dedup_resolution",
        ):
            for payload in (
                markdown({"type": kind}, "relearn"),
                json.dumps({"type": kind, "text": "relearn"}),
            ):
                with self.subTest(kind=kind):
                    projected = project_candidate({"kind": "document", "final": payload})
                    self.assertFalse(projected["_origin"]["eligible_for_learning"])
                    self.assertEqual(projected["final"], "")

    def test_cli_visibility_and_history(self):
        self.note("architecture", managed=False, rationale="latency")
        self.note("shared", scope="global")
        self.assertIn("main/architecture", self.hits())
        self.assertEqual(
            self.cli("project-complete", "--scope", "alpha", "--expected-revision", "1", "--reason", "done")[
                "state"
            ],
            "completed",
        )
        self.assertEqual(self.hits(), {"main/shared"})
        self.assertEqual(self.m.project_lifecycle_revision("ALPHA"), 2)
        self.assertEqual(self.cli("project-status", "--scope", "alpha")["state"], "completed")
        summary = self.cli("project-archive", "--scope", "alpha")
        self.assertIn(summary["permalink"], self.hits(True))
        self.assertIn("main/architecture", self.hits(True))
        self.cli("project-reopen", "--scope", "alpha", "--reason", "change")
        self.assertEqual(self.hits(), {"main/architecture", "main/shared"})

    def method(self, name, *, scope="alpha", check="Check the debit",
               action="Deduplicate cobalt receipts", **fields):
        parts = ["When fulfilling a request", action, "Exclude invalid receipts", check]
        self.note(
            name, "\n\n".join(parts), scope=scope, type="procedure", status="verified",
            proof=dict(
                current_spans=parts, rule_roles=["when", "action", "avoid", "verify"],
                review_method="scoped_consumer_evidence", verification={"tests": [check]},
                effective_metadata={"status": "verified", "verified_at": datetime.now(timezone.utc).isoformat()},
            ),
            **fields,
        )

    def test_close_reviews_local_methods_once(self):
        self.method("first")
        self.method("repeat", check="Check concurrent debits")
        self.method("restricted", exceptions="Manual receipts")
        self.method("external", scope="beta", check="Other private verification")
        self.method("expired", valid_to="2000-01-01")
        self.method("example", acceptance_fixture=True)
        self.note("decision", "cobalt retention period", managed=False)
        args = ("project-complete", "--scope", "alpha", "--reason", "delivered", "--expected-revision", "1")
        result = self.cli(*args)
        self.assertIn("retrospective", result)
        archive = result["retrospective"]
        self.assertEqual(archive["summary_revision"], 1)
        self.assertEqual(len(archive["methods"]), 2)
        general = next(item for item in archive["methods"] if not item["conditions"])
        self.assertEqual(general["rule"]["avoid"], ["Exclude invalid receipts"])
        self.assertEqual(set(general["rule"]["verify"]), {"Check the debit", "Check concurrent debits"})
        self.assertEqual({item["source"] for item in general["evidence"]}, {"main/first", "main/repeat"})
        self.assertTrue(all(item["review"] for item in general["evidence"]))
        self.assertEqual([m["conditions"] for m in archive["methods"] if m["conditions"]],
                         [{"exceptions": "Manual receipts"}])
        cold = parse_note(self.vault / archive["path"], self.vault)
        self.assertEqual(cold["scope"], "alpha")
        self.assertIn("cobalt retention period", cold["content"])
        self.assertNotIn("Other private verification", cold["content"])
        self.assertFalse(self.hits())
        self.assertFalse(self.m.recall("cobalt", scope="gamma", mode="text")["results"])
        again = self.cli(*args)
        self.assertEqual((again["event_id"], again["retrospective"]), (result["event_id"], archive))
        self.assertEqual(self.cli("project-archive", "--scope", "alpha"), archive)
        self.assertEqual(self.cli("project-status", "--scope", "alpha")["lifecycle_revision"], 2)

    def test_retire_without_verified_evidence_has_no_empty_history(self):
        parts = ["On timeout", "Retry cobalt", "Check reply"]
        self.note("draft", "\n\n".join(parts), type="procedure", status="verified",
                  proof=dict(current_spans=parts, rule_roles=["when", "action", "verify"]))
        self.trivia()
        args = ("project-retire", "--scope", "alpha", "--reason", "offline")
        self.assertEqual(self.cli(*args)["state"], "retired")
        self.assertEqual(self.cli(*args)["lifecycle_revision"], 2)
        summary = self.cli("project-archive", "--scope", "alpha")
        self.assertEqual((summary["methods"], summary["path"]), ([], None))
        self.assertEqual(self.hits(True), {"main/draft", "main/temp"})
        self.assertFalse([n for n in self.m.notes() if n["meta"].get("type") == "project_retrospective"])

    def test_new_closure_after_reopen_starts_a_new_review(self):
        self.method("first")
        args = ("project-retire", "--scope", "alpha", "--reason", "end")
        first = self.cli(*args)
        self.assertIn("retrospective", first)
        previous = first["retrospective"]
        self.assertEqual(len(previous["methods"]), 1)
        self.assertIn(previous["permalink"], self.hits(True))
        self.cli("project-reopen", "--scope", "alpha", "--reason", "new work")
        self.assertEqual(self.hits(), {"main/first"})
        self.method("second", check="Verify recovery")
        next_close = self.cli(*args)
        self.assertEqual(next_close["lifecycle_revision"], 4)
        revised = next_close["retrospective"]
        self.assertEqual(revised["summary_revision"], 2)
        self.assertEqual(revised["permalink"], previous["permalink"])
        self.assertEqual(len(revised["methods"][0]["evidence"]), 2)

    def test_cli_can_resume_an_owner_closed_project_without_a_second_closure(self):
        import project_lifecycle as p

        self.method("current")
        self.method("local", check=r"Verify C:\Users\alice\workspace")
        first = p.complete_project(self.db, "alpha", reason="done", expected_revision=1,
                                   origin={"actor": "owner"}, event_id="owner-done")
        args = ("project-complete", "--scope", "alpha", "--reason", "already delivered")
        resumed = self.cli(*args)
        self.assertEqual(resumed["event_id"], first["event_id"])
        self.assertEqual(resumed["retrospective"]["methods"][0]["rule"]["verify"], ["Check the debit"])
        self.assertEqual(self.cli("project-status", "--scope", "alpha")["reason"], "done")
        self.assertNotIn("alice", json.dumps(resumed))
        self.note("current", "updated project decision", managed=False)
        revised = self.cli(*args)["retrospective"]
        self.assertEqual(revised["methods"], [])
        self.assertEqual(revised["summary_revision"], 2)
        self.assertNotIn("Deduplicate cobalt receipts",
                         parse_note(self.vault / revised["path"], self.vault)["content"])
        with self.assertRaisesRegex(ValueError, "lifecycle_revision_mismatch"):
            p.close_project(self.m, "alpha", retire=False, reason="stale", expected_revision=0)

    def cross_project(self):
        return [n for n in self.m.notes() if n["scope"] == "global" and n["meta"].get("type") == "reusable_method"]

    def test_cross_project_reference_requires_two_proofs_and_retracts_on_revocation(self):
        import project_lifecycle as p

        self.method("internal-order-id")
        args = ("project-complete", "--scope", "alpha", "--reason", "end")
        self.cli(*args)
        self.assertEqual(self.cross_project(), [])
        self.method("internal-retry-id", scope="beta", check="Confirm the settlement")
        self.cli(*args)
        cards = self.cross_project()
        self.assertEqual(len(cards), 1)
        item = cards[0]
        self.assertEqual(item["_admission"]["decision"], "reference")
        self.assertFalse(item["meta"]["auto_inject"])
        self.assertIn("When fulfilling a request", item["content"])
        self.assertIn("Deduplicate cobalt receipts", item["content"])
        self.assertIn("Exclude invalid receipts", item["content"])
        raw = (self.vault / item["path"]).read_text(encoding="utf8")
        for value in ("internal-order-id", "internal-retry-id", "alpha", "beta", "Confirm the settlement"):
            self.assertNotIn(value, raw)
        self.assertFalse(self.m.recall("cobalt", scope="gamma", mode="text")["results"])
        before = item["_admission"]["review_id"]
        self.cli(*args)
        self.assertEqual([n["_admission"]["review_id"] for n in self.cross_project()], [before])
        held = next(n for n in self.m.notes() if n["permalink"] == "main/internal-retry-id")
        review(self.db, held, "rejected", "beta", "revoked", {"reviewed": True})
        self.assertEqual(p.reconcile_project_methods(self.m)["withdrawn"], [item["path"]])
        self.assertFalse(self.cross_project())
        self.assertFalse(self.m.recall("cobalt", scope="gamma", mode="text", include_history=True)["results"])

    def test_cross_project_reference_preserves_other_authors_and_ignores_secrets(self):
        import project_lifecycle as p

        self.method("one")
        self.method("two", scope="beta", check="Check the retry")
        self.cli("project-retire", "--scope", "alpha", "--reason", "done")
        cards = self.cross_project()
        self.assertEqual(len(cards), 1)
        card = self.vault / cards[0]["path"]
        with card.open("a", encoding="utf8") as f:
            f.write("\nManual qualification.\n")
        self.method("one", check="Check token=private-value")
        result = p.reconcile_project_methods(self.m)
        self.assertIn(cards[0]["path"], result["blocked"])
        self.assertIn("Manual qualification.", card.read_text(encoding="utf8"))
        self.assertEqual(len(self.cross_project()), 1)
        bound = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False, session_scope="D:/work")
        self.addCleanup(bound.close)
        with self.assertRaises(PermissionError):
            p.reconcile_project_methods(bound)

    def test_cross_project_method_rejects_project_identity_conflicting_or_same_proofs(self):
        self.method("one")
        self.method("copy", scope="beta")
        args = ("project-retire", "--scope", "alpha", "--reason", "done")
        result = self.cli(*args)
        self.assertEqual(result.get("cross_project", {}).get("created"), [])
        self.assertFalse(self.cross_project())
        for check in ("Check alpha account", "Read C:/user/secret", "Check token=private-value"):
            self.method("copy", scope="beta", check=check)
            self.cli(*args)
            self.assertFalse(self.cross_project())
        self.method("copy", scope="beta", check="Verify ledger")
        self.method("different", scope="beta", check="Verify B", action="Never deduplicate cobalt receipts")
        self.cli(*args)
        self.assertFalse(self.cross_project())

    def test_same_method_lifecycle_reopen_and_fresh_evidence_update(self):
        import project_lifecycle as p

        self.method("one", scope="D:/a")
        self.method("two", scope="D:/b", check="Verify ledger")
        first = self.cli("project-complete", "--scope", "D:/a", "--reason", "completed")
        self.assertEqual(len(first["cross_project"]["created"]), 1)
        path = first["cross_project"]["created"][0]
        self.method("new", scope="D:/west", check="Check records")
        self.assertEqual(p.reconcile_project_methods(self.m)["updated"], [path])
        self.assertEqual([n["path"] for n in self.cross_project()], [path])
        self.assertEqual(self.cli("project-reopen", "--scope", "D:/a", "--reason", "resumed")[
            "cross_project"]["withdrawn"], [path])
        self.assertFalse(self.cross_project())

    def test_proofs_are_rechecked_even_before_a_delayed_source_notification(self):
        import project_lifecycle as p

        self.method("one")
        self.method("two", scope="beta", check="Verify ledger")
        p.complete_project(self.db, "alpha", reason="done")
        listener = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False, catalog_events=True)
        self.addCleanup(listener.close)
        first = p.reconcile_project_methods(listener)["created"]
        self.assertEqual(len(first), 1)
        with (self.vault / "two.md").open("a", encoding="utf8") as f:
            f.write("Only for a single run.\n")
        self.assertEqual(p.reconcile_project_methods(listener)["withdrawn"], first)
        self.assertFalse(self.cross_project())

    def test_authored_cross_project_lesson_is_not_duplicated(self):
        self.method("one")
        self.method("two", scope="beta", check="Verify ledger")
        directory = self.vault / "engineering" / "cross-project-methods"
        directory.mkdir(parents=True)
        original = self.note("engineering/cross-project-methods/owner",
                             "When fulfilling a request\nDeduplicate cobalt receipts\nExclude invalid receipts",
                             scope="global", managed=False)
        self.cli("project-retire", "--scope", "alpha", "--reason", "done")
        self.assertFalse(self.cross_project())
        self.assertEqual(self.hits(), {original["permalink"]})

    def test_listener_archives_only_confirmed_closures_once_then_refreshes_changes(self):
        import project_lifecycle as p

        self.method("first")
        self.note("decision", "Keep the cobalt ledger", managed=False)
        p.complete_project(self.db, "alpha", reason="confirmed")
        first = p.reconcile_projects(self.m)
        histories = [n for n in self.m.notes() if n["meta"].get("type") == "project_retrospective"]
        self.assertEqual(len(histories), 1)
        self.assertIn("Keep the cobalt ledger", histories[0]["content"])
        self.assertIn("Deduplicate cobalt receipts", histories[0]["content"])
        self.assertEqual(first["retrospectives"]["alpha"]["summary_revision"], 1)
        self.assertFalse(p.reconcile_projects(self.m)["retrospectives"])
        self.note("decision", "Use the corrected cobalt ledger", managed=False)
        self.assertEqual(p.reconcile_projects(self.m)["retrospectives"]["alpha"]["summary_revision"], 2)
        histories = [n for n in self.m.notes() if n["meta"].get("type") == "project_retrospective"]
        self.assertEqual(len(histories), 1)
        self.assertIn("Use the corrected cobalt ledger", histories[0]["content"])

    def test_manual_retrospective_changes_are_not_overwritten_by_the_listener(self):
        import project_lifecycle as p

        self.note("decision", "Keep the cobalt ledger")
        args = self.cli("project-complete", "--scope", "alpha", "--reason", "finished")
        target = self.vault / args["retrospective"]["path"]
        with target.open("a", encoding="utf8") as f:
            f.write("Additional owner constraint.\n")
        self.note("decision", "Use the corrected ledger")
        self.assertEqual(p.reconcile_projects(self.m).get("blocked_retrospectives"), ["alpha"])
        self.assertIn("Additional owner constraint.", target.read_text(encoding="utf8"))

    def test_probe_outage_and_reappearance(self):
        import project_lifecycle as p

        root = self.home / "missing"
        with self.db:
            self.db.execute(
                "INSERT INTO admission_scope_aliases VALUES(?,?,?)", (str(root), "alpha", "owner")
            )
        p.reconcile_projects(self.m, now=START)

        def status():
            return p.project_status(self.db, "alpha")

        self.assertEqual(status()["state"], "missing_observed")

        def denied(path):
            raise PermissionError()

        for fn in (denied, lambda path: False):
            p.reconcile_projects(self.m, now=START + 9 * DAY, probe_fn=fn)
        self.assertEqual(status()["missing_observations"], 1)
        self.assertEqual(
            self.db.execute("SELECT missing_streak FROM project_workspace_instances").fetchone()[0], 1
        )
        p.reconcile_projects(self.m, now=START + 10 * DAY)
        p.reconcile_projects(self.m, now=START + 11 * DAY)
        self.assertEqual(status()["state"], "retired_candidate")
        self.trivia()
        with self.assertRaises(ValueError):
            p.quarantine_eligible(self.m, "alpha")
        root.mkdir()
        p.reconcile_projects(self.m, now=START + 12 * DAY)
        self.assertEqual(status()["state"], "active")
        self.assertEqual(status()["missing_observations"], 0)
        root.rmdir()
        with self.db:
            self.db.execute(
                "INSERT INTO admission_scope_aliases VALUES(?,?,?)", (str(self.vault), "alpha", "owner")
            )
        p.reconcile_projects(self.m, now=START + 13 * DAY)
        self.assertEqual(status()["state"], "active")

    def test_event_receipt_and_cas(self):
        import project_lifecycle as p

        self.trivia()
        event = dict(
            event_id="owner-1",
            project_id="alpha",
            event_type="complete",
            expected_revision=1,
            reason="done",
            origin={"actor": "owner"},
        )
        first = p.apply_lifecycle_event(self.db, event)
        self.assertEqual(first["applied_revision"], 2)
        with self.assertRaises(ValueError):
            p.retire_project(self.db, "alpha", reason="late", expected_revision=1)
        p.reconcile_projects(self.m)
        self.assertEqual(
            self.db.execute("SELECT decision FROM knowledge_triage_records").fetchone()[0],
            "quarantine_candidate",
        )
        p.reopen_project(self.db, "alpha", reason="new")
        again = p.apply_lifecycle_event(self.db, event)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["applied_revision"], first["applied_revision"])
        self.assertEqual(self.m.project_lifecycle_revision("alpha"), 3)
        with self.assertRaisesRegex(ValueError, "event_identity_conflict"):
            p.apply_lifecycle_event(self.db, dict(event, reason="other"))

    def test_scoring_dependencies_and_cold_summary(self):
        import project_lifecycle as p

        parts = [
            "On timeout",
            r"Retry C:\Users\alice\private /home/alice/db token=sensitive-key",
            "Check response",
        ]
        self.note(
            "method",
            "\n\n".join(parts),
            type="procedure",
            status="verified",
            proof=dict(current_spans=parts, rule_roles=["when", "action", "verify"]),
        )
        self.note("decision", managed=False, rationale="rejected shared workers")
        self.note("human", managed=False, type="note", obsolete=True)
        self.trivia("pin", pinned=True)
        self.trivia("dispute", status="disputed")
        self.trivia("live", session_id="s1")
        (self.home / "checkpoint-lifecycle.json").write_text(
            json.dumps(dict(schema=1, active_sessions=["s1"]))
        )
        self.trivia("used")
        self.note("reader", scope="beta", depends_on=["main/used"])
        self.trivia()
        p.retire_project(self.db, "alpha", reason="done")
        report = p.triage_project(self.m, "alpha")
        self.assertEqual(
            report["counts"], dict(reusable_candidate=1, archive_historical=1, quarantine_candidate=1, hold=5)
        )
        sanitized = self.db.execute(
            "SELECT sanitized_method_json FROM knowledge_triage_records WHERE path='method.md'"
        ).fetchone()[0]
        self.assertEqual(json.loads(sanitized)["verify"], ["Check response"])
        for private in ("alice", "private", "sensitive-key"):
            self.assertNotIn(private, sanitized)
        self.assertFalse(self.m.recall("Retry", scope="beta")["results"])
        summary = p.archive_project_history(self.m, "alpha")
        self.assertEqual(p.archive_project_history(self.m, "alpha")["summary_revision"], 1)
        cold = parse_note(self.vault / summary["path"], self.vault)
        self.assertTrue(cold["meta"]["historical"])
        self.assertFalse(cold["meta"]["auto_inject"])
        self.assertEqual([b["permalink"] for b in cold["meta"]["source_bindings"]], ["main/decision"])
        self.note("decision", "another design", managed=False)
        self.assertEqual(p.archive_project_history(self.m, "alpha")["summary_revision"], 2)
        target = self.vault / summary["path"]
        target.write_text("owner notes", encoding="utf8")
        with self.assertRaises((ValueError, FileExistsError)):
            p.archive_project_history(self.m, "alpha")
        self.assertEqual(target.read_text(), "owner notes")
        self.assertEqual(
            [x["path"] for x in p.quarantine_eligible(self.m, "alpha")["quarantined"]], ["temp.md"]
        )

    def caches(self, name):
        from derived_pages import TABLES
        from hook_delivery import _table

        with self.db:
            for sql in TABLES:
                self.db.execute(sql)
            _table(self.db)
            self.db.execute("INSERT INTO memory_page_current VALUES('guide','1',NULL)")
            self.db.execute(
                "INSERT INTO memory_page_versions VALUES('guide','1',?,NULL)",
                (json.dumps({"citations": ["main/" + name]}),),
            )
            self.db.execute(
                "INSERT INTO memory_hook_deliveries(identity,receipt,bindings) VALUES('h','r',?)",
                (json.dumps([{"path": name + ".md", "source": "main/" + name}]),),
            )

    def invalidated(self):
        self.assertTrue(self.db.execute("SELECT invalid_reason FROM memory_page_current").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM memory_hook_deliveries").fetchone()[0], 0)

    def prepare(self):
        import project_lifecycle as p

        self.trivia()
        p.complete_project(self.db, "alpha", reason="finished")
        p.triage_project(self.m, "alpha")
        return p

    def test_quarantine_restore_purge_and_tombstone(self):
        p = self.prepare()
        path = self.vault / "temp.md"
        original = path.read_bytes()
        self.caches("temp")
        p.quarantine_eligible(self.m, "alpha", dry_run=True)
        self.assertEqual(path.read_bytes(), original)
        op = p.quarantine_eligible(self.m, "alpha", now=START)["quarantined"][0]
        self.invalidated()
        self.assertNotIn("main/temp", self.hits(True))
        path.write_text("occupied")
        with self.assertRaises(FileExistsError):
            p.restore_quarantined(self.m, op["operation_id"])
        self.assertEqual(path.read_text(), "occupied")
        path.unlink()
        p.restore_quarantined(self.m, "main/temp")
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("main/temp", self.hits(True))
        op = p.quarantine_eligible(self.m, "alpha", now=START)["quarantined"][0]
        self.assertFalse(p.purge_expired(self.m, now=START + 29 * DAY)["purged"])
        self.assertEqual(len(p.purge_expired(self.m, now=START + 30 * DAY)["purged"]), 1)
        self.assertFalse(Path(op["quarantine_path"]).exists())
        self.assertEqual(
            json.loads(self.db.execute("SELECT document FROM admission_reviews").fetchone()[0]),
            {"purged": True, "operation_id": op["operation_id"]},
        )
        p.reopen_project(self.db, "alpha", reason="new")
        path.write_bytes(original)
        self.assertEqual(self.m.governance()["records"][0]["state"], "tombstoned")
        self.assertNotIn("main/temp", self.hits(True))

    def test_changed_review_document_and_reopen_block_deletion(self):
        p = self.prepare()
        path = self.vault / "temp.md"
        review(self.db, parse_note(path, self.vault), "accepted", "alpha", "new review", {"checked": True})
        self.assertFalse(p.quarantine_eligible(self.m, "alpha")["quarantined"])
        p.triage_project(self.m, "alpha")
        prior = path.read_bytes()
        path.write_bytes(prior + b"edited")
        self.assertFalse(p.quarantine_eligible(self.m, "alpha")["quarantined"])
        path.write_bytes(prior)
        op = p.quarantine_eligible(self.m, "alpha", now=START)["quarantined"][0]
        self.note("reader", scope="beta", depends_on="main/temp")
        self.assertTrue(p.purge_expired(self.m, now=START + 32 * DAY)["blocked"])
        (self.vault / "reader.md").unlink()
        p.reopen_project(self.db, "alpha", reason="new")
        self.assertTrue(p.purge_expired(self.m, now=START + 33 * DAY)["blocked"])
        self.assertEqual(Path(op["quarantine_path"]).read_bytes(), prior)

    def test_evidence_units_polarity_and_scope(self):
        import knowledge_dedup as d

        a = self.claim("a", "120 seconds")
        b = self.claim("b", "2 minutes")
        self.assertEqual(d.resolve_candidate(self.db, a, [a])["action"], "NOOP")
        result = d.resolve_candidate(self.db, b, [a])
        self.assertEqual(result["action"], "MERGE")
        self.assertEqual(set(result["evidence_sources"]), {"main/a", "main/b"})
        self.assertEqual(d.resolve_candidate(self.db, b, [a])["action"], "NOOP")
        c = self.claim("c", "120s", scope="beta")
        self.assertEqual(d.resolve_candidate(self.db, c, [a])["action"], "TRANSFER_CANDIDATE")
        self.assertEqual(d.normalize_typed_value("1024 B"), d.normalize_typed_value("1 KB"))
        self.assertNotEqual(d.normalize_typed_value("1 kB"), d.normalize_typed_value("1 KiB"))
        for x, y in (("version 1.10", "version 1.1"), ("v2.0", "v2.0.1")):
            self.assertNotEqual(d.normalize_typed_value(x), d.normalize_typed_value(y))
        win = self.claim("win", "允许自动删除", applicability="Windows")
        linux = self.claim("linux", "禁止自动删除", applicability="Linux")
        self.assertEqual(d.resolve_candidate(self.db, linux, [win])["action"], "SPLIT")
        no = self.claim("no", "禁止自动删除", applicability="Windows")
        self.assertEqual(d.resolve_candidate(self.db, no, [win])["action"], "CONFLICT")
        self.assertTrue(
            all(
                not r["usable_as_current"]
                for r in self.m.governance()["records"]
                if r["path"] in {"win.md", "no.md"}
            )
        )

    def test_correction_preserves_knowledge_time(self):
        import knowledge_dedup as d

        a = self.claim("a", "120s", valid_from="2026-12-01", automatic_capture=True)
        b = self.claim("b", "180s", valid_from="2026-12-10", status="verified", type="correction")
        self.assertEqual(d.resolve_candidate(self.db, a, [], now="2026-12-01")["action"], "ADD")
        self.caches("a")
        result = d.resolve_candidate(self.db, b, [a], now="2026-12-14")
        self.assertEqual(result["action"], "SUPERSEDE")
        self.invalidated()

        def values(day, known):
            return [
                x["value_text"]
                for x in d.query_assertions(
                    self.db, scope="alpha", effective_at="2026-12-" + day, known_at="2026-12-" + known
                )
            ]

        self.assertEqual(values("12", "12"), ["120s"])
        self.assertEqual(values("12", "15"), ["180s"])
        self.assertEqual(values("09", "15"), ["120s"])
        self.assertEqual(values("10", "14"), ["180s"])
        states = {x["path"]: x["state"] for x in self.m.governance()["records"]}
        self.assertEqual(states, {"a.md": "superseded", "b.md": "current"})

    def test_propose_review_and_adjacent_intervals(self):
        import knowledge_dedup as d

        a = self.claim("owner", "120s", managed=False, valid_until="2026-12-10")
        original = (self.vault / "owner.md").read_bytes()
        b = self.claim("new", "180s", valid_from="2026-12-10")
        self.assertEqual(d.resolve_candidate(self.db, b, [a])["action"], "ADD")
        c = self.claim("change", "60s", valid_until="2026-12-10")
        self.assertEqual(d.resolve_candidate(self.db, c, [a])["action"], "PROPOSE")
        self.assertEqual((self.vault / "owner.md").read_bytes(), original)
        x, y = self.note("x", "Token refresh"), self.note("y", "Refresh access credentials")
        sim = {"x.md": [1, 0], "y.md": [0.9, 0.43589]}
        for _ in range(2):
            self.assertEqual(d.resolve_candidate(self.db, y, [x], vectors=sim)["action"], "REVIEW_CANDIDATE")
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM knowledge_dedup_candidates WHERE source_path='y.md'"
            ).fetchone()[0],
            1,
        )

    def test_git_sibling_outlives_registered_checkout(self):
        import project_lifecycle as p

        root = self.home / "source"
        linked = self.home / "linked"

        def git(*args):
            subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                cwd=self.home,
                check=True,
                capture_output=True,
            )

        git("init", str(root))
        git("-C", str(root), "commit", "--allow-empty", "-m", "initial")
        git("-C", str(root), "worktree", "add", "--detach", str(linked))
        with self.db:
            self.db.execute(
                "INSERT INTO admission_scope_aliases VALUES(?,?,?)", (str(linked), "alpha", "owner")
            )
        p.reconcile_projects(self.m)
        git("-C", str(root), "worktree", "remove", str(linked))
        p.reconcile_projects(self.m)
        self.assertEqual(p.project_status(self.db, "alpha")["state"], "active")
        self.assertEqual(
            {r[0] for r in self.db.execute("SELECT presence_state FROM project_workspace_instances")},
            {"present", "missing"},
        )

    def test_recovery_of_interrupted_move_and_modified_quarantine(self):
        import sqlite3

        p = self.prepare()
        with self.db:
            self.db.execute("""CREATE TRIGGER simulate_failure BEFORE DELETE ON memory_catalog_notes
                BEGIN SELECT RAISE(ABORT, 'interrupted catalog write'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            p.quarantine_eligible(self.m, "alpha", now=START)
        with self.db:
            self.db.execute("DROP TRIGGER simulate_failure")
        p.reconcile_projects(self.m, now=START + DAY)
        self.assertFalse(self.hits(True))
        record = self.db.execute("SELECT * FROM knowledge_quarantine_records").fetchone()
        self.assertEqual(record["state"], "quarantined")
        copy = Path(record["quarantine_path"])
        original = copy.read_bytes()
        copy.write_bytes(original + b"tampered")
        self.assertEqual(p.purge_expired(self.m, now=START + 31 * DAY)["blocked"], [record["operation_id"]])
        self.assertFalse(self.db.execute("SELECT * FROM knowledge_retention_tombstones").fetchall())
        copy.write_bytes(original)
        p.restore_quarantined(self.m, record["operation_id"])
        self.assertEqual((self.vault / "temp.md").read_bytes(), original)
        self.assertIn("main/temp", self.hits(True))

    def test_active_note_and_hard_protections_survive_retirement(self):
        import project_lifecycle as p

        self.note(
            "active",
            type="pattern",
            status="verified",
            verified_at=datetime.now(timezone.utc).isoformat(),
            ephemeral=True,
        )
        self.trivia("multi", projects=["alpha", "beta"])
        self.trivia("busy", in_use=True)
        self.assertIn("main/active", self.hits())
        p.retire_project(self.db, "alpha", reason="retired")
        self.assertFalse(self.hits())
        p.triage_project(self.m, "alpha")
        with self.assertRaises(ValueError):
            p.quarantine_eligible(self.m, "alpha", expected_revision=1)
        moved = p.quarantine_eligible(self.m, "alpha", grace_days=0)
        self.assertEqual([r["path"] for r in moved["quarantined"]], ["active.md"])
        self.assertEqual(self.hits(True), {"main/multi", "main/busy"})
        p.purge_expired(self.m)
        p.reopen_project(self.db, "alpha", reason="returned")
        self.assertNotIn("main/active", self.hits())

    def test_online_scan_keeps_three_successive_corrections_and_consolidates_current_evidence(self):
        import knowledge_dedup as d

        self.claim("first", "120s", valid_from="2026-12-01", automatic_capture=True)
        self.claim(
            "second", "180s", valid_from="2026-12-10", type="correction", status="verified", date="2026-12-11"
        )
        self.claim(
            "third", "240s", valid_from="2026-12-13", type="correction", status="verified", date="2026-12-13"
        )
        d.scan_duplicates(self.m, scope="alpha", now="2026-12-14")
        self.assertEqual(
            [
                r["value_text"]
                for r in d.query_assertions(
                    self.db, scope="alpha", effective_at="2026-12-15", known_at="2026-12-15"
                )
            ],
            ["240s"],
        )
        self.assertEqual(
            [
                r["value_text"]
                for r in d.query_assertions(
                    self.db, scope="alpha", effective_at="2026-12-11", known_at="2026-12-15"
                )
            ],
            ["180s"],
        )
        self.assertEqual(self.cli("dedup-scan", "--scope", "alpha")["counts"], {"NOOP": 3})

    def test_contradictory_polarity_same_typed_value_and_unauthorized_evidence(self):
        import knowledge_dedup as d

        a = self.note("yes", "允许自动删除", fact_key="cleanup", value="自动删除")
        b = self.note("no", "禁止自动删除", fact_key="cleanup", value="自动删除")
        self.assertEqual(d.resolve_candidate(self.db, b, [a])["action"], "CONFLICT")
        self.assertFalse(self.m.recall("自动删除")["results"])
        c = self.note("copy", "允许自动删除", fact_key="cleanup", value="自动删除")
        review(self.db, c, "rejected", "alpha", "denied", {"verified": False})
        self.assertEqual(d.resolve_candidate(self.db, c, [a])["action"], "PROPOSE")
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM knowledge_assertion_evidence WHERE source_permalink='main/copy'"
            ).fetchone()
        )

    def test_cli_reconciliation_is_incremental_and_quarantine_checks_reviewed_bytes(self):
        self.trivia()
        self.cli("project-retire", "--scope", "alpha", "--reason", "done")
        self.assertEqual(self.cli("project-reconcile")["triaged"], {})
        self.trivia("second")
        self.assertEqual(self.cli("project-reconcile")["triaged"]["alpha"]["quarantine_candidate"], 2)
        path = self.vault / "temp.md"
        # A new BOM changes the physical original without changing the parsed document.
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
        result = self.cli("project-quarantine", "--scope", "alpha", "--dry-run")
        self.assertEqual(result["eligible"], ["second.md"])
        self.assertEqual(result["blocked"], ["temp.md"])

    def test_purge_removes_machine_text_from_ledger_and_derived_indexes(self):
        import knowledge_dedup as d

        p = self.prepare()
        d.scan_duplicates(self.m, scope="alpha")
        with self.db:
            self.db.execute("INSERT INTO memory_vectors VALUES('temp.md','v','local','[1]')")
            self.db.execute("INSERT INTO memory_document_topics VALUES('temp.md','v',?)", (b"body",))
            self.db.execute(
                """INSERT INTO memory_topic_points(path,offset,partition,token,vector)
                          VALUES('temp.md',0,'alpha','token',?)""",
                (b"body",),
            )
            self.db.execute("INSERT INTO memory_topic_members SELECT id,id,1 FROM memory_topic_points")
        p.quarantine_eligible(self.m, "alpha", grace_days=0)
        for table in (
            "memory_vectors",
            "memory_document_topics",
            "memory_topic_points",
            "memory_topic_members",
        ):
            self.assertEqual(self.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT partition FROM memory_topic_dirty").fetchone()[0], "alpha")
        self.assertEqual(len(p.purge_expired(self.m)["purged"]), 1)
        self.assertEqual(d.query_assertions(self.db, scope="alpha"), [])

    def test_semantic_vectors_are_local_and_scope_separated(self):
        import knowledge_dedup as d

        a = self.note("first", "Check the retry limit", value="120 seconds")
        b = self.note("second", "Retry budget", value="2 minutes")
        c = self.note("third", "Wait before retry", scope="beta", value="2 minutes")
        sim = {"first.md": [1, 0], "second.md": [0.96, 0.28], "third.md": [0.96, 0.28]}
        self.assertEqual(d.resolve_candidate(self.db, b, [a], vectors=sim)["action"], "MERGE")
        self.assertEqual(d.resolve_candidate(self.db, c, [a], vectors=sim)["action"], "TRANSFER_CANDIDATE")
        self.assertFalse(d.query_assertions(self.db, scope="beta"))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM knowledge_assertion_evidence").fetchone()[0], 2
        )

    def test_same_number_alone_is_not_an_equivalent_fact(self):
        import knowledge_dedup as d

        a = self.note("price", "cost per request", value="2")
        b = self.note("budget", "maximum concurrent requests", value="2")
        self.assertEqual(d.resolve_candidate(self.db, b, [a])["action"], "ADD")

    def test_conflict_after_second_review_does_not_rewrite_earlier_status(self):
        import knowledge_dedup as d

        a, b = self.claim("a", "120s"), self.claim("b", "180s")
        d.resolve_candidate(self.db, a, [], now="2026-12-01")
        d.resolve_candidate(self.db, b, [a], now="2026-12-10")

        def status(known):
            return [
                r["status"]
                for r in d.query_assertions(self.db, scope="alpha", known_at=known, effective_at="2026-12-12")
            ]

        self.assertEqual(status("2026-12-08"), ["ACTIVE"])
        self.assertEqual(status("2026-12-11"), ["DISPUTED", "DISPUTED"])
