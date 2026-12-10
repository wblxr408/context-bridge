import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
from org_web import make_server
from org_rules import OrgRegistry


class OrganizationWeb(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "org.sqlite"
        self.server = make_server(self.db, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, action, data=None, token=None, origin=None):
        host, port = self.server.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        headers = {"Content-Type": "application/json", "Origin": origin or f"http://{host}:{port}"}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            conn.request("POST", "/api", json.dumps({"action": action, "data": data or {}}), headers)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, json.loads(body) if "application/json" in resp.getheader("Content-Type", "") else {}
        finally:
            conn.close()

    def test_unauthenticated_visitors_cannot_read_team_and_foreign_origins_cannot_submit(self):
        self.assertEqual(self.call("view")[0], 401)
        self.assertEqual(self.call("propose", {"rule": "Q"}, "any-token", "https://unrelated.example")[0], 403)
        self.assertEqual(self.call("enroll", {"team": "x", "member": "y"}, "any-token")[0], 400)

    def test_opening_page_serves_with_strict_csp_and_no_tenant_leak(self):
        host, port = self.server.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/opening", headers={"Host": f"{host}:{port}"})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.getheader("Content-Type", ""))
            self.assertIn("default-src 'none'", resp.getheader("Content-Security-Policy", ""))
            self.assertNotIn("{{NONCE}}", body)
            self.assertNotIn("{{OPENING_CSS}}", body)
            self.assertNotIn("{{OPENING_JS}}", body)
            self.assertIn("context bridge", body)
            self.assertIn("peekingEyes", body)
            self.assertIn(">Bridge<", body)

            conn.request("GET", "/", headers={"Host": f"{host}:{port}"})
            resp2 = conn.getresponse()
            body2 = resp2.read().decode("utf-8")
            self.assertEqual(resp2.status, 200)
            self.assertIn("default-src 'none'", resp2.getheader("Content-Security-Policy", ""))
            self.assertNotIn("{{UI_CSS}}", body2)
            self.assertNotIn("{{KNOWLEDGE_JS}}", body2)
            self.assertNotIn("{{WORKFLOW_JS}}", body2)
            self.assertNotIn("{{DIRECT_CONFIG}}", body2)
            self.assertNotIn("{{BODY_CLASS}}", body2)
            self.assertNotIn("{{NONCE}}", body2)
            self.assertIn("成员登录", body2)
            self.assertIn('"enabled": false', body2)
        finally:
            conn.close()

    def test_direct_loopback_mode_skips_token_while_preserving_csrf_and_role_isolation(self):
        direct_db = Path(self.temp.name) / "direct.sqlite"
        registry = OrgRegistry(direct_db)
        rev_tok = registry.enroll("本地知识库", "审核甲", "reviewer")["token"]
        mem_tok = registry.enroll("本地知识库", "成员乙", "member")["token"]
        ag_tok = registry.assign_agent("本地知识库", "代理丙", "审核甲", "研发")["token"]

        srv = make_server(direct_db, 0, direct=True)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        host, port = srv.server_address

        def post_direct(path, action, data=None, actor_idx=None, origin=None):
            conn = http.client.HTTPConnection(host, port, timeout=5)
            headers = {"Content-Type": "application/json", "Origin": origin or f"http://{host}:{port}"}
            if actor_idx is not None:
                headers["X-Bridge-Actor-Index"] = str(actor_idx)
            try:
                conn.request("POST", path, json.dumps({"action": action, "data": data or {}}), headers)
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, json.loads(body) if "application/json" in resp.getheader("Content-Type", "") else {}
            finally:
                conn.close()

        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/", headers={"Host": f"{host}:{port}"})
            resp = conn.getresponse()
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("is-direct", html)
            self.assertIn('"enabled": true', html)
            self.assertNotIn(rev_tok, html)
            self.assertNotIn(mem_tok, html)
            self.assertNotIn(ag_tok, html)
        finally:
            conn.close()

        # Default actor (index 0) is reviewer; no Bearer token needed
        st, v0 = post_direct("/api", "view")
        self.assertEqual(st, 200, v0)
        self.assertEqual((v0["team"], v0["member"], v0["role"]), ("本地知识库", "审核甲", "reviewer"))

        # /api/memory also works without token for human actors
        st_mem, mem_res = post_direct("/api/memory", "knowledge_memory", {"scope": "研发", "op": "read", "layer": "index"}, actor_idx=1)
        self.assertEqual(st_mem, 200, mem_res)
        self.assertEqual(mem_res, {"runs": []})

        # Foreign Origin is STILL blocked even in direct mode
        st_csrf, _ = post_direct("/api", "view", origin="https://evil.example")
        self.assertEqual(st_csrf, 403)

        # Agent actor (index 2) keeps strict role isolation
        st_ag, v_ag = post_direct("/api", "view", actor_idx=2)
        self.assertEqual(st_ag, 200, v_ag)
        self.assertEqual((v_ag["member"], v_ag["role"], v_ag["scope"]), ("代理丙", "agent", "研发"))
        st_ag_mem, _ = post_direct("/api/memory", "knowledge_memory", {"scope": "研发", "op": "read", "layer": "index"}, actor_idx=2)
        self.assertEqual(st_ag_mem, 403)

        # Revoking an actor immediately removes them from local direct access
        registry.revoke("本地知识库", "成员乙")
        actors_after = registry.list_local_actors()
        self.assertEqual([a["member"] for a in actors_after], ["审核甲", "代理丙"])

    def test_two_members_can_trace_one_affected_result_and_close_its_review(self):
        registry = OrgRegistry(self.db)
        registry.enable_rehearsal_scope("研制","发布",reason="隔离的历史版 HTTP 合约复演")
        a = registry.enroll("研制", "甲", "member")["token"]
        b = registry.enroll("研制", "乙", "reviewer")["token"]
        p = {"rule": "交付核对", "scope": "发布", "base": 0, "text": "保留原件", "source": "工单 A §2"}

        def submit(token, action, data):
            status, answer = self.call(action, data, token)
            self.assertEqual(status, 200, (action, answer))
            return answer

        initial = submit(a, "propose", p)
        self.assertEqual(initial["version"], 1)
        key = {"rule": p["rule"], "version": 1}
        submit(b, "publish", key)
        submit(a, "use", {**key, "scope": "发布", "task": "交付 A", "result": "附件 #2"})
        submit(a, "propose", {**p, "base": 1, "text": "同时保留签署日期"})
        submit(b, "publish", {**key, "version": 2})
        visible = submit(a, "view", {})
        self.assertEqual([(v["task"], v["result"], v["against"], v["status"]) for v in visible["reviews"]],
                         [("交付 A", "附件 #2", 2, "open")])
        submit(a, "resolve", {"review_id": visible["reviews"][0]["id"], "against": 2,
                              "disposition": "corrected", "note": "附件已补签署日期"})
        updated = submit(b, "view", {})
        self.assertEqual((updated["member"], updated["reviews"][0]["note"]), ("乙", "附件已补签署日期"))
        self.assertEqual([(v["result"], v["version"]) for v in updated["uses"]],
                         [("附件 #2", 1), ("附件 #2", 2)])
        self.assertTrue(any(e["kind"] == "resolve" and e["member"] == "甲" for e in updated["events"]))
