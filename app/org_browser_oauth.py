"""Server-side OAuth authorization code flow for the loopback workbench."""
import base64
import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from urllib import error, parse, request

import org_access
import org_enterprise
from org_rules import clean, RegistryError


@dataclass(frozen=True)
class Provider:
    issuer: str
    client: str
    audience: str

    @classmethod
    def configured(cls):
        provider = cls(*(os.environ.get(k, "") for k in (
            "BRIDGE_OIDC_ISSUER", "BRIDGE_OIDC_CLIENT_ID", "BRIDGE_OIDC_AUDIENCE")))
        if not (org_access.trusted_issuer(provider.issuer) and provider.client and provider.audience
                and os.environ.get("BRIDGE_OIDC_CLIENT_SECRET")):
            raise RegistryError(503, "尚未配置企业身份服务，请联系工作台管理员。")
        return provider

    def endpoint(self, name):
        return self.issuer.rstrip("/") + "/protocol/openid-connect/" + name


def exchange(provider, code, verifier, callback):
    body = parse.urlencode({"grant_type": "authorization_code", "code": code,
                            "redirect_uri": callback, "code_verifier": verifier}).encode()
    req = request.Request(provider.endpoint("token"), data=body,
                          headers={"Authorization": org_access.client_authorization(),
                                   "Accept": "application/json"})
    try:
        with request.build_opener(org_access.NoRedirect).open(req, timeout=8) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError
        result = json.loads(raw)
        if not isinstance(result, dict) or str(result.get("token_type", "")).lower() != "bearer":
            raise ValueError
        token = result.get("access_token")
        if not isinstance(token, str) or not 0 < len(token) <= 16379:
            raise ValueError
        return token
    except (ValueError, UnicodeError, OSError, error.URLError):
        raise RegistryError(401, "身份服务未能完成授权，请重新登录。") from None


class ExpiringStore:
    """Short-lived server state, bounded and atomically consumed on callback."""
    def __init__(self):
        self.entries = {}
        self.lock = threading.Lock()

    def prune(self):
        now = time.monotonic()
        with self.lock:
            self.entries = {k: item for k, item in self.entries.items() if item[0] > now}

    def put(self, value, ttl):
        key = secrets.token_urlsafe(32)
        with self.lock:
            now = time.monotonic()
            if len(self.entries) >= 1024:
                raise RegistryError(429, "登录请求已达上限，请稍后再试。")
            self.entries[key] = (now + ttl, value)
        return key

    def get(self, key, consume=False):
        with self.lock:
            entry = self.entries.pop(key, None) if consume else self.entries.get(key)
            if entry and entry[0] > time.monotonic():
                return entry[1]
            return None


class BrowserOAuth:
    def __init__(self, registry):
        self.registry = registry
        self.flows = ExpiringStore()
        self.sessions = ExpiringStore()

    def start(self, data, callback):
        if not isinstance(data, dict) or set(data) != {"enterprise"}:
            raise RegistryError(400, "请输入企业标识。")
        enterprise = clean(data["enterprise"], "enterprise")
        provider = Provider.configured()
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(32)
        flow = self.flows.put((state, enterprise, provider, verifier, callback), 300)
        params = {"response_type": "code", "client_id": provider.client, "redirect_uri": callback,
                  "scope": "openid", "state": state, "code_challenge": challenge,
                  "code_challenge_method": "S256", "prompt": "login"}
        return flow, provider.endpoint("auth") + "?" + parse.urlencode(params)

    def finish(self, cookie, query, callback):
        flow = self.flows.get(cookie, consume=True)
        if not flow or query.get("state") != [flow[0]] or callback != flow[4]:
            raise RegistryError(403, "本次登录请求已失效，请从工作台重新登录。")
        _, enterprise, provider, verifier, _ = flow
        if (Provider.configured() != provider or query.get("iss", [provider.issuer]) != [provider.issuer]
                or "error" in query or len(query.get("code", [])) != 1):
            raise RegistryError(403, "授权未完成，请返回工作台重试。")
        upstream = exchange(provider, clean(query["code"][0], "code", 8192), verifier, callback)
        principal = org_access.introspect(upstream)
        with self.registry.transaction() as db:
            table = org_enterprise.identity_table(db, enterprise)
            account = db.execute(f"SELECT member FROM {table} WHERE team=? AND issuer=? AND subject=?",
                                 (enterprise, *principal)).fetchone()
            if not account:
                raise RegistryError(403, "此身份尚未绑定到所选企业的账号。")
            login = org_enterprise.login(db, "oidc:" + upstream, {"enterprise": enterprise, "account": account[0]}, principal)
            return self.sessions.put((login["token"], secrets.token_urlsafe(24)), 28800)

    def logout(self, key):
        session = self.sessions.get(key, consume=True)
        if session:
            with self.registry.transaction() as db:
                org_enterprise.logout(db, session[0], {})
