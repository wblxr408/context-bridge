"""Loopback consumers of the private Codex callback channel."""
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from resource_broker import ResourceBroker
from resource_client import MAX_REQUEST, MAX_RESPONSE, receive, send


class HookChannel(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner = ResourceBroker(self.home, {})
        self.owner.hook_catalog = object()  # PostCompact needs no catalog reads.
        self.owner.start()
        self.addCleanup(self.owner.close)
        self.endpoint = json.loads(self.owner.endpoint.read_text(encoding="utf-8"))
        self.token = self.endpoint["token"]

    def connect(self):
        return self.enterContext(socket.create_connection(("127.0.0.1", self.endpoint["port"]), 2))

    def envelope(self):
        params = dict(client="codex", mcp=True, payload=dict(hook_event_name="PostCompact", cwd=str(self.home)))
        return dict(token=self.token, native_channel=1, message=dict(method="engineering/native_hook", params=params))

    def callback(self, conn):
        send(conn, self.envelope(), MAX_REQUEST)
        self.assertEqual(receive(conn, MAX_RESPONSE), {"output": {}, "ack": False})
        try:
            return receive(conn, MAX_RESPONSE)
        except ConnectionError:
            self.fail("The callback closed before advertising reuse")

    def probe(self, conn):
        send(conn, dict(token=self.token, probe=1), MAX_REQUEST)
        self.assertEqual(receive(conn, MAX_RESPONSE), {"ready": True})

    def disconnected(self, conn):
        with self.assertRaises(ConnectionError):
            receive(conn, MAX_RESPONSE)

    def test_reuse_requires_probe_and_ends_at_32_callbacks(self):
        conn = self.connect()
        for i in range(32):
            if i:
                self.probe(conn)
            self.assertEqual(self.callback(conn), {"reusable": i < 31})
        self.disconnected(conn)
        self.assertEqual(self.endpoint["native_channel_version"], 1)

    def test_ack_precedes_reuse_and_stays_on_the_same_socket(self):
        conn = self.connect()
        recorded = []
        def flushed(ack):
            recorded.append("confirmed")
            return True
        with patch("native_hook.prepare", return_value=({"systemMessage":"context"}, flushed)):
            send(conn, self.envelope(), MAX_REQUEST)
            self.assertEqual(receive(conn, MAX_RESPONSE), {"output":{"systemMessage":"context"}, "ack":True})
            self.assertEqual(recorded, [])
            send(conn, {"flushed": True}, MAX_REQUEST)
            self.assertEqual(receive(conn, MAX_RESPONSE), {"acknowledged":True})
            self.assertEqual(receive(conn, MAX_RESPONSE), {"reusable":True})
        self.assertEqual(recorded, ["confirmed"])
        self.probe(conn)
        self.assertEqual(self.callback(conn), {"reusable": True})

    def test_only_four_idle_connections_and_expiry(self):
        held = [self.connect() for _ in range(4)]
        for conn in held:
            self.assertEqual(self.callback(conn), {"reusable": True})
        extra = self.connect()
        self.assertEqual(self.callback(extra), {"reusable": False})
        self.disconnected(extra)
        for conn in held:
            self.disconnected(conn)
        self.assertEqual(self.callback(self.connect()), {"reusable": True})

    def test_legacy_clients_and_public_messages_are_one_shot(self):
        for change in ("legacy", "bool", "nested", "public", "session"):
            conn, request = self.connect(), self.envelope()
            if change == "legacy":
                del request["native_channel"]
            elif change == "bool":
                request["native_channel"] = True
            elif change == "nested":
                request["message"]["params"]["native_channel"] = request.pop("native_channel")
            elif change == "public":
                request["message"]["params"]["mcp"] = 1
            else:
                request["session"] = {"session_id": "mcp", "scope": str(self.home)}
            send(conn, request, MAX_REQUEST)
            response = receive(conn, MAX_RESPONSE)
            if change == "session":
                self.assertIn("broker_error", response)
            else:
                self.assertEqual(response, {"output": {}, "ack": False})
            self.disconnected(conn)

    def test_public_rpc_cannot_enable_channel_even_with_identical_params(self):
        conn, request = self.connect(), self.envelope()
        request["message"].update(method="ping", id=7)
        send(conn, request, MAX_REQUEST)
        self.assertEqual(receive(conn, MAX_RESPONSE), {"id":7,"jsonrpc":"2.0","result":{}})
        self.disconnected(conn)
        conn, request = self.connect(), self.envelope()
        request["token"] = "untrusted"
        send(conn, request, MAX_REQUEST)
        self.assertIn("broker_error", receive(conn, MAX_RESPONSE))
        self.disconnected(conn)

    def test_shutdown_releases_both_waiting_states(self):
        idle, ready = self.connect(), self.connect()
        for conn in (idle, ready):
            self.assertEqual(self.callback(conn), {"reusable": True})
        self.probe(ready)
        self.owner.close()
        for conn in (idle, ready):
            self.disconnected(conn)

    def test_oversized_followup_frames_disconnect_without_another_callback(self):
        for size in (129, MAX_REQUEST + 1):
            conn = self.connect()
            self.assertEqual(self.callback(conn), {"reusable": True})
            if size > MAX_REQUEST:
                self.probe(conn)
            conn.sendall(struct.pack("!I", size))
            self.disconnected(conn)

    def test_invalid_probe_wrong_token_and_switch_to_rpc_close_channel(self):
        for change in ("missing", "secret", "bool", "switch", "token", "session"):
            conn = self.connect()
            self.assertEqual(self.callback(conn), {"reusable": True})
            request = self.envelope()
            if change in ("secret", "bool"):
                request = dict(token="invalid" if change == "secret" else self.token,
                               probe=True if change == "bool" else 1)
            elif change != "missing":
                self.probe(conn)
                if change == "switch":
                    request["message"] = dict(method="ping", id=1)
                elif change == "token":
                    request["token"] = "invalid"
                else:
                    request["session"] = None
            send(conn, request, MAX_REQUEST)
            self.disconnected(conn)
