import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry, RegistryError


class EnterpriseGovernance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = OrgRegistry(Path(directory.name) / "org.db")
        self.keys = {name: self.registry.enroll("acme", name)["token"]
                     for name in ("chair", "director", "second", "gm", "lead", "employee", "peer")}
        self.registry.access_admin("enterprise-create", team="acme", chair="chair")
        self.chair = self.login("chair")

    def login(self, member, team="acme", key=None):
        return self.call(key or self.keys[member], "enterprise-login", enterprise=team, account=member)["token"]

    def call(self, token, action, **payload):
        return self.registry.execute(token, action, payload)

    def denied(self, status, key, action, **payload):
        with self.assertRaises(RegistryError) as exc:
            self.call(key, action, **payload)
        self.assertEqual(exc.exception.status, status)

    def assign(self, actor, account, position, unit=""):
        self.call(actor, "enterprise-assign", account=account, position=position, unit=unit)
        return self.login(account)

    def teams(self):
        manager = self.assign(self.chair, "gm", "general_manager")
        for unit in ("design", "sales"):
            self.call(manager, "enterprise-team", unit=unit)
        lead = self.assign(manager, "lead", "team_lead", "design")
        return manager, lead

    def propose(self, token, scope, name):
        return self.call(token, "propose-reviewed", rule=name, scope=scope, base=0,
                         text="Check receipts", source="manual", quote="Check receipts",
                         source_text="Check receipts", fact_at="2026-01-01T00:00:00Z",
                         operation="pay", outside_operation="book", outcome="review")

    def test_login_binds_enterprise_and_account_logout_ends_one_session(self):
        other = self.registry.enroll("second-company", "chair")["token"]
        self.registry.access_admin("enterprise-create", team="second-company", chair="chair")
        self.denied(401, self.keys["chair"], "enterprise-login", enterprise="second-company", account="chair")
        self.denied(401, self.keys["chair"], "enterprise-login", enterprise="acme", account="director")
        self.denied(401, self.keys["director"], "enterprise-login", enterprise="acme", account="director")
        self.denied(401, self.keys["chair"], "view")
        second = self.login("chair", "second-company", other)
        self.assertEqual(self.call(second, "view")["enterprise"], "second-company")
        concurrent = self.login("chair")
        self.call(self.chair, "enterprise-logout")
        self.denied(401, self.chair, "view")
        self.assertEqual(self.call(concurrent, "view")["position"], "chair")
        self.assertEqual(self.call(concurrent, "view")["level"], 5)

    def test_one_independent_director_approves_enterprise_rule(self):
        director = self.assign(self.chair, "director", "board_director")
        second = self.assign(self.chair, "second", "board_director")
        manager, lead = self.teams()
        self.propose(director, "@enterprise", "charter")
        for key in (director, self.chair, manager, lead):
            self.denied(403, key, "publish", rule="charter", version=1)
        self.assertEqual(self.call(second, "publish", rule="charter", version=1)["status"], "active")
        self.denied(403, director, "enterprise-assign", account="employee", position="board_director", unit="")
        self.call(self.chair, "enterprise-unassign", account="second")
        self.denied(401, second, "view")

    def test_project_grant_and_relation_export_respect_enterprise_roles(self):
        manager, lead = self.teams()
        employee = self.assign(lead, "employee", "team_member", "design")
        peer = self.assign(manager, "peer", "team_lead", "sales")
        director = self.assign(self.chair, "director", "board_director")
        self.registry.access_admin("project", team="acme", scope="design")
        for actor in ("employee", "peer", "director"):
            self.registry.access_admin("grant", team="acme", scope="design",
                                       subject_type="member", subject=actor, level="review")
        self.call(employee, "result", scope="design", task="plan", result="private")
        self.assertEqual(self.call(peer, "view")["results"], [])
        self.denied(403, director, "result", scope="design", task="plan", result="denied")
        export = self.registry.access_admin("export-relations", team="acme")
        def grants(account):
            return {item["relation"] for item in export["tuples"]
                    if item["object"] == export["ids"]["projects"]["design"]
                    and item["user"] == export["ids"]["members"][account]}
        self.assertNotIn("active_member", grants("peer"))
        self.assertNotIn("review_grant", grants("director"))
        self.assertIn("read_grant", grants("director"))
        self.assertIn("write_grant", grants("employee"))

    def test_adopting_an_existing_ledger_requires_team_assignment_for_its_history(self):
        old = self.registry.enroll("legacy", "old", "reviewer")["token"]
        chair_key = self.registry.enroll("legacy", "chair")["token"]
        self.call(old, "result", scope="archive", task="first", result="before-adoption")
        self.registry.access_admin("enterprise-create", team="legacy", chair="chair")
        chair = self.login("chair", "legacy", chair_key)
        self.denied(401, old, "view")
        self.assertEqual(self.call(chair, "view")["results"], [])
        self.call(chair, "enterprise-assign", account="old", position="general_manager", unit="")
        manager = self.login("old", "legacy", old)
        self.call(manager, "enterprise-team", unit="ops")
        self.call(manager, "enterprise-scope", unit="ops", scope="archive")
        self.assertEqual(self.call(manager, "view")["results"][0]["result"], "before-adoption")

    def test_sponsor_must_hold_scope_before_grant_is_issued(self):
        _, lead = self.teams()
        self.assign(lead, "employee", "team_member", "design")
        with self.assertRaises(RegistryError) as denied:
            self.registry.assign_agent("acme", "robot", "employee", "sales")
        self.assertEqual(denied.exception.status, 403)

    def test_transfer_invalidates_task_authority_and_pending_delivery(self):
        from org_workflow_worker import bind, run_job
        manager, lead = self.teams()
        employee = self.assign(lead, "employee", "team_member", "design")
        robot = self.registry.assign_agent("acme", "robot", "employee", "design")["token"]
        self.call(employee, "lease-issue", scope="design", task="plan", actor="robot",
                  capabilities=["board-read"], ttl=300, calls=10, tokens=10000, version="v1")
        lease = self.call(robot, "lease-claim", scope="design", task="plan")["token"]
        self.call(lease, "board-read", scope="design", task="plan")
        self.propose(employee, "design", "policy")
        self.call(lead, "publish", rule="policy", version=1)
        self.call(employee, "use", rule="policy", version=1, scope="design", task="plan", result="r1")
        bind(self.registry.path, "acme", "design", "openlineage", "http://127.0.0.1:1", "test")
        job = self.call(employee, "workflow-enqueue", key="first", adapter="openlineage", scope="design",
                        rule="policy", version=1, task="plan", result="r1", external_id="report")
        self.assign(manager, "employee", "team_member", "sales")
        # Moving back must not revive the old job or lease.
        self.assign(manager, "employee", "team_member", "design")
        with self.assertRaises(RegistryError):
            self.call(lease, "board-read", scope="design", task="plan")
        self.assertEqual(run_job(self.registry.path, job["id"])["status"], "blocked")

    def test_same_sso_subject_has_independent_appointments_in_two_enterprises(self):
        from unittest.mock import patch
        issuer = "https://sso.example.test"
        self.registry.enroll("beta", "owner")
        self.registry.access_admin("enterprise-create", team="beta", chair="owner")
        self.assign(self.chair, "director", "board_director")
        for team, account in (("beta", "owner"), ("acme", "director")):
            self.registry.access_admin("identity", team=team, member=account, issuer=issuer, subject="shared")
        with patch("org_access.introspect", return_value=(issuer, "shared")):
            self.assertEqual(self.call(self.login("owner", "beta", "oidc:x"), "view")["position"], "chair")
            self.assertEqual(self.call(self.login("director", key="oidc:x"), "view")["position"], "board_director")
            self.denied(401, "oidc:x", "enterprise-login", enterprise="acme", account="chair")

    def test_bound_sso_rechecks_identity_and_local_rotation_requires_new_login(self):
        from unittest.mock import patch
        issuer = "https://sso.example.test"
        self.registry.access_admin("identity", team="acme", member="chair", issuer=issuer, subject="01")
        with patch("org_access.introspect", return_value=(issuer, "01")):
            session = self.login("chair", key="oidc:upstream.fixture")
            self.assertEqual(self.call(session, "view")["position"], "chair")
            self.denied(401, "oidc:upstream.fixture", "view")
            self.registry.access_admin("unbind-identity", team="acme", member="chair", issuer=issuer, subject="01")
            self.denied(401, session, "view")
        new_key = self.registry.enroll("acme", "chair", rotate=True)["token"]
        self.denied(401, self.chair, "view")
        self.denied(401, self.keys["chair"], "enterprise-login", enterprise="acme", account="chair")
        self.assertEqual(self.call(self.login("chair", key=new_key), "view")["member"], "chair")

    def test_flat_teams_and_transfer_revoke_previous_access(self):
        manager, lead = self.teams()
        member = self.assign(lead, "employee", "team_member", "design")
        peer = self.assign(manager, "peer", "team_lead", "sales")
        self.call(member, "result", scope="design", task="plan", result="prototype")
        self.denied(403, member, "result", scope="unassigned", task="plan", result="x")
        self.denied(403, peer, "enterprise-assign", account="employee", position="team_member", unit="sales")
        self.denied(403, lead, "enterprise-assign", account="employee", position="board_director", unit="")
        self.propose(member, "design", "product")
        self.denied(403, peer, "publish", rule="product", version=1)
        self.assertEqual(self.call(lead, "publish", rule="product", version=1)["status"], "active")
        self.assertEqual(self.call(peer, "view")["results"], [])
        self.assertEqual(len(self.call(manager, "view")["results"]), 1)
        moved = self.assign(manager, "employee", "team_member", "sales")
        self.denied(401, member, "view")
        self.assertEqual(self.call(moved, "view")["results"], [])
        self.denied(403, moved, "events-page", scope="design", after=0)
        self.call(moved, "result", scope="sales", task="plan", result="new")
