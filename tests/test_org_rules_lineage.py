"""Business evidence for version impact, transitive results and prospective changes."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry, RegistryError


class ResultImpact(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = OrgRegistry(Path(tmp.name) / "team.db")
        self.db.enable_rehearsal_scope("team","docs",reason="Isolated historical impact replay")
        self.alice = self.db.enroll("team", "alice")["token"]
        self.bob = self.db.enroll("team", "bob", "reviewer")["token"]
        self.outside = self.db.enroll("other", "alice", "reviewer")["token"]
        self.act = self.db.execute
        self.revise(0)

    def revise(self, base, policy=None):
        v = self.act(self.alice, "propose", dict(base=base, rule="R", scope="docs", text="version", source="case"))["version"]
        try:
            return self.act(self.bob, "publish", dict(rule="R", version=v, **({"review_policy": policy} if policy else {})))
        except RegistryError as e:
            self.fail(f"Reviewer could not publish the chosen effective policy: {e.status} {e}")

    def use(self, task, v=1):
        return self.act(self.alice, "use", dict(scope="docs", task=task, result=task + "@1", rule="R", version=v))

    def result(self, task, scope="docs", member=None):
        try:
            return self.act(member or self.alice, "result", dict(scope=scope, task=task, result=task + "@1"))
        except RegistryError as e:
            self.fail(f"Member could not register own deliverable: {e.status} {e}")

    def edge(self, parent, child, member=None):
        return self.act(member or self.alice, "derive", dict(scope="docs", parent_task=parent,
                      parent_result=parent+"@1", task=child, result=child+"@1"))

    def reject(self, expected, fn, *args):
        with self.assertRaises(RegistryError) as c:
            fn(*args)
        self.assertEqual(c.exception.status, expected, str(c.exception))

    def view(self):
        return self.act(self.bob, "view", {})

    def test_diamond_paths_have_one_ticket_per_result_and_an_owner(self):
        self.use("origin")
        for child in ("a", "b", "out", "unrelated"):
            self.result(child)
        for parent, child in (("origin","b"),("origin","a"),("b","out"),("a","out")):
            self.edge(parent,child)
        self.assertFalse(self.edge("b","out")["new"])
        impact = self.revise(1)
        self.assertEqual((impact["review_policy"], impact["direct_count"], impact["indirect_count"]), ("historical",1,3))
        board=self.view()
        cases={r["task"]:r for r in board["reviews"]}
        self.assertEqual(set(cases), {"a","b","origin","out"})
        self.assertEqual(len(board["reviews"]),4)
        self.assertEqual((cases["origin"]["impact"], cases["out"]["impact"], cases["out"]["owner"]),("direct","indirect","alice"))
        self.assertEqual([p["task"] for p in cases["out"]["path"]], ["origin","a","out"])
        self.assertEqual([(x["task"],x["version"]) for x in board["uses"]],[("origin",1)])

    def test_independent_stops_that_path_and_confirmed_indirect_stays_indirect(self):
        self.use("origin")
        for t in ("pass","stop","past-stop"):
            self.result(t)
        for pair in (("origin","pass"),("origin","stop"),("stop","past-stop")):
            self.edge(*pair)
        self.revise(1)
        for r in self.view()["reviews"]:
            if r["task"] != "past-stop":
                self.act(self.alice,"resolve",dict(review_id=r["id"], against=2,
                    disposition="independent" if r["task"]=="stop" else "confirmed",note="read original file"))
        answer=self.act(self.bob,"withdraw",dict(rule="R",version=2,reason="source changed"))
        self.assertEqual((answer["direct_count"],answer["indirect_count"]),(1,1))
        cases={r["task"]:r for r in self.view()["reviews"] if r["version"]==2}
        self.assertEqual(set(cases),{"origin","pass"})
        self.assertEqual(cases["pass"]["impact"],"indirect")
        self.assertEqual([x["task"] for x in cases["pass"]["path"]],["origin","pass"])
        self.assertEqual([x["task"] for x in self.view()["uses"] if x["version"]==2],["origin"])

    def test_future_only_preserves_visible_history_and_prior_pending_cases(self):
        self.use("first")
        self.revise(1)
        self.use("future",2)
        answer=self.revise(2,"future_only")
        self.assertEqual((answer["review_policy"],answer["direct_count"],answer["indirect_count"]),("future_only",0,0))
        self.use("present",3)
        answer=self.act(self.bob,"withdraw",dict(rule="R",version=3,reason="next quarter",review_policy="future_only"))
        self.assertEqual(answer["indirect_count"],0)
        board=self.view()
        self.assertEqual([(r["task"],r["status"]) for r in board["reviews"]],[("first","open")])
        self.assertCountEqual([(x["task"],x["version"]) for x in board["uses"]],[("first",1),("future",2),("present",3)])
        self.assertEqual(next(e for e in board["events"] if e["kind"]=="withdraw")["review_policy"],"future_only")
        self.reject(409,self.use,"late",3)

    def test_graph_boundaries_and_permissions(self):
        self.result("a")
        self.result("b",member=self.bob)
        self.result("restricted",scope="internal")
        self.result("elsewhere",member=self.outside)
        self.reject(403,self.edge,"a","b")
        self.edge("a","b",self.bob)
        self.reject(409,self.edge,"b","a")
        self.reject(409,self.edge,"a","a")
        self.reject(404,self.edge,"a","restricted")
        self.reject(404,self.edge,"a","elsewhere")
        agent=self.db.assign_agent("team","assistant","alice","docs")["token"]
        self.reject(403,self.edge,"a","b",agent)
        self.assertEqual(self.act(agent,"view",{})["derivations"],[])
        self.assertEqual(len(self.view()["derivations"]),1)

    def test_next_revision_uses_live_alternative_after_shortest_parent_was_severed(self):
        self.use("origin")
        for name in ("a","b","out"):
            self.result(name)
        for parent,child in (("origin","a"),("origin","b"),("a","out"),("b","out")):
            self.edge(parent,child)
        self.revise(1)
        before=self.view()["reviews"]
        for r in before:
            disp="independent" if r["task"]=="a" else "confirmed"
            self.act(self.alice,"resolve",dict(review_id=r["id"],against=2,disposition=disp,note="checked original"))
        self.revise(2)
        cases={r["task"]:r for r in self.view()["reviews"] if r["version"]==2}
        self.assertEqual(set(cases),{"origin","b","out"})
        self.assertEqual([n["task"] for n in cases["out"]["path"]],["origin","b","out"])

    def test_confirmed_child_without_current_root_identifies_previous_review_as_evidence(self):
        self.use("origin")
        self.result("child")
        self.edge("origin","child")
        self.revise(1)
        original=next(r for r in self.view()["reviews"] if r["task"]=="child")
        self.act(self.alice,"resolve",dict(review_id=original["id"],against=2,disposition="corrected",note="child checked against v2"))
        self.revise(2)
        current=[r for r in self.view()["reviews"] if r["version"]==2]
        self.assertEqual([(r["task"],r["impact"],[n["task"] for n in r["path"]],r.get("basis_review_id"))
                          for r in current],[("child","indirect",["child"],original["id"])])
