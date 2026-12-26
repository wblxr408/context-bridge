"""Serve the local team rules workbench using only the standard library."""

import argparse
import contextlib
import json
from html import escape
from http.cookies import SimpleCookie, CookieError
from org_browser_oauth import BrowserOAuth
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
from urllib.parse import urlsplit, parse_qs
import org_federation

from org_rules import OrgRegistry, RegistryError, ALL_ACTIONS
from session_scope import (
    FORBIDDEN_GRANT_ISSUERS,
    MAX_GRANT_DURATION_MINUTES,
    canonicalize_scope,
    ensure_scope_schema,
    issue_scope_grant,
    list_scope_grants,
    read_scope_audit,
    revoke_scope_grant,
    scope_within,
)


SCOPE_ACTIONS = {"scope_grants_list", "scope_grant_issue", "scope_grant_revoke"}
ACTIONS = ALL_ACTIONS | SCOPE_ACTIONS
A2ABREAK_BASELINE_LABEL = "v2.0 (experimental)"
PAGE = Path(__file__).with_name("org_ui.html")
OPENING_PAGE = Path(__file__).with_name("org_opening.html")


def require_grant_target(db, team, member, target):
    """Apply project ACLs to the whole subtree covered by a canonical grant."""
    from org_access import require_scope

    # Registry names are case-sensitive. A grant also covers descendants, so
    # check both registered ancestors and any protected subprojects it includes.
    projects = db.execute(
        """SELECT scope FROM org_projects WHERE team=?
           UNION SELECT scope FROM enterprise_scopes WHERE team=?""",
        (team, team),
    )
    exact = False
    for (name,) in projects:
        scope = canonicalize_scope(name)
        if scope == target:
            exact = True
        elif "global" in (scope, target) or not (scope_within(scope, target) or scope_within(target, scope)):
            continue
        require_scope(db, team, member, name, "review")
    if not exact:
        require_scope(db, team, member, target, "review")


def local_actor(handler):
    if handler.headers.get_all("X-Bridge-Actor-Index", []):
        raise RegistryError(409, "编号选择已停用，请刷新工作台并重新选择原成员。")
    selectors = handler.headers.get_all("X-Bridge-Actor", [])
    if not selectors:
        raise RegistryError(409, "请刷新工作台并选择成员。")
    if len(selectors) != 1:
        raise RegistryError(400, "本地身份无效")
    actors = handler.server.registry.list_local_actors()
    chosen = next((r for r in actors if r['selection'] == selectors[0]), None)
    if chosen is None:
        raise RegistryError(409, "本机成员已变更，请刷新工作台重新选择。")
    return chosen["team"],chosen["member"],chosen["selection"]


class Workbench(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Request URLs supplied by clients must never enter local logs.
        pass

    def reply(self, status, value, html=False, nonce=None, cookies=()):
        body = value.encode("utf-8") if html else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        for cookie in cookies:
            self.send_header('Set-Cookie', cookie)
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

    def cookie_name(self, kind):
        return f"cb_{kind}_{self.server.server_port}"

    def cookie_value(self, kind):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        item = cookies.get(self.cookie_name(kind))
        return item.value if item else ""

    def cookie(self, kind, value, age):
        site = "Lax" if kind == "flow" else "Strict"
        return f"{self.cookie_name(kind)}={value}; Path=/; HttpOnly; SameSite={site}; Max-Age={age}"

    def callback_url(self):
        return "http://" + self.headers["Host"] + "/auth/callback"

    def callback(self):
        try:
            session = self.server.oauth.finish(self.cookie_value("flow"),
                parse_qs(urlsplit(self.path).query, max_num_fields=12), self.callback_url())
        except (RegistryError, ValueError, sqlite3.Error) as exc:
            status = exc.status if isinstance(exc, RegistryError) else 400
            message = str(exc) if isinstance(exc, RegistryError) else "授权回调无效。"
            return self.reply(status, '<html lang="zh-CN"><meta charset="utf-8"><title>登录未完成</title><h1>登录未完成</h1><p>'
                              + escape(message) + '</p><a href="/">返回工作台</a></html>', True,
                              cookies=(self.cookie("flow", "", 0),))
        self.server.oauth.logout(self.cookie_value("session"))
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Set-Cookie", self.cookie("session", session, 28800))
        self.send_header("Set-Cookie", self.cookie("flow", "", 0))
        self.end_headers()

    def do_GET(self):
        if not self.valid_host():
            return self.reply(403, {"error": "当前工作台仅可从本机访问"})
        if urlsplit(self.path).path == "/auth/callback":
            return self.callback()
        if urlsplit(self.path).path == "/events":
            return self.event_stream()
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
        for marker,source in (("{{UI_CSS}}","org_ui.css"),("{{KNOWLEDGE_JS}}","org_knowledge_ui.js"),("{{WORKFLOW_JS}}","org_workflow_ui.js"),("{{VAULT_JS}}","org_vault_ui.js"),("{{ENTERPRISE_JS}}","org_enterprise_ui.js"),("{{SCOPE_JS}}","org_scope_ui.js")):
            page=page.replace(marker,PAGE.with_name(source).read_text(encoding="utf-8"))
        page=page.replace("{{DIRECT_CONFIG}}", direct_json).replace("{{BODY_CLASS}}", body_class)
        self.reply(200,page.replace("{{NONCE}}",nonce),True,nonce)

    def event_stream(self):
        auth=self.headers.get_all("Authorization",[])
        session = self.server.oauth.sessions.get(self.cookie_value("session")) if not auth else None
        if session:
            token = session[0]
        elif len(auth) == 1 and auth[0].startswith("Bearer "):
            token = auth[0][7:]
        else:
            return self.reply(401, {"error":"请登录企业账号。"})
        scope=parse_qs(urlsplit(self.path).query).get("scope",[""])[0]
        cursor=self.headers.get("Last-Event-ID","0")
        if not cursor.isascii() or not cursor.isdecimal() or len(cursor)>18: return self.reply(400,{"error":"Invalid cursor"})
        if not self.server.stream_slots.acquire(False): return self.reply(429,{"error":"Stream capacity reached"})
        started=False
        try:
            self.connection.settimeout(2)
            until=time.monotonic()+60
            after=int(cursor)
            delay = 0.25
            page = self.server.registry.execute(token, "events-page", {"scope":scope,"after":after})
            while time.monotonic()<until:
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
                if not page["events"]:
                    time.sleep(min(delay, max(0, until-time.monotonic())))
                    delay=min(2.0, 2*delay)
                else:
                    delay=0.25
                if time.monotonic()>=until:
                    break
                # A subscription pays for opening and subsequent nonempty pages.
                # Empty polls still re-check revocation but never consume task calls.
                reg = self.server.registry
                from org_access import introspect, require_scope
                principal = introspect(token[5:]) if token.startswith("oidc:") else None
                with reg.transaction(False) as db:
                    team,member,role=reg.identity(db,token,principal)
                    if role=="agent":
                        from org_leases import authorize
                        authorize(db,token,"events-page",{"scope":scope})
                    require_scope(db,team,member,scope,"read")
                    page={"events":org_federation.events(db,team,scope,after)}
                if role=="agent" and page["events"]:
                    page=reg.execute(token, "events-page", {"scope":scope,"after":after})
        except RegistryError as exc:
            # After headers, revocation is EOF. No terminal event may reach subscribers.
            if not started:
                self.reply(exc.status, {"error": str(exc)})
        except OSError:
            pass
        finally:
            self.close_connection=True
            self.server.stream_slots.release()

    def do_POST(self):
        if not self.valid_host():
            return self.reply(403, {"error": "当前工作台仅可从本机访问"})
        if self.path.startswith("/reconcile/"):
            from vault_reconcile import handle
            return handle(self)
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
        if self.path not in ("/api","/api/memory","/api/attachment","/auth/start","/auth/logout"):
            return self.reply(404, {"error": "未知接口"})
        if self.headers.get_all("Origin", []) != ["http://" + self.headers["Host"]]:
            return self.reply(403, {"error": "请从本机工作台提交"})
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403, {"error": "请从本机工作台提交"})
        auth = self.headers.get_all("Authorization", [])
        direct_identity = None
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
            if self.path == "/auth/start":
                flow, url = self.server.oauth.start(msg, self.callback_url())
                return self.reply(200, {"url":url}, cookies=(self.cookie("flow",flow,300),))
            cookie = self.cookie_value("session")
            session = self.server.oauth.sessions.get(cookie) if cookie and not auth else None
            context = self.headers.get("X-Workbench-Context", "")
            if self.path == "/auth/logout":
                if session and context != session[1]:
                    return self.reply(403, {"error":"当前登录账号已切换，请刷新工作台。"})
                self.server.oauth.logout(cookie)
                return self.reply(200, {"signed_out":True}, cookies=(self.cookie("session","",0),))
            if (not isinstance(msg, dict) or set(msg) != {"action", "data"}
                    or not isinstance(msg["action"], str) or msg["action"] not in ACTIONS
                    or not isinstance(msg["data"], dict)):
                return self.reply(400, {"error": "未知操作或参数"})
            if self.path=="/api/attachment" and msg["action"]!="catalog-attach":
                return self.reply(400,{"error":"此接口只接受附件写入"})
            if self.path=="/api/memory" and msg["action"]!="knowledge_memory":
                return self.reply(400, {"error":"此接口只接受记忆操作"})
            if msg["action"] == "enterprise-login":
                return self.reply(403, {"error":"请使用企业 OAuth 登录。"})
            if session:
                if (msg["action"] != "view" or context) and context != session[1]:
                    return self.reply(403, {"error":"当前登录账号已切换，请刷新工作台。"})
                credential = session[0]
            elif len(auth) == 1 and auth[0].startswith("Bearer ") and auth[0][7:]:
                credential = auth[0][7:]
            elif not cookie and not context and getattr(self.server, "direct", False) and not auth:
                if (msg["action"] == "view" and "X-Bridge-Actor" not in self.headers
                        and "X-Bridge-Actor-Index" not in self.headers):
                    return self.reply(200, {"actors": self.server.registry.list_local_actors()})
                direct_identity = local_actor(self)
                credential = ""
            else:
                return self.reply(401, {"error":"请登录企业账号。"})
            if msg["action"] in SCOPE_ACTIONS:
                result = self._handle_scope_action(msg["action"], msg["data"], credential, direct_identity)
            else:
                result = self.server.registry.execute(credential, msg["action"], msg["data"], direct_identity=direct_identity)
            if session and msg["action"] == "view":
                result["browser_context"] = session[1]
        except RegistryError as exc:
            return self.reply(exc.status, {"error": str(exc)})
        except (ValueError, UnicodeError, RecursionError):
            return self.reply(400, {"error": "请求不是有效的 UTF-8 JSON"})
        except sqlite3.Error:
            return self.reply(503, {"error": "账本暂时不能访问，请稍后重试"})
        self.reply(200, result)

    def _handle_scope_action(self, action, data, credential, direct_identity):
        """Human-only cross-scope grant & audit controls (A2AB-03 / A2AB-06 / A2AB-08 / A2AB-18)."""
        if self.headers.get("MCP-Protocol-Version") or self.headers.get("X-Agent-Id"):
            raise RegistryError(403, "受托代理或 MCP 调用方禁止访问跨作用域授权控制。")
        caller_role = (self.headers.get("X-Caller-Role") or "").strip()
        if caller_role:
            prefix = caller_role.split(":", 1)[0].strip().casefold()
            if caller_role.casefold() in FORBIDDEN_GRANT_ISSUERS or prefix in FORBIDDEN_GRANT_ISSUERS:
                raise RegistryError(403, "受托代理或自动化主体禁止访问跨作用域授权控制。")

        if direct_identity is None:
            if (
                not isinstance(credential, str)
                or not 1 <= len(credential) <= (16500 if credential.startswith("sso.") else 16384 if credential.startswith("oidc:") else 256)
            ):
                raise RegistryError(401, "Invalid or revoked member token")
            if credential.startswith("lease."):
                raise RegistryError(403, "仅人类成员可管理跨作用域授权（A2AB-08 限制）。")
        from org_access import introspect
        external = introspect(credential[5:]) if direct_identity is None and credential.startswith("oidc:") else None
        registry = self.server.registry
        scope_db_path = (self.server.scope_db_path or registry.path).resolve()
        shared = scope_db_path != registry.path.resolve()
        writing = action != "scope_grants_list"
        # Serialize permission changes with mutations, including when grants live
        # in a separate database. Reuse the registry connection in workbench mode.
        with registry.transaction(write=writing) as db, contextlib.ExitStack() as stack:
            tenant_id, principal_id, role = registry.identity(
                db, credential, external, direct_identity=direct_identity
            )
            if role not in ("member", "reviewer") or not tenant_id or not principal_id:
                raise RegistryError(403, "仅人类成员可访问跨作用域授权（A2AB-08 限制）。")
            can_manage = role == "reviewer"
            if writing and not can_manage:
                raise RegistryError(403, "仅审核人可签发或撤销跨作用域授权。")
            admin = can_manage and (tenant_id, principal_id) in self.server.scope_admins
            actor = f"org_workbench:{tenant_id}/{principal_id}"

            sdb = db
            if shared:
                sdb = stack.enter_context(contextlib.closing(sqlite3.connect(scope_db_path, timeout=15)))
            ensure_scope_schema(sdb)
            if action == "scope_grants_list":
                allowed = {"active_only", "limit", "decision", "session_id"}
                if set(data) - allowed:
                    raise RegistryError(400, "未知筛选参数")
                active_only = data.get("active_only", False)
                if not isinstance(active_only, bool):
                    raise RegistryError(400, "active_only 必须为布尔值")
                limit = data.get("limit", 100)
                if type(limit) is not int or not 1 <= limit <= 500:
                    raise RegistryError(400, "limit 须为 1–500 的整数")
                decision = data.get("decision")
                if decision is not None and decision not in ("denied", "allowed_via_grant", "grant_issued", "grant_revoked"):
                    raise RegistryError(400, "无效的审计决策筛选条件")
                session_id = data.get("session_id")
                if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
                    raise RegistryError(400, "无效的 session_id")

                all_grants = list_scope_grants(
                    sdb, active_only=False, session_id=session_id,
                    tenant_id=tenant_id, principal_id=principal_id, allow_unowned_admin=False,
                )
                active_grants = [g for g in all_grants if g.get("active")]
                shown_grants = active_grants if active_only else all_grants

                def audit_page(filter_decision):
                    return read_scope_audit(
                        sdb, limit=limit, decision=filter_decision, session_id=session_id,
                        tenant_id=tenant_id, principal_id=principal_id, allow_unowned_admin=False,
                    )

                audit_entries = audit_page(decision)
                all_recent_audit = audit_entries if decision is None else audit_page(None)
                return {
                    "tenant_id": tenant_id,
                    "principal_id": principal_id,
                    "can_manage": can_manage,
                    "require_bound_context": not admin,
                    "scope_db_path": str(scope_db_path),
                    "scope_db_mode": "shared" if shared else "workbench",
                    "grants": shown_grants,
                    "active_count": len(active_grants),
                    "once_count": sum(1 for g in active_grants if g.get("grant_mode") == "once"),
                    "multi_count": sum(1 for g in active_grants if g.get("grant_mode") == "multi"),
                    "total_count": len(all_grants),
                    "audit": audit_entries,
                    "audit_count": len(audit_entries),
                    "allowed_count": sum(1 for e in all_recent_audit if e.get("decision") == "allowed_via_grant"),
                    "denied_count": sum(1 for e in all_recent_audit if e.get("decision") == "denied"),
                    "a2abreak_baseline": A2ABREAK_BASELINE_LABEL,
                }

            if action == "scope_grant_issue":
                allowed = {"target_scope", "grant_mode", "duration_minutes", "ttl_seconds", "reason", "session_id", "bound_scope"}
                if set(data) - allowed:
                    raise RegistryError(400, "包含未允许的授权字段")
                target_scope = canonicalize_scope(data.get("target_scope"))
                if not target_scope or target_scope == "unknown":
                    raise RegistryError(400, "需要有效的目标作用域。")
                require_grant_target(db, tenant_id, principal_id, target_scope)
                reason = data.get("reason")
                grant_mode = data.get("grant_mode", "once")
                if not isinstance(grant_mode, str):
                    raise RegistryError(400, "无效的授权模式。")
                session_id = data.get("session_id")
                bound_scope = data.get("bound_scope")
                if session_id is not None:
                    if not isinstance(session_id, str) or not session_id.strip():
                        raise RegistryError(400, "session_id 须为非空字符串")
                    session_id = session_id.strip()
                if bound_scope is not None:
                    if not isinstance(bound_scope, str) or not bound_scope.strip():
                        raise RegistryError(400, "bound_scope 须为非空字符串")
                    bound_scope = bound_scope.strip()
                has_dur = "duration_minutes" in data and data["duration_minutes"] is not None
                has_ttl = "ttl_seconds" in data and data["ttl_seconds"] is not None
                if has_dur and has_ttl:
                    raise RegistryError(400, "duration_minutes 与 ttl_seconds 不能同时传入")
                if has_ttl:
                    ttl_val = data["ttl_seconds"]
                    if isinstance(ttl_val, bool) or not isinstance(ttl_val, (int, float)) or ttl_val <= 0 or ttl_val > MAX_GRANT_DURATION_MINUTES * 60:
                        raise RegistryError(400, "ttl_seconds 超出有效范围")
                    duration_minutes = float(ttl_val) / 60.0
                else:
                    duration_minutes = data.get("duration_minutes", 30)
                    if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, (int, float)) or duration_minutes <= 0 or duration_minutes > MAX_GRANT_DURATION_MINUTES:
                        raise RegistryError(400, f"duration_minutes 须在 (0, {MAX_GRANT_DURATION_MINUTES}] 之间")
                try:
                    grant = issue_scope_grant(
                        sdb,
                        target_scope,
                        duration_minutes=duration_minutes,
                        issued_by=actor,
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        require_bound_context=True,
                        admin_override=admin,
                        reason=reason or "",
                        session_id=session_id,
                        bound_scope=bound_scope,
                        grant_mode=grant_mode,
                    )
                except ValueError as exc:
                    raise RegistryError(400, str(exc)) from exc
                return {**grant, "grant": grant, "a2abreak_baseline": A2ABREAK_BASELINE_LABEL}

            if action == "scope_grant_revoke":
                if set(data) != {"grant_id"} or not isinstance(data.get("grant_id"), str) or not data["grant_id"].strip():
                    raise RegistryError(400, "需要有效的 grant_id")
                result = revoke_scope_grant(
                    sdb, data["grant_id"].strip(), revoked_by=actor,
                    tenant_id=tenant_id, principal_id=principal_id, allow_unowned_admin=False,
                )
                if not result.get("revoked"):
                    raise RegistryError(404, "未找到有效授权或该授权已撤销。")
                return {**result, "a2abreak_baseline": A2ABREAK_BASELINE_LABEL}

            raise RegistryError(400, "未知操作")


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
        try:
            self.maintain_leases()
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.next_maintenance = time.monotonic()+5
                logging.warning("Lease maintenance deferred on lock contention")
            else:
                logging.exception("Lease maintenance failed")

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


    def maintain_leases(self):
        if time.monotonic() < self.next_maintenance: return
        self.next_maintenance=time.monotonic()+30
        self.oauth.sessions.prune()
        self.oauth.flows.prune()
        from org_leases import reclaim
        with self.registry.transaction() as db:
            for (team,) in db.execute("SELECT DISTINCT team FROM org_leases WHERE revoked=0").fetchall():
                reclaim(db,team)
            db.execute("DELETE FROM org_exposures WHERE expires<=unixepoch()")


def make_server(db_path, port=8764, direct=False, scope_db_path=None, *, scope_admins=()):
    registry = OrgRegistry(db_path)
    server = MemoryWorkbenchServer(("127.0.0.1", port), Workbench)
    server.registry = registry
    server.direct = bool(direct)
    server.scope_db_path = Path(scope_db_path) if scope_db_path is not None else None
    # Only explicitly designated (team, reviewer) pairs may omit both bindings.
    server.scope_admins = frozenset(scope_admins)
    server.oauth = BrowserOAuth(registry)
    server.next_maintenance=time.monotonic()+30
    server.stream_slots = threading.BoundedSemaphore(16)
    return server


def main():
    parser = argparse.ArgumentParser(description="Context Bridge 团队规则工作台")
    parser.add_argument("--db", required=True)
    parser.add_argument("--scope-db", default=None, help="可选：指向共享工程记忆服务 state.sqlite 的跨作用域授权库路径")
    parser.add_argument("--port", type=int, default=8764)
    parser.add_argument("--direct", action="store_true", help="本机免口令直连模式（仅限 127.0.0.1 本机访问）")
    args = parser.parse_args()
    with make_server(args.db, args.port, direct=args.direct, scope_db_path=args.scope_db) as server:
        mode = " [direct loopback]" if args.direct else ""
        print(f"Context Bridge{mode}: http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
