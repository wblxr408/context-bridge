"""Isolated Keycloak provider for the browser acceptance runs (loopback only)."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch
import uuid


@contextmanager
def realm(server, enterprise, accounts):
    with socket.socket() as port_picker:
        port_picker.bind(("127.0.0.1", 0))
        port = port_picker.getsockname()[1]
    issuer = f"http://localhost:{port}/realms/workbench"
    origin = f"http://127.0.0.1:{server.server_port}"
    secret = secrets.token_urlsafe(32)
    env = dict(BRIDGE_OIDC_ISSUER=issuer, BRIDGE_OIDC_AUDIENCE="workbench",
               BRIDGE_OIDC_CLIENT_ID="workbench", BRIDGE_OIDC_CLIENT_SECRET=secret,
               BRIDGE_OIDC_ALLOW_LOOPBACK_HTTP="1")
    people = {}
    users = []
    with patch.dict(os.environ, env), tempfile.TemporaryDirectory() as directory:
        for index, account in enumerate(accounts, 1):
            username = f"user{index}"
            password = secrets.token_urlsafe(18)
            subject = str(uuid.uuid4())
            people[account] = (username, password)
            server.registry.access_admin("identity", team=enterprise, member=account, issuer=issuer, subject=subject)
            users.append({"id":subject, "username":username, "enabled":True, "emailVerified":True,
                          "email":username+"@example.test", "firstName":username, "lastName":"Example",
                          "credentials":[{"type":"password","value":password,"temporary":False}]})
        config = {"realm":"workbench","enabled":True,"sslRequired":"external","users":users,
                  "clients":[{"clientId":"workbench","secret":secret,"publicClient":False,
                              "standardFlowEnabled":True,"directAccessGrantsEnabled":False,
                              "redirectUris":[origin+"/auth/callback"],
                              "attributes":{"pkce.code.challenge.method":"S256"},
                              "protocolMappers":[{"name":"workbench-audience","protocol":"openid-connect",
                                "protocolMapper":"oidc-audience-mapper","config":{"included.client.audience":"workbench",
                                "access.token.claim":"true","introspection.token.claim":"true"}}]}]}
        path = Path(directory) / "realm.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        name = "cb-workbench-" + secrets.token_hex(6)
        subprocess.run(["docker","run","--rm","-d","--name",name,"-p",f"127.0.0.1:{port}:8080",
                        "--mount",f"type=bind,source={path},target=/opt/keycloak/data/import/realm.json,readonly",
                        "quay.io/keycloak/keycloak:26.8.2","start-dev","--import-realm",
                        "--hostname",f"http://localhost:{port}"], check=True, stdout=subprocess.DEVNULL)
        try:
            yield people
        finally:
            subprocess.run(["docker","stop","-t","1",name], check=True, stdout=subprocess.DEVNULL)


def login(page, origin, enterprise, credentials):
    from playwright.sync_api import Error
    deadline = time.monotonic() + 100
    while True:
        page.goto(origin)
        page.get_by_label("企业标识").fill(enterprise)
        page.get_by_role("button", name="使用企业账号登录").click()
        try:
            selector = page.locator("#username:visible, #reset-login:visible, a#kc-try-another-way:visible")
            selector.first.wait_for(timeout=3500)
            if not page.locator("#username").is_visible():
                selector.first.click()
                page.locator("#username").wait_for(timeout=5000)
            break
        except Error:
            # Docker can publish the port before Keycloak serves the authorization request.
            if page.locator("form").count() and not page.locator("#login").count():
                labels = page.locator("a, button, h1").all_text_contents()
                raise RuntimeError("Keycloak requires another account selection: " + " ".join(labels)) from None
            if time.monotonic() >= deadline:
                raise
    page.locator("#username").fill(credentials[0])
    page.locator("#password").fill(credentials[1])
    page.locator("#kc-login").click(timeout=45000)
    try:
        page.locator("#desk").wait_for(timeout=18000)
    except Error as exc:
        # Only report the user-visible failure, never callback URLs or credentials.
        message = page.locator("body > p, #notice, #input-error").all_text_contents()
        raise RuntimeError("OAuth sign-in failed: " + " ".join(message)) from exc
