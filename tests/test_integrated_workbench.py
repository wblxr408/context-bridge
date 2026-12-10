"""A governed company session and a local personal catalog can share one registry."""
import tempfile
import unittest
from pathlib import Path

from org_rules import OrgRegistry, RegistryError


class IntegratedWorkbench(unittest.TestCase):
    def test_catalog_keeps_enterprise_login_and_local_identity_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            reg = OrgRegistry(Path(temp) / "workbench.sqlite")
            reg.enroll("personal", "reader", "reviewer")
            company_token = reg.enroll("company", "chair", "reviewer")["token"]
            reg.access_admin("enterprise-create", team="company", chair="chair")
            actors = getattr(reg, "list_local_actors", lambda: [])()
            self.assertIn(("personal", "reader"), [(a["team"], a["member"]) for a in actors])
            self.assertNotIn("company", [a["team"] for a in actors])
            page = reg.execute("", "catalog-browse", {}, direct_identity=("personal", "reader"))
            self.assertEqual(page["items"], [])
            with self.assertRaises(RegistryError):
                reg.execute("", "catalog-browse", {}, direct_identity=("company", "chair"))
            signed_in = reg.execute(company_token, "enterprise-login", {"enterprise": "company", "account": "chair"})
            company = reg.execute(signed_in["token"], "view", {})
            self.assertEqual((company["enterprise"], company["position"]), ("company", "chair"))
            self.assertEqual(reg.execute(signed_in["token"], "catalog-browse", {})["items"], [])
