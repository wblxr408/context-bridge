"""Serve the local team rules workbench using only the standard library."""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit, parse_qs
import org_federation

from org_rules import OrgRegistry, RegistryError, ALL_ACTIONS


ACTIONS = ALL_ACTIONS
PAGE = Path(__file__).with_name("org_ui.html")


class Workbench(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Request URLs supplied by clients must never enter local logs.
        pass

    def reply(self, status, value, html=False, nonce=None):
        body = value.encode("utf-8") if html else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'; connect-src 'self'; " +
                         (f"style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'" if html else ""))
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        port = self.server.server_port
        suffix = "" if port == 80 else f":{port}"
        return self.headers.get_all("Host", []) in ([f"127.0.0.1{suffix}"], [f"localhost{suffix}"])

    def do_GET(self):
        if not self.valid_host():
            return self.reply(403, {"error": "当前工作台仅可从本机访问"})
        if urlsplit(self.path).path == "/events":
            return self.event_stream()
        if self.path != "/":
            return self.reply(404, {"error": "未知页面"})
        nonce = secrets.token_urlsafe(24)
        page=PAGE.read_text(encoding="utf-8")
        for marker,source in (("{{KNOWLEDGE_JS}}","org_knowledge_ui.js"),("{{WORKFLOW_JS}}","org_workflow_ui.js"),("{{ENTERPRISE_JS}}","org_enterprise_ui.js")):
            page=page.replace(marker,PAGE.with_name(source).read_text(encoding="utf-8"))
        self.reply(200,page.replace("{{NONCE}}",nonce),True,nonce)

    def event_stream(self):
        auth=self.headers.get_all("Authorization",[])
        if len(auth)!=1 or not auth[0].startswith("Bearer "): return self.reply(401,{"error":"Bearer required"})
        scope=parse_qs(urlsplit(self.path).query).get("scope",[""])[0]
        cursor=self.headers.get("Last-Event-ID","0")
        if not cursor.isascii() or not cursor.isdecimal() or len(cursor)>18: return self.reply(400,{"error":"Invalid cursor"})
        if not self.server.stream_slots.acquire(False): return self.reply(429,{"error":"Stream capacity reached"})
        started=False
        try:
            self.connection.settimeout(2)
            until=time.monotonic()+60
            after=int(cursor)
            while time.monotonic()<until:
                page=self.server.registry.execute(auth[0][7:],"events-page",{"scope":scope,"after":after})
                if not started:
                    self.send_response(200)
                    self.send_header("Content-Type","text/event-stream")
                    self.send_header("Cache-Control","no-store")
                    self.end_headers()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    started=True
                for item in page["events"]:
                    # Acquire a short transaction at egress; revocation and delivery are serialized.
                    reg=self.server.registry
                    token=auth[0][7:]
                    from org_access import introspect,require_scope
                    principal=introspect(token[5:]) if token.startswith("oidc:") else None
                    with reg.transaction() as db:
                        team,member,role=reg.identity(db,token,principal)
                        if role=="agent":
                            from org_leases import authorize
                            authorize(db,token,"events-page",{"scope":scope})
                        require_scope(db,team,member,scope,"read")
                        after=item["id"]
                        self.wfile.write(f"id: {after}\ndata: {json.dumps(item)}\n\n".encode())
                        self.wfile.flush()
                if not page["events"]: time.sleep(0.25)
        except RegistryError as exc:
            if not started: self.reply(exc.status,{"error":str(exc)})
        except OSError:
            pass
        finally:
            self.close_connection=True
            self.server.stream_slots.release()

    def do_POST(self):
        if not self.valid_host():
            return self.reply(403, {"error": "当前工作台仅可从本机访问"})
        if self.path=="/federation":
            auth=self.headers.get_all("Authorization",[])
            if len(auth)!=1 or not auth[0].startswith("Bearer "): return self.reply(401,{"error":"Peer credential required"})
            lengths=self.headers.get_all("Content-Length",[])
            if self.headers.get("Transfer-Encoding") or len(lengths)!=1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0])>4:
                return self.reply(400,{"error":"Invalid envelope size"})
            try:
                d=json.loads(self.rfile.read(int(lengths[0])))
                if not isinstance(d,dict): raise ValueError
                result=org_federation.serve(self.server.registry,auth[0][7:],d)
            except RegistryError as exc: return self.reply(exc.status,{"error":str(exc)})
            except (ValueError,RecursionError): return self.reply(400,{"error":"Invalid envelope"})
            return self.reply(200,result)
        if self.path not in ("/api","/api/memory"):
            return self.reply(404, {"error": "未知接口"})
        if self.headers.get_all("Origin", []) != ["http://" + self.headers["Host"]]:
            return self.reply(403, {"error": "请从本机工作台提交"})
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403, {"error": "请从本机工作台提交"})
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer ") or not auth[0][7:]:
            return self.reply(401, {"error": "请输入成员口令"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "请求必须为 JSON"})
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 8:
            return self.reply(400, {"error": "请求长度无效"})
        length = int(lengths[0])
        limit = 8*1024*1024 if self.path=="/api/memory" else 65536
        if length > limit:
            return self.reply(413, {"error": "请求超过该接口限额"})
        try:
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            if (not isinstance(msg, dict) or set(msg) != {"action", "data"}
                    or not isinstance(msg["action"], str) or msg["action"] not in ACTIONS
                    or not isinstance(msg["data"], dict)):
                return self.reply(400, {"error": "未知操作或参数"})
            if self.path=="/api/memory" and msg["action"]!="knowledge_memory":
                return self.reply(400, {"error":"此接口只接受记忆操作"})
            result = self.server.registry.execute(auth[0][7:], msg["action"], msg["data"])
        except RegistryError as exc:
            return self.reply(exc.status, {"error": str(exc)})
        except (ValueError, UnicodeError, RecursionError):
            return self.reply(400, {"error": "请求不是有效的 UTF-8 JSON"})
        except sqlite3.Error:
            return self.reply(503, {"error": "账本暂时不能访问，请稍后重试"})
        self.reply(200, result)


class OrgServer(ThreadingHTTPServer):
    def service_actions(self):
        if time.monotonic() < self.next_maintenance: return
        self.next_maintenance=time.monotonic()+30
        from org_leases import reclaim
        with self.registry.transaction() as db:
            for (team,) in db.execute("SELECT DISTINCT team FROM org_leases WHERE revoked=0").fetchall():
                reclaim(db,team)
            db.execute("DELETE FROM org_exposures WHERE expires<=unixepoch()")


def make_server(db_path, port=8764):
    registry = OrgRegistry(db_path)
    server = OrgServer(("127.0.0.1", port), Workbench)
    server.registry = registry
    server.next_maintenance=time.monotonic()+30
    server.stream_slots = threading.BoundedSemaphore(16)
    return server


def main():
    parser = argparse.ArgumentParser(description="Context Bridge 团队规则工作台")
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, default=8764)
    args = parser.parse_args()
    with make_server(args.db, args.port) as server:
        print(f"Context Bridge: http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
