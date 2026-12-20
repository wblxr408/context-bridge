"""Exercise the public directory, scoped recall and completed delivery outcomes."""
from datetime import datetime, timezone
from math import sqrt
from test_knowledge_delivery import DeliveryCase, SCOPE, citations
from knowledge_index import browse
from knowledge_feedback import record, report
from memory_runtime import scope_key, parse_note
from admission import review


class Corpus:
    embedding_name = "controlled-neighbourhoods"

    def __init__(self):
        self.rows = {}
        self.encoded = []

    def embed(self, texts):
        self.encoded.extend(texts)
        return [self.rows[t.splitlines()[0]] for t in texts]


class Evolution(DeliveryCase):
    def setUp(self):
        super().setUp()
        self.runtime.models = self.model = Corpus()

    def populate(self, n, axis, affinity, label, body=None):
        for j in range(n):
            title = label+str(j)
            vector = [0.] * 26
            vector[axis] = sqrt(affinity)
            vector[axis+1+j] = sqrt(1-affinity)
            self.model.rows[title] = vector
            self.note(title,title,body or "object_"+title)
        self.runtime.catalog_reconcile()

    def test_density_and_fact_drilldown(self):
        self.populate(6,0,.595,"rare")
        self.populate(6,10,.94,"close")
        page=browse(self.runtime,SCOPE)
        self.assertEqual(page["navigation"]["isolated_count"],0)
        domains=page["navigation"]["domains"]
        self.assertEqual(len(domains),2)
        self.assertEqual(len({d["threshold"] for d in domains}),2)
        for domain in domains:
            group=browse(self.runtime,SCOPE,topic=domain["id"])
            self.assertEqual(group["sources"],6)
            branch=group["navigation"]["groups"][0]
            leaves=browse(self.runtime,SCOPE,topic=branch["id"])["navigation"]["subtopics"]
            self.assertEqual(sum(item["primary"] for item in leaves),6)
            for leaf in leaves:
                subtree=browse(self.runtime,SCOPE,topic=leaf["id"])
                self.assertEqual({e["source"] for f in subtree["facts"] for e in f["evidence"]},
                                 set(leaf["sources"]))

    def test_revisions_split_and_rejoin(self):
        self.populate(6,0,.96,"p")
        def branches():
            return {frozenset(x["sources"]) for x in
                    browse(self.runtime,SCOPE)["navigation"].get("subtopics",[])}
        full=frozenset("main/p"+str(i) for i in range(6))
        self.assertEqual(branches(),{full})
        self.model.encoded.clear()
        for phase in [1,0]:
            for i in (0,1,2):
                name="p"+str(i)
                self.model.rows[name]=([.69,.72] if phase else [1.,0.])+[0.]*24
                self.note(name,name,"updated_"+name+str(phase))
            self.runtime.catalog_reconcile()
            partial=frozenset(["main/p0","main/p1","main/p2"])
            self.assertEqual(branches(),{partial,full-partial} if phase else {full})
        self.assertEqual(len(self.model.encoded),6)

    def test_only_explicit_use_strengthens_a_borderline_pair_and_correction_breaks_it(self):
        self.populate(2,0,.61,"pair")
        self.model.rows["proof"]=[0.]*25+[1.]
        self.note("proof","proof","原始结算凭证已失效。")
        for i,body in enumerate(["票据索引根据日期创建。","会计账本按批次排序。"]):
            self.note("pair"+str(i),"pair"+str(i),body)
        self.runtime.catalog_reconcile()
        self.runtime.models=None
        def linked():
            return browse(self.runtime,SCOPE)["navigation"]["group_count"]
        self.assertEqual(linked(),0)
        for session in ("a","b","c"):
            self.deliver(self.ask("票据索引和会计账本", session_id=session))
            claims=report(self.runtime.db,scope_key(SCOPE),session)["claims"]
            self.assertEqual(len(claims),2)
            if session=="a":self.assertEqual(linked(),0)
            for claim in claims:
                args=(self.runtime,scope_key(SCOPE),session,session,claim["receipt"],claim["unit"])
                self.assertTrue(record(*args,"used")["accepted"])
        self.assertEqual(linked(),1)
        self.assertTrue(record(*args,"corrected","main/proof")["accepted"])
        self.assertEqual(linked(),0)

    def verified(self,name,scope,proof,action="按凭证流水号去重。",avoid="禁止复用过期凭证。"):
        parts=["退款入账时。",action,avoid,"核实"+proof+"。"]
        self.model.rows[name]=[1.]+[0.]*25
        path=self.note(name,name,"\n\n".join(parts),scope,approved=False)
        note=parse_note(path,self.vault)
        review(self.runtime.db,note,"accepted",scope,"independent evidence",
               dict(review_method="scoped_consumer_evidence",current_spans=parts,
                    verification={"tests":[proof]},rule_roles=["when","action","avoid","verify"],
                    effective_metadata=dict(type="pattern",status="verified",
                       verified_at=datetime.now(timezone.utc).isoformat())))
        self.runtime.catalog_reconcile()

    def test_method_transfer_requires_distinct_current_proofs_and_no_leak(self):
        self.verified("local",SCOPE,"local acceptance")
        self.verified("copy","D:/second","local acceptance")
        self.verified("wrong","D:/third","other acceptance",avoid="允许复用过期凭证。")
        def methods():
            return browse(self.runtime,None,library=True).get("methods",[])
        self.assertFalse(methods())
        self.verified("verified","D:/second","external acceptance")
        self.assertEqual(len(methods()),1)
        pair=methods()[0]
        self.assertEqual(len(set(x["scope"] for x in pair["evidence"])),2)
        self.assertEqual({x["source"] for x in pair["evidence"]},{"main/local","main/verified"})
        self.assertFalse(browse(self.runtime,SCOPE).get("methods"))
        self.assertEqual(citations(self.ask("退款入账凭证流水号如何去重？")),["main/local"])
        self.note("verified","verified","更正历史规则。","D:/second",approved=False)
        self.runtime.catalog_reconcile()
        self.assertFalse(methods())

    def test_weak_siblings_share_domain_but_keep_their_own_facts(self):
        # Twelve distinct documents in two tight families, with several
        # weaker links between the families, and one unrelated outlier.
        for j in range(12):
            name="work"+str(j)
            v=[sqrt(.46),sqrt(.45) if j<6 else 0,0 if j<6 else sqrt(.45)]+[0.]*12
            v[j+3]=.30
            self.model.rows[name]=v
            self.note(name,name,"- [fact] atom_"+str(j)+"\n- [fact] item_"+str(j))
        self.runtime.catalog_reconcile()
        nav=browse(self.runtime,SCOPE)["navigation"]
        self.assertEqual(nav.get("domain_count"),1)
        self.assertEqual(nav["group_count"],2)
        self.assertEqual(nav["subtopic_count"],2)
        for child in nav["subtopics"]:
            scoped=browse(self.runtime,SCOPE,topic=child["id"])
            self.assertEqual(scoped["fact_count"],12)
            self.assertEqual(len(scoped["leaves"]),12)

    def test_owner_can_reuse_only_the_destination_projection(self):
        self.verified("pay",SCOPE,"payout")
        self.verified("invoice","D:/other","invoice")
        home=browse(self.runtime,None,library=True)
        self.assertEqual(home.get("method_count",0),1)
        from knowledge_index import reuse
        key=home["methods"][0]["id"]
        plan=reuse(self.runtime,key,SCOPE)
        self.assertEqual(plan["source"],"main/pay")
        self.assertEqual(plan["rule"]["verify"],["核实payout。"])
        self.assertIsNone(reuse(self.runtime,key,"D:/third"))
        self.note("invoice","invoice","新规则。","D:/other",approved=False)
        self.runtime.catalog_reconcile()
        self.assertIsNone(reuse(self.runtime,key,SCOPE))

    def test_sparse_related_recall_updates_without_literal_expansion(self):
        self.populate(6,0,.58,"rare")
        self.runtime.models=None
        def recalled(query):
            return {x["permalink"] for x in self.runtime.recall(query,scope=SCOPE,mode="adaptive",
                    allow_semantic=False,limit=10)["results"]}
        self.assertEqual(recalled('"object_rare0"'),{"main/rare0"})
        self.assertEqual(len(recalled("object_rare0 相关经验")),6)

    def test_related_expansion_honours_repeated_declines_and_releases_new_review(self):
        self.populate(2,0,.86,"edge")
        self.runtime.models=None
        def expand():
            return {r["permalink"] for r in self.runtime.recall("object_edge0 相关经验",scope=SCOPE,
                    mode="adaptive",allow_semantic=False)["results"]}
        self.assertEqual(len(expand()),2)
        import time
        db=self.runtime.db
        current=next(n for n in self.runtime.notes() if n["permalink"]=="main/edge1")
        from hook_delivery import _table
        with db:
            _table(db)
            for session in ("one","two","three"):
                db.execute("INSERT INTO memory_owner_signals VALUES(?,?,?,?,?,?,?,?)",
                    (scope_key(SCOPE),"main/edge1",current["_admission"]["review_id"],
                     session,session,"unused",session,time.time()))
        self.assertEqual(expand(),{"main/edge0"})
        self.runtime.models=self.model
        self.note("edge1","edge1","fresh revision")
        self.runtime.catalog_reconcile()
        self.runtime.models=None
        self.assertEqual(len(expand()),2)

    def test_reuse_in_new_project_needs_a_matching_local_approval(self):
        self.verified("one",SCOPE,"one")
        self.verified("two","D:/other","two")
        key=browse(self.runtime,None,library=True)["methods"][0]["id"]
        from knowledge_index import reuse
        local="- [条件] 退款入账时。\n- [做法] 按凭证流水号去重。\n- [限制] 禁止复用过期凭证。"
        self.note("third","local",local,"D:/third",approved=False)
        self.assertIsNone(reuse(self.runtime,key,"D:/third"))
        self.note("third","local",local,"D:/third")
        applied=reuse(self.runtime,key,"D:/third")
        self.assertTrue(applied)
        self.assertEqual(applied["source"],"main/third")
        self.assertEqual(set(applied["rule"]),{"when","action","avoid"})

    def test_page_every_level_and_do_not_mix_sibling_branches(self):
        self.populate(6,0,.89,"red")
        self.populate(6,10,.89,"blue")
        def page(offset):
            return browse(self.runtime,SCOPE,limit=1,offset=offset)["navigation"]["domains"]
        self.assertNotEqual(page(0),page(1))
        self.assertEqual(page(2),[])
        for row in page(0)+page(1):
            nav=browse(self.runtime,SCOPE,topic=row["id"])["navigation"]
            self.assertEqual({x["parent"] for x in nav["groups"]},{row["id"]})

    def test_repeated_single_source_adoption_selects_a_representative(self):
        self.populate(2,0,.90,"case")
        self.runtime.models=None
        def group():
            return browse(self.runtime,SCOPE)["navigation"]["groups"][0]
        before=group()
        target=next(x for x in ("case0","case1") if "main/"+x!=before["representative"])
        for session in ("proved-a","proved-b"):
            self.deliver(self.ask("object_"+target,session_id=session))
            claims=report(self.runtime.db,scope_key(SCOPE),session)["claims"]
            self.assertEqual(len(claims),1)
            for c in claims:
                self.assertTrue(record(self.runtime,scope_key(SCOPE),session,session,
                                       c["receipt"],c["unit"],"used")["recorded"])
        after=group()
        self.assertEqual(after["representative"],"main/"+target)
        self.assertEqual(before["sources"],after["sources"])

    def test_workspace_spellings_are_not_two_independent_projects(self):
        self.verified("source","D:/alpha","case 1")
        self.verified("alias","D://alpha","case 2")
        self.assertEqual(browse(self.runtime,None,library=True)["method_count"],0)

    def test_weak_pair_stays_in_the_isolated_list_without_a_dead_end_domain(self):
        self.populate(2,0,.53,"separate")
        nav=browse(self.runtime,SCOPE)["navigation"]
        self.assertEqual(nav["isolated_count"],2)
        self.assertEqual(nav["domains"],[])

    def test_every_parent_can_be_reconstructed_from_its_children(self):
        self.populate(4,0,.89,"near")
        self.model.rows["weak"]=[.54]+[0.]*24+[.84]
        self.note("weak","weak","outlying record")
        self.runtime.catalog_reconcile()
        nav=browse(self.runtime,SCOPE)["navigation"]
        for d in nav["domains"]:
            self.assertEqual(set(d["sources"]),{s for g in nav["groups"] if
                g["parent"]==d["id"] for s in g["sources"]})
