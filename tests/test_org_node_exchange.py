import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib import request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_web import make_server
from org_rules import OrgRegistry, RegistryError


class NodeExchange(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = OrgRegistry(self.base / "source.sqlite")
        self.receiver = OrgRegistry(self.base / "receiver.sqlite")
        self.sender = self.source.enroll("source", "one", "reviewer")["token"]
        self.reader = self.receiver.enroll("remote", "two", "reviewer")["token"]
        server = make_server(self.source.path, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_resume_bound_peer_delivery_and_redacted_contract(self):
        from base64 import b64encode

        try:
            self.source.execute(self.sender, "events-page", dict(scope="s", after=0))
        except RegistryError as exc:
            self.fail(f"Scope event replay unavailable: {exc}")
        import org_federation as federation

        credential = federation.bind_export(
            self.source,
            "source",
            "s",
            "consumer",
            "contract-77",
            rule="restricted-name",
        )
        federation.bind_import(
            self.receiver, "remote", "r", "origin", self.url, "BRIDGE_TEST_PEER_TOKEN"
        )
        raw = b"published artifact" * 4400
        data = {
            "scope": "s",
            "peer": "consumer",
            "artifact": "bundle",
            "generation": 1,
            "content": b64encode(raw).decode(),
        }
        self.source.execute(self.sender, "artifact-offer", data)
        args = dict(scope="r", peer="origin", artifact="bundle", generation=1)
        with patch.dict(os.environ, BRIDGE_TEST_PEER_TOKEN=credential):
            first = federation.pull(self.receiver, self.reader, **args, limit=1)
            self.assertFalse(first["complete"])
            with self.assertRaises(RegistryError):
                self.receiver.execute(self.reader, "artifact-read", args)
            restarted = OrgRegistry(self.receiver.path)
            self.assertTrue(federation.pull(restarted, self.reader, **args)["complete"])
            self.assertEqual(
                data["content"],
                restarted.execute(self.reader, "artifact-read", args)["content"],
            )
            self.source.execute(
                self.sender,
                "propose-reviewed",
                dict(
                    scope="s",
                    rule="restricted-name",
                    base=0,
                    text="secret manual",
                    source="private",
                    quote="secret manual",
                    source_text="secret manual",
                    fact_at="2026-01-01T00:00:00Z",
                    operation="pay",
                    outside_operation="shop",
                    outcome="deny",
                ),
            )
            second = self.source.enroll("source", "second", "reviewer")["token"]
            self.source.execute(
                second, "publish", dict(rule="restricted-name", version=1)
            )
            federation.pull_signals(restarted, self.reader, "r", "origin")
            events = restarted.execute(
                self.reader, "events-page", dict(scope="r", after=0)
            )["events"]
            self.assertEqual(
                [
                    {
                        "contract": "contract-77",
                        "kind": "review-required",
                        "id": events[0]["id"],
                    }
                ],
                events,
            )

    def test_live_subscription_closes_when_credential_revoked(self):
        req = request.Request(
            self.url + "/events?scope=s",
            headers={"Authorization": "Bearer " + self.sender},
        )
        from urllib.error import HTTPError

        try:
            stream = request.urlopen(req, timeout=4)
        except HTTPError as exc:
            self.fail(f"Subscription rejected with HTTP {exc.code}")
        with stream:
            self.assertEqual(b": connected\n", stream.readline())
            self.assertEqual(b"\n", stream.readline())
            self.source.execute(
                self.sender,
                "propose-reviewed",
                dict(
                    scope="s",
                    rule="local",
                    base=0,
                    text="sensitive wording",
                    source="private",
                    quote="sensitive wording",
                    source_text="sensitive wording",
                    fact_at="2026-01-01T00:00:00Z",
                    operation="pay",
                    outside_operation="shop",
                    outcome="review",
                ),
            )
            reviewer = self.source.enroll("source", "approver", "reviewer")["token"]
            self.source.execute(reviewer, "publish", {"rule": "local", "version": 1})
            event_id = stream.readline().decode().strip().split(" ", 1)[1]
            event = json.loads(stream.readline().decode().removeprefix("data: "))
            self.assertEqual(
                {"id": int(event_id), "kind": "publish", "rule": "local", "version": 1},
                event,
            )
            self.source.revoke("source", "one")
            self.assertNotIn(b"data:", stream.read())
