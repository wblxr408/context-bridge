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
