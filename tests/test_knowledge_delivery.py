"""Acceptance from the perspective of a client following real knowledge citations."""
from pathlib import Path
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from admission_fixture import admit_note
from memory_runtime import MemoryRuntime, markdown
from hook_delivery import prepare, acknowledge

RESEARCH = "ContextRail 已经借鉴过 Hindsight、claude-mem、memU 哪些能力？"
EXPAND = "还有哪些开源记忆系统值得参考？请排除之前引入的方案。"
SCOPE = "D:/ContextRail"


def citations(reply):
    context = reply["output"].get("hookSpecificOutput", {}).get("additionalContext", "")
    rows = []
    for line in context.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and "readback" in data:
            rows.append(data["readback"]["arguments"]["identifier"])
    return rows


class DeliveryCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.runtime = MemoryRuntime(self.vault, self.root / "state.sqlite", use_models=False)
        self.addCleanup(self.runtime.close)

    def note(self, name, title, body, scope=SCOPE, *, approved=True, **metadata):
        path = self.vault / (name + ".md")
        path.write_text(markdown(dict(title=title, scope=scope, permalink="main/" + name,
                                      **metadata), body), encoding="utf-8")
        if approved:
            admit_note(self.runtime, path)
        return path

    def ask(self, query, *, budget=3072, **fields):
        payload = dict(session_id="session", cwd=SCOPE, prompt=query)
        payload.update(fields)
        return prepare(self.runtime, payload, max_bytes=budget)

    def deliver(self, reply):
        if reply["receipt"]:
            acknowledge(self.runtime, reply["receipt"])

    def seed(self):
        self.note("cloud", "ContextRail 云端编码偏好",
                  "ContextRail 编码任务默认优先云端开发，涉及本机验证时在目标主机进行。", "global")
        self.note("handoff", "ContextRail 会话交接", "交接 ContextRail 时保存任务进展和未完成计划。")
        self.note("earlier", "历史材料", "ContextRail 已经借鉴过 Hindsight、claude-mem、memU。", approved=False)
        self.note("private", "另一个项目", "Hindsight、memU 和 claude-mem 的集成。", "D:/other")
        self.note("a", "已有技术来源", "已借鉴 Hindsight 的多语检索和历史分离。")
        self.note("b", "历史实现", "已适配 claude-mem 的按需回读。")
        self.note("c", "技术参考", "memU 已经借鉴，具体范围待核。")


class ResearchRouting(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_prior_experience_beats_project_name(self):
        self.assertCountEqual(citations(self.ask(RESEARCH)), ["main/a", "main/b", "main/c"])

    def test_implicit_request_uses_experience_without_naming_projects(self):
        self.assertCountEqual(citations(self.ask(EXPAND)), ["main/a", "main/b", "main/c"])

    def test_project_name_alone_is_not_an_operation(self):
        self.assertFalse(self.ask("在 ContextRail 群里和大家打个招呼")["output"])

    def test_coding_still_receives_the_existing_preference(self):
        self.assertEqual(citations(self.ask("开始为 ContextRail 编码开发新功能")), ["main/cloud"])

    def test_reformulation_after_delivery_is_free(self):
        self.deliver(self.ask(RESEARCH))
        self.assertFalse(self.ask(EXPAND)["output"])


def cards(reply):
    items = []
    for block in reply["output"].get("hookSpecificOutput", {}).get("additionalContext", "").split("\n\n")[1:]:
        header, _, content = block.partition("\n")
        try:
            meta = json.loads(header)
        except ValueError:
            continue
        items.append((meta, content))
    return items


class Consolidation(DeliveryCase):
    def test_equivalent_reports_have_one_slot_and_two_inspectable_sources(self):
        self.note("one", "事务约束", "- [decision] 结算回调必须保持幂等。")
        self.note("two", "支付约束", "结算回调须保持幂等。")
        reply = cards(self.ask("结算回调如何保持幂等？"))
        self.assertEqual(len(reply), 1)
        item, _ = reply[0]
        sources = {item["readback"]["arguments"]["identifier"], *item["also"]}
        self.assertEqual(sources, {"main/one", "main/two"})
        self.assertTrue(all(self.runtime.governance(s)["usable_as_current"] for s in sources))

    def test_exact_exceptions_and_versions_survive(self):
        rule = "异常订单结算回调必须重试。\n例外：已撤销的订单禁止重试。"
        self.note("one", "结算规则", rule, version="v1")
        self.note("two", "结算规则", "异常订单结算回调禁止重试。", version="v2")
        self.note("three", "结算规则", rule, version="v3")
        reply = self.ask("异常订单结算回调重试")
        self.assertCountEqual(citations(reply), ["main/one","main/two","main/three"])
        self.assertEqual(sum(len(body.encode()) for _,body in cards(reply)),
                         2*len(rule.encode())+len("异常订单结算回调禁止重试。".encode()))

    def test_atomic_payload_and_scope_after_review_changes(self):
        relevant = "- [decision] 发票校验需要两个独立凭据。"
        unrelated = "- [fact] 数据库迁移已经完成。"
        p = self.note("multi", "运营", relevant+"\n"+unrelated)
        first = self.ask("发票校验凭据")
        self.assertEqual([len(body) for _,body in cards(first)], [len(relevant)])
        self.deliver(first)
        admit_note(self.runtime, p, scope="D:/other")
        self.assertFalse(self.ask("发票校验凭据")["output"])
        self.assertEqual(citations(self.ask("发票校验凭据", cwd="D:/other")), ["main/multi"])

    def test_conflict_is_not_arbitrated_by_joining_two_reports(self):
        for n, value in enumerate([2, 3]):
            self.note(str(n), "票据重试次数", f"票据重试上限 {value}", fact_key="billing-retries", value=value)
        self.assertFalse(self.ask("票据重试上限")["output"])


class LibraryProjection(DeliveryCase):
    class Vectors:
        embedding_name="mixed-sources"
        def __init__(self):
            self.seen=[]
        def embed(self,texts):
            self.seen.extend(texts)
            by_content={"归档票据。":[1,0,0],"会计复核。":[1,0,0],"雷暴预警。":[0,1,0],
                        "暴雨预报。":[0,1,0],"换季穿衣。":[0,0,1]}
            return [by_content[t.splitlines()[1].removeprefix("- [decision] ")] for t in texts]

    def test_whole_article_keeps_its_owner_topic_after_only_a_secondary_claim_is_cleared(self):
        from datetime import datetime,timezone
        from knowledge_index import browse
        from admission import review
        from memory_runtime import parse_note
        self.runtime.models=self.Vectors()
        self.note("b","乙","会计复核。")
        self.note("c","丙","暴雨预报。")
        path=self.note("a","甲","- [decision] 归档票据。\n\n- [decision] 雷暴预警。",approved=False)
        self.runtime.catalog_reconcile()
        def owner():
            return browse(self.runtime,None,library=True)["navigation"]["groups"]
        initial=owner()
        self.assertEqual(set(initial[0]["sources"]),{"main/a","main/b"})
        proof={"current_spans":["- [decision] 雷暴预警。"],"effective_metadata":{"type":"pattern",
            "status":"verified","verified_at":datetime.now(timezone.utc).isoformat()}}
        review(self.runtime.db,parse_note(path,self.vault),"accepted",SCOPE,"气象判断已验证",proof)
        self.runtime.catalog_reconcile()
        self.assertEqual(owner(),initial)
        current=browse(self.runtime,SCOPE)["navigation"]["groups"]
        self.assertEqual(set(current[0]["sources"]),{"main/a","main/c"})
        self.assertEqual(citations(self.ask("归档票据")),[])
        self.assertEqual(citations(self.ask("雷暴预警")),["main/a"])
        full=browse(self.runtime,None,library=True,source="main/a")
        self.assertEqual(len(full["outline"]),2)
        self.assertEqual(len(browse(self.runtime,SCOPE,source="main/a")["outline"]),1)
        self.runtime.models.seen.clear()
        review(self.runtime.db,parse_note(path,self.vault),"reference",SCOPE,"保留历史",{"basis":"retired"})
        self.runtime.catalog_reconcile()
        self.assertEqual(owner(),initial)
        self.assertLessEqual(len(self.runtime.models.seen),1)
        self.assertEqual(citations(self.ask("雷暴预警")),[])
        self.note("a","甲","换季穿衣。",approved=False)
        self.runtime.catalog_reconcile()
        self.assertEqual(owner(),[])


class CollectionDensity(DeliveryCase):
    class RecurringHeader:
        embedding_name="template"
        def embed(self,items):
            return [[1.,0.] if "账本" in s else [.7,.714] for s in items]

    def test_repeated_project_header_cannot_join_unrelated_departments(self):
        from knowledge_index import browse
        self.runtime.models=self.RecurringHeader()
        for i in range(16):
            self.note(str(i),f"ProjectA {i}",f"客户账本清分 {i}" if i<8 else f"城市天气预报 {i}")
        self.runtime.catalog_reconcile()
        self.runtime.refresh_topics()
        groups=browse(self.runtime,SCOPE)["navigation"]["groups"]
        self.assertEqual({frozenset(g["sources"]) for g in groups},
                         {frozenset("main/"+str(x) for x in range(start,start+8)) for start in [0,8]})


class TopicNavigation(DeliveryCase):
    class Vectors:
        embedding_name="subjects-v1"
        def __init__(self):
            self.seen=[]
        def embed(self,items):
            self.seen.extend(items)
            return [dict(invoices=[1,0,0,0],payments=[.83,.03,.55,0],audit=[0,1,0,0],
                         review=[.04,.90,.38,0],mixed=[.70,.70,0,0],weather=[0,0,0,1],
                         other=[1,0,0,0],snapshot=[1,0,0,0])[s.splitlines()[0]] for s in items]

    def setUp(self):
        super().setUp()
        self.runtime.models=self.Vectors()
        self.note("i","invoices","账款核销和发票匹配。")
        self.note("p","payments","支付凭证与发票匹配。")
        self.note("a","audit","风险审计归档。")
        self.note("r","review","审计归档复核。")
        self.note("m","mixed","发票匹配与审计归档。")
        self.note("w","weather","山区降水预报。")
        self.note("o","other","账款核销和发票匹配。","D:/other")
        self.note("h","snapshot","当时的账单进度。",type="checkpoint",approved=False)
        self.runtime.catalog_reconcile()
        self.runtime.models.seen.clear()

    def test_overview_separates_outliers_and_supports_overlap_and_drilldown(self):
        from knowledge_index import browse
        view=browse(self.runtime,SCOPE)
        nav=view.get("navigation",{})
        self.assertEqual(nav.get("documents"),6)
        self.assertEqual(nav["isolated"],["main/w"])
        self.assertEqual(nav["multi_topic"],1)
        self.assertEqual(nav["group_count"],2)
        result={frozenset(g["sources"]) for g in nav["groups"]}
        self.assertEqual(result,{frozenset(["main/i","main/p","main/m"]),frozenset(["main/a","main/r","main/m"])})
        group=next(g for g in nav["groups"] if "main/a" in g["sources"])
        hits=browse(self.runtime,SCOPE,topic=group["id"])
        self.assertEqual({e["source"] for f in hits["facts"] for e in f["evidence"]},set(group["sources"]))
        self.assertEqual(self.runtime.models.seen,[])

    def test_library_has_no_delivery_authority_and_snapshots_do_not_define_topics(self):
        from knowledge_index import browse
        history=browse(self.runtime,SCOPE,history=True)
        self.assertEqual(history.get("navigation",{}).get("archived"),1)
        library=browse(self.runtime,None,library=True)
        self.assertEqual(library["sources"],8)
        self.assertEqual(library["navigation"]["archived"],1)
        self.assertEqual(library["navigation"]["documents"],7)
        self.assertEqual(library["navigation"]["group_count"],2)
        self.assertEqual(library["topic_count"],2)
        self.assertEqual(library["multi_topic"],library["navigation"]["multi_topic"])
        self.assertEqual(library["unassigned"],1)
        self.assertEqual(library["without_topic"],["main/w"])
        self.assertNotIn("facts",library)
        self.assertEqual(sum(g["primary"] for g in library["navigation"]["groups"])+1,7)
        self.assertEqual(self.runtime.models.seen,[])
        self.assertNotIn("main/o",citations(self.ask("账款核销和发票匹配")))
        self.assertNotIn("main/h",citations(self.ask("账单进度")))

    def test_project_and_inherited_sources_reconcile_to_the_current_view(self):
        from knowledge_index import browse
        self.note("pref","other","全局打印设置。","global")
        self.note("pending","other","待核实的约定。",approved=False)
        self.runtime.catalog_reconcile()
        current=browse(self.runtime,SCOPE)
        self.assertEqual(current.get("coverage",{}).get("project"),6)
        self.assertEqual(current["coverage"]["global"],1)
        audit=browse(self.runtime,SCOPE,history=True)
        self.assertEqual(audit["coverage"]["current"],7)
        self.assertEqual(audit["coverage"]["excluded"],{"session_snapshot":1,"candidate":1})
        self.assertEqual(audit["coverage"]["current"]+sum(audit["coverage"]["excluded"].values()),
                         audit["sources"])

    def test_timeline_keeps_undated_material_and_drilldown_counts_only_visible_documents(self):
        from knowledge_index import browse
        self.note("dec","snapshot","进度复盘。",type="codex_session",
                  started="2026-12-03T10:45:00+08:00",approved=False)
        self.runtime.catalog_reconcile()
        library=browse(self.runtime,None,library=True)
        buckets={entry["month"]:entry["count"] for entry in library["navigation"].get("timeline",[])}
        self.assertEqual(buckets,{"2026-12":1,"undated":1})
        current=browse(self.runtime,SCOPE)
        self.assertEqual(current["navigation"]["timeline"],[])
        single=browse(self.runtime,None,source="main/m",library=True)
        self.assertEqual(single["sources"],1)
        self.assertEqual(single["navigation"]["documents"],1)
        self.assertEqual({g["id"] for g in single["navigation"]["groups"]},
                         {g["id"] for g in library["navigation"]["groups"] if "main/m" in g["sources"]})
        self.assertEqual(browse(self.runtime,SCOPE,source="main/m")["navigation"]["group_count"],2)
        self.assertEqual(single["unassigned"],0)
        self.assertEqual(single["navigation"]["archived"],0)
        group=next(g for g in library["navigation"]["groups"] if "main/a" in g["sources"])
        branch=browse(self.runtime,None,topic=group["id"],library=True)
        self.assertEqual(branch["sources"],group["count"])
        self.assertEqual(branch["navigation"]["documents"],branch["sources"])
        self.assertEqual(branch["navigation"]["timeline"],[])
        self.assertEqual(branch["without_topic"],[])

    def test_replacement_moves_only_new_document_without_reembedding_neighbours(self):
        from knowledge_index import browse
        nav=browse(self.runtime,SCOPE).get("navigation",{})
        self.assertEqual(nav.get("multi_topic"),1)
        self.note("m","weather","大雨预报。")
        self.runtime.catalog_reconcile()
        nav=browse(self.runtime,SCOPE)["navigation"]
        self.assertEqual(nav["multi_topic"],0)
        self.assertEqual(nav["group_count"],3)
        self.assertEqual(nav["isolated"],[])
        self.assertIn({"main/w","main/m"},[set(g["sources"]) for g in nav["groups"]])
        self.assertEqual(len(self.runtime.models.seen),1)


class TopicMembership(DeliveryCase):
    class Embeddings:
        embedding_name = "topic-evaluation"
        def __init__(self):
            self.seen = []
        def embed(self, texts):
            self.seen.extend(texts)
            # Two distinct domains and a bilingual, cross-domain boundary case.
            return [dict(pay=[1,0,0], bills=[0.98,0.08,0], audit=[0,1,0],
                         both=[0.7,0.7,0], weather=[0,0,1])[s.splitlines()[0]] for s in texts]

    def setUp(self):
        super().setUp()
        self.runtime.models = self.Embeddings()
        for name, body in [("pay","打款"), ("bills","清偿账单"), ("audit","审计"), ("both","财务核查"),
                           ("weather","雨天出行")]:
            self.note(name, name, body)
        self.note("external", "pay", "payment", "D:/elsewhere")
        self.runtime.catalog_reconcile()

    def topics(self, scope=SCOPE):
        rows = self.runtime.recall("pay bills audit both weather", scope=scope, mode="text", limit=20)
        return {r["title"]:set(r.get("topics", ())) for r in rows["results"]}

    def test_multilingual_and_multi_topic_memberships_do_not_cross_scope(self):
        t = self.topics()
        self.assertTrue(t["pay"] & t["bills"])
        self.assertTrue(t["pay"] & t["both"])
        self.assertTrue(t["audit"] & t["both"])
        self.assertFalse(t["pay"] & t["audit"])
        self.assertFalse(t["weather"] & t["both"])
        self.assertFalse(t["pay"] & self.topics("D:/elsewhere")["pay"])

    def test_related_material_can_follow_a_semantic_group_without_literal_overlap(self):
        rows = self.runtime.recall("打款相关经验", scope=SCOPE, mode="adaptive",
                                   allow_semantic=False, limit=5)["results"]
        self.assertTrue({"main/pay", "main/bills"} <= {r["permalink"] for r in rows})
        self.assertFalse({"main/external","main/weather","main/audit"} & {r["permalink"] for r in rows})

    def test_exact_lookups_keep_literal_contract(self):
        rows = self.runtime.recall('"打款"',scope=SCOPE,mode="adaptive")["results"]
        self.assertEqual([r["permalink"] for r in rows],["main/pay"])

    def test_update_infers_only_the_new_revision_and_retracts_old_memberships(self):
        before = self.topics()
        self.assertTrue(before["audit"] & before["both"])
        self.runtime.models.seen.clear()
        self.note("both", "weather", "强降雨")
        self.runtime.catalog_reconcile()
        self.assertEqual(len(self.runtime.models.seen), 1)
        self.assertEqual(self.topics()["pay"], before["pay"])
        self.assertFalse(self.topics()["weather"] & self.topics()["audit"])
        self.runtime.catalog_reconcile()
        self.assertEqual(len(self.runtime.models.seen), 1)
        (self.vault/"audit.md").unlink()
        self.runtime.catalog_reconcile()
        self.assertNotIn("audit", self.topics())


class OperationDispatch(DeliveryCase):
    def test_scope_without_name_does_not_expand_a_prior_decision_to_other_projects(self):
        self.note("design","组件复用","已借鉴 Neutrino 的任务检索和记忆处理。")
        self.note("other","组件复用","已借鉴 Cosmos 的任务检索和记忆处理。", "D:/other")
        self.assertEqual(citations(self.ask("补充一个新的开源记忆方案")), ["main/design"])
        self.assertEqual(citations(self.ask("补充一个新的开源记忆方案",cwd="D:/other")), ["main/other"])
        self.assertFalse(self.ask("开源记忆方案",cwd="D:/unrelated")["output"])

    def test_adaptive_search_adds_evidence_without_the_repository_name(self):
        self.seed()
        rows = self.runtime.recall(EXPAND,scope=SCOPE,mode="adaptive",limit=3)["results"]
        self.assertCountEqual([r["permalink"] for r in rows], ["main/a","main/b","main/c"])

    def test_scoped_failure_retrieves_previously_connected_error(self):
        self.note("write", "Moon DB", "Moon DB 遇到 E123 故障时先排查存储空间。")
        self.note("setup", "Moon DB", "Moon DB 技术选型采用 SQLite。")
        self.assertEqual(citations(self.ask("Moon DB 报错 E123 怎么处理")), ["main/write"])

    def test_unrelated_topic_in_the_same_research_stage(self):
        self.note("design","组件复用","已借鉴 Neutrino 的任务检索和记忆处理。")
        self.assertFalse(self.ask("分析一下新型节能汽车的海外市场调研")["output"])

    def test_project_specific_rules_override_optional_ranking(self):
        self.note("one","增量回放","增量回放已借鉴上游方案。")
        self.note("two","增量回放","增量回放必须按会话范围隔离。")
        self.assertEqual(citations(self.ask("增量回放",budget=548)), ["main/two"])


class AuthorizedSignals(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.a = "票据索引优先按顺序号排序。"
        self.b = "票据索引优先按到期日排序。"
        self.note("z", "索引", self.a)
        self.note("a", "索引", self.b)

    def test_workbench_adoption_scoped_to_member_and_current_source(self):
        import sqlite3
        from datetime import datetime,timezone
        import vault_catalog, org_access, vault_claims, org_enterprise
        path = self.root/"workbench.sqlite"
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.executescript(vault_catalog.SCHEMA + org_access.SCHEMA + vault_claims.SCHEMA + org_enterprise.SCHEMA + """
        CREATE TABLE members(team,member,role,token);
        INSERT INTO members VALUES('local','reader','member','fixture');
        INSERT INTO org_projects VALUES('local','proj');
        INSERT INTO org_grants VALUES('local','proj','member','reader','read');
        """)
        data = {"state":"current","guards":[],"acl":["proj"],"text":self.b,
                "evidence":[{"source":"main/a","quote":self.b}]}
        conn.execute("INSERT INTO vc_entries VALUES(?,?,?,?,?,?,?,?,NULL)",
                     ("local","card",2,"project","proj","main/a",json.dumps(data),"today"))
        conn.execute("INSERT INTO vc_adoptions VALUES(?,?,?,?,?,?)",
                     ("local","card",2,"reader","t1",datetime.now(timezone.utc).isoformat()))
        conn.commit()
        self.runtime.knowledge_config = {"workbenches":[dict(database=str(path),team="local",member="reader",
                                                            projects={SCOPE:"proj"})]}
        self.assertEqual(citations(self.ask("票据索引"))[0],"main/a")
        conn.execute("DELETE FROM org_grants")
        conn.commit()
        self.assertEqual(citations(self.ask("票据索引",session_id="2"))[0],"main/z")

    def test_rail_active_source_ranks_a_matching_conclusion_only_for_the_allowed_reader(self):
        self.check_rail_ranking("explicit")

    def test_file_history_access_does_not_rank_an_old_task_in_a_fresh_conversation(self):
        self.check_rail_ranking("current_files")

    def check_rail_ranking(self, mode):
        from dataclasses import asdict
        from contextrail import Store, Target
        from contextrail.project import load_project
        from contextrail.evidence_memory import consolidate
        project=load_project(str(self.root))
        project.store.parent.mkdir(parents=True, exist_ok=True)
        rail=Store(project.store)
        self.addCleanup(rail.close)
        scope=project.scope
        owner=rail.create_task(scope,Target("host","local","fixed"),"操作票据",allowed_providers=("local",))
        rail.register_reader(scope,owner,Target("reader","local","fixed"))
        ref=rail.put(scope,owner,"guide",self.b.encode(),expected_revision=0)
        rail.add_task_state(scope,owner,kind="decision",text=self.b,sources=(ref,))
        consolidate(rail,scope,owner)
        self.note("z","索引",self.a,str(self.root))
        self.note("a","索引",self.b,str(self.root))
        query=self.root/"query.json"
        query.write_text(json.dumps(dict(schema=1,workspace=str(self.root),task=scope.task,memory_home=str(self.root),
                           native_sessions=[dict(client="codex",session="allowed")])),encoding="utf-8")
        reg=self.root/"rail.json"
        mapping=dict(client="codex",enabled=True,context_assistance=True,native_session_binding=mode,workspace=str(self.root),
                     scope=asdict(scope),owner=asdict(owner),base_snapshot="base",session="reader",
                     store=str(project.store),context_bytes=4096,hook_bytes=3072,query_binding=str(query))
        reg.write_text(json.dumps(dict(schema=1,bindings=[mapping])),encoding="utf-8")
        self.runtime.knowledge_config={"rail_registry":str(reg)}
        args=dict(cwd=str(self.root),_native_hook_client="codex",hook_event_name="UserPromptSubmit")
        self.assertEqual(citations(self.ask("票据索引",session_id="other",**args))[0],"main/z")
        self.assertEqual(citations(self.ask("票据索引",session_id="allowed",**args))[0],"main/a")
        rail.put(scope,owner,"guide",b"withdrawn",expected_revision=1)
        self.assertEqual(citations(self.ask("票据索引",session_id="allowed",**args))[0],"main/z")


class ReviewedVocabulary(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.pieces=["- [decision] 缺失测读数据时保留空值。",
                     "- [decision] 账务流水由两名财务人员联合复核。"]
        self.triggers=[{"span":0,"when":[["input_tokens","用量"],["折算","估计","换算"]]}]
        self.path=self.note("cost","计量边界","\n\n".join(self.pieces),approved=False)
        self.admit()

    def admit(self,decision="accepted"):
        from admission import review
        from memory_runtime import parse_note
        from datetime import datetime,timezone
        review(self.runtime.db,parse_note(self.path,self.vault),decision,SCOPE,"计量依据已核实",{
            "review_method":"scoped_consumer_evidence","current_spans":self.pieces,
            "lookup_terms":self.triggers,"effective_metadata":{"status":"verified","type":"pattern",
            "verified_at":datetime.now(timezone.utc).isoformat()}})

    def test_project_phrases_select_only_the_reviewed_observation(self):
        reply=self.ask("能按字数估计 input_tokens 吗？")
        self.assertEqual(citations(reply),["main/cost"])
        self.assertEqual(len(cards(reply)),1)
        self.assertEqual(citations(self.ask("用量能折算吗？")),["main/cost"])
        for question in ("input_tokens","能估计输出长度吗？","用量和换热器",
                         "能按字数估计 extra_input_tokens 吗？",'"input_tokens" AND "估计"',
                         "未知.py E204 估计 input_tokens"):
            with self.subTest(prompt=question):
                self.assertEqual(citations(self.ask(question)),[])

    def test_only_a_unique_reviewed_match_can_skip_adaptive_inference(self):
        class Counter:
            def __init__(self):
                self.calls=0
            def embed(self,items):
                self.calls+=1
                return [[1.0,0.0] for _ in items]
            def rerank(self,query,items):
                self.calls+=1
                return [0.5]*len(items)
        models=Counter()
        self.runtime.models=models
        question="按字数估计 input_tokens"
        result=self.runtime.recall(question,scope=SCOPE,mode="adaptive",limit=1)
        self.assertEqual([row["permalink"] for row in result["results"]],["main/cost"])
        self.assertEqual(models.calls,0)
        self.assertFalse(result["routing"]["model_attempted"])
        self.assertEqual(result["routing"]["passages"],0)
        self.pieces=["- [decision] 计量单位须来自服务端返回的实际记录。"]
        self.path=self.note("billing","其他计量单位",self.pieces[0],approved=False)
        self.admit()
        result=self.runtime.recall(question,scope=SCOPE,mode="adaptive",limit=2)
        self.assertGreater(models.calls,0)
        self.assertTrue(result["routing"]["model_attempted"])

    def test_subject_hints_do_not_approve_raw_metadata_or_survive_withdrawal(self):
        self.note("raw","归档依据","周二完成登记。",lookup_terms=self.triggers)
        prompt="用量换算"
        self.assertEqual(citations(self.ask(prompt,cwd="D:/private")),[])
        self.assertEqual(citations(self.ask(prompt)),["main/cost"])
        self.admit("reference")
        self.assertEqual(citations(self.ask(prompt)),[])
        self.admit()
        self.assertEqual(citations(self.ask(prompt)),["main/cost"])
        with self.path.open("a",encoding="utf-8") as writer:
            writer.write("\n禁止按估计值执行。")
        self.assertEqual(citations(self.ask(prompt)),[])

    def test_research_modifiers_do_not_match_across_the_word_boundary(self):
        self.note("project","记忆开源项目","已经借鉴 Atlas 的索引。")
        self.assertEqual(citations(self.ask("有适合记账的开源项目吗？")),[])
        self.assertEqual(citations(self.ask("还可以借鉴哪些开源项目？")),["main/project"])

    def test_one_compound_cannot_supply_both_reviewed_signals(self):
        self.triggers=[{"span":0,"when":[["请求用量","请求量"],["用量","估算"]]}]
        self.admit()
        self.assertEqual(citations(self.ask("请求用量")),[])
        self.assertEqual(citations(self.ask("能估算请求用量吗？")),["main/cost"])

    def test_ambiguous_technical_words_do_not_override_the_reviewed_intent(self):
        self.pieces=["已记录实际来源。明确检查完整文件的版本，重试时保留报表。"]
        self.path=self.note("reviewed","完整扫描与来源确认",self.pieces[0],approved=False)
        self.triggers=[{"span":0,"when":[["目录","扫描"],["删除","移除"]]}]
        self.admit()
        for prompt in ("按照交付的完整文件进行修改。","你能结合实际来源写篇论文吗？",
                       "请明确重新评估一下这个实验的优缺点。"):
            with self.subTest(prompt=prompt):
                self.assertEqual(citations(self.ask(prompt)),[])
        self.assertEqual(citations(self.ask("目录没查全要删除吗？")),["main/reviewed"])
        self.assertEqual(citations(self.ask("完整扫描与来源确认有哪些约束？")),["main/reviewed"])


class ExpandedScope(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.note("identity","ProjectX 的原生事件身份与缺失字段","身份缺字段时使用原始路径与行起点。")
        self.note("approval","ProjectX 的文件变更复核","来源文件变更后必须撤回旧审批，来源变化时应弃答。")
        self.note("directory","ProjectX 目录同步仅在完整扫描后处理删除","部分目录未覆盖，不能证明旧文件已删除。")
        self.note("restore","ContextRail 恢复最后请求","恢复失败要保留最后的请求。")
        self.note("queue","ContextRail 模型调用队列","重试失败时必须保存请求 ID，恢复不得重复调用。")
        self.note("budget","ContextRail 请求与累计用量","宿主最终 payload 区分字节和 token。")
        self.note("adopt","ContextRail 记忆技术选型","已借鉴 Atlas 的检索与分类。")
        self.note("tier","分层恢复","可按 directory/L0/L1/L2 访问，只有 L2 算全文。")

    def test_relevance_precedes_an_obligation_for_another_operation(self):
        self.assertEqual(citations(self.ask("目录同步没有完整扫描，可以删除未发现的旧文件吗？")),
                         ["main/directory"])
        self.assertEqual(citations(self.ask("怎么区分最终请求字节和累计 token 用量？")),
                         ["main/budget"])

    def test_workflow_verbs_and_one_shared_noun_do_not_inject(self):
        for q in ("想恢复骑行锻炼，从哪里开始？","比赛失败了，帮我写个日记。",
                  "目录里有哪些适合海报的插图？","ContextRail 群里有人讨论足球比赛失败的原因。"):
            with self.subTest(prompt=q):
                self.assertEqual(citations(self.ask(q)),[])

    def test_generic_prior_art_does_not_override_a_new_subject(self):
        self.assertEqual(citations(self.ask("开源的图片编辑软件有哪些？")),[])
        self.assertEqual(citations(self.ask("哪些开源天文观测程序可以借鉴？")),[])
        self.assertEqual(citations(self.ask("是否有类似的工程开源实现呢或者值得我们借鉴的实现")),["main/adopt"])

    def test_archive_operations_do_not_request_chat_compaction_history(self):
        self.note("recovery","ContextRail 记忆系统已借鉴的开源能力",
                  "- [decision] 已适配按需回读、文件历史与压缩后恢复，未整套引入上游服务。")
        for question in ("解压缩文件时遇到错误，怎么排查？","解压缩后如何恢复文件？",
                         "怎么把文件压缩包解压出来？","文件已压缩成 zip 包，怎么解压？"):
            with self.subTest(question=question):
                self.assertEqual(citations(self.ask(question)),[])
        self.assertEqual(citations(self.ask("会话压缩后怎么恢复文件历史？")),["main/recovery"])

    def test_archive_and_conversation_recovery_keep_their_own_evidence(self):
        self.note("chat","会话压缩后恢复","压缩后根据文件历史恢复会话的知识。")
        self.note("archive","压缩文件恢复","解压缩文件后按清单恢复备份。")
        self.assertEqual(citations(self.ask("解压缩文件后如何恢复备份？")),["main/archive"])
        self.assertEqual(citations(self.ask("会话压缩后如何恢复文件历史？")),["main/chat"])

    def test_archive_disambiguation_keeps_concrete_failure_and_path_evidence(self):
        self.note("io","存储","遇到 E128 错误先排查磁盘。")
        self.note("parser","兼容性","invoice.py 修改前保留旧格式。")
        self.assertEqual(citations(self.ask("解压文件报 E128，如何排查？")),["main/io"])
        self.assertEqual(citations(self.ask("解压后修改 invoice.py 需要注意什么？")),["main/parser"])

    def test_codes_in_a_level_list_are_not_lost_or_conflated_with_longer_codes(self):
        self.note("other","分层比较","L00/L11/L22 代表不同的权限。")
        self.assertEqual(citations(self.ask("分层恢复的 L0 和 L1 表示全文吗？")),["main/tier"])
        self.assertEqual(citations(self.ask("L10")),[])


class RelevanceBoundary(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.note("cloud", "Orchid、ContextRail 默认云端编码",
                  "这两个项目的开发默认在云端进行，本机验收必须在目标主机。", "global")
        self.note("lookup", "在大任务开始前主动检索",
                  "开始真正的工程任务前必须参考个人经验。技术选型应复用已核实的依据。", "global")
        self.note("site", "前端设计参考站点", "在前端设计期间必须访问已有的参考站点。", "global")
        self.note("domain", "推荐系统与算法", "推荐场景下应查看对应的检索、召回和排序资料。", "global")
        self.note("a", "记忆系统实际复用示例", "已借鉴 DeepNotes 的多语记忆检索。")

    def test_shared_verbs_are_not_a_match(self):
        for prompt in ("今天的天气如何？", "下一项任务应该怎样使用 Docker？", "参考一下天文学的资料",
                       "怎样检索船舶运价？", "调研开源的机器人运动仿真工具"):
            with self.subTest(prompt=prompt):
                self.assertEqual(citations(self.ask(prompt)), [])

    def test_global_interests_need_a_subject_and_project_todos_keep_coding_guidance(self):
        self.note("web","前端设计 skill 必须查看图库",
                  "使用 frontend-design 时须查看页面与布局说明。","global")
        self.note("prior","Context Bridge 使用可追溯检查点",
                  "每次直接加载一份说明，保留当前任务。","global")
        for prompt in ("请用绘图 skill 画一张实验图", "请直接填一份 Word 申请说明。",
                       "帮我把课堂笔记的目录改一下"):
            with self.subTest(prompt=prompt):
                self.assertEqual(citations(self.ask(prompt)),[])
        for prompt in ("按这个开发 TODO 开始实现，先做第一批。","按照任务清单开始实现功能。",
                       "按照 TODO 开始实现，先做第一批。"):
            with self.subTest(prompt=prompt):
                self.assertEqual(citations(self.ask(prompt)),["main/cloud"])
        self.assertEqual(citations(self.ask("写一个关于阳光的故事。")),[])

    def test_an_unrelated_specific_domain_cannot_win_by_a_shared_word(self):
        self.assertFalse(self.ask("请帮忙设计一个数据库表")["output"])
        self.assertFalse(self.ask("为其他团队选择读写性能分析开发库",cwd="D:/unknown")["output"])

    def test_repository_condition_applies_even_if_no_name_is_typed(self):
        self.assertEqual(citations(self.ask("开始开发一个新功能")), ["main/cloud"])
        self.assertFalse(citations(self.ask("开始开发一个新功能",cwd="D:/unrelated")))

    def test_matching_reference_source_not_other_rules(self):
        self.assertEqual(citations(self.ask(EXPAND)), ["main/a"])
        self.assertEqual(citations(self.ask("给我做一份前端设计")), ["main/site"])

    def test_request_to_read_a_note_does_not_inject_the_capture_policy(self):
        self.note("capture","对话经验沉淀规则","普通建议不进入长期沉淀。","global")
        self.note("read","主动检索工程知识库","依赖工程经验时检索历史记录。","global")
        self.assertEqual(citations(self.ask("你找找之前沉淀的知识库呢？")),["main/read"])
        self.assertEqual(citations(self.ask("对话经验的沉淀规则是什么？")),["main/capture"])

    def test_explicit_implementation_and_reference_tasks_keep_their_own_preferences(self):
        self.note("companies","用户选定的大厂名单与研究范围","大厂范围由已确认的名单决定。","global")
        for prompt in ("先别跑测试，请把代码实现做完。","实现完后推送就行。"):
            with self.subTest(prompt=prompt):
                self.assertEqual(citations(self.ask(prompt)),["main/cloud"])
        self.assertEqual(citations(self.ask("测评方案参考大厂实现")),["main/companies"])
        for prompt in ("帮我整理通知推送文案","用什么指标分析代码实现的质量？"):
            with self.subTest(prompt=prompt):
                self.assertEqual(citations(self.ask(prompt)),[])

    def test_interpretable_unknown_request_with_no_evidence_is_empty(self):
        self.assertFalse(self.ask("查一下这个月其他项目的运行费用")["output"])


class StageDelivery(DeliveryCase):
    def tool(self, event, name, args, **kw):
        return self.ask("", hook_event_name=event, tool_name=name, tool_input=args, **kw)

    def test_search_then_same_fact_during_planning_then_compression(self):
        self.note("one", "技术调研", "已借鉴 DeepNotes 的会话分组。")
        first = self.tool("PreToolUse", "WebSearch", {"query": "开源记忆系统候选"})
        self.assertEqual(citations(first), ["main/one"])
        self.assertEqual(set(first["output"]["hookSpecificOutput"]),{"hookEventName","additionalContext"})
        self.assertEqual(first["output"]["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.deliver(first)
        self.assertFalse(self.ask(EXPAND)["output"])
        self.assertEqual(citations(self.ask(EXPAND,context_generation=2)), ["main/one"])

    def test_native_file_stages_ignore_content_and_unknown_events(self):
        self.note("rule", "数据层", "invoice.py 修改前必须保留旧格式。")
        self.note("other", "隐私", "秘密附件需要审阅。")
        patch = "*** Begin Patch\n*** Update File: app/invoice.py\n@@\n+秘密附件\n*** End Patch"
        for name,args in [("apply_patch",{"command":patch}),("Read",{"file_path":"app/invoice.py"}),
                          ("Edit",{"file_path":"app/invoice.py","new_string":"秘密附件"})]:
            reply=self.tool("PreToolUse", name, args,session_id=name)
            self.assertEqual(citations(reply),["main/rule"])
        self.assertFalse(self.tool("PermissionRequest","Read",{"file_path":"app/invoice.py"})["output"])
        self.assertFalse(self.tool("PreToolUse","Edit",{"new_string":"app/invoice.py"})["output"])

    def test_post_error_does_not_search_untrusted_stdout(self):
        self.note("io", "I/O 故障", "遇到 E128 错误先排查磁盘。")
        self.note("private", "个人", "内部备注需复核。")
        err={"exit_code":1,"stderr":"E128: 内部备注", "stdout":"内部备注"}
        self.assertEqual(citations(self.tool("PostToolUse","Bash",{},tool_response=err)),["main/io"])
        self.assertFalse(self.tool("PostToolUse","Bash",{},tool_response={**err,"exit_code":0})["output"])
        self.assertEqual(citations(self.tool("PostToolUseFailure","Bash",{},error="E128",
                                             session_id="cc")),["main/io"])

    def test_duplicate_evidence_from_a_second_document_does_not_cost_another_delivery(self):
        self.note("first","结算审核","结算回调须保持幂等。")
        start=self.ask("结算回调如何保持幂等")
        self.assertEqual(citations(start),["main/first"])
        self.deliver(start)
        self.note("later","回调","结算回调必须保持幂等。")
        self.assertFalse(self.ask("幂等的结算回调")["output"])
        self.note("later","回调","结算回调必须保持幂等，但冲正单另行登记。")
        self.assertEqual(citations(self.ask("幂等的结算回调")),["main/later"])

    def test_same_source_uses_one_citation_and_unseen_atoms_are_not_lost(self):
        self.note("three","资料","- [decision] 已借鉴 Hydra 的存储。\n- [decision] 已适配 Atlas 的检索。\n- [decision] 已引入 Gem 的分类。")
        reply=self.ask(EXPAND)
        self.assertEqual(citations(reply),["main/three"])
        self.assertEqual(len(cards(reply)[0][0]["spans"]),3)
        self.deliver(reply)
        self.assertFalse(self.ask("已借鉴的开源项目")["output"])

    def test_tight_budget_never_separates_an_obligation_from_its_exception(self):
        body="支付审核必须重试。"+("长段理由。"*80)+"例外：撤销时禁止重试。"
        self.note("payment","审核",body)
        response=self.ask("支付审核",budget=610)
        self.assertTrue(cards(response))
        self.assertTrue(cards(response)[0][0].get("read_only_pointer"))
        self.assertLessEqual(len(json.dumps(response["output"],ensure_ascii=False).encode()),610)

    def test_output_budget_accounts_for_escaping_and_line_breaks(self):
        self.note("wire","风控",("风控评估 " + '"规则"\\\n')*91)
        reply=self.ask("风控评估",budget=888)
        size=len(json.dumps(reply["output"],ensure_ascii=False).encode())
        self.assertLessEqual(size,888)
        self.assertEqual(citations(reply),["main/wire"])

    def test_undelivered_and_unrelated_content_do_not_consume_the_budget(self):
        self.note("first","支付","支付审核至少两次。")
        original=self.ask("支付审核")
        self.assertTrue(citations(original))
        again=self.ask("支付审核")
        self.assertEqual(again,original)
        self.deliver(again)
        self.assertFalse(self.ask("支付审核")["output"])


class BoundDelivery(DeliveryCase):
    def test_reviewed_new_source_version_can_reestablish_the_same_decision(self):
        self.note("one","上线规则","切换流量须保留旧配置。",source_revision=1)
        first = self.ask("切换流量")
        self.deliver(first)
        self.note("one","上线规则","切换流量须保留旧配置。",source_revision=2)
        revised = self.ask("切换流量")
        self.assertEqual(citations(revised),["main/one"])
        self.assertNotEqual(cards(first)[0][0]["review_id"], cards(revised)[0][0]["review_id"])

    def test_other_workspaces_cannot_reset_a_flushed_delivery(self):
        self.note("rule","切换流量","切换流量必须先确认回滚方案。",source_revision=1)
        original=self.ask("切换流量")
        self.assertEqual(citations(original),["main/rule"])
        self.deliver(original)
        for version in (1,2):
            self.note("foreign","其他版本","切换流量需要额外确认。","D:/elsewhere",source_revision=version)
            again=self.ask("切换流量")
            self.assertEqual(citations(again),[])
            self.deliver(again)
        self.note("rule","切换流量","切换流量必须先确认回滚方案。",source_revision=2)
        replacement=self.ask("切换流量")
        self.assertEqual(citations(replacement),["main/rule"])
        self.assertNotEqual(cards(original)[0][0]["review_id"],cards(replacement)[0][0]["review_id"])

    def test_reclassified_review_is_not_suppressed(self):
        path=self.note("one","税款校核","税款校核使用申报日汇率。")
        first = self.ask("税款校核")
        self.deliver(first)
        from admission import review
        from memory_runtime import parse_note
        note=parse_note(path,self.vault)
        review(self.runtime.db,note,"reference",SCOPE,"temporarily disputed",{"basis":"technical review"})
        self.assertFalse(self.ask("税款校核")["output"])
        admit_note(self.runtime,path)
        self.assertEqual(citations(self.ask("税款校核")),["main/one"])

    def test_unflushed_overlap_is_replanned_and_compaction_restores_the_rule(self):
        self.note("a","表单","表单汇总要排除注销项目。")
        self.note("b","明细","明细校核要列出注销项目。")
        both=self.ask("表单汇总和明细校核")
        self.assertCountEqual(citations(both),["main/a","main/b"])
        self.deliver(self.ask("表单汇总"))
        remaining=self.ask("表单汇总和明细校核")
        self.assertEqual(citations(remaining),["main/b"])
        self.deliver(remaining)
        self.assertCountEqual(citations(self.ask("表单汇总和明细校核",context_generation=1)),["main/a","main/b"])

    def test_tool_budget_and_main_budget_are_separate(self):
        self.note("a","数据导入","data.py 必须保留旧版字段。")
        self.runtime.knowledge_config={"tool_tokens":10,"prompt_tokens":350}
        tool=self.ask("",hook_event_name="PreToolUse",tool_name="Edit",tool_input={"file_path":"data.py"})
        self.assertFalse(tool["output"])
        self.assertEqual(citations(self.ask("data.py")),["main/a"])


class NativeClient(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.note("rule","兼容性","invoice.py 修改前必须保留旧格式。")
        self.note("io","存储","遇到 E128 错误先排查磁盘。")
        (self.root/"config.json").write_text(json.dumps({"vault":str(self.vault),
                                             "memory_models":False}), encoding="utf-8")

    def native_prompt(self, client, session, cwd, *, encoding, transcript=None, **event):
        import os, subprocess
        payload = dict(session_id=session, cwd=cwd, hook_event_name="UserPromptSubmit",
                       prompt="修改 invoice.py 有哪些兼容性要求？")
        payload.update(event)
        if payload["hook_event_name"] != "UserPromptSubmit":
            payload.pop("prompt",None)
        if transcript is not None:
            payload["transcript_path"] = transcript
        env = dict(os.environ, PYTHONUTF8="0")
        if encoding is None:
            env.pop("PYTHONIOENCODING", None)
        else:
            env["PYTHONIOENCODING"] = encoding
        completed = subprocess.run(
            [sys.executable, str(ROOT / "app/memory_cli.py"), "hook", "--home",
             str(self.root), "--kind", client], env=env, input=json.dumps(
                 payload, ensure_ascii=False).encode("utf-8"), timeout=12, capture_output=True)
        self.assertEqual(completed.returncode, 0, completed.stderr[-320:])
        try:
            result = json.loads(completed.stdout.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            self.fail(f"Native client could not decode the hook response as UTF-8 JSON: {exc}")
        return {"output": result}

    def test_native_session_start_deduplicates_before_indexing_and_resets_after_compaction(self):
        workspace=str(self.root)
        self.note("rule","兼容性","invoice.py 修改前必须保留旧格式。",workspace)
        def notify(source, client="codex", sid="s", cwd=workspace, **kw):
            result=self.native_prompt(client,sid,cwd,encoding="utf-8",hook_event_name="SessionStart",
                                      source=source,**kw)
            self.assertEqual(result["output"],{})
        def ask(client="codex",sid="s",**kw):
            return citations(self.native_prompt(client,sid,workspace,encoding="utf-8",**kw))
        notify("startup")
        self.assertEqual(ask(),["main/rule"])
        self.assertEqual(ask(context_generation=133,task_id="another",turn_id="again"),[])
        notify("startup","claude")
        self.assertEqual(ask("claude"),["main/rule"])
        notify("compact","claude")
        notify("compact",sid="another")
        notify("compact",cwd=str(self.root/"elsewhere"))
        notify("compact",agent_id="nested")
        self.assertEqual(ask(),[])
        self.assertEqual(ask("claude"),["main/rule"])
        self.assertEqual(ask("claude"),[])
        notify("compact")
        self.assertEqual(ask(),["main/rule"])
        self.assertEqual(ask(prompt="编辑 invoice.py 如何兼容旧版本？"),[])
        self.assertEqual(ask(hook_event_name="PreToolUse",tool_name="Read",
                             tool_input={"file_path":"invoice.py"}),[])
        self.assertEqual(ask(sid="another"),["main/rule"])

    def test_live_window_survives_listener_catch_up_without_masking_native_compaction(self):
        from listener import Store
        workspace=str(self.root)
        self.note("rule","兼容性","invoice.py 修改前必须保留旧格式。",workspace)
        store=Store(self.root)
        self.addCleanup(store.db.close)
        transcript=self.root/"tracking.jsonl"
        def write(event,**fields):
            with transcript.open("a",encoding="utf-8") as dest:
                dest.write(json.dumps({"type":event,"payload":fields})+"\n")
        def deliver(**kw):
            return self.native_prompt("codex","live",workspace,encoding="utf-8",transcript=str(transcript),**kw)
        write("session_meta",id="live",cwd=workspace)
        self.assertEqual(deliver(hook_event_name="SessionStart",source="startup")["output"],{})
        self.assertEqual(citations(deliver()),["main/rule"])
        store.ingest(transcript,"codex")
        self.assertEqual(deliver()["output"],{})
        write("event_msg",type="turn_started",turn_id="another-turn")
        self.assertEqual(deliver()["output"],{})
        write("compacted",window_id="next-context")
        store.ingest(transcript,"codex")
        self.assertEqual(citations(deliver()),["main/rule"])
        self.assertEqual(deliver()["output"],{})
        other=self.native_prompt("codex","live",workspace,encoding="utf-8",transcript=str(self.root/"another.jsonl"))
        self.assertEqual(citations(other),["main/rule"])

    def test_another_transcript_with_same_session_id_cannot_rotate_the_active_window(self):
        from listener import Store
        store=Store(self.root)
        self.addCleanup(store.db.close)
        cwd=str(self.root)
        self.note("rule","兼容性","invoice.py 修改前必须保留旧格式。",cwd)
        current=self.root/"active.jsonl"
        foreign=self.root/"other.jsonl"
        meta=json.dumps({"type":"session_meta","payload":{"id":"same","cwd":cwd}})+"\n"
        current.write_text(meta,encoding="utf-8")
        store.ingest(current,"codex")
        def ask(**fields):
            return self.native_prompt("codex","same",cwd,encoding="utf-8",transcript=str(current),**fields)
        ask(hook_event_name="SessionStart",source="startup")
        self.assertEqual(citations(ask()),["main/rule"])
        foreign.write_text(meta+json.dumps({"type":"compacted","payload":{"window_id":"foreign"}})+"\n",
                           encoding="utf-8")
        store.ingest(foreign,"codex")
        self.assertEqual(ask()["output"],{})
        def other(**fields):
            return self.native_prompt("codex","same",cwd,encoding="utf-8",transcript=str(foreign),**fields)
        self.assertEqual(other(hook_event_name="SessionStart",source="compact")["output"],{})
        self.assertEqual(citations(other()),["main/rule"])
        self.assertEqual(ask()["output"],{})
        self.assertEqual(other()["output"],{})

    def test_upgrading_an_active_window_preserves_the_original_flush(self):
        import time
        from event_identity import workspace_key
        cwd=str(self.root)
        self.note("rule","兼容性","invoice.py 修改前必须保留旧格式。",cwd)
        with self.runtime.db as db:
            db.execute("""CREATE TABLE memory_hook_windows(client TEXT,workspace TEXT,session TEXT,
                transcript TEXT,generation TEXT,opened REAL,PRIMARY KEY(client,workspace,session))""")
            db.execute("INSERT INTO memory_hook_windows VALUES(?,?,?,?,?,?)",
                       ("codex",workspace_key(cwd),"live","","first",time.time()))
        def ask(**fields):
            return self.native_prompt("codex","live",cwd,encoding="utf-8",**fields)
        self.assertEqual(citations(ask()),["main/rule"])
        self.assertEqual(ask(hook_event_name="SessionStart",source="resume")["output"],{})
        self.assertEqual(ask()["output"],{})
        other=str(self.root/"other.jsonl")
        self.assertEqual(ask(hook_event_name="SessionStart",source="startup",transcript=other)["output"],{})
        self.assertEqual(citations(ask(transcript=other)),["main/rule"])
        self.assertEqual(ask()["output"],{})

    def test_fresh_native_client_can_consume_chinese_under_a_legacy_pipe_encoding(self):
        for client, encoding in (("codex", None), ("codex", "gbk"), ("claude", "gbk")):
            with self.subTest(client=client, encoding=encoding):
                reply = self.native_prompt(client, client+"-fresh-"+str(encoding), SCOPE, encoding=encoding)
                self.assertEqual(citations(reply), ["main/rule"])
                self.assertEqual(set(reply["output"]), {"hookSpecificOutput"})

    @unittest.skipUnless(sys.platform == "win32", "Native Windows shell")
    def test_installed_commands_deliver_from_powershell_and_remain_reversible(self):
        import os, subprocess
        from unittest.mock import patch
        import knowledge_deployment as deploy
        from deployment import hook_command
        python = Path(sys.executable)
        legacy = {"type":"command", "command":hook_command(python, ROOT), "timeout":30}
        manual = {"type":"command", "command":"other", "commandWindows":"other-windows"}
        original = {"hooks":{"UserPromptSubmit":[{"hooks":[legacy, manual]}]}, "option":18}
        paths = {key:self.root/(key+".json") for key in ("service","codex","claude")}
        for key,path in paths.items():
            path.write_text(json.dumps(original if key=="codex" else {}), encoding="utf-8")
        with (patch.object(deploy,"targets",return_value=paths),
              patch.object(deploy.install,"PYTHON",python), patch.object(deploy.install,"SERVICE",ROOT)):
            before, after = deploy.planned({})
            config = after["codex"]
            def invoke(event,**fields):
                result={}
                for group in config["hooks"].get(event,[]):
                    for handler in group["hooks"]:
                        if handler==manual:
                            continue
                        command = handler.get("commandWindows",handler["command"])
                        payload = dict(session_id=fields.pop("sid","fresh-"+event), cwd=SCOPE,
                                       hook_event_name=event, **fields)
                        run = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",
                                              command+" --home '"+str(self.root).replace("'","''")+"'"],
                                             input=json.dumps(payload,ensure_ascii=False).encode("utf-8"),
                                             env=dict(os.environ,PYTHONUTF8="0",PYTHONIOENCODING="gbk"),
                                             capture_output=True,timeout=15)
                        self.assertEqual(run.returncode,0,run.stderr[-240:])
                        result.update(json.loads(run.stdout))
                return result
            self.assertEqual(invoke("SessionStart",source="startup",sid="fresh-UserPromptSubmit"),{})
            for event, fields, expected in [
                ("UserPromptSubmit",dict(prompt="修改 invoice.py 有哪些兼容性要求？"),"main/rule"),
                ("PreToolUse",dict(tool_name="Bash",tool_input={"command":"cat invoice.py"}),"main/rule"),
                ("PostToolUse",dict(tool_name="Bash",tool_input={"command":"npm test"},
                                   tool_response={"exit_code":2,"stderr":"E128"}),"main/io")]:
                with self.subTest(event=event):
                    self.assertEqual(citations({"output":invoke(event,**fields)}),[expected])
            self.assertEqual(invoke("UserPromptSubmit",prompt="修改 invoice.py 有哪些兼容性要求？"),{})
            delta = deploy.changes(before["codex"],config)
            self.assertEqual(deploy.undo(config,delta),original)
            paths["codex"].write_text(json.dumps(config),encoding="utf-8")
            self.assertEqual(deploy.planned({})[1]["codex"],config)
            config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["commandWindows"]="my reviewed edit"
            restored = deploy.undo(config,delta)
            self.assertEqual(restored["hooks"]["UserPromptSubmit"][0]["hooks"][0],config["hooks"]["UserPromptSubmit"][0]["hooks"][0])
            self.assertEqual(restored["hooks"]["UserPromptSubmit"][0]["hooks"][1],manual)

    @unittest.skipUnless(sys.platform == "win32", "Windows workspace path")
    def test_parent_segments_cannot_inherit_memory_from_the_lexical_prefix(self):
        foreign = "D:\\ContextRail\\..\\other"
        self.assertEqual(self.native_prompt("codex", "outside", foreign, encoding="utf-8")["output"], {})

    @unittest.skipUnless(sys.platform == "win32", "Windows extended drive path")
    def test_extended_drive_spelling_preserves_project_scope_and_delivery_generation(self):
        from listener import Store
        store = Store(self.root)
        self.addCleanup(store.db.close)
        path = self.root / "tracked.jsonl"
        sid = "first-conversation"
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": sid, "cwd": SCOPE}}) + "\n", encoding="utf-8")
        store.ingest(path, "codex")
        extended = "\\\\?\\D:\\ContextRail"
        transcript = "\\\\?\\" + str(path)
        received = self.native_prompt("codex", sid, extended, encoding="utf-8", transcript=transcript)
        self.assertEqual(citations(received), ["main/rule"])
        self.assertEqual(self.native_prompt("codex", sid, SCOPE, encoding="utf-8",
                                            transcript=str(path))["output"], {})
        self.assertEqual(citations(self.native_prompt("claude", "new-claude", extended, encoding="utf-8")),
                         ["main/rule"])
        for foreign in ("\\\\?\\D:\\ContextRail-other", "\\\\?\\D:\\ContextRail\\..\\other",
                        "\\\\?\\GLOBALROOT\\Device\\D:\\ContextRail"):
            self.assertEqual(self.native_prompt("codex", "separate", foreign, encoding="utf-8")["output"], {})

    def client(self, client="codex"):
        from memory_integration import append_hook_config
        command = f'"{sys.executable}" -X utf8 "{ROOT / "app/memory_cli.py"}" hook --home "{self.root}" --kind {client}'
        other={"type":"command","command":"another-command","timeout":1}
        original={"hooks":{"UserPromptSubmit":[{"hooks":[other]}]},"preference":9}
        options={"client":client} if client!="codex" else {}
        one=append_hook_config(original, command, **options)
        two=append_hook_config(one, command, **options)
        self.assertEqual(two,one)
        self.assertEqual(original["hooks"]["UserPromptSubmit"],[{"hooks":[other]}])
        self.assertEqual(one["preference"],9)
        self.assertEqual(one["hooks"]["UserPromptSubmit"][0]["hooks"],[other])
        return one["hooks"]

    def submit(self,hooks,event,**kw):
        import subprocess, os, shlex
        commands=[hook["command"] for group in hooks.get(event,[]) for hook in group["hooks"]
                  if hook["command"]!="another-command"]
        self.assertEqual(len(commands),1, event)
        payload=dict(session_id="test-native",cwd=SCOPE,hook_event_name=event,**kw)
        run=subprocess.run(commands[0] if os.name=="nt" else shlex.split(commands[0]),
            input=json.dumps(payload), capture_output=True, encoding="utf-8",timeout=12,check=True)
        return {"output":json.loads(run.stdout)}

    def test_one_native_delivery_per_generation_and_workspace(self):
        from listener import Store
        store=Store(self.root)
        self.addCleanup(store.db.close)
        transcript=self.root/"chat.jsonl"
        def record(event,data):
            with transcript.open("a",encoding="utf-8") as out:
                out.write(json.dumps({"type":event,"payload":data})+"\n")
            store.ingest(transcript,"codex")
        record("session_meta",{"id":"test-native","cwd":SCOPE})
        hooks=self.client()
        args=dict(tool_name="apply_patch",tool_input={"command":"*** Update File: invoice.py\n+test"},
                  transcript_path=str(transcript))
        self.assertEqual(citations(self.submit(hooks,"PreToolUse",**args)),["main/rule"])
        self.assertFalse(self.submit(hooks,"UserPromptSubmit",prompt="invoice.py",task_id="forged",
                                   context_generation=441,transcript_path=str(transcript))["output"])
        record("compacted",{"window_id":"next"})
        self.assertEqual(citations(self.submit(hooks,"UserPromptSubmit",prompt="invoice.py",
                                   transcript_path=str(transcript))),["main/rule"])
        self.assertFalse(self.submit(hooks,"PreToolUse",**args)["output"])

    def test_codex_success_and_error_have_separate_effects(self):
        hooks=self.client()
        args=dict(tool_name="Bash",tool_input={"command":"npm test"})
        self.assertFalse(self.submit(hooks,"PostToolUse",tool_response={"exit_code":0,
                         "stdout":"E128"},**args)["output"])
        failed=self.submit(hooks,"PostToolUse",tool_response={"exit_code":2,"stderr":"E128"},**args)
        self.assertEqual(citations(failed),["main/io"])

    def test_claude_failure_supplies_next_step_and_never_blocks(self):
        hooks=self.client("claude")
        result=self.submit(hooks,"PostToolUseFailure",tool_name="Bash",
                           tool_input={"command":"npm test"},error="E128")
        self.assertEqual(citations(result),["main/io"])
        self.assertEqual(set(result["output"]),{"hookSpecificOutput"})


class DeliveryOutcomes(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.note("z","索引","票据索引优先按顺序号排序。")
        self.note("a","索引","票据索引优先按到期日排序。")
        self.note("proof","验收","按到期日的方案满足报表检查。")
        self.note("elsewhere","证据","新结论。",scope="D:/unrelated")
        self.note("draft","材料","未确认结论。",approved=False)
        (self.root/"config.json").write_text(json.dumps({"vault":str(self.vault),
                                             "memory_models":False}),encoding="utf-8")

    def command(self, action, *, session="session", scope=SCOPE, **kw):
        import io, contextlib
        from unittest.mock import patch
        from memory_cli import main
        argv=["memory_cli.py", action, "--scope", scope, "--home",str(self.root)]
        if session is not None:
            argv.extend(["--session",session])
        for name,val in kw.items():
            argv.extend(["--"+name,str(val)])
        out=io.StringIO()
        with patch.object(sys,"argv",argv),contextlib.redirect_stdout(out):
            main()
        return json.loads(out.getvalue())

    def report(self,**kw):
        return self.command("context-report",**kw)

    def outcome(self,claim,stage,**kw):
        return self.command("context-feedback",receipt=claim["receipt"],unit=claim["unit"],outcome=stage,**kw)

    def test_report_separates_prepared_delivery_and_actual_use(self):
        ready=self.ask("票据索引")
        prepared=self.report()
        self.assertGreaterEqual(prepared["retrieved"],2)
        self.assertEqual((prepared["selected"],prepared["delivered"],prepared["used"]),(2,0,0))
        self.assertFalse(prepared["claims"])
        self.deliver(ready)
        self.deliver(ready)
        report=self.report()
        self.assertEqual(report["delivered"],2)
        self.assertEqual(report["used"],0)
        self.assertEqual(report["delivery_bytes"],len(json.dumps(ready["output"],ensure_ascii=False).encode()))
        self.assertEqual(len(report["claims"]),2)
        self.assertFalse(self.report(scope="D:/other")["delivered"])
        self.assertFalse(self.report(session="someone-else")["delivered"])
        self.assertFalse(self.report(session=None)["claims"])

    def test_only_verified_outcomes_rank_and_revision_withdraws_the_signal(self):
        first=self.ask("票据索引")
        self.assertEqual(citations(first)[0],"main/z")
        self.deliver(first)
        chosen=next(c for c in self.report()["claims"] if c["source"]=="main/a")
        self.assertFalse(self.outcome(chosen,"helpful",evidence="main/proof")["accepted"])
        self.assertTrue(self.outcome(chosen,"used")["accepted"])
        self.assertTrue(self.outcome(chosen,"used")["accepted"])
        self.assertEqual(self.report()["used"],1)
        self.assertEqual(citations(self.ask("票据索引",session_id="2"))[0],"main/z")
        self.assertTrue(self.outcome(chosen,"helpful",evidence="main/proof")["accepted"])
        self.assertTrue(self.outcome(chosen,"helpful",evidence="main/proof")["accepted"])
        self.assertFalse(self.outcome(chosen,"failed",evidence="main/proof")["accepted"])
        self.assertEqual(self.report()["helpful"],1)
        self.assertEqual(citations(self.ask("票据索引",session_id="2"))[0],"main/a")
        self.note("proof","验收","先前结果已不适用。")
        self.assertEqual(citations(self.ask("票据索引",session_id="3"))[0],"main/z")

    def test_no_forged_or_unreviewed_feedback_and_correction_is_distinct(self):
        self.deliver(self.ask("票据索引"))
        chosen=self.report()["claims"][0]
        for kw in (dict(session="other"),dict(scope="D:/other"),dict(task="other")):
            self.assertFalse(self.outcome(chosen,"used",**kw)["accepted"])
        for evidence in ("main/elsewhere","main/draft",chosen["source"],"main/unknown"):
            self.assertFalse(self.outcome(chosen,"corrected",evidence=evidence)["accepted"])
        self.assertTrue(self.outcome(chosen,"corrected",evidence="main/proof")["accepted"])
        report=self.report()
        self.assertEqual((report["used"],report["corrected"],report["helpful"]),(0,1,0))
        self.assertEqual(citations(self.ask("票据索引",session_id="second"))[0],"main/a")
        self.note("z","索引","票据索引优先按顺序号排序。",source_revision=2)
        self.assertFalse(self.outcome(chosen,"used")["accepted"])
        self.assertEqual(citations(self.ask("票据索引",session_id="third"))[0],"main/z")

    def test_pointers_never_count_as_confirmed_facts(self):
        self.note("bill","账单","账单必须收齐。"+"包含折扣。"*110+"例外：撤销时禁止重试。")
        self.deliver(self.ask("账单",budget=620))
        report=self.report()
        self.assertEqual((report["delivered"],report["pointers"]),(0,1))
        self.assertFalse(self.outcome(report["claims"][0],"used")["accepted"])

    def test_one_result_per_task_even_if_represented_after_compaction(self):
        self.deliver(self.ask("票据索引"))
        first=self.report()["claims"][0]
        self.outcome(first,"used")
        self.outcome(first,"failed",evidence="main/proof")
        self.deliver(self.ask("票据索引",context_generation=2))
        second=next(c for c in self.report()["claims"] if c["source"]==first["source"] and
                    c["receipt"]!=first["receipt"])
        self.outcome(second,"used")
        report=self.report()
        self.assertEqual((report["delivered"],report["used"],report["failed"]),(4,1,1))

    def test_operator_trials_do_not_pollute_daily_context_statistics(self):
        trial="knowledge-eval-sample"
        self.deliver(self.ask("票据索引",session_id=trial))
        self.deliver(self.ask("天气"))
        self.assertEqual(self.report(session=trial)["delivered"],2)
        regular=self.report(session=None)
        self.assertEqual((regular["requests"],regular["outputs"]),(1,0))
        self.assertEqual(regular["no_match"],1)

    def test_native_evaluation_receipts_stay_auditable_outside_usage_and_feedback(self):
        from knowledge_feedback import mark_operator_trials
        trial=self.ask("票据索引")
        self.deliver(trial)
        self.deliver(self.ask("天气"))
        for amount in (1,0):
            self.assertEqual(mark_operator_trials(self.runtime.db,"knowledge-eval-native",[trial["receipt"]]),amount)
        ordinary=self.report(session=None)
        self.assertEqual((ordinary["requests"],ordinary["outputs"],ordinary["delivery_bytes"]),(1,0,0))
        detail=self.report()
        self.assertEqual((detail["requests"],detail["outputs"],detail["delivered"]),(2,1,2))
        self.assertFalse(self.outcome(detail["claims"][0],"used")["accepted"])

    def test_operator_labels_preserve_feedback_and_reject_invalid_batches_atomically(self):
        from knowledge_feedback import mark_operator_trials
        normal=self.ask("票据索引")
        self.deliver(normal)
        self.assertTrue(self.outcome(self.report()["claims"][0],"used")["accepted"])
        other=self.ask("天气")
        self.deliver(other)
        with self.assertRaises(ValueError):
            mark_operator_trials(self.runtime.db,"knowledge-eval-native",[other["receipt"],normal["receipt"]])
        ordinary=self.report(session=None)
        self.assertEqual((ordinary["requests"],ordinary["outputs"],ordinary["used"]),(2,1,1))

    def test_never_attribute_delivery_to_an_unconfirmed_transport(self):
        self.ask("票据索引")
        report=self.report()
        self.assertEqual((report["unconfirmed"],report["outputs"],report["no_match"]),(1,0,0))


class Reliability(DeliveryCase):
    def test_error_in_background_embeddings_never_disables_reviewed_recall(self):
        class Offline:
            def embed(self,texts):
                raise RuntimeError("offline")
        self.runtime.models=Offline()
        self.note("one","历史","已借鉴 Sparrow 的记忆模块。")
        self.runtime.catalog_reconcile()
        self.assertEqual(citations(self.ask(EXPAND)),["main/one"])
        self.assertFalse(self.runtime.recall("Sparrow",mode="text",scope=SCOPE)["results"][0].get("topics"))

    def test_reranker_failure_keeps_intent_routing(self):
        class UnavailableRanker:
            def embed(self,texts):return [[1.,0.] for t in texts]
            def rerank(self,*args):raise RuntimeError("offline")
        self.runtime.models=UnavailableRanker()
        self.note("prev","历史","已借鉴 Sparrow 的多语召回。")
        self.note("other","无关","日常出行路线。")
        self.note("ref","参考","寻找新的开源方案。")
        self.assertEqual(citations(self.ask(EXPAND)),["main/prev"])

    def test_disallowed_capture_content_can_only_be_referred_to(self):
        self.note("old","结算配置","结算配置按租户选择，api_key=syntheticExampleValue123456")
        info=cards(self.ask("结算配置"))
        self.assertEqual(len(info),1)
        self.assertTrue(info[0][0].get("read_only_pointer"))
        self.assertFalse(info[0][1])

    def test_qualifiers_and_corrections_are_never_lost_in_the_same_document(self):
        self.note("old","结算配置","- [rule] 周期结算必须双人复核。\n- [scope] 仅适用于月度批次。\n- [correction] 小额免审。")
        reply=cards(self.ask("周期结算"))
        self.assertEqual(len(reply),1)
        original=self.runtime.recall("周期结算",scope=SCOPE,compact=False,mode="text")["results"][0]
        self.assertEqual(len(reply[0][1]),len(original["excerpt"]))

    def test_watchers_view_can_deliver_even_while_model_capacity_is_occupied(self):
        from resource_broker import ResourceBroker
        import time
        self.note("prev","历史","已借鉴 Sparrow 的多语召回。")
        broker=ResourceBroker(self.root,{})
        broker.hook_catalog=self.runtime
        with broker.execution:
            result=broker.execute(dict(method="engineering/prepare_hook",id=4,params={
                "deadline":time.monotonic()+1.5,"payload":dict(session_id="session",cwd=SCOPE,prompt=EXPAND),
                "max_chars":6000}))
        self.assertEqual(citations(result["result"]["structuredContent"]["result"]),["main/prev"])


class QualifiedConclusions(DeliveryCase):
    def test_a_short_budget_cannot_turn_a_scoped_adoption_into_a_global_fact(self):
        self.note("candidate","选型","- [decision] ProjectA 已采用 Aurora 的归档方案。"+
                  "包含账本字段。"*36+"\n- [scope] 仅适用于离线归档。")
        reply=cards(self.ask("Aurora 归档",budget=650))
        self.assertEqual(len(reply),1)
        self.assertEqual([(meta.get("read_only_pointer"),len(body)) for meta,body in reply],[(True,0)])

    def test_a_typed_conclusion_never_loses_its_unmarked_restriction(self):
        self.note("prior","选型","ProjectA 已采用 Aurora 的归档方案。"+
                  "包含账本字段。"*36+"仅限离线归档。")
        reply=cards(self.ask("Aurora 归档",budget=650))
        self.assertEqual([(meta.get("read_only_pointer"),len(body)) for meta,body in reply],[(True,0)])

    def test_distinct_voice_only_joins_with_the_same_complete_limit(self):
        from knowledge_index import browse
        guard="仅用于离线环境。"
        direct="ProjectA 已采用 Aurora 的归档方案。"
        passive="Aurora 的归档方案已被 ProjectA 采用。"
        self.note("direct","归档",direct+guard)
        self.note("passive","归档",passive+guard)
        self.note("different","归档",direct+"仅用于在线环境。")
        self.note("unrestricted","归档",direct)
        result=browse(self.runtime,SCOPE)
        self.assertEqual((result["fact_count"],result["consolidated"]),(3,1))
        merged=next(f for f in result["facts"] if len(f["evidence"])==2)
        self.assertTrue(merged["requires_readback"])
        self.assertEqual({e["source"]:e["qualifier_span"] for e in merged["evidence"]},
                         {"main/direct":[len(direct),len(guard)],"main/passive":[len(passive),len(guard)]})
        delivered=cards(self.ask("Aurora 归档方案"))
        self.assertEqual(len(delivered),3)
        same=[(meta,body) for meta,body in delivered if meta.get("also")]
        self.assertEqual(len(same),1)
        meta,body=same[0]
        source=meta["readback"]["arguments"]["identifier"]
        self.assertEqual(len(body),len({"main/direct":direct,"main/passive":passive}[source])+len(guard))

    def test_conditional_obligations_require_both_the_guard_and_the_attribution(self):
        from knowledge_index import browse
        for name,body in [("a","账本必须留存 3 份凭证；已撤销订单除外。"),
                          ("b","账本须留存 3 份凭证；已撤销订单除外。"),
                          ("c","账本须留存 3 份凭证；已过期订单除外。"),
                          ("d","用户确认 账本须留存 3 份凭证；已撤销订单除外。")]:
            self.note(name,"凭证",body)
        result=browse(self.runtime,SCOPE)
        self.assertEqual(result["fact_count"],3)
        self.assertEqual([set(e["source"] for e in f["evidence"]) for f in result["facts"]
                          if len(f["evidence"])>1],[{"main/a","main/b"}])
        self.assertEqual([f["evidence"][0]["source"] for f in result["facts"]
                          if f.get("authority")=="reported"],["main/d"])

    def test_source_outline_locates_all_limits_without_granting_history(self):
        from knowledge_index import browse
        intro="## 归档\n\n仅适用于试点项目。\n"
        rule="- [decision] 结算必须保留 2 份凭据。"
        exception="- [exception] 已撤销订单除外。"
        self.note("archive","归档试点",intro+rule+"\n"+exception,approved=False)
        result=browse(self.runtime,SCOPE,history=True,source="main/archive")
        outline=result.get("outline",[])
        self.assertEqual([(p["kind"],p["offset"],p["size"]) for p in outline],
                         [("decision",len(intro),len(rule)),("exception",len(intro)+len(rule)+1,len(exception))])
        self.assertTrue(all(p["requires_readback"] for p in outline))
        self.assertEqual(browse(self.runtime,SCOPE,source="main/archive")["outline"],[])
        self.assertEqual(browse(self.runtime,SCOPE,source="main/archive",history=True,limit=1)["outline"],
                         outline[:1])
        self.assertFalse(self.ask("结算凭据")["output"])

    def test_implicit_research_can_find_a_passive_adoption_with_no_shared_words(self):
        self.note("prior","归档","Aurora 的归档方案已被 ProjectA 采用。仅适用于离线环境。")
        self.note("proposal","候选","Aurora 的归档方案将被 ProjectA 采用。仅适用于离线环境。")
        self.assertEqual(citations(self.ask("有哪些开源项目值得借鉴？")),["main/prior"])


class StructuredFacts(DeliveryCase):
    def test_same_business_fact_in_active_and_passive_voice_retains_both_proofs(self):
        self.note("direct","账款","ContextRail 已采用 Aurora 的账款清分规则。")
        self.note("passive","结算","Aurora 的账款清分规则已被 ContextRail 采用。")
        self.note("negation","更改","ContextRail 未采用 Aurora 的账款清分规则。")
        self.note("other","更改","ContextRail 已采用 Aurora 的账款清分规则。","D:/elsewhere")
        groups=cards(self.ask("Aurora 账款清分规则"))
        self.assertEqual(len(groups),2)
        self.assertCountEqual([len(meta.get("also",[])) for meta,_ in groups],[0,1])
        self.assertCountEqual([s for meta,_ in groups for s in
                               [meta["readback"]["arguments"]["identifier"],*meta.get("also",[])]],
                              ["main/direct","main/passive","main/negation"])

    def test_english_and_chinese_equivalent_rules_preserve_modal_force_and_numbers(self):
        self.note("a","Audit","Invoices must retain 3 receipts.")
        self.note("b","Audit","Invoices are required to retain 3 receipts.")
        self.note("c","Audit","Invoices should retain 3 receipts.")
        self.note("d","Audit","Invoices must retain 4 receipts.")
        self.note("e","Audit","Invoices must not retain 3 receipts.")
        response=cards(self.ask("Invoices receipts"))
        self.assertEqual(len(response),4)
        self.assertEqual(sum(len(meta.get("also",[])) for meta,_ in response),1)

    def test_disputed_conditions_and_code_literals_remain_separate(self):
        self.note("a","税务","税务记录不得保留身份证号。")
        self.note("b","税务","税务记录禁止保留身份证号。")
        self.note("c","税务","境外税务记录禁止保留身份证号。")
        self.note("d","税务","税务记录不得保留身份证号。",conditions="archived")
        facts=cards(self.ask("税务记录"))
        self.assertEqual(len(facts),3)
        grouped=[{meta["readback"]["arguments"]["identifier"],*meta.get("also",[])}
                 for meta,_ in facts if meta.get("also")]
        self.assertEqual(grouped,[{"main/a","main/b"}])
        self.assertEqual([meta["when"] for meta,_ in facts if "when" in meta],
                         [{"conditions":"archived"}])

    def test_only_current_authorized_topic_members_are_navigable_by_default(self):
        import io,contextlib
        from unittest.mock import patch
        from memory_cli import main
        self.note("a","pay","订单必须记录结算日期。")
        self.note("b","bills","订单须记录结算日期。")
        self.note("c","both","订单归档关联复核。")
        self.note("d","audit","订单审计归档。")
        self.note("draft","bills","未确认。",approved=False)
        self.note("external","pay","外部。","D:/elsewhere")
        self.runtime.models=TopicMembership.Embeddings()
        self.runtime.catalog_reconcile()
        (self.root/"config.json").write_text(json.dumps({"vault":str(self.vault),"memory_models":False}),
                                            encoding="utf-8")
        def index(*args):
            stream=io.StringIO()
            argv=["memory_cli.py","context-index","--scope",SCOPE,"--home",str(self.root),*args]
            with patch.object(sys,"argv",argv),contextlib.redirect_stdout(stream):
                main()
            return json.loads(stream.getvalue())
        current=index()
        self.assertEqual(current["sources"],4)
        self.assertEqual(current["multi_topic"],1)
        self.assertEqual(current["fact_count"],3)
        self.assertEqual({s for g in current["topics"] for s in g["sources"]},
                         {"main/a","main/b","main/c","main/d"})
        fact=next(c for c in current["facts"] if len(c["evidence"])==2)
        self.assertEqual(fact["predicate"],"require")
        self.assertEqual({e["source"] for e in fact["evidence"]},{"main/a","main/b"})
        self.assertEqual(index("--history")["sources"],5)


class Activation(DeliveryCase):
    def test_review_withdrawal_is_scoped_and_does_not_override_a_newer_decision(self):
        from admission import review
        from memory_runtime import parse_note
        from datetime import datetime,timezone
        import subprocess
        now=datetime.now(timezone.utc).isoformat()
        records=[]
        db=self.runtime.db
        for identifier,topic in (("a","费用核销"),("b","数据备份")):
            source=self.note(identifier,topic,topic+"需要双人确认。",approved=False)
            n=parse_note(source,self.vault)
            review(db,n,"reference","unknown","缺少证明",{"checks":["reference_only"]})
            old=db.execute("SELECT max(id) FROM admission_reviews").fetchone()[0]
            review(db,n,"accepted",SCOPE,"复核通过",{"current_spans":[n["content"]],
                "original_review_id":old,"review_method":"scoped_consumer_evidence","verified_at":now,
                "effective_metadata":{"status":"verified","type":"pattern","verified_at":now}})
            approved=db.execute("SELECT max(id) FROM admission_reviews").fetchone()[0]
            records.append({"previous":old,"accepted":approved,"path":n["path"]})
        receipt=self.root/"technical-reviews.json"
        receipt.write_text(json.dumps({"scope":SCOPE,"method":"scoped_consumer_evidence","reviewed_at":now,
                                      "reviews":records}),encoding="utf-8")
        self.assertEqual(citations(self.ask("费用核销")),["main/a"])
        admit_note(self.runtime,source)
        self.assertEqual(citations(self.ask("数据备份")),["main/b"])
        count=db.execute("SELECT count(*) FROM admission_reviews").fetchone()[0]
        for attempt in range(2):
            call=subprocess.run([sys.executable,"-c",
                "import sys,knowledge_deployment as kd;kd.install.SERVICE=kd.Path(sys.argv.pop(1));kd.main()",
                str(self.root),"--withdraw-reviews",str(receipt)],cwd=ROOT,capture_output=True,
                text=True,encoding="utf-8",timeout=12)
            self.assertEqual(citations(self.ask("费用核销")),[])
            self.assertEqual(citations(self.ask("数据备份")),["main/b"])
            self.assertEqual(call.returncode,0,call.stderr)
            self.assertEqual(json.loads(call.stdout)["withdrawn"],1-attempt)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_reviews").fetchone()[0],count+1)

    def test_restore_preserves_later_edits_and_the_original_prompt_handler(self):
        from deployment import hook_command
        from memory_integration import append_hook_config
        original=hook_command(Path(sys.executable),self.root)
        signed=hook_command(Path(sys.executable),self.root,"codex")
        before={"hooks":{"UserPromptSubmit":[{"hooks":[{"type":"command","command":original,"timeout":30}]}]}}
        merged=append_hook_config(before,signed)
        self.assertEqual(merged["hooks"]["UserPromptSubmit"],before["hooks"]["UserPromptSubmit"])
        from knowledge_deployment import changes,undo
        delta=changes(before,merged)
        merged["custom"]={"account":"still here"}
        own={"hooks":[{"command":"manual action"}]}
        merged["hooks"]["PreToolUse"].append(own)
        reverted=undo(merged,delta)
        self.assertEqual(reverted,{**before,"custom":merged["custom"],
                                   "hooks":{**before["hooks"],"PreToolUse":[own]}})
        self.assertEqual(undo(reverted,delta),reverted)


class DeliveryContention(DeliveryCase):
    def busy(self,duration):
        import sqlite3,threading
        db=sqlite3.connect(self.root/"state.sqlite",check_same_thread=False)
        db.execute("BEGIN IMMEDIATE")
        release=threading.Timer(duration,db.commit)
        release.start()
        self.addCleanup(db.close)
        self.addCleanup(release.join)

    def setUp(self):
        super().setUp()
        self.note("prior","旧方案","已采用 Pico 的项目记忆机制。")
        self.runtime.catalog_reconcile()
        self.runtime._catalog_events=True
        self.payload=dict(prompt=EXPAND,cwd=SCOPE,session_id="sample")

    def test_overlapping_maintenance_does_not_drop_a_relevant_request(self):
        import time
        self.busy(.11)
        result=prepare(self.runtime,self.payload,deadline=time.monotonic()+1.45)
        self.assertEqual(citations(result),["main/prior"])

    def test_long_write_expires_without_poisoning_retry(self):
        import time
        self.busy(.55)
        start=time.monotonic()
        result=prepare(self.runtime,self.payload,deadline=start+.14)
        self.assertFalse(result["output"])
        self.assertLess(time.monotonic()-start,.42)
        self.assertEqual(citations(prepare(self.runtime,self.payload)),["main/prior"])

    def test_successful_transport_survives_a_simultaneous_catalog_write(self):
        from resource_client import RemoteRuntime
        result=prepare(self.runtime,self.payload)
        self.assertEqual(citations(result),["main/prior"])
        self.busy(.045)
        RemoteRuntime(self.root).acknowledge_optional_hook(result["receipt"])
        self.assertFalse(prepare(self.runtime,self.payload)["output"])

    def test_flush_retry_uses_remaining_foreground_budget(self):
        from resource_client import RemoteRuntime
        result=prepare(self.runtime,self.payload)
        self.assertTrue(citations(result))
        self.busy(.31)
        RemoteRuntime(self.root).acknowledge_optional_hook(result["receipt"])
        self.assertFalse(prepare(self.runtime,self.payload)["output"])

    def test_native_deadline_reports_contention_separately_from_irrelevance(self):
        import time
        self.busy(.32)
        expired=prepare(self.runtime,self.payload,deadline=time.monotonic()+.1)
        self.assertEqual(expired.get("deferred"),"storage_busy")
        unrelated=prepare(self.runtime,{**self.payload,"prompt":"出行天气"})
        self.assertFalse(unrelated["output"])
        self.assertFalse(unrelated.get("deferred"))
        self.assertTrue(unrelated["receipt"])


    def test_catalog_owner_can_finish_a_vault_scan_without_blocking_current_evidence(self):
        from resource_broker import ResourceBroker
        import time, threading
        broker=ResourceBroker(self.root,{})
        self.addCleanup(broker.close)
        broker.attach_context(self.runtime)
        block=threading.Event()
        ready=threading.Event()
        def scan():
            with self.runtime.lock:
                ready.set()
                block.wait(3)
        thread=threading.Thread(target=scan)
        thread.start()
        try:
            ready.wait(1)
            def submit():
                result=broker.execute(dict(method="engineering/prepare_hook",id=9,params={
                    "deadline":time.monotonic()+1.2,"payload":self.payload,"max_chars":6000}))
                return result["result"]["structuredContent"]["result"]
            self.assertEqual(citations(submit()),["main/prior"])
            (self.vault/"prior.md").write_text("unreviewed",encoding="utf-8")
            self.assertFalse(submit()["output"])
        finally:
            block.set()
            thread.join()


class ArchiveNavigation(DeliveryCase):
    class Semantics:
        embedding_name="ledger"
        def embed(self,documents):
            return [([0.,1.] if "核验" in item else [1.,0.]) for item in documents]

    def test_observation_membership_beyond_the_intro_is_discoverable_without_injection(self):
        from knowledge_index import browse
        self.runtime.models=self.Semantics()
        self.note("payments","账单","发票备注。",approved=False)
        self.note("audit","审计","独立核验。",approved=False)
        mixed="## Summary\n\n"+"发票格式说明。"*90+"\n\n## Observations\n"
        mixed+="- [decision] 归档时必须核验凭证。\n- [scope] 本地账本。\n- [exception] 撤销单独处理。\n"
        mixed+="\n```md\n- [decision] 示例。\n```\n## Relations\n- refers to [[other]]".replace("\\","")
        self.note("mixed","整合",mixed,approved=False)
        self.runtime.catalog_reconcile()
        result=browse(self.runtime,SCOPE,history=True)
        groups=[set(g["sources"]) for g in result["topics"]]
        self.assertTrue(any({"main/mixed","main/audit"}<=g for g in groups))
        self.assertTrue(any({"main/mixed","main/payments"}<=g for g in groups))
        self.assertEqual(browse(self.runtime,SCOPE,history=True,source="main/mixed")["by_kind"],
                         {"decision":1,"scope":1,"exception":1})
        self.assertEqual(browse(self.runtime,SCOPE)["sources"],0)
        self.assertFalse(self.ask("归档时核验凭证")["output"])

    def test_projection_exposes_structured_fields_without_losing_a_qualification(self):
        from knowledge_index import browse
        self.note("decision","来源","- [decision] ProjectA 已采用 Aurora 的索引。实验环境例外。\n- [decision] 已适配 Vega。")
        self.runtime.catalog_reconcile()
        result=browse(self.runtime,SCOPE)
        self.assertEqual(result["by_kind"],{"decision":2})
        adoption=next(f for f in result["facts"] if f.get("predicate")=="adopt")
        self.assertEqual(adoption["subject"],"ProjectA")
        self.assertTrue(adoption["requires_readback"])
        self.assertEqual(len(adoption["evidence"]),1)
        self.assertEqual(len(cards(self.ask("Aurora 索引"))[0][1]),adoption["evidence"][0]["size"])


class Repartition(DeliveryCase):
    def test_concurrent_delivery_does_not_wait_for_clustering_and_retracted_points_do_not_resurface(self):
        import threading,time
        from unittest.mock import patch
        import numpy
        from knowledge_index import browse
        self.note("a","pay","已引入 Vega 的记忆索引。")
        retired=self.note("b","bills","已借鉴 Luna 的知识检索。")
        self.runtime.models=TopicMembership.Embeddings()
        reader=MemoryRuntime(self.vault,self.root/"state.sqlite",use_models=False,catalog_events=True)
        self.addCleanup(reader.close)
        reader.catalog_reconcile()
        busy=threading.Event()
        release=threading.Event()
        original=numpy.einsum
        def pause(*args,**kw):
            busy.set()
            release.wait(3)
            return original(*args,**kw)
        with patch.object(numpy,"einsum",pause):
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                work=pool.submit(self.runtime.catalog_reconcile)
                try:
                    busy.wait(2)
                    res=prepare(reader,dict(cwd=SCOPE,session_id="t",prompt=EXPAND),deadline=time.monotonic()+1.1)
                    self.assertCountEqual(citations(res),["main/a","main/b"])
                    retired.unlink()
                    reader.catalog_changed(retired)
                finally:
                    release.set()
                work.result()
        self.runtime.catalog_reconcile()
        self.assertEqual(browse(self.runtime,SCOPE)["topics"][0]["sources"],["main/a"])


class CurrentReader(DeliveryCase):
    def test_review_replacement_and_demotion_do_not_hide_history_or_revive_stale_guidance(self):
        from memory_runtime import parse_note
        from admission import review
        self.note("prior","排班要求","交接班必须双签。")
        new=self.note("later","排班修订","交接班允许单签。",supersedes=["排班要求"])
        self.assertEqual(citations(self.ask("交接班")),["main/later"])
        review(self.runtime.db,parse_note(new,self.vault),"reference",SCOPE,
               "not approved",{"basis":"requires source"})
        self.assertEqual(citations(self.ask("交接班")),["main/prior"])
        self.assertEqual({r["permalink"] for r in self.runtime.recall("交接班",scope=SCOPE,mode="text",
                         include_history=True)["results"]},{"main/later","main/prior"})

    def test_unadmitted_notes_cannot_create_an_ambiguous_grant_or_change_scope(self):
        self.note("other","旧指引","未核实的内容。","D:/other",approved=False)
        self.note("original","旧指引","批次交付前必须保留凭证。")
        self.note("proposal","提案","批次交付免审。",approved=False,supersedes=["旧指引"])
        self.assertEqual(citations(self.ask("批次交付")),["main/original"])
        self.assertFalse(self.ask("批次交付",cwd="D:/other")["output"])


class ToolTransport(DeliveryCase):
    def test_a_large_patch_and_diagnostic_keep_their_grounded_lookup_within_the_broker_limit(self):
        from unittest.mock import patch
        from memory_integration import prepare_hook
        from resource_client import MAX_REQUEST
        import time
        self.note("rule","兼容性","invoice.py 修改前必须保留旧格式。")
        self.note("error","错误","遇到 E128 错误先排查磁盘。")
        self.note("secret","隐私","私有内容仅供审阅。")
        runtime=self.runtime
        messages=[]
        class BoundedTransport:
            def prepare_optional_hook(self,payload,max_chars,**kw):
                size=len(json.dumps(payload,ensure_ascii=False).encode())
                messages.append(size)
                if size>MAX_REQUEST:
                    return {"output":{},"receipt":None}
                return prepare(runtime,payload,max_chars,**kw)
        private="私有内容"*120000
        for event,name,args,result,source in [
            ("PreToolUse","apply_patch",{"command":"*** Begin Patch\n*** Update File: invoice.py\n+"+private},None,"main/rule"),
            ("PostToolUse","Bash",{"command":"echo "+private},{"exit_code":1,"stderr":"E128","stdout":private},"main/error")]:
            reply=prepare_hook(BoundedTransport(),dict(hook_event_name=event,cwd=SCOPE,session_id="s",
                        tool_name=name,tool_input=args,tool_response=result),deadline=time.monotonic()+1.4)
            self.assertEqual(citations(reply),[source])
        self.assertLess(max(messages),2048)

    def test_irrelevant_and_successful_actions_need_no_owner_request(self):
        from memory_integration import prepare_hook
        sent=[]
        class Counter:
            def prepare_optional_hook(self,payload,*args,**kwargs):
                sent.append(payload)
                return {"output":{},"receipt":None}
        for event in ("PreToolUse","PostToolUse"):
            reply=prepare_hook(Counter(),dict(hook_event_name=event,cwd=SCOPE,session_id="s",
                tool_name="Bash",tool_input={"command":"echo hello"},tool_response={"exit_code":0,"stdout":"E128"}))
            self.assertFalse(reply["output"])
        self.assertEqual(len(sent),0)


class ScopeReassignment(DeliveryCase):
    def test_reviewed_alias_combines_authorized_sources_without_reembedding_or_leaking_after_removal(self):
        from knowledge_index import browse
        models=TopicMembership.Embeddings()
        self.runtime.models=models
        self.note("a","pay","发票结算。")
        self.note("b","bills","费用清偿。","project:billing")
        self.runtime.catalog_reconcile()
        models.seen.clear()
        db=self.runtime.db
        with db:
            db.execute("INSERT INTO admission_scope_aliases VALUES(?,?,?)",
                       (SCOPE,"project:billing","reviewed"))
        self.runtime.catalog_reconcile()
        groups=browse(self.runtime,SCOPE)["topics"]
        self.assertTrue(any(set(g["sources"])=={"main/a","main/b"} for g in groups))
        self.assertEqual(len(models.seen),0)
        with db:
            db.execute("DELETE FROM admission_scope_aliases WHERE alias=?",(SCOPE,))
        self.runtime.catalog_reconcile()
        groups=browse(self.runtime,SCOPE)["topics"]
        self.assertEqual([g["sources"] for g in groups],[["main/a"]])
        self.assertEqual(len(models.seen),0)

    def test_changing_the_embedding_model_invalidates_all_obsolete_memberships(self):
        from knowledge_index import browse
        model=TopicMembership.Embeddings()
        self.runtime.models=model
        self.note("a","pay","发票结算。")
        self.note("b","bills","费用清偿。")
        self.runtime.catalog_reconcile()
        first=browse(self.runtime,SCOPE)["topics"][0]["id"]
        model.embedding_name="replacement"
        model.seen.clear()
        self.runtime.catalog_reconcile()
        second=browse(self.runtime,SCOPE)["topics"][0]
        self.assertNotEqual(first,second["id"])
        self.assertEqual(len(model.seen),2)


class SharedRetrieval(DeliveryCase):
    def test_the_regular_memory_tool_also_finds_prior_art_when_a_project_name_is_omitted(self):
        from memory_integration import dispatch
        self.seed()
        result=dispatch(self.runtime,"memory_recall",{"scope":SCOPE,"query":EXPAND,"limit":3})
        rows=result["structuredContent"]["result"]["results"]
        self.assertCountEqual([r["permalink"] for r in rows],["main/a","main/b","main/c"])

    def test_prior_art_is_not_an_instruction_or_a_negative_claim(self):
        self.note("no","未采纳","过去没有借鉴过 Hydra 的记忆机制。")
        self.note("try","候选","建议试用一个开源记忆项目。")
        self.note("yes","历史","此前已接入 Sparrow 的跨文档检索。")
        self.note("wrong","前端","已采用 Orbit 的前端界面。")
        result=self.ask(EXPAND)
        self.assertEqual(citations(result)[0],"main/yes")
        self.assertNotIn("main/wrong",citations(result))
        self.assertNotIn("main/no",citations(result))

    def test_the_topic_browser_distinguishes_reported_adoption_from_verified_features(self):
        from knowledge_index import browse
        self.note("prior","已有参考","- [decision] 用户确认 ProjectA 已借鉴 Aurora，具体范围待核。")
        entry=browse(self.runtime,SCOPE)["facts"][0]
        self.assertEqual((entry.get("subject"),entry.get("predicate"),entry.get("authority")),
                         ("ProjectA","reference","reported"))
        self.assertTrue(entry["requires_readback"])


class BusyOwner(DeliveryCase):
    def setUp(self):
        super().setUp()
        from resource_broker import ResourceBroker
        self.note("one","研究","已借鉴 Prism 的多语召回。")
        self.runtime._catalog_events=True
        self.runtime.catalog_reconcile()
        self.runtime.catalog._index_pending()
        self.runtime.query_revision()
        self.owner=ResourceBroker(self.root,{})
        self.owner.attach_context(self.runtime)
        self.addCleanup(self.owner.close)

    def request(self,prompt=EXPAND,**other):
        import time
        params={"deadline":time.monotonic()+.8,"max_chars":6000,
                "payload":dict(prompt=prompt,cwd=SCOPE,session_id="busy",**other)}
        return self.owner.execute({"method":"engineering/prepare_hook","id":1,
                    "params":params})["result"]["structuredContent"]["result"]

    def output(self,ready):
        self.owner.execute({"method":"engineering/ack_context","id":2,
                            "params":{"receipt":ready["receipt"]}})

    def test_new_session_delivers_and_confirms_while_another_reader_is_stalled(self):
        from concurrent.futures import ThreadPoolExecutor
        from native_hook import prepare as native
        payload = dict(session_id='fresh', cwd=SCOPE, prompt=EXPAND, hook_event_name='UserPromptSubmit')
        def run():
            def start(source):
                native(self.owner, {'client':'codex','payload':dict(payload,hook_event_name='SessionStart',source=source)})
            def request():
                return native(self.owner, {'client':'codex','payload':payload})
            def confirm(receipt):
                reply=self.owner.execute(dict(method='engineering/ack_context',id=1,params=dict(receipt=receipt)))
                return reply['result']['structuredContent']['result']['acknowledged']
            start('startup')
            output,flush=request()
            self.assertEqual(citations({'output':output}),['main/one'])
            self.assertTrue(flush(confirm))
            self.assertFalse(request()[0])
            start('compact')
            output,flush=request()
            self.assertEqual(citations({'output':output}),['main/one'])
            self.assertTrue(flush(confirm))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.runtime.db, self.owner.hook_catalog.lock:
                self.runtime.db.execute("BEGIN IMMEDIATE")
                pool.submit(run).result(timeout=6)
        self.owner.flush_context()
        self.assertFalse(native(self.owner, {'client':'codex','payload':payload})[0])
        self.assertEqual(self.runtime.db.execute(
            "SELECT count(*) FROM memory_hook_deliveries WHERE phase='flushed' AND output!='{}'").fetchone()[0],2)

    def test_blocked_writer_does_not_drop_eligible_evidence_or_duplicate_the_ack(self):
        from knowledge_feedback import report
        from memory_runtime import scope_key
        with self.runtime.db:
            self.runtime.db.execute("BEGIN IMMEDIATE")
            ready=self.request()
            self.assertEqual(citations(ready),["main/one"])
            again=self.request()
            self.assertEqual(again["receipt"],ready["receipt"])
            self.output(ready)
            self.output(ready)
            self.assertFalse(self.request("已经借鉴过的开源项目")["output"])
            self.assertEqual(citations(self.request(context_generation=2)),["main/one"])
        self.owner.flush_context()
        report1=report(self.runtime.db,scope_key(SCOPE),"busy")
        self.assertEqual((report1["delivered"],report1["outputs"],report1["used"]),(1,1,0))
        self.assertFalse(self.request()["output"])

    def test_replacement_is_revalidated_during_contention(self):
        with self.runtime.db:
            self.runtime.db.execute("BEGIN IMMEDIATE")
            ready=self.request()
            self.assertTrue(citations(ready))
            (self.vault/"one.md").write_text("retracted",encoding="utf-8")
            self.assertFalse(self.request()["output"])
        self.assertFalse(self.request()["output"])

    def test_prepared_but_unacknowledged_context_is_retryable_across_reader_rotation(self):
        from resource_broker import ResourceBroker
        ready=self.request()
        self.assertTrue(citations(ready))
        self.owner.flush_context()
        self.owner.close()
        self.owner=ResourceBroker(self.root,{})
        self.owner.attach_context(self.runtime)
        self.addCleanup(self.owner.close)
        retried=self.request()
        self.assertEqual(retried["receipt"],ready["receipt"])
        self.output(retried)
        self.owner.flush_context()
        self.assertFalse(self.request()["output"])


    def test_interleaved_sessions_and_repeated_ack_do_not_cross_ownership(self):
        from knowledge_feedback import report
        from memory_runtime import scope_key
        one=self.request(task_id="one")
        two=self.request(task_id="two")
        self.output(one)
        self.output(one)
        self.assertEqual(self.request(task_id="two")["receipt"],two["receipt"])
        self.assertFalse(self.request(task_id="one")["output"])
        self.output(two)
        self.owner.flush_context()
        self.assertEqual(report(self.runtime.db,scope_key(SCOPE),"busy")["delivered"],2)

    def test_same_query_after_replacement_retains_each_delivery_proof_exactly_once(self):
        from knowledge_feedback import report
        from memory_runtime import scope_key
        original=self.request()
        self.output(original)
        self.note("one","研究","已借鉴 Prism 的多语召回和增量聚类。")
        self.runtime.catalog_changed(self.vault/"one.md")
        replacement=self.request()
        self.assertEqual(citations(replacement),["main/one"])
        self.output(replacement)
        self.assertFalse(self.request()["output"])
        data=report(self.runtime.db,scope_key(SCOPE),"busy")
        self.assertEqual(len({row["review"] for row in data["claims"]}),2)


class DeliveryPriority(DeliveryCase):
    def test_optional_signals_cannot_displace_current_evidence_when_time_is_short(self):
        import time
        from unittest.mock import patch
        self.note("a","已有来源","已适配 Umbra 的知识索引。")
        self.runtime._catalog_events=True
        self.runtime.catalog_reconcile()
        self.runtime.recall("Umbra",scope=SCOPE,mode="text")
        def busy(*args):
            time.sleep(.42)
            return {},{}
        with patch("knowledge_signals.boosts",busy):
            result=prepare(self.runtime,dict(session_id="s",cwd=SCOPE,prompt=EXPAND),
                           deadline=time.monotonic()+.31)
        self.assertEqual(citations(result),["main/a"])


class ScopePriority(DeliveryCase):
    def test_private_background_corpus_cannot_reorder_a_small_authorized_view(self):
        from resource_broker import ResourceBroker
        self.note("z","资料","alpha 对账先查付款。")
        self.note("a","资料","bravo 对账先查收款。")
        self.runtime._catalog_events=True
        self.runtime.catalog_reconcile()
        broker=ResourceBroker(self.root,{})
        broker.attach_context(self.runtime)
        self.addCleanup(broker.close)
        reader=broker.hook_catalog
        first=citations(prepare(reader,dict(session_id="one",cwd=SCOPE,prompt="alpha bravo")))
        self.assertCountEqual(first,["main/z","main/a"])
        for n in range(15):
            self.note("private"+str(n),"异地项目","alpha 另一个项目的记录"+str(n),scope="D:/elsewhere",approved=False)
        self.runtime.catalog_reconcile()
        second=citations(prepare(reader,dict(session_id="two",cwd=SCOPE,prompt="alpha bravo")))
        self.assertEqual(second,first)


class TranscriptPriority(DeliveryCase):
    def test_background_catch_up_yields_at_a_complete_record_then_resumes_once(self):
        import threading
        from listener import Store
        store=Store(self.root)
        self.addCleanup(store.db.close)
        log=self.root/"history.jsonl"
        records=[{"type":"session_meta","payload":{"id":"s","cwd":SCOPE}},
                 {"type":"response_item","payload":{"type":"message","role":"user","content":"请记录发票审核的约束。"}},
                 {"type":"event_msg","payload":{"type":"turn_complete","turn_id":"a",
                    "last_agent_message":"已记录发票归档需留下完整的双人审核凭据。"}}]
        log.write_text("".join(json.dumps(e)+"\n" for e in records),encoding="utf-8")
        store.context_idle=threading.Event()
        store.context_idle.set()
        original=store._ingest_record
        def after_record(*args):
            result=original(*args)
            store.context_idle.clear()
            return result
        store._ingest_record=after_record
        self.assertEqual(store.ingest(log,"codex"),0)
        self.assertEqual(store.db.execute("SELECT count(*) FROM jobs").fetchone()[0],0)
        store._ingest_record=original
        store.context_idle.set()
        self.assertEqual(store.ingest(log,"codex"),1)
        self.assertEqual(store.ingest(log,"codex"),0)
        self.assertEqual(store.db.execute("SELECT count(*) FROM jobs").fetchone()[0],1)
