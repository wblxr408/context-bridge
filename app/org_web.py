"""Serve the local team rules workbench using only the standard library."""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
import logging

from org_rules import OrgRegistry, RegistryError, ALL_ACTIONS


ACTIONS = ALL_ACTIONS
PAGE = Path(__file__).with_name("org_ui.html")
OPENING_PAGE = Path(__file__).with_name("org_opening.html")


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
        route = self.path.split("?", 1)[0]
        if route.startswith("/reconcile/"):
            from vault_reconcile import handle
            return handle(self)
        if route in ("/opening", "/intro"):
            nonce = secrets.token_urlsafe(24)
            page = OPENING_PAGE.read_text(encoding="utf-8")
            for marker, source in (("{{OPENING_CSS}}", "org_opening.css"), ("{{OPENING_JS}}", "org_opening.js")):
                page = page.replace(marker, OPENING_PAGE.with_name(source).read_text(encoding="utf-8"))
            return self.reply(200, page.replace("{{NONCE}}", nonce), True, nonce)
        if route != "/":
            return self.reply(404, {"error": "未知页面"})
        nonce = secrets.token_urlsafe(24)
        page=PAGE.read_text(encoding="utf-8")
        direct_cfg = {"enabled": False, "actors": []}
        if getattr(self.server, "direct", False):
            actors = self.server.registry.list_local_actors()
            if actors:
                direct_cfg = {"enabled": True, "actors": actors}
        direct_json = json.dumps(direct_cfg, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        body_class = "is-direct is-authed" if direct_cfg["enabled"] else ""
        for marker,source in (("{{UI_CSS}}","org_ui.css"),("{{KNOWLEDGE_JS}}","org_knowledge_ui.js"),("{{WORKFLOW_JS}}","org_workflow_ui.js"),("{{VAULT_JS}}","org_vault_ui.js")):
            page=page.replace(marker,PAGE.with_name(source).read_text(encoding="utf-8"))
        page=page.replace("{{DIRECT_CONFIG}}", direct_json).replace("{{BODY_CLASS}}", body_class)
        self.reply(200,page.replace("{{NONCE}}",nonce),True,nonce)

    def do_POST(self):
        if not self.valid_host():
            return self.reply(403, {"error": "当前工作台仅可从本机访问"})
        if self.path.startswith("/reconcile/"):
            from vault_reconcile import handle
            return handle(self)
        if self.path not in ("/api","/api/memory","/api/attachment"):
            return self.reply(404, {"error": "未知接口"})
        if self.headers.get_all("Origin", []) != ["http://" + self.headers["Host"]]:
            return self.reply(403, {"error": "请从本机工作台提交"})
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403, {"error": "请从本机工作台提交"})
        auth = self.headers.get_all("Authorization", [])
        direct_identity = None
        if len(auth) == 1 and auth[0].startswith("Bearer ") and auth[0][7:]:
            bearer = auth[0][7:]
        elif getattr(self.server, "direct", False) and not auth:
            idx_vals = self.headers.get_all("X-Bridge-Actor-Index", ["0"])
            if len(idx_vals) != 1 or not idx_vals[0].isascii() or not idx_vals[0].isdecimal() or len(idx_vals[0]) > 4:
                return self.reply(400, {"error": "本地身份编号无效"})
            idx = int(idx_vals[0])
            actors = self.server.registry.list_local_actors()
            if not actors or idx >= len(actors):
                return self.reply(401, {"error": "当前账本暂无可用的本地成员"})
            direct_identity = (actors[idx]["team"], actors[idx]["member"])
            bearer = ""
        else:
            return self.reply(401, {"error": "请输入成员口令"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "请求必须为 JSON"})
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 8:
            return self.reply(400, {"error": "请求长度无效"})
        length = int(lengths[0])
        limit = {"/api/memory":8*1024*1024, "/api/attachment":45*1024*1024}.get(self.path,65536)
        if length > limit:
            return self.reply(413, {"error": "请求超过该接口限额"})
        try:
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            if (not isinstance(msg, dict) or set(msg) != {"action", "data"}
                    or not isinstance(msg["action"], str) or msg["action"] not in ACTIONS
                    or not isinstance(msg["data"], dict)):
                return self.reply(400, {"error": "未知操作或参数"})
            if self.path=="/api/attachment" and msg["action"]!="catalog-attach":
                return self.reply(400,{"error":"此接口只接受附件写入"})
            if self.path=="/api/memory" and msg["action"]!="knowledge_memory":
                return self.reply(400, {"error":"此接口只接受记忆操作"})
            result = self.server.registry.execute(bearer, msg["action"], msg["data"], direct_identity=direct_identity)
        except RegistryError as exc:
            return self.reply(exc.status, {"error": str(exc)})
        except (ValueError, UnicodeError, RecursionError):
            return self.reply(400, {"error": "请求不是有效的 UTF-8 JSON"})
        except sqlite3.Error:
            return self.reply(503, {"error": "账本暂时不能访问，请稍后重试"})
        self.reply(200, result)


class MemoryWorkbenchServer(ThreadingHTTPServer):
    next_collection=0.0

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.catalog_worker=ThreadPoolExecutor(max_workers=1,thread_name_prefix="catalog-sync")
        self.catalog_future=None
        self.catalog_monitor=None

    def server_close(self):
        self.catalog_worker.shutdown(wait=True)
        if self.catalog_monitor:self.catalog_monitor.close()
        super().server_close()

    def service_actions(self):
        if time.monotonic()>=self.next_collection:
            from org_memory_freshness import maintain
            self.next_collection=time.monotonic()+60
            from vault_build import CatalogMonitor
            if self.catalog_monitor is None:
                self.catalog_monitor=CatalogMonitor(self.registry)
            if self.catalog_future is None or self.catalog_future.done():
                if self.catalog_future is not None:
                    try:self.catalog_future.result()
                    except Exception:logging.exception("Catalog synchronization will retry")
                self.catalog_future=self.catalog_worker.submit(self.catalog_monitor.update)
            try:
                maintain(self.registry)
            except (sqlite3.Error,OSError,ValueError) as exc:
                logging.getLogger(__name__).warning("Deferred memory maintenance: %s",exc)


def make_server(db_path, port=8764, direct=False):
    registry = OrgRegistry(db_path)
    server = MemoryWorkbenchServer(("127.0.0.1", port), Workbench)
    server.registry = registry
    server.direct = bool(direct)
    return server


def main():
    parser = argparse.ArgumentParser(description="Context Bridge 团队规则工作台")
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, default=8764)
    parser.add_argument("--direct", action="store_true", help="本机免口令直连模式（仅限 127.0.0.1 本机访问）")
    args = parser.parse_args()
    with make_server(args.db, args.port, direct=args.direct) as server:
        mode = " [direct loopback]" if args.direct else ""
        print(f"Context Bridge{mode}: http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
