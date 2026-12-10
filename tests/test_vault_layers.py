"""Member-facing retrieval and adoption on a layered, versioned import."""

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry, RegistryError


class LayeredVault(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.reg = OrgRegistry(Path(temp.name) / "team.db")
        self.token = self.reg.enroll("team", "reader", "reviewer")["token"]
        self.source = sqlite3.connect(":memory:")
        self.addCleanup(self.source.close)
        self.source.row_factory = sqlite3.Row
        self.source.executescript("""
            CREATE TABLE project(id INTEGER,name TEXT);
            INSERT INTO project VALUES (1,'main');
            CREATE TABLE entity(id INTEGER,project_id INTEGER,external_id TEXT,permalink TEXT,file_path TEXT,
                title TEXT,note_type TEXT,entity_metadata TEXT,updated_at TEXT);
            CREATE TABLE observation(id INTEGER,entity_id INTEGER,category TEXT,content TEXT);
            CREATE TABLE relation(from_id INTEGER,to_id INTEGER,relation_type TEXT);
            CREATE TABLE note_content(entity_id INTEGER,markdown_content TEXT);
        """)
        for i, scope, word in [(1, "alpha", "目录"), (2, "beta", "地图")]:
            note = f"main/{scope}/coverage"
            self.source.execute(
                "insert into entity values(?,1,?,?,?,?,?,?,?)",
                (
                    i,
                    f"id{i}",
                    note,
                    f"decisions/{scope}/coverage.md",
                    word + "采集",
                    "decision",
                    json.dumps({"status": "accepted", "project": scope}),
                    "2026-01-01",
                ),
            )
            self.source.execute(
                "insert into observation values (?,?,?,?)",
                (10 * i, i, "constraint", word + "采集缺项时必须检查覆盖范围。"),
            )
            self.source.execute(
                "insert into note_content values (?,?)",
                (i, word + "采集缺项时必须检查覆盖范围。"),
            )
            with self.reg.transaction() as db:
                db.execute(
                    "insert into rules values(?,?,?,?,?,?,?,?,?)",
                    (
                        "team",
                        word + "采集",
                        1,
                        0,
                        scope,
                        word,
                        note,
                        "reader",
                        "active",
                    ),
                )
        self.source.execute("insert into relation values(2,1,'relates_to')")
        self.config = {
            "methods": [
                {
                    "id": "coverage",
                    "title": "缺项的判断",
                    "procedure": "先核对覆盖范围。",
                    "boundary": "要求来源应能记录目标。",
                    "cues": ["缺项"],
                    "sources": [
                        {
                            "source": "main/alpha/coverage",
                            "quote": "目录采集缺项时必须检查覆盖范围。",
                        },
                        {
                            "source": "main/beta/coverage",
                            "quote": "地图采集缺项时必须检查覆盖范围。",
                        },
                    ],
                }
            ]
        }

    def build(self):
        # First assert the member-facing contract against the baseline application.
        try:
            self.reg.execute(self.token, "catalog-browse", {})
        except RegistryError as exc:
            self.fail(f"成员无法检索分层知识：{exc}")
        from vault_build import rebuild

        return rebuild(self.reg, self.source, "team", "main", self.config, lambda s: s)

    def act(self, action="catalog-browse", **data):
        return self.reg.execute(self.token, action, data)

    def test_trigger_and_adoption_are_independent_and_isolated(self):
        self.build()
        data = self.act(project="alpha", layer="rules", query="采集缺项")
        self.assertEqual(
            [r["text"] for r in data["items"]], ["目录采集缺项时必须检查覆盖范围。"]
        )
        item = data["items"][0]
        self.assertEqual(self.act(project="alpha", layer="frequent")["items"], [])
        args = {"key": item["key"], "revision": item["revision"]}
        for task in ["release-1", "release-1", "release-2"]:
            self.act("catalog-adopt", task=task, **args)
        self.assertEqual(
            self.act(project="alpha", layer="frequent")["items"][0]["uses"], 2
        )
        self.build()
        self.assertEqual(
            self.act(project="alpha", layer="frequent")["items"][0]["uses"], 2
        )

    def test_method_loses_support_on_change_and_keeps_original_evidence(self):
        self.build()
        page = self.act(layer="methods", query="缺项")
        self.assertEqual(len(page["items"]), 1)
        item = page["items"][0]
        detail = self.act("catalog-detail", key=item["key"], revision=item["revision"])
        self.assertEqual({s["project"] for s in detail["evidence"]}, {"alpha", "beta"})
        self.source.execute(
            "update observation set content='已另行调查。' where entity_id=2"
        )
        self.source.execute(
            "update note_content set markdown_content='已另行调查。' where entity_id=2"
        )
        self.build()
        self.assertEqual(self.act(layer="methods", query="缺项")["items"], [])
        history = self.act("catalog-detail", key=item["key"], revision=item["revision"])
        self.assertTrue(history["historical"])
        self.assertEqual({s["project"] for s in history["evidence"]}, {"alpha", "beta"})

    def test_limited_member_cannot_infer_private_method_or_backlink(self):
        self.build()
        with self.reg.transaction() as db:
            db.execute("insert into org_projects values('team','beta')")
        self.assertEqual(self.act(layer="methods")["items"], [])
        item = self.act(project="alpha", layer="rules")["items"][0]
        detail = self.act("catalog-detail", key=item["key"], revision=item["revision"])
        self.assertEqual(detail["relations"], [])
        self.assertNotIn("beta", self.act()["projects"])

    def test_new_project_can_retrieve_methods_and_contribute_a_new_case(self):
        self.config["schemas"] = [
            {
                "id": "coverage",
                "title": "覆盖后的判定",
                "procedure": "先核验覆盖。",
                "boundary": "来源应当能记录目标。",
                "cues": ["缺项"],
                "conditions": [["缺项"], ["覆盖范围"]],
            }
        ]
        self.source.execute(
            "insert into entity values(3,1,'id3','main/gamma/trace','decisions/gamma/trace.md','库存记录','decision',?,?)",
            (json.dumps({"project": "gamma", "status": "accepted"}), "2026-02-01"),
        )
        self.source.execute(
            "insert into observation values(30,3,'lesson','库存有缺项时，核实覆盖范围。')"
        )
        self.build()
        items = self.act(layer="methods", project="gamma", query="缺项")["items"]
        self.assertEqual({i["title"] for i in items}, {"覆盖后的判定", "缺项的判断"})
        item = next(i for i in items if i["title"] == "覆盖后的判定")
        evidence = self.act(
            "catalog-detail", key=item["key"], revision=item["revision"]
        )["evidence"]
        self.assertEqual({s["project"] for s in evidence}, {"alpha", "beta", "gamma"})

    def test_reference_export_returns_a_resolvable_block_and_catalog_entity(self):
        self.build()
        item = self.act(project="alpha", layer="rules")["items"][0]
        d = self.act("catalog-detail", key=item["key"], revision=item["revision"])
        self.assertIn("exports", d, "需要能复制进下游工具的结论和段落引用")
        self.assertEqual(
            d["exports"]["backstage"]["apiVersion"], "backstage.io/v1alpha1"
        )
        self.assertEqual(d["exports"]["backstage"]["kind"], "Resource")
        self.assertIn("((" + item["key"] + "))", d["exports"]["logseq"])
        located = self.act(layer="source", source=d["relations"][0]["peer"])
        self.assertEqual(located["items"][0]["project"], "beta")

    def test_member_pin_is_personal_and_does_not_manufacture_usage(self):
        self.build()
        item = self.act(project="alpha", layer="rules")["items"][0]
        args = {"key": item["key"], "revision": item["revision"]}
        self.act("catalog-pin", enabled=True, **args)
        pinned = self.act(project="alpha", layer="frequent")["items"][0]
        self.assertEqual((pinned["pinned"], pinned["uses"]), (True, 0))
        self.act("catalog-pin", enabled=False, **args)
        self.assertEqual(self.act(project="alpha", layer="frequent")["items"], [])

    def test_reindexing_a_note_preserves_adoption_of_unchanged_claim(self):
        self.build()
        item = self.act(project="alpha", layer="rules")["items"][0]
        for task in ["one", "two"]:
            self.act(
                "catalog-adopt", key=item["key"], revision=item["revision"], task=task
            )
        self.source.execute("update observation set id=555 where entity_id=1")
        self.source.execute("update entity set updated_at='2026-04-01' where id=1")
        self.build()
        frequent = self.act(project="alpha", layer="frequent")["items"]
        self.assertEqual([(i["key"], i["uses"]) for i in frequent], [(item["key"], 2)])

    def test_canonical_method_changes_follow_the_vault_note(self):
        m = self.config.pop("methods")[0]
        path = "engineering/cross-project-methods/coverage.md"
        self.config["method_notes"] = [path]
        meta = {
            "status": "experimental",
            "catalog_synthesis": {k: m[k] for k in ("id", "cues", "sources")},
        }
        self.source.execute(
            "insert into entity values(3,1,'id3','main/cards/coverage',?,'覆盖判定','note',?,?)",
            (path, json.dumps(meta), "2026-04-01"),
        )
        self.source.execute(
            "insert into note_content values(3,?)",
            ("## 判断方法\n\n核查全部来源。\n\n## 适用边界\n\n局部采集。",),
        )
        self.build()
        cards = self.act(layer="methods")["items"]
        self.assertEqual([i["title"] for i in cards], ["覆盖判定"])
        self.source.execute(
            "update note_content set markdown_content=replace(markdown_content,'核查全部来源','先明确可观测范围') where entity_id=3"
        )
        self.build()
        revised = self.act(layer="methods")["items"][0]
        self.assertIn("先明确可观测范围", revised["text"])
        self.assertGreater(revised["revision"], cards[0]["revision"])

    def test_original_workbench_distinguishes_an_imported_observation_from_a_task_use(
        self,
    ):
        self.build()
        with self.reg.transaction() as db:
            for task in ("constraint · #10", "decision · #9999", "release-1"):
                db.execute(
                    "insert into uses values(?,?,?,?,?,?,?)",
                    ("team", "目录采集", 1, "alpha", task, "一次记录", "reader"),
                )
        page = self.act("view")
        origins = {u["task"]: u.get("origin") for u in page["uses"]}
        self.assertEqual(
            origins,
            {
                "constraint · #10": "imported_observation",
                "decision · #9999": "unverified_observation",
                "release-1": "registered_use",
            },
        )


if __name__ == "__main__":
    unittest.main()
