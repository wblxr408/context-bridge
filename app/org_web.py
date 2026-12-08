"""Serve the local team rules workbench using only the standard library."""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import sqlite3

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
        if self.path != "/":
            return self.reply(404, {"error": "未知页面"})
        nonce = secrets.token_urlsafe(24)
        page=PAGE.read_text(encoding="utf-8")
        for marker,source in (("{{KNOWLEDGE_JS}}","org_knowledge_ui.js"),("{{WORKFLOW_JS}}","org_workflow_ui.js")):
            page=page.replace(marker,PAGE.with_name(source).read_text(encoding="utf-8"))
        self.reply(200,page.replace("{{NONCE}}",nonce),True,nonce)

    def do_POST(self):
        if not self.valid_host():
            return self.reply(403, {"error": "当前工作台仅可从本机访问"})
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


def make_server(db_path, port=8764):
    registry = OrgRegistry(db_path)
    server = ThreadingHTTPServer(("127.0.0.1", port), Workbench)
    server.registry = registry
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
