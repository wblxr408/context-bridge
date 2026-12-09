"""Browser OAuth contract through the loopback HTTP service."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_web import make_server


class BrowserLogin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.server = make_server(Path(temp.name) / "registry.db", 0)
        self.reg = self.server.registry
        self.reg.enroll("company", "ada")
        self.reg.access_admin("enterprise-create", team="company", chair="ada")
        self.issuer = "https://identity.example/realms/company"
        self.reg.access_admin("identity", team="company", member="ada", issuer=self.issuer, subject="person-id")
        env = patch.dict(os.environ, BRIDGE_OIDC_ISSUER=self.issuer, BRIDGE_OIDC_CLIENT_ID="bridge",
                         BRIDGE_OIDC_CLIENT_SECRET="fixture-secret", BRIDGE_OIDC_AUDIENCE="bridge")
        env.start()
        self.addCleanup(env.stop)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None, cookie="", context=""):
        host, port = self.server.server_address
        con = http.client.HTTPConnection(host, port, timeout=5)
        headers = {"Origin": f"http://{host}:{port}", "Content-Type": "application/json",
                   "Cookie": cookie, "X-Workbench-Context": context}
        try:
            con.request("GET" if data is None else "POST", path,
                        None if data is None else json.dumps(data), headers)
            response = con.getresponse()
            body = response.read()
            return response.status, response.headers, (json.loads(body) if body and
                "application/json" in response.headers.get("Content-Type", "") else None)
        finally:
            con.close()

    def start(self, enterprise="company"):
        status, hdr, data = self.request("/auth/start", {"enterprise": enterprise})
        self.assertEqual(status, 200)
        target = urlsplit(data["url"])
        self.assertEqual(target.netloc, "identity.example")
        params = parse_qs(target.query)
        self.assertEqual((params["response_type"], params["code_challenge_method"]), (["code"], ["S256"]))
        return hdr["Set-Cookie"].split(";")[0], params

    def test_callback_login_scope_and_logout(self):
        cookie, params = self.start()
        callback = "/auth/callback?" + urlencode({"code": "from-provider", "state": params["state"][0]})
        with patch("org_browser_oauth.exchange", return_value="private-upstream-token") as exchange, \
             patch("org_access.introspect", return_value=(self.issuer, "person-id")):
            self.assertEqual(self.request(callback)[0], 403)
            status, hdr, _ = self.request(callback, cookie=cookie)
            self.assertEqual(status, 303)
            self.assertEqual(hdr["Location"], "/")
            self.assertEqual(exchange.call_count, 1)
            session_cookie = next(c for c in hdr.get_all("Set-Cookie") if "cb_session_" in c)
            self.assertIn("HttpOnly", session_cookie)
            self.assertNotIn("private-upstream-token", session_cookie)
            session_cookie = session_cookie.split(";")[0]
            self.assertEqual(self.request(callback, cookie=cookie)[0], 403)
            status, _, view = self.request("/api", {"action": "view", "data": {}}, session_cookie)
            self.assertEqual((status, view["enterprise"], view["position"]), (200, "company", "chair"))
            action = {"action": "enterprise-assign", "data": {}}
            self.assertEqual(self.request("/api", action, session_cookie, "previous-tab")[0], 403)
            stream = http.client.HTTPConnection(*self.server.server_address, timeout=5)
            self.addCleanup(stream.close)
            stream.request("GET", "/events?scope=%40enterprise", headers={"Cookie":session_cookie})
            response = stream.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.readline(), b": connected\n")
            self.assertEqual(response.readline(), b"\n")
            status, _, _ = self.request("/auth/logout", {}, session_cookie, view["browser_context"])
            self.assertEqual(status, 200)
            self.assertEqual(response.read(), b"")
            self.assertEqual(self.request("/api", {"action":"view","data":{}}, session_cookie)[0], 401)

    def test_unbound_enterprise_cannot_obtain_browser_session(self):
        cookie, params = self.start("other-company")
        callback = "/auth/callback?" + urlencode({"code": "from-provider", "state": params["state"][0]})
        with patch("org_browser_oauth.exchange", return_value="upstream"), \
             patch("org_access.introspect", return_value=(self.issuer, "person-id")):
            status, hdr, _ = self.request(callback, cookie=cookie)
            self.assertEqual(status, 403)
            self.assertFalse(any("cb_session_" in c for c in hdr.get_all("Set-Cookie", [])))
