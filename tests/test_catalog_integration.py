import base64
import json
import random
import unittest

import test_vault_layers as fixtures


class CatalogIntegration(unittest.TestCase):
    setUp = fixtures.LayeredVault.setUp
    act = fixtures.LayeredVault.act
    build = fixtures.LayeredVault.build

    def note(self, number, title, body, claims=None):
        meta = {"project": "alpha", "status": "accepted"}
        if claims:
            meta["catalog_statements"] = claims
        self.source.execute(
            "insert into entity values(?,1,?,?,?,?,?,?,?)",
            (
                number,
                str(number),
                "main/alpha/" + str(number),
                f"notes/{number}.md",
                title,
                "note",
                json.dumps(meta),
                "2026-12-08",
            ),
        )
        self.source.execute(
            "insert into observation values(?,?,?,?)",
            (number * 10, number, "decision", body),
        )
        self.source.execute("insert into note_content values(?,?)", (number, body))

    def item(self, title):
        entries = self.act(layer="source", source=title)["items"]
        self.assertTrue(entries)
        return {k: entries[0][k] for k in ("key", "revision")}

    def test_upgrading_a_preexisting_historical_revision_recovers_its_statement(self):
        payload = {
            "text": "队列最多保留五份副本。",
            "title": "旧手册",
            "source_title": "旧手册",
            "category": "decision",
            "acl": ["alpha"],
            "guards": [],
            "state": "current",
            "cues": [],
            "evidence": [
                {
                    "source": "main/legacy",
                    "title": "旧手册",
                    "project": "alpha",
                    "anchor": "obs:5",
                    "quote": "队列最多保留五份副本。",
                    "line": 5,
                }
            ],
        }
        with self.reg.transaction() as db:
            db.execute(
                "insert into vc_entries values(?,?,?,?,?,?,?,?,?)",
                (
                    "team",
                    "legacy",
                    1,
                    "project",
                    "alpha",
                    "main/legacy",
                    json.dumps(payload),
                    "2026-01-01",
                    "2026-04-01",
                ),
            )
        self.reg = fixtures.OrgRegistry(self.reg.path)
        when = self.act("catalog-detail", key="legacy", revision=1)
        self.assertTrue(when["historical"])
        self.assertEqual(
            when["statement_export"][0]["references"][0]["snaks"]["P7"][0]["datavalue"][
                "value"
            ],
            payload["text"],
        )

    def test_same_body_survives_a_revision_with_independent_provenance(self):
        self.build()
        original = self.item("main/alpha/coverage")
        self.source.execute("update entity set title='目录核验' where id=1")
        self.build()
        latest = self.item("main/alpha/coverage")
        self.assertGreater(latest["revision"], original["revision"])
        first = self.act("catalog-detail", **original)
        last = self.act("catalog-detail", **latest)
        self.assertEqual(first["text"], last["text"])
        self.assertNotEqual(first["evidence"][0]["title"], last["evidence"][0]["title"])
        self.assertEqual(last["storage"]["body_revisions"], 2)
        with self.reg.transaction(write=False) as db:
            data = [
                json.loads(r[0])
                for r in db.execute(
                    "select data from vc_entries where key=?", (original["key"],)
                )
            ]
        self.assertFalse(
            any(first["text"] in json.dumps(v, ensure_ascii=False) for v in data)
        )

    def test_small_factual_edit_between_free_text_notes_is_queued_on_sync(self):
        self.note(3, "运行手册", "归档队列默认保留三份副本。")
        self.note(4, "交接说明", "归档队列默认保留五份副本。")
        self.build()
        a = self.item("main/alpha/3")
        pairs = self.act("catalog-compare", **a)["matches"]
        self.assertEqual(
            [(r["assessment"], r["right"]["quote"]) for r in pairs],
            [("possible_change", "归档队列默认保留五份副本。")],
        )
        self.assertEqual(self.act("catalog-detail", **a)["state"], "current")
        self.assertIn(
            a["key"], [i["key"] for i in self.act(layer="comparisons")["items"]]
        )

    def test_related_uses_authorized_semantic_sources_without_a_shared_word(self):
        from unittest.mock import patch

        self.note(3, "归档", "夜间自动归档。")
        self.note(4, "Maintenance", "The archive job runs overnight.")
        self.build()
        item = self.item("main/alpha/3")
        with (
            patch(
                "vault_verification.shared_sources",
                return_value=["main/alpha/4", "main/beta/coverage"],
                create=True,
            ),
            patch(
                "vault_verification.classify",
                side_effect=lambda _, ps: [{"label": "NOT_ENOUGH_INFO"} for p in ps],
            ),
        ):
            hits = self.act("catalog-related", **item, query="夜间自动归档。")["result"]
        self.assertEqual([h["statement"]["source"] for h in hits], ["main/alpha/4"])
        self.assertFalse(hits[0]["match"])

    def test_long_original_retains_its_last_evidence_sentence(self):
        tail = "尾注：全部判定均以原始记录为准。"
        body = "这是经核实的来源记录。" * 720 + tail
        self.note(3, "完整轨迹", body)
        self.build()
        item = self.item("main/alpha/3")
        detail = self.act("catalog-detail", **item)
        self.assertEqual(detail["text"], body)
        self.assertEqual(detail["evidence"][0]["quote"], body)

    def test_attachment_revision_reuses_chunks_and_both_downloads_open(self):
        self.build()
        item = self.item("main/alpha/coverage")
        original = random.Random(982).randbytes(700000)
        changed = b"new paragraph\n" * 180 + original

        def upload(body, base):
            return self.act(
                "catalog-attach",
                **item,
                name="trace.bin",
                base=base,
                content=base64.b64encode(body).decode(),
            )

        a = upload(original, 0)
        b = upload(changed, 1)
        self.assertLess(b["written_bytes"], len(changed) // 2)
        self.assertEqual(upload(changed, 1)["version"], b["version"])
        for version, expected in [(a["version"], original), (b["version"], changed)]:
            actual = self.act(
                "catalog-download", **item, name="trace.bin", version=version
            )
            self.assertEqual(base64.b64decode(actual["content"]), expected)
        self.assertEqual(len(self.act("catalog-detail", **item)["attachments"]), 2)

    def test_rationales_contexts_and_review_change_the_member_result(self):
        self.note(3, "发布报告", "旧V2在57图上的 pooled micro-F1 为93.70%。")
        self.note(4, "复算", "旧V2在57图上的 pooled micro-F1 为94.10%。")
        self.note(5, "泛化实验", "旧V2在80图上的 pooled micro-F1 为95.00%。")
        self.build()
        first = self.item("main/alpha/3")
        comparisons = self.act("catalog-compare", **first)["matches"]
        pairs = {m["right"]["source"]: m for m in comparisons}
        conflict = pairs["main/alpha/4"]
        self.assertEqual(conflict["assessment"], "contradiction")
        self.assertEqual(pairs["main/alpha/5"]["assessment"], "different_context")
        self.assertEqual(
            conflict["right"]["quote"], "旧V2在57图上的 pooled micro-F1 为94.10%。"
        )
        self.assertEqual(self.act("catalog-detail", **first)["state"], "needs_review")
        self.act(
            "catalog-resolve",
            left=conflict["left"]["id"],
            right=conflict["right"]["id"],
            disposition="prefer_left",
            reason="已核实发布方冻结的原记录。",
        )
        self.assertEqual(self.act("catalog-detail", **first)["state"], "current")
        self.assertEqual(
            self.act("catalog-detail", **self.item("main/alpha/4"))["state"],
            "superseded_claim",
        )
        self.source.execute(
            "update observation set content='旧V2在57图上的 pooled micro-F1 为92.00%。' where entity_id=4"
        )
        self.build()
        self.assertEqual(self.act("catalog-detail", **first)["state"], "needs_review")
        past = self.act(
            "catalog-compare",
            key=conflict["right"]["key"],
            revision=conflict["right"]["revision"],
        )
        self.assertTrue(past["historical"])
        self.assertEqual(
            past["matches"][0]["decision"]["reason"], "已核实发布方冻结的原记录。"
        )

    def test_reviewer_abstention_and_full_paged_history(self):
        self.note(3, "发布报告", "旧V2在57图上的 pooled micro-F1 为93.70%。")
        self.note(4, "复算", "旧V2在57图上的 pooled micro-F1 为94.10%。")
        self.build()
        first = self.item("main/alpha/3")
        pair = self.act("catalog-compare", **first)["matches"][0]
        for turn in range(32):
            self.act(
                "catalog-resolve",
                left=pair["left"]["id"],
                right=pair["right"]["id"],
                disposition="insufficient",
                reason=f"核对第{turn + 1}份记录后仍缺乏测量依据。",
            )
        state_before_edit = self.act("catalog-detail", **first)["state"]
        self.source.execute(
            "update observation set content='修订后需重新测量。' where entity_id=3"
        )
        self.build()
        page = self.act("catalog-compare", **first, offset=30)
        self.assertEqual(
            [m["decision"]["reason"] for m in page["matches"]],
            ["核对第2份记录后仍缺乏测量依据。", "核对第1份记录后仍缺乏测量依据。"],
        )
        self.assertEqual(state_before_edit, "needs_review")

    def test_alias_confirmation_and_insufficient_evidence(self):
        def named(i, alias, body):
            self.note(
                i,
                alias,
                body,
                [
                    {
                        "subject": alias,
                        "predicate": "延时",
                        "value": "12 ms",
                        "quote": body,
                        "qualifiers": {"阶段": "验收"},
                    }
                ],
            )

        named(3, "归档服务", "归档服务验收延时为12 ms。")
        named(4, "Archive Worker", "Archive Worker 验收延时为12 ms。")
        self.build()
        first = self.item("main/alpha/3")
        found = self.act("catalog-compare", **first)["matches"]
        match = next(m for m in found if m["right"]["source"] == "main/alpha/4")
        self.assertEqual(match["assessment"], "unconfirmed_entity")
        self.act(
            "catalog-resolve",
            left=match["left"]["id"],
            right=match["right"]["id"],
            disposition="same_subject",
            reason="服务登记表确认中英文名称。",
        )
        self.assertEqual(
            self.act("catalog-compare", **first)["matches"][0]["assessment"],
            "agreement",
        )

    def test_revision_flags_and_verification_keep_the_original_evidence(self):
        self.note(3, "部署要求", "发布服务必须开启审计。")
        self.build()
        a = self.item("main/alpha/3")
        self.source.execute(
            "update observation set content='发布服务禁止开启审计。' where entity_id=3"
        )
        self.source.execute(
            "update note_content set markdown_content='发布服务禁止开启审计。' where entity_id=3"
        )
        self.build()
        b = self.item("main/alpha/3")
        flag = self.act("catalog-detail", **b)["change"]
        self.assertEqual(
            (flag["kind"], flag["previous"]), ("factual_revision", a["revision"])
        )
        check = self.act("catalog-verify", **b, claim="发布服务必须开启审计。")
        self.assertEqual(check["label"], "REFUTES")
        self.assertEqual(check["evidence"][0]["quote"], "发布服务禁止开启审计。")
        self.assertEqual(
            self.act("catalog-verify", **a, claim="发布服务必须开启审计。")["label"],
            "SUPPORTS",
        )
        export = self.act("catalog-detail", **b)["statement_export"][0]
        self.assertEqual(export["type"], "statement")
        self.assertTrue(export["references"][0]["snaks"])

    def test_bound_source_changes_are_published_without_another_member_sync(self):
        import sqlite3

        self.build()
        source_path = self.reg.path.with_name("original.sqlite")
        self.source.commit()
        saved = sqlite3.connect(source_path)
        self.source.backup(saved)
        self.addCleanup(saved.close)
        settings = self.reg.path.with_name("settings.json")
        settings.write_text("{}", encoding="utf-8")
        sanitizer = self.reg.path.parent
        (sanitizer / "capture_sanitizer.py").write_text(
            "def clean_text(s): return s\n", encoding="utf-8"
        )
        with self.reg.transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO vc_bindings VALUES(?,?,?,?,?)",
                ("team", str(source_path), "main", str(settings), str(sanitizer)),
            )
        from vault_build import CatalogMonitor

        monitor = CatalogMonitor(self.reg)
        self.addCleanup(monitor.close)
        monitor.update()
        saved.execute(
            "UPDATE observation SET content='目录核验的变更已完成。' WHERE entity_id=1"
        )
        saved.execute(
            "UPDATE note_content SET markdown_content='目录核验的变更已完成。' WHERE entity_id=1"
        )
        saved.commit()
        monitor.update()
        item = self.item("main/alpha/coverage")
        self.assertEqual(
            self.act("catalog-detail", **item)["text"], "目录核验的变更已完成。"
        )
        self.assertEqual(monitor.update(), [])

    def test_openrefine_client_reconciles_visible_statements_using_form_protocol(self):
        from org_web import make_server
        import threading
        import urllib.parse
        import urllib.request

        self.note(3, "冻结评估", "旧V2在57图上的 pooled micro-F1 为93.70%。")
        self.build()
        server = make_server(self.reg.path, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/reconcile/alpha"
            queries = {"q0": {"query": "冻结评估", "type": "statement", "limit": 3}}
            req = urllib.request.Request(
                url,
                data=urllib.parse.urlencode({"queries": json.dumps(queries)}).encode(),
                headers={"Authorization": "Bearer " + self.token},
            )
            with urllib.request.urlopen(req) as response:
                found = json.load(response)["q0"]["result"]
            self.assertEqual((found[0]["name"], found[0]["match"]), ("冻结评估", True))
            with urllib.request.urlopen(url) as response:
                manifest = json.load(response)
            self.assertEqual(manifest["defaultTypes"][0]["id"], "statement")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_rounded_values_and_changed_conditions_are_not_false_contradictions(self):
        self.note(3, "论文旧V2", "旧V2在57图上的 pooled micro-F1 为93.706294%。")
        self.note(4, "摘要", "旧V2在57图上的 pooled micro-F1 为93.71%。")
        self.note(5, "本地筛选器", "本地筛选器的F1达到91.99%。")
        self.build()
        item = self.item("main/alpha/3")
        matches = {
            r["right"]["source"]: r["assessment"]
            for r in self.act("catalog-compare", **item)["matches"]
        }
        self.assertEqual(matches["main/alpha/4"], "compatible_precision")
        self.assertEqual(matches["main/alpha/5"], "different_context")
        self.assertEqual(self.act("catalog-detail", **item)["state"], "current")

    def test_comparison_does_not_disclose_a_peer_after_revoking_its_scope(self):
        self.note(3, "甲方说明", "旧V2在57图上的 pooled micro-F1 为93.70%。")
        self.note(4, "乙方说明", "旧V2在57图上的 pooled micro-F1 为94.10%。")
        with self.reg.transaction() as db:
            db.execute(
                "INSERT INTO rules VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "team",
                    "乙方",
                    1,
                    0,
                    "private",
                    "受限",
                    "main/alpha/4",
                    "reader",
                    "active",
                ),
            )
        self.build()
        a = self.item("main/alpha/3")
        self.assertEqual(self.act("catalog-compare", **a)["total"], 1)
        with self.reg.transaction() as db:
            db.execute("INSERT INTO org_projects VALUES('team','private')")
        self.assertEqual(self.act("catalog-compare", **a)["total"], 0)
        self.assertEqual(self.act("catalog-detail", **a)["state"], "current")


if __name__ == "__main__":
    unittest.main()
