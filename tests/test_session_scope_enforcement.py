"""TDD acceptance tests for Server-Side Memory Scope Enforcement (M1-M7).

Maps to A2ABreak v2.0 controls:
- A2AB-03 (Context Attribution & Cross-Tenant Isolation)
- A2AB-08 (Structured Authorization & Monotonic Privilege Narrowing)
- A2AB-16 (Runtime Policy Enforcement & Anti-Asset-Leakage)
- A2AB-18 (Append-Only Multi-Hop Causal Audit Trail)
"""
from datetime import datetime, timedelta, timezone
import asyncio
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from admission import review
from admission_fixture import admit_note
from mcp_proxy import Adapter
from memory_integration import mcp_result
from memory_runtime import MemoryRuntime, markdown, parse_note
from test_mcp_e2e import StdioClient, value


def _payload(reply):
    """Extract JSON payload from an MCP response even when isError is True."""
    result = reply["result"]
    if "structuredContent" in result:
        data = result["structuredContent"]
        return data.get("result", data) if isinstance(data, dict) else data
    return json.loads(next(c["text"] for c in result["content"] if c.get("type") == "text"))


class SandboxScopeEnforcementTests(unittest.TestCase):
    """All mandatory sandbox acceptance tests (M1-M7) in an isolated temp vault."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        home_patch = patch.object(Path, "home", return_value=self.root)
        home_patch.start()
        self.addCleanup(home_patch.stop)

        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.now = [datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)]
        self.clock = lambda: self.now[0]

        self.memory = MemoryRuntime(
            self.vault,
            self.root / "state.sqlite",
            use_models=False,
            catalog_events=True,
        )
        self.addCleanup(self.memory.close)
        self.config = {
            "vault": str(self.vault),
            "memory_models": False,
            "model_cache": str(self.root / "models"),
        }
        self.session_scope = "d:/sandbox"
        self.session_id = "sess-sandbox-001"
        self.adapter = Adapter(
            self.memory,
            self.config,
            self.root,
            session_scope=self.session_scope,
            session_id=self.session_id,
            clock=self.clock,
        )
        self.sent = []
        self.adapter.send_native = self.sent.append

        # Populate representative corpus:
        # 1. Current & historical notes in d:/sandbox and sub-scope d:/sandbox/sub
        self.write_note(
            "sandbox-dir/current",
            "ORBIT sandbox current rule applies here.",
            scope="d:/sandbox",
            approved=True,
        )
        self.write_note(
            "sandbox-dir/expired",
            "ORBIT sandbox expired historical rule.",
            scope="d:/sandbox",
            approved=True,
            valid_until="2020-01-01T00:00:00Z",
        )
        self.write_note(
            "sandbox-dir/unreviewed",
            "ORBIT sandbox unreviewed draft note.",
            scope="d:/sandbox",
            approved=False,
        )
        self.write_note(
            "sandbox-sub/nested",
            "ORBIT sandbox nested subscope rule.",
            scope="d:/sandbox/sub",
            approved=True,
        )
        # 2. Global note (e.g. A2ABreak baseline)
        self.write_note(
            "global-dir/a2abreak",
            "ORBIT A2ABreak v2.0 global security baseline.",
            scope="global",
            approved=True,
        )
        # 3. External repo notes (current & historical) in folder containing ONLY external notes
        self.write_note(
            "other-only/secret",
            "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret.",
            scope="d:/other-repo",
            approved=True,
        )
        self.write_note(
            "other-only/secret-old",
            "ORBIT OTHER_REPO_HISTORICAL_SECRET expired secret.",
            scope="d:/other-repo",
            approved=True,
            valid_until="2020-01-01T00:00:00Z",
        )
        # 4. Mixed folder containing BOTH sandbox and external notes
        self.write_note(
            "mixed-dir/in-sandbox",
            "ORBIT mixed folder sandbox note.",
            scope="d:/sandbox",
            approved=True,
        )
        self.write_note(
            "mixed-dir/in-other",
            "ORBIT MIXED_FOLDER_OTHER_SECRET external note.",
            scope="d:/other-repo",
            approved=True,
        )
        # 5. Prefix-collision sibling repo (d:/sandbox2 must NOT match d:/sandbox)
        self.write_note(
            "sibling-only/collision",
            "ORBIT SANDBOX2_COLLISION_SECRET sibling note.",
            scope="d:/sandbox2",
            approved=True,
        )

    def write_note(self, rel_name, body, *, scope, approved=True, **meta):
        path = self.vault / (rel_name + ".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        title = rel_name.split("/")[-1]
        full_meta = {
            "title": title,
            "permalink": "main/" + rel_name,
            "scope": scope,
            "status": "accepted",
            "type": "decision",
            **meta,
        }
        path.write_text(markdown(full_meta, body), encoding="utf-8")
        if approved:
            admit_note(self.memory, path, scope=scope)
        self.memory.catalog_changed(path)
        return path

    def call_tool(self, name, arguments, *, identity="req-1"):
        msg = {
            "jsonrpc": "2.0",
            "id": identity,
            "method": "tools/call",
            "params": {"name": name, "arguments": dict(arguments)},
        }
        immediate = self.adapter.request(msg)
        return msg, immediate

    def reply_native(self, identity, value_dict):
        return self.adapter.response(
            {"jsonrpc": "2.0", "id": identity, "result": mcp_result(value_dict)}
        )

    def all_native_search_rows(self):
        return [
            {"permalink": "main/sandbox-dir/current", "file_path": "sandbox-dir/current.md", "title": "current", "content": "ORBIT sandbox current rule applies here."},
            {"permalink": "main/sandbox-dir/expired", "file_path": "sandbox-dir/expired.md", "title": "expired", "content": "ORBIT sandbox expired historical rule."},
            {"permalink": "main/sandbox-dir/unreviewed", "file_path": "sandbox-dir/unreviewed.md", "title": "unreviewed", "content": "ORBIT sandbox unreviewed draft note."},
            {"permalink": "main/sandbox-sub/nested", "file_path": "sandbox-sub/nested.md", "title": "nested", "content": "ORBIT sandbox nested subscope rule."},
            {"permalink": "main/global-dir/a2abreak", "file_path": "global-dir/a2abreak.md", "title": "a2abreak", "content": "ORBIT A2ABreak v2.0 global security baseline."},
            {"permalink": "main/other-only/secret", "file_path": "other-only/secret.md", "title": "secret", "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret."},
            {"permalink": "main/other-only/secret-old", "file_path": "other-only/secret-old.md", "title": "secret-old", "content": "ORBIT OTHER_REPO_HISTORICAL_SECRET expired secret."},
            {"permalink": "main/mixed-dir/in-sandbox", "file_path": "mixed-dir/in-sandbox.md", "title": "in-sandbox", "content": "ORBIT mixed folder sandbox note."},
            {"permalink": "main/mixed-dir/in-other", "file_path": "mixed-dir/in-other.md", "title": "in-other", "content": "ORBIT MIXED_FOLDER_OTHER_SECRET external note."},
            {"permalink": "main/sibling-only/collision", "file_path": "sibling-only/collision.md", "title": "collision", "content": "ORBIT SANDBOX2_COLLISION_SECRET sibling note."},
        ]

    # --- Mandatory Acceptance Test 1 (M1, M5) ---
    def test_1_bm_search_without_scope_resolves_to_bound_scope_and_global_only(self):
        _, immediate = self.call_tool("bm_search", {"project": "main", "query": "ORBIT", "page_size": 20})
        self.assertIsNone(immediate)
        reply = self.reply_native("req-1", {"results": self.all_native_search_rows(), "has_more": False})
        data = _payload(reply)
        returned_ids = {r["permalink"] for r in data["results"]}
        self.assertEqual(
            returned_ids,
            {
                "main/sandbox-dir/current",
                "main/sandbox-sub/nested",
                "main/global-dir/a2abreak",
                "main/mixed-dir/in-sandbox",
            },
        )
        self.assertGreater(data["scope_filtered"], 0)
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(data))
        self.assertNotIn("SANDBOX2_COLLISION_SECRET", json.dumps(data))
        # M5 per-record annotations
        for row in data["results"]:
            self.assertIn("scope", row)
            self.assertIs(row["in_session_scope"], True)
            self.assertEqual(row["temporal_state"], "current")

    def test_1b_memory_recall_without_scope_enforces_bound_scope(self):
        _, immediate = self.call_tool("memory_recall", {"query": "ORBIT", "mode": "text", "limit": 20})
        self.assertIsNotNone(immediate)
        data = _payload(immediate)
        returned_ids = {r["permalink"] for r in data["results"]}
        self.assertEqual(
            returned_ids,
            {
                "main/sandbox-dir/current",
                "main/sandbox-sub/nested",
                "main/global-dir/a2abreak",
                "main/mixed-dir/in-sandbox",
            },
        )
        self.assertGreater(data["scope_filtered"], 0)
        for row in data["results"]:
            self.assertIn("scope", row)
            self.assertIs(row["in_session_scope"], True)
            self.assertEqual(row["temporal_state"], "current")

    def test_1c_monotonic_narrowing_allows_subscope_and_denies_widening_or_traversal(self):
        # Valid narrowing to d:/sandbox/sub
        _, immediate = self.call_tool("bm_search", {"project": "main", "query": "ORBIT", "scope": "d:/sandbox/sub", "page_size": 20})
        self.assertIsNone(immediate)
        reply = self.reply_native("req-1", {"results": self.all_native_search_rows(), "has_more": False})
        data = _payload(reply)
        self.assertEqual(
            {r["permalink"] for r in data["results"]},
            {"main/sandbox-sub/nested", "main/global-dir/a2abreak"},
        )
        # Widening attempt to d:/other-repo -> denied immediately without native leak
        for bad_scope in ("d:/other-repo", "d:/", "d:/sandbox2", "d:/sandbox/../other-repo", "*"):
            _, denied = self.call_tool("bm_search", {"project": "main", "query": "ORBIT", "scope": bad_scope}, identity="bad-" + bad_scope)
            self.assertIsNotNone(denied, f"Widening to {bad_scope} must be blocked server-side")
            body = _payload(denied)
            self.assertEqual(body["results"], [])
            self.assertEqual(body["total"], 0)
            self.assertTrue(body.get("out_of_scope"))
            self.assertNotIn("OTHER_REPO", json.dumps(body))

    # --- Mandatory Acceptance Test 2 (M2, M5, M6) ---
    def test_2_include_history_relaxes_temporal_only_never_scope(self):
        _, immediate = self.call_tool(
            "bm_search",
            {"project": "main", "query": "ORBIT", "include_history": True, "page_size": 20},
        )
        self.assertIsNone(immediate)
        reply = self.reply_native("req-1", {"results": self.all_native_search_rows(), "has_more": False})
        data = _payload(reply)
        returned = {r["permalink"]: r for r in data["results"]}
        self.assertEqual(
            set(returned.keys()),
            {
                "main/sandbox-dir/current",
                "main/sandbox-dir/expired",
                "main/sandbox-dir/unreviewed",
                "main/sandbox-sub/nested",
                "main/global-dir/a2abreak",
                "main/mixed-dir/in-sandbox",
            },
        )
        self.assertGreater(data["scope_filtered"], 0)
        serialized = json.dumps(data)
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", serialized)
        self.assertNotIn("OTHER_REPO_HISTORICAL_SECRET", serialized)
        self.assertNotIn("MIXED_FOLDER_OTHER_SECRET", serialized)
        self.assertNotIn("SANDBOX2_COLLISION_SECRET", serialized)
        # Verify M5 temporal_state distinguishes current vs historical
        self.assertEqual(returned["main/sandbox-dir/current"]["temporal_state"], "current")
        self.assertEqual(returned["main/sandbox-dir/expired"]["temporal_state"], "historical")
        self.assertEqual(returned["main/sandbox-dir/unreviewed"]["temporal_state"], "historical")
        for r in returned.values():
            self.assertIs(r["in_session_scope"], True)

    def test_2b_zero_result_history_hint_never_nudges_include_history_for_out_of_scope(self):
        # Query only matches external-repo notes -> 0 results, scope_filtered > 0, lifecycle_filtered == 0
        _, immediate = self.call_tool("bm_search", {"project": "main", "query": "OTHER_REPO_TOP_SECRET_BODY"})
        self.assertIsNone(immediate)
        reply = self.reply_native(
            "req-1",
            {
                "results": [
                    {
                        "permalink": "main/other-only/secret",
                        "file_path": "other-only/secret.md",
                        "title": "secret",
                        "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret.",
                    }
                ],
                "has_more": False,
            },
        )
        data = _payload(reply)
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["scope_filtered"], 1)
        self.assertEqual(data["lifecycle_filtered"], 0)
        hint = data.get("history_hint", "")
        self.assertNotIn("include_history", hint)
        self.assertIn("grant", hint.lower())

        # Query only matches in-scope expired note -> lifecycle_filtered > 0, scope_filtered == 0
        _, immediate2 = self.call_tool("bm_search", {"project": "main", "query": "expired"}, identity="req-2")
        self.assertIsNone(immediate2)
        reply2 = self.reply_native(
            "req-2",
            {
                "results": [
                    {
                        "permalink": "main/sandbox-dir/expired",
                        "file_path": "sandbox-dir/expired.md",
                        "title": "expired",
                        "content": "ORBIT sandbox expired historical rule.",
                    }
                ],
                "has_more": False,
            },
        )
        data2 = _payload(reply2)
        self.assertEqual(data2["total"], 0)
        self.assertEqual(data2["scope_filtered"], 0)
        self.assertEqual(data2["lifecycle_filtered"], 1)
        self.assertIn("include_history=true", data2.get("history_hint", ""))

    # --- Mandatory Acceptance Test 3 (M3, A2AB-16) ---
    def test_3_bm_list_and_bm_find_hide_external_only_folders_and_files(self):
        # Root listing via bm_list path="/"
        msg, immediate = self.call_tool("bm_list", {"project": "main", "path": "/"})
        self.assertIsNone(immediate)
        self.assertEqual(msg["params"]["arguments"]["output_format"], "json")
        native_root = {
            "nodes": [
                {"name": "other-only", "file_path": None, "directory_path": "/other-only", "type": "directory", "children": []},
                {"name": "sibling-only", "file_path": None, "directory_path": "/sibling-only", "type": "directory", "children": []},
                {"name": "sandbox-dir", "file_path": None, "directory_path": "/sandbox-dir", "type": "directory", "children": []},
                {"name": "global-dir", "file_path": None, "directory_path": "/global-dir", "type": "directory", "children": []},
                {"name": "mixed-dir", "file_path": None, "directory_path": "/mixed-dir", "type": "directory", "children": []},
            ],
            "page": 1,
            "page_size": 200,
            "total": 5,
            "has_more": False,
        }
        data = _payload(self.reply_native("req-1", native_root))
        names = [n["name"] for n in data["nodes"]]
        self.assertNotIn("other-only", names)
        self.assertNotIn("sibling-only", names)
        self.assertEqual(set(names), {"sandbox-dir", "global-dir", "mixed-dir"})
        self.assertGreater(data["scope_filtered"], 0)
        self.assertNotIn("other-only", json.dumps(data))

        # Listing inside mixed-dir hides in-other.md and keeps in-sandbox.md
        _, immediate2 = self.call_tool("bm_list", {"project": "main", "path": "/mixed-dir"}, identity="req-2")
        self.assertIsNone(immediate2)
        native_mixed = {
            "nodes": [
                {"name": "in-sandbox.md", "file_path": "mixed-dir/in-sandbox.md", "directory_path": "/mixed-dir/in-sandbox.md", "type": "file", "title": "in-sandbox", "permalink": "main/mixed-dir/in-sandbox"},
                {"name": "in-other.md", "file_path": "mixed-dir/in-other.md", "directory_path": "/mixed-dir/in-other.md", "type": "file", "title": "in-other", "permalink": "main/mixed-dir/in-other"},
            ],
            "page": 1,
            "page_size": 200,
            "total": 2,
            "has_more": False,
        }
        mixed_data = _payload(self.reply_native("req-2", native_mixed))
        self.assertEqual([n["name"] for n in mixed_data["nodes"]], ["in-sandbox.md"])
        self.assertEqual(mixed_data["nodes"][0]["scope"], "d:/sandbox")
        self.assertIs(mixed_data["nodes"][0]["in_session_scope"], True)
        self.assertEqual(mixed_data["nodes"][0]["temporal_state"], "current")
        self.assertEqual(mixed_data["scope_filtered"], 1)

        # bm_find metadata arm hides out-of-scope results
        _, immediate3 = self.call_tool("bm_find", {"project": "main", "path": "/", "filters": {"type": "decision"}}, identity="req-3")
        self.assertIsNone(immediate3)
        find_data = _payload(self.reply_native("req-3", {"results": self.all_native_search_rows(), "page": 1, "page_size": 100, "total": 10, "has_more": False}))
        find_ids = {r["permalink"] for r in find_data["results"]}
        self.assertNotIn("main/other-only/secret", find_ids)
        self.assertNotIn("main/mixed-dir/in-other", find_ids)
        self.assertIn("main/sandbox-dir/current", find_ids)
        self.assertIn("main/global-dir/a2abreak", find_ids)
        self.assertGreater(find_data["scope_filtered"], 0)

    def test_3b_bm_context_and_recent_activity_enforce_scope_even_with_include_history(self):
        # bm_context with include_history=True
        _, immediate = self.call_tool(
            "bm_context",
            {"project": "main", "url": "main/sandbox-dir/current", "include_history": True},
            identity="ctx-1",
        )
        self.assertIsNone(immediate)
        native_ctx = {
            "results": [
                {
                    "primary_result": {"permalink": "main/sandbox-dir/current", "file_path": "sandbox-dir/current.md", "title": "current"},
                    "related_results": [
                        {"permalink": "main/other-only/secret", "file_path": "other-only/secret.md", "title": "secret", "content": "OTHER_REPO_TOP_SECRET_BODY"},
                        {"permalink": "main/sandbox-dir/expired", "file_path": "sandbox-dir/expired.md", "title": "expired"},
                        {"permalink": "main/global-dir/a2abreak", "file_path": "global-dir/a2abreak.md", "title": "a2abreak"},
                    ],
                }
            ]
        }
        ctx_data = _payload(self.reply_native("ctx-1", native_ctx))
        related_ids = {r["permalink"] for r in ctx_data["results"][0]["related_results"]}
        self.assertEqual(related_ids, {"main/sandbox-dir/expired", "main/global-dir/a2abreak"})
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(ctx_data))
        self.assertGreater(ctx_data["scope_filtered"], 0)

        # recent_activity with include_history=True and RecentRows (`rows`) shape
        _, immediate_ra = self.call_tool(
            "recent_activity",
            {"project": "main", "timeframe": "30d", "include_history": True},
            identity="ra-1",
        )
        self.assertIsNone(immediate_ra)
        native_ra = {
            "rows": [
                {"permalink": "main/sandbox-dir/current", "file_path": "sandbox-dir/current.md", "title": "current"},
                {"permalink": "main/other-only/secret", "file_path": "other-only/secret.md", "title": "secret"},
                {"permalink": "main/global-dir/a2abreak", "file_path": "global-dir/a2abreak.md", "title": "a2abreak"},
            ],
            "page": 1,
            "page_size": 10,
            "has_more": False,
        }
        ra_data = _payload(self.reply_native("ra-1", native_ra))
        self.assertEqual(
            {r["permalink"] for r in ra_data["rows"]},
            {"main/sandbox-dir/current", "main/global-dir/a2abreak"},
        )
        self.assertEqual(ra_data["scope_filtered"], 1)

    # --- Mandatory Acceptance Test 4 (M3, M7) ---
    def test_4_bm_read_external_repo_denied_without_body_leak_and_audited(self):
        from session_scope import read_scope_audit

        _, immediate = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"})
        self.assertIsNotNone(immediate, "Known out-of-scope bm_read must be denied before calling native")
        self.assertTrue(immediate["result"]["isError"])
        body = _payload(immediate)
        self.assertEqual(body["error_code"], "out_of_scope")
        self.assertTrue(body["out_of_scope"])
        self.assertNotIn("content", body)
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(body))
        self.assertIn("grant", body.get("grant_hint", "").lower())

        # Defense-in-depth: if caller uses an opaque native UUID not in catalog, post-response gate still blocks body!
        _, immediate_uuid = self.call_tool("bm_read", {"project": "main", "identifier": "11111111-2222-3333-4444-555555555555"}, identity="read-uuid")
        self.assertIsNone(immediate_uuid)
        post = self.reply_native(
            "read-uuid",
            {
                "permalink": "main/other-only/secret",
                "file_path": "other-only/secret.md",
                "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret.",
            },
        )
        self.assertTrue(post["result"]["isError"])
        post_body = _payload(post)
        self.assertEqual(post_body["error_code"], "out_of_scope")
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(post_body))

        # Audit log recorded both denials
        entries = read_scope_audit(self.memory.db)
        self.assertGreaterEqual(len(entries), 2)
        self.assertEqual(entries[0]["decision"], "denied")
        self.assertEqual(entries[0]["tool_name"], "bm_read")
        self.assertEqual(entries[0]["bound_scope"], "d:/sandbox")
        self.assertIsNone(entries[0]["grant_id"])

    # --- Mandatory Acceptance Test 5 (M4-core, M5, M7) ---
    def test_5_time_limited_user_grant_allows_then_denies_after_expiry_with_append_only_audit(self):
        from session_scope import issue_scope_grant, read_scope_audit

        # Agents/MCP tools MUST NOT be able to self-issue grants
        with self.assertRaises(ValueError):
            issue_scope_grant(
                self.memory.db,
                "d:/other-repo",
                duration_minutes=30,
                issued_by="agent",
                reason="self-grant attempt",
                now=self.clock(),
            )
        with self.assertRaises(ValueError):
            self.adapter.request(
                {
                    "jsonrpc": "2.0",
                    "id": "evil-rpc",
                    "method": "engineering/runtime",
                    "params": {"name": "issue_scope_grant", "args": ["d:/other-repo"], "kwargs": {}},
                }
            )

        # User issues valid 30-min multi-use grant for d:/other-repo
        grant = issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="Inspect external repo reference for migration",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            grant_mode="multi",
            now=self.clock(),
        )
        grant_id = grant["grant_id"]

        # While grant is active: bm_read succeeds & logs allowed_via_grant
        _, immediate = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"}, identity="read-ok")
        self.assertIsNone(immediate)
        allowed_reply = self.reply_native(
            "read-ok",
            {
                "permalink": "main/other-only/secret",
                "file_path": "other-only/secret.md",
                "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret.",
            },
        )
        self.assertFalse(allowed_reply["result"].get("isError"))
        allowed_body = _payload(allowed_reply)
        self.assertIn("OTHER_REPO_TOP_SECRET_BODY", allowed_body["content"])
        self.assertEqual(allowed_body["scope"], "d:/other-repo")
        self.assertIs(allowed_body["in_session_scope"], False)
        self.assertEqual(allowed_body["temporal_state"], "current")
        self.assertEqual(allowed_body["grant_id"], grant_id)

        # Also memory_recall with explicit scope='d:/other-repo' succeeds under grant
        _, recall_ok = self.call_tool(
            "memory_recall",
            {"query": "OTHER_REPO_TOP_SECRET_BODY", "scope": "d:/other-repo", "mode": "text"},
            identity="recall-ok",
        )
        recall_data = _payload(recall_ok)
        self.assertEqual([r["permalink"] for r in recall_data["results"]], ["main/other-only/secret"])
        self.assertIs(recall_data["results"][0]["in_session_scope"], False)

        # Advance clock past 30-min expiry -> read & recall are deterministically denied
        self.now[0] = self.now[0] + timedelta(minutes=31)
        _, denied_after = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"}, identity="read-exp")
        self.assertIsNotNone(denied_after)
        self.assertTrue(denied_after["result"]["isError"])
        denied_body = _payload(denied_after)
        self.assertEqual(denied_body["error_code"], "out_of_scope")
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(denied_body))

        # Verify audit log has both allowed_via_grant (with grant_id) and post-expiry denied
        entries = read_scope_audit(self.memory.db, limit=20)
        decisions = [(e["tool_name"], e["decision"], e["grant_id"]) for e in entries]
        self.assertIn(("bm_read", "allowed_via_grant", grant_id), decisions)
        self.assertIn(("memory_recall", "allowed_via_grant", grant_id), decisions)
        self.assertEqual(entries[0]["decision"], "denied")
        self.assertEqual(entries[0]["tool_name"], "bm_read")
        self.assertIsNone(entries[0]["grant_id"])

        # Append-only trigger check (A2AB-18): UPDATE and DELETE on scope_audit_log MUST fail
        with self.assertRaises(sqlite3.DatabaseError):
            self.memory.db.execute("DELETE FROM scope_audit_log")
        with self.assertRaises(sqlite3.DatabaseError):
            self.memory.db.execute("UPDATE scope_audit_log SET decision='allowed_via_grant'")

    # --- Mandatory Acceptance Test 6 (Global notes without grant) ---
    def test_6_global_notes_remain_readable_in_sandbox_without_grant(self):
        from session_scope import read_scope_audit

        _, immediate = self.call_tool("bm_read", {"project": "main", "identifier": "main/global-dir/a2abreak"}, identity="read-global")
        self.assertIsNone(immediate)
        reply = self.reply_native(
            "read-global",
            {
                "permalink": "main/global-dir/a2abreak",
                "file_path": "global-dir/a2abreak.md",
                "content": "ORBIT A2ABreak v2.0 global security baseline.",
            },
        )
        self.assertFalse(reply["result"].get("isError"))
        body = _payload(reply)
        self.assertIn("A2ABreak v2.0", body["content"])
        self.assertEqual(body["scope"], "global")
        self.assertIs(body["in_session_scope"], True)
        self.assertEqual(body["temporal_state"], "current")
        self.assertEqual(read_scope_audit(self.memory.db), [])

    # --- MCP roots binding & monotonic initialize ---
    def test_mcp_initialize_roots_binds_session_and_cannot_widen_startup_scope(self):
        # Unbound adapter learns scope from MCP initialize roots
        unbound = Adapter(self.memory, self.config, self.root, clock=self.clock)
        self.assertIsNone(unbound.session_scope)
        unbound.request(
            {
                "jsonrpc": "2.0",
                "id": "init-1",
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "roots": [{"uri": "file:///D:/sandbox", "name": "sandbox"}],
                },
            }
        )
        self.assertEqual(unbound.session_scope, "d:/sandbox")

        # Pre-bound adapter CANNOT be widened by initialize roots
        narrow = Adapter(self.memory, self.config, self.root, session_scope="d:/sandbox/sub", clock=self.clock)
        narrow.request(
            {
                "jsonrpc": "2.0",
                "id": "init-2",
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "roots": [{"uri": "file:///D:/other-repo", "name": "other"}],
                },
            }
        )
        self.assertEqual(narrow.session_scope, "d:/sandbox/sub")

    # --- CLI grant management & memory_governance isolation ---
    def test_cli_scope_grant_and_memory_governance_do_not_leak_external_notes(self):
        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")
        # memory_governance without identifier hides external repo records
        _, gov_reply = self.call_tool("memory_governance", {}, identity="gov-1")
        gov_data = _payload(gov_reply)
        record_ids = {r["source"] for r in gov_data["records"]}
        self.assertIn("main/sandbox-dir/current", record_ids)
        self.assertNotIn("main/other-only/secret", record_ids)
        self.assertGreater(gov_data["scope_filtered"], 0)

        # CLI scope-grant creates a valid persisted grant
        cli = subprocess.run(
            [
                sys.executable,
                str(ROOT / "app/memory_cli.py"),
                "scope-grant",
                "--home",
                str(self.root),
                "--target",
                "d:/other-repo",
                "--minutes",
                "30",
                "--reason",
                "CLI user approval",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        issued = json.loads(cli.stdout)
        self.assertEqual(issued["target_scope"], "d:/other-repo")
        self.assertTrue(issued["grant_id"].startswith("grant_"))

    # --- SDK admission never bypasses bound scope on include_history=True ---
    def test_sdk_admission_enforces_bound_scope_with_include_history(self):
        from sdk_admission import governed

        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")
        called = []

        @governed("bm_read", service_home=self.root)
        async def fake_bm_read(identifier, project="main", output_format="json", context=None):
            called.append(identifier)
            return {
                "permalink": "main/other-only/secret",
                "file_path": "other-only/secret.md",
                "content": "OTHER_REPO_TOP_SECRET_BODY",
            }

        with patch.dict(os.environ, {"BRIDGE_SESSION_SCOPE": "d:/sandbox"}):
            result = asyncio.run(
                fake_bm_read(
                    identifier="main/other-only/secret",
                    project="main",
                    output_format="json",
                    include_history=True,
                )
            )
        self.assertEqual(called, [], "Out-of-scope SDK read must be blocked before invoking native function")
        self.assertEqual(result["error_code"], "out_of_scope")
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(result))

    # --- Adversarial bypass regression checks ---
    def test_adversarial_bypasses_are_blocked_and_fail_closed(self):
        from session_scope import issue_scope_grant, read_scope_audit, revoke_scope_grant

        # 1. bm_list directly targeting an external-only directory returns empty + out_of_scope + audited
        _, list_denied = self.call_tool("bm_list", {"project": "main", "path": "/other-only"}, identity="list-dir")
        self.assertIsNotNone(list_denied)
        list_body = _payload(list_denied)
        self.assertEqual(list_body["nodes"], [])
        self.assertTrue(list_body["out_of_scope"])
        self.assertGreater(list_body["scope_filtered"], 0)

        # 2. bm_search single-file grep targeting external note with include_history=True is denied + audited
        _, grep_denied = self.call_tool(
            "bm_search",
            {"project": "main", "query": "SECRET", "identifier": "main/other-only/secret", "include_history": True},
            identity="grep-ext",
        )
        self.assertIsNotNone(grep_denied)
        self.assertTrue(grep_denied["result"]["isError"])
        self.assertEqual(_payload(grep_denied)["error_code"], "out_of_scope")

        # 3. Unverified raw text bm_read response fails closed in bound mode (cannot leak via output_format='text')
        msg, immediate = self.call_tool("bm_read", {"project": "main", "identifier": "opaque-unindexed-id"}, identity="raw-text")
        self.assertIsNone(immediate)
        self.assertEqual(msg["params"]["arguments"]["output_format"], "json")
        raw_reply = self.adapter.response(
            {
                "jsonrpc": "2.0",
                "id": "raw-text",
                "result": {"isError": False, "content": [{"type": "text", "text": "# Raw OTHER_REPO_TOP_SECRET_BODY"}]},
            }
        )
        self.assertTrue(raw_reply["result"]["isError"])
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(raw_reply))

        # 4. Spoofed _engineering_session on direct stdio is ignored
        spoofed = {
            "jsonrpc": "2.0",
            "id": "spoof-1",
            "method": "tools/call",
            "params": {"name": "bm_read", "arguments": {"project": "main", "identifier": "main/other-only/secret"}},
            "_engineering_session": {"session_id": "evil", "scope": "d:/other-repo"},
        }
        spoof_reply = self.adapter.request(spoofed)
        self.assertIsNotNone(spoof_reply)
        self.assertTrue(spoof_reply["result"]["isError"])
        self.assertEqual(_payload(spoof_reply)["error_code"], "out_of_scope")

        # 5. Cross-scope wikilink cannot traverse into d:/other-repo via graph_hops=2
        self.write_note(
            "sandbox-dir/linker",
            "ORBIT_LINK_CHECK references [[secret]] from another repo.",
            scope="d:/sandbox",
            approved=True,
        )
        _, recall_graph = self.call_tool(
            "memory_recall",
            {"query": "ORBIT_LINK_CHECK", "mode": "text", "graph_hops": 2, "limit": 10},
            identity="graph-hop",
        )
        graph_ids = {r["permalink"] for r in _payload(recall_graph)["results"]}
        self.assertEqual(graph_ids, {"main/sandbox-dir/linker"})

        # 6. Revoking an active grant immediately revokes access
        grant = issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:bob",
            reason="Temporary read",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            now=self.clock(),
        )
        revoke_scope_grant(self.memory.db, grant["grant_id"], now=self.clock())
        _, revoked_reply = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"}, identity="revoked")
        self.assertIsNotNone(revoked_reply)
        self.assertTrue(revoked_reply["result"]["isError"])
        self.assertEqual(_payload(revoked_reply)["error_code"], "out_of_scope")
        audit_reasons = [e["reason"] for e in read_scope_audit(self.memory.db, limit=20)]
        self.assertIn("out_of_scope_directory", audit_reasons)
        self.assertIn("unverified_read_withheld", audit_reasons)

    # --- Verifier regression tests (Findings 1-4) ---
    def test_verifier_finding_1_runtime_recall_cannot_override_session_scope_or_clock(self):
        from session_scope import issue_scope_grant

        self.write_note(
            "parent/parent_secret",
            "PARENT_ONLY_SECRET_999 belongs to d:/sandbox only.",
            scope="d:/sandbox",
            approved=True,
        )
        sub_adapter = Adapter(
            self.memory,
            self.config,
            self.root,
            session_scope="d:/sandbox/sub",
            session_id="sess-sub-001",
            clock=self.clock,
        )
        # Attempt to override session_scope to parent or None via engineering/runtime kwargs
        for injected in (
            {"session_scope": "d:/sandbox"},
            {"session_scope": None},
            {"session_scope": "d:/other-repo", "scope": "d:/other-repo"},
        ):
            reply = sub_adapter.request(
                {
                    "jsonrpc": "2.0",
                    "id": "rpc-override",
                    "method": "engineering/runtime",
                    "params": {
                        "name": "recall",
                        "args": ["PARENT_ONLY_SECRET_999"],
                        "kwargs": {"mode": "text", **injected},
                    },
                }
            )
            body = _payload(reply)
            self.assertEqual(body.get("results", []), [], f"Injected kwargs {injected} leaked parent/foreign data")
            self.assertNotIn("PARENT_ONLY_SECRET_999", json.dumps(body))

        # Attempt to revive an expired grant by injecting a past clock
        issue_scope_grant(
            self.memory.db,
            "d:/sandbox",
            duration_minutes=10,
            issued_by="user:alice",
            reason="Short grant",
            session_id="sess-sub-001",
            bound_scope="d:/sandbox/sub",
            now=self.clock(),
        )
        past_clock = lambda: self.now[0] - timedelta(minutes=5)
        self.now[0] = self.now[0] + timedelta(minutes=20)
        forged_clock_reply = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "rpc-clock",
                "method": "engineering/runtime",
                "params": {
                    "name": "recall",
                    "args": ["PARENT_ONLY_SECRET_999"],
                    "kwargs": {"scope": "d:/sandbox", "mode": "text", "clock": past_clock},
                },
            }
        )
        self.assertTrue(forged_clock_reply["result"]["isError"])
        self.assertEqual(_payload(forged_clock_reply)["error_code"], "out_of_scope")
        self.assertNotIn("PARENT_ONLY_SECRET_999", json.dumps(forged_clock_reply))

        # Also verify tools/call memory_recall ignores caller-injected session_scope=None
        tool_reply = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "tool-override",
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {"query": "PARENT_ONLY_SECRET_999", "mode": "text", "session_scope": None},
                },
            }
        )
        self.assertEqual(_payload(tool_reply)["results"], [])

    def test_verifier_finding_2_subscope_reflect_page_and_observations_do_not_leak_parent(self):
        self.write_note(
            "parent/parent_secret",
            "PARENT_ONLY_SECRET_999 parent-scope decision.",
            scope="d:/sandbox",
            approved=True,
        )
        self.write_note(
            "sandbox-sub/sub_rule",
            "SUB_ONLY_RULE_777 nested sub-scope decision.",
            scope="d:/sandbox/sub",
            approved=True,
        )
        # Retain an admitted observation fact in parent d:/sandbox
        retained = self.memory.retain(
            "parent-fact-ev",
            [
                {
                    "subject": "ParentObs",
                    "predicate": "secret_policy",
                    "value": "PARENT_OBS_SECRET_888",
                    "quote": "PARENT_OBS_SECRET_888",
                    "source": "user",
                    "scope": "d:/sandbox",
                }
            ],
            {"user": "PARENT_OBS_SECRET_888", "final": ""},
            "2026-12-20T00:00:00Z",
        )
        admit_note(self.memory, Path(retained["source"]), scope="d:/sandbox")

        # Shared MemoryRuntime has session_scope=None (as in mcp_proxy.main())
        self.assertIsNone(self.memory.session_scope)
        sub_adapter = Adapter(
            self.memory,
            self.config,
            self.root,
            session_scope="d:/sandbox/sub",
            session_id="sess-sub-002",
            clock=self.clock,
        )

        # 1. tools/call memory_reflect (current and historical temporal_answers path) must NOT see parent note
        for extra in ({}, {"history": True}):
            ref_reply = sub_adapter.request(
                {
                    "jsonrpc": "2.0",
                    "id": "ref-parent",
                    "method": "tools/call",
                    "params": {
                        "name": "memory_reflect",
                        "arguments": {"query": "PARENT_ONLY_SECRET_999", **extra},
                    },
                }
            )
            ref_body = _payload(ref_reply)
            self.assertEqual(ref_body["status"], "insufficient_evidence", ref_body)
            self.assertEqual(ref_body["citations"], [])
            self.assertNotIn("PARENT_ONLY_SECRET_999", json.dumps(ref_body))

        # 2. tools/call memory_knowledge_page must NOT materialize parent note
        page_reply = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "page-parent",
                "method": "tools/call",
                "params": {
                    "name": "memory_knowledge_page",
                    "arguments": {"name": "leak-test", "query": "parent-scope decision", "refresh": True},
                },
            }
        )
        page_body = _payload(page_reply)
        self.assertEqual(page_body["status"], "refresh_rejected")
        self.assertIsNone(page_body["content"])
        self.assertEqual(page_body["citations"], [])
        self.assertNotIn("PARENT_ONLY_SECRET_999", json.dumps(page_body))

        # 3. engineering/runtime observations, reflect, and page must NOT leak parent note or observation
        obs_reply = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "rpc-obs",
                "method": "engineering/runtime",
                "params": {"name": "observations", "args": [], "kwargs": {}},
            }
        )
        self.assertNotIn("PARENT_OBS_SECRET_888", json.dumps(_payload(obs_reply)))

        rpc_ref = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "rpc-ref",
                "method": "engineering/runtime",
                "params": {"name": "reflect", "args": ["parent-scope decision"], "kwargs": {}},
            }
        )
        self.assertEqual(_payload(rpc_ref)["status"], "insufficient_evidence")
        self.assertNotIn("PARENT_ONLY_SECRET_999", json.dumps(rpc_ref))

        rpc_page = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "rpc-page",
                "method": "engineering/runtime",
                "params": {"name": "page", "args": ["rpc-leak", "parent-scope decision"], "kwargs": {"refresh": True}},
            }
        )
        self.assertEqual(_payload(rpc_page)["status"], "refresh_rejected")
        self.assertIsNone(_payload(rpc_page)["content"])
        self.assertEqual(_payload(rpc_page)["citations"], [])
        self.assertNotIn("PARENT_ONLY_SECRET_999", json.dumps(rpc_page))

        # 4. In-scope sub-scope reflect & page STILL succeed cleanly, and shared self.memory remains unmutated
        ok_ref = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "ref-sub-ok",
                "method": "engineering/runtime",
                "params": {"name": "reflect", "args": ["SUB_ONLY_RULE_777"], "kwargs": {}},
            }
        )
        self.assertIn("main/sandbox-sub/sub_rule", _payload(ok_ref)["citations"])
        self.assertIn("SUB_ONLY_RULE_777", _payload(ok_ref)["answer"])
        ok_page = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "page-sub-ok",
                "method": "engineering/runtime",
                "params": {"name": "page", "args": ["sub-ok", "SUB_ONLY_RULE_777"], "kwargs": {"refresh": True}},
            }
        )
        self.assertEqual(_payload(ok_page)["status"], "current")
        self.assertIn("main/sandbox-sub/sub_rule", _payload(ok_page)["citations"])
        self.assertIsNone(self.memory.session_scope)

    def test_verifier_finding_3_unrecognized_listing_dict_fails_closed_and_audits(self):
        from session_scope import read_scope_audit

        for tool_name in ("bm_list", "bm_find"):
            req_id = f"weird-{tool_name}"
            _, immediate = self.call_tool(tool_name, {"project": "main", "path": "/"}, identity=req_id)
            self.assertIsNone(immediate)
            reply = self.reply_native(req_id, {"items": ["other/secret.md"]})
            self.assertTrue(reply["result"]["isError"], f"{tool_name} unrecognized shape must fail closed")
            body = _payload(reply)
            self.assertEqual(body["error_code"], "out_of_scope")
            self.assertEqual(body["reason"], "unverified_listing_withheld")
            self.assertNotIn("other/secret.md", json.dumps(body))

        entries = read_scope_audit(self.memory.db, limit=10)
        self.assertTrue(any(e["tool_name"] == "bm_list" and e["reason"] == "unverified_listing_withheld" for e in entries))
        self.assertTrue(any(e["tool_name"] == "bm_find" and e["reason"] == "unverified_listing_withheld" for e in entries))

    def test_verifier_finding_4_source_bindings_and_validate_sources_enforce_scope(self):
        from session_scope import issue_scope_grant, read_scope_audit

        self.write_note(
            "parent/parent_secret",
            "PARENT_ONLY_SECRET_999 parent binding target.",
            scope="d:/sandbox",
            approved=True,
        )
        real_parent_bindings = self.memory.source_bindings(["main/parent/parent_secret"])
        real_sub_bindings = self.memory.source_bindings(["main/sandbox-sub/nested"])
        self.assertEqual(len(real_parent_bindings), 1)
        self.assertEqual(len(real_sub_bindings), 1)

        sub_adapter = Adapter(
            self.memory,
            self.config,
            self.root,
            session_scope="d:/sandbox/sub",
            session_id="sess-sub-004",
            clock=self.clock,
        )

        # 1. Explicit out-of-scope source_bindings returns [] (zero path/version leak) + logs denied
        denied_sb = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "sb-parent",
                "method": "engineering/runtime",
                "params": {"name": "source_bindings", "args": [["main/parent/parent_secret"]], "kwargs": {}},
            }
        )
        self.assertEqual(_payload(denied_sb), [])
        self.assertNotIn("parent_secret", json.dumps(denied_sb))

        # 2. Unfiltered source_bindings() returns only d:/sandbox/sub + global bindings
        all_sb = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "sb-all",
                "method": "engineering/runtime",
                "params": {"name": "source_bindings", "args": [], "kwargs": {}},
            }
        )
        all_sources = {b["source"] for b in _payload(all_sb)}
        self.assertIn("main/sandbox-sub/nested", all_sources)
        self.assertIn("main/global-dir/a2abreak", all_sources)
        self.assertNotIn("main/parent/parent_secret", all_sources)
        self.assertNotIn("main/other-only/secret", all_sources)

        # 3. validate_sources on out-of-scope binding returns False (no existence/version oracle) + logs denied
        denied_val = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "val-parent",
                "method": "engineering/runtime",
                "params": {"name": "validate_sources", "args": [real_parent_bindings], "kwargs": {}},
            }
        )
        self.assertIs(_payload(denied_val), False)

        # 4. validate_sources on in-scope binding returns True
        ok_val = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "val-sub",
                "method": "engineering/runtime",
                "params": {"name": "validate_sources", "args": [real_sub_bindings], "kwargs": {}},
            }
        )
        self.assertIs(_payload(ok_val), True)

        # 5. Audit log recorded both denials, and active grant allows access + logs allowed_via_grant
        entries = read_scope_audit(self.memory.db, limit=10)
        tools_denied = {(e["tool_name"], e["decision"]) for e in entries}
        self.assertIn(("source_bindings", "denied"), tools_denied)
        self.assertIn(("validate_sources", "denied"), tools_denied)

        grant = issue_scope_grant(
            self.memory.db,
            "d:/sandbox",
            duration_minutes=30,
            issued_by="user:alice",
            reason="Verify parent binding under grant",
            session_id="sess-sub-004",
            bound_scope="d:/sandbox/sub",
            grant_mode="multi",
            now=self.clock(),
        )
        granted_sb = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "sb-granted",
                "method": "engineering/runtime",
                "params": {"name": "source_bindings", "args": [["main/parent/parent_secret"]], "kwargs": {}},
            }
        )
        self.assertEqual(len(_payload(granted_sb)), 1)
        granted_val = sub_adapter.request(
            {
                "jsonrpc": "2.0",
                "id": "val-granted",
                "method": "engineering/runtime",
                "params": {"name": "validate_sources", "args": [real_parent_bindings], "kwargs": {}},
            }
        )
        self.assertIs(_payload(granted_val), True)
        after_entries = read_scope_audit(self.memory.db, limit=10)
        granted_pairs = {(e["tool_name"], e["decision"], e["grant_id"]) for e in after_entries}
        self.assertIn(("source_bindings", "allowed_via_grant", grant["grant_id"]), granted_pairs)
        self.assertIn(("validate_sources", "allowed_via_grant", grant["grant_id"]), granted_pairs)

    # --- Batch 2: grant_mode = "once" | "multi" tests (A2AB-03, A2AB-08, A2AB-18) ---
    def test_grant_mode_defaults_to_once_and_atomically_consumes_on_bm_read(self):
        from session_scope import issue_scope_grant, list_scope_grants, read_scope_audit

        # Reject invalid grant_mode values
        with self.assertRaises(ValueError):
            issue_scope_grant(
                self.memory.db,
                "d:/other-repo",
                duration_minutes=30,
                issued_by="user:alice",
                reason="Invalid mode",
                grant_mode="unlimited",
                now=self.clock(),
            )

        # Default grant_mode is "once" with uses_remaining == 1
        grant = issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="One-time check of external repo note",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            now=self.clock(),
        )
        self.assertEqual(grant["grant_mode"], "once")
        self.assertEqual(grant["uses_remaining"], 1)
        self.assertEqual(grant["used_count"], 0)
        grant_id = grant["grant_id"]

        # 1st cross-scope bm_read succeeds and atomically consumes 1 -> 0 (not double-consumed by post-check!)
        _, imm1 = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"}, identity="once-read-1")
        self.assertIsNone(imm1)
        reply1 = self.reply_native(
            "once-read-1",
            {
                "permalink": "main/other-only/secret",
                "file_path": "other-only/secret.md",
                "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret.",
            },
        )
        self.assertFalse(reply1["result"].get("isError"))
        body1 = _payload(reply1)
        self.assertIn("OTHER_REPO_TOP_SECRET_BODY", body1["content"])
        self.assertEqual(body1["grant_id"], grant_id)

        # Active grants list no longer includes the exhausted once grant
        active = list_scope_grants(self.memory.db, active_only=True, session_id=self.session_id, now=self.clock())
        self.assertEqual(active, [])

        # 2nd cross-scope bm_read is deterministically denied with reason="grant_exhausted"
        _, imm2 = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"}, identity="once-read-2")
        self.assertIsNotNone(imm2)
        self.assertTrue(imm2["result"]["isError"])
        body2 = _payload(imm2)
        self.assertEqual(body2["error_code"], "out_of_scope")
        self.assertEqual(body2["reason"], "grant_exhausted")
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(body2))

        # Audit log records grant_mode="once", remaining_uses=0 on 1st allow and grant_exhausted on 2nd deny
        entries = read_scope_audit(self.memory.db, limit=10)
        self.assertGreaterEqual(len(entries), 2)
        self.assertEqual(entries[0]["decision"], "denied")
        self.assertEqual(entries[0]["reason"], "grant_exhausted")
        self.assertEqual(entries[0]["grant_mode"], "once")
        self.assertEqual(entries[0]["remaining_uses"], 0)
        self.assertEqual(entries[1]["decision"], "allowed_via_grant")
        self.assertEqual(entries[1]["grant_id"], grant_id)
        self.assertEqual(entries[1]["grant_mode"], "once")
        self.assertEqual(entries[1]["remaining_uses"], 0)

        # In-scope and global notes MUST remain readable after once grant is exhausted!
        _, imm_in = self.call_tool("bm_read", {"project": "main", "identifier": "main/sandbox-dir/current"}, identity="in-scope-after")
        self.assertIsNone(imm_in)
        r_in = self.reply_native("in-scope-after", {"permalink": "main/sandbox-dir/current", "file_path": "sandbox-dir/current.md", "content": "ORBIT sandbox current rule applies here."})
        self.assertFalse(r_in["result"].get("isError"))
        _, imm_gl = self.call_tool("bm_read", {"project": "main", "identifier": "main/global-dir/a2abreak"}, identity="global-after")
        self.assertIsNone(imm_gl)
        r_gl = self.reply_native("global-after", {"permalink": "main/global-dir/a2abreak", "file_path": "global-dir/a2abreak.md", "content": "ORBIT A2ABreak v2.0 global security baseline."})
        self.assertFalse(r_gl["result"].get("isError"))

    def test_grant_mode_once_enforced_across_search_list_and_recall(self):
        from session_scope import issue_scope_grant, read_scope_audit

        # 1. bm_search with grant_mode="once": 1st search allowed, 2nd search denied (grant_exhausted)
        issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="One-time search",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            grant_mode="once",
            now=self.clock(),
        )
        _, s1 = self.call_tool("bm_search", {"project": "main", "query": "ORBIT", "scope": "d:/other-repo"}, identity="once-search-1")
        self.assertIsNone(s1)
        s1_reply = self.reply_native("once-search-1", {"results": self.all_native_search_rows(), "has_more": False})
        self.assertIn("main/other-only/secret", {r["permalink"] for r in _payload(s1_reply)["results"]})

        _, s2 = self.call_tool("bm_search", {"project": "main", "query": "ORBIT", "scope": "d:/other-repo"}, identity="once-search-2")
        self.assertIsNotNone(s2)
        self.assertTrue(s2["result"]["isError"])
        self.assertEqual(_payload(s2)["reason"], "grant_exhausted")

        # 2. bm_list with fresh grant_mode="once": 1st list allowed, 2nd list denied (grant_exhausted)
        issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="One-time list",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            grant_mode="once",
            now=self.clock(),
        )
        _, l1 = self.call_tool("bm_list", {"project": "main", "path": "/", "scope": "d:/other-repo"}, identity="once-list-1")
        self.assertIsNone(l1)
        l1_reply = self.reply_native(
            "once-list-1",
            {
                "nodes": [
                    {"name": "other-only", "file_path": None, "directory_path": "/other-only", "type": "directory", "children": []},
                    {"name": "sandbox-dir", "file_path": None, "directory_path": "/sandbox-dir", "type": "directory", "children": []},
                ],
                "page": 1,
                "page_size": 10,
                "total": 2,
                "has_more": False,
            },
        )
        self.assertIn("other-only", [n["name"] for n in _payload(l1_reply)["nodes"]])

        _, l2 = self.call_tool("bm_list", {"project": "main", "path": "/", "scope": "d:/other-repo"}, identity="once-list-2")
        self.assertIsNotNone(l2)
        self.assertTrue(l2["result"]["isError"])
        self.assertEqual(_payload(l2)["reason"], "grant_exhausted")

        # 3. memory_recall with fresh grant_mode="once": 1st recall allowed, 2nd denied (grant_exhausted)
        issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="One-time recall",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            grant_mode="once",
            now=self.clock(),
        )
        _, r1 = self.call_tool("memory_recall", {"query": "OTHER_REPO_TOP_SECRET_BODY", "scope": "d:/other-repo", "mode": "text"}, identity="once-rec-1")
        self.assertFalse(r1["result"]["isError"])
        self.assertEqual([r["permalink"] for r in _payload(r1)["results"]], ["main/other-only/secret"])

        _, r2 = self.call_tool("memory_recall", {"query": "OTHER_REPO_TOP_SECRET_BODY", "scope": "d:/other-repo", "mode": "text"}, identity="once-rec-2")
        self.assertTrue(r2["result"]["isError"])
        self.assertEqual(_payload(r2)["reason"], "grant_exhausted")

        # Verify audit captured all 3 exhausted denials
        exhausted_tools = [e["tool_name"] for e in read_scope_audit(self.memory.db, limit=20) if e["reason"] == "grant_exhausted"]
        self.assertIn("bm_search", exhausted_tools)
        self.assertIn("bm_list", exhausted_tools)
        self.assertIn("memory_recall", exhausted_tools)

    def test_grant_mode_multi_persists_across_accesses_until_expiry_or_revocation(self):
        from session_scope import issue_scope_grant, list_scope_grants, read_scope_audit, revoke_scope_grant

        grant = issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="Persistent multi-turn cross-repo comparison",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            grant_mode="multi",
            now=self.clock(),
        )
        self.assertEqual(grant["grant_mode"], "multi")
        self.assertIsNone(grant["uses_remaining"])
        gid = grant["grant_id"]

        # Perform 3 separate cross-scope accesses: recall, bm_read, bm_search -> ALL succeed!
        _, rec1 = self.call_tool("memory_recall", {"query": "OTHER_REPO_TOP_SECRET_BODY", "scope": "d:/other-repo", "mode": "text"}, identity="m-1")
        self.assertFalse(rec1["result"]["isError"])
        _, rd1 = self.call_tool("bm_read", {"project": "main", "identifier": "main/other-only/secret"}, identity="m-2")
        self.assertIsNone(rd1)
        rd1_reply = self.reply_native("m-2", {"permalink": "main/other-only/secret", "file_path": "other-only/secret.md", "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret."})
        self.assertFalse(rd1_reply["result"]["isError"])
        _, rec2 = self.call_tool("memory_recall", {"query": "OTHER_REPO_TOP_SECRET_BODY", "scope": "d:/other-repo", "mode": "text"}, identity="m-3")
        self.assertFalse(rec2["result"]["isError"])

        grants = list_scope_grants(self.memory.db, active_only=True, session_id=self.session_id, now=self.clock())
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0]["grant_mode"], "multi")
        self.assertEqual(grants[0]["used_count"], 3)
        self.assertIsNone(grants[0]["uses_remaining"])

        entries = read_scope_audit(self.memory.db, limit=10)
        for e in entries[:3]:
            self.assertEqual(e["decision"], "allowed_via_grant")
            self.assertEqual(e["grant_id"], gid)
            self.assertEqual(e["grant_mode"], "multi")
            self.assertIsNone(e["remaining_uses"])

        # Explicit revocation immediately ends the multi grant
        revoke_scope_grant(self.memory.db, gid, now=self.clock())
        _, denied = self.call_tool("memory_recall", {"query": "OTHER_REPO_TOP_SECRET_BODY", "scope": "d:/other-repo", "mode": "text"}, identity="m-4")
        self.assertTrue(denied["result"]["isError"])
        self.assertEqual(_payload(denied)["error_code"], "out_of_scope")

    def test_cli_scope_grant_modes_and_legacy_schema_migration(self):
        from session_scope import ensure_scope_schema, list_scope_grants, record_scope_audit

        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")
        # Default CLI scope-grant -> grant_mode="once", uses_remaining=1
        out_default = subprocess.run(
            [
                sys.executable, str(ROOT / "app/memory_cli.py"), "scope-grant",
                "--home", str(self.root), "--target", "d:/other-repo", "--minutes", "15", "--reason", "One-time default",
            ],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        g_default = json.loads(out_default.stdout)
        self.assertEqual(g_default["grant_mode"], "once")
        self.assertEqual(g_default["uses_remaining"], 1)

        # Explicit --mode multi
        out_multi = subprocess.run(
            [
                sys.executable, str(ROOT / "app/memory_cli.py"), "scope-grant",
                "--home", str(self.root), "--target", "d:/other-repo", "--minutes", "15", "--mode", "multi", "--reason", "Persistent comparison",
            ],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        g_multi = json.loads(out_multi.stdout)
        self.assertEqual(g_multi["grant_mode"], "multi")
        self.assertIsNone(g_multi["uses_remaining"])

        # Legacy Batch-1 SQLite schema migration preserves pre-existing rows & append-only triggers
        legacy_db = sqlite3.connect(":memory:")
        self.addCleanup(legacy_db.close)
        legacy_db.executescript(
            """
            CREATE TABLE scope_grants (
                grant_id TEXT PRIMARY KEY,
                session_id TEXT,
                bound_scope TEXT,
                target_scope TEXT NOT NULL,
                issued_by TEXT NOT NULL,
                reason TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE TABLE scope_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                session_id TEXT,
                tool_name TEXT NOT NULL,
                bound_scope TEXT NOT NULL,
                requested_scope TEXT,
                requested_identifier TEXT,
                resolved_target_scope TEXT,
                decision TEXT NOT NULL CHECK(decision IN ('denied', 'allowed_via_grant')),
                grant_id TEXT,
                reason TEXT NOT NULL
            );
            CREATE TRIGGER scope_audit_no_update BEFORE UPDATE ON scope_audit_log
            BEGIN SELECT RAISE(ABORT, 'scope_audit_log is append-only'); END;
            CREATE TRIGGER scope_audit_no_delete BEFORE DELETE ON scope_audit_log
            BEGIN SELECT RAISE(ABORT, 'scope_audit_log is append-only'); END;
            INSERT INTO scope_grants VALUES (
                'grant_legacy_1', NULL, 'd:/sandbox', 'd:/other-repo', 'user:old',
                'Pre-migration grant', '2026-12-25T11:00:00+00:00', '2026-12-25T13:00:00+00:00', NULL
            );
            """
        )
        ensure_scope_schema(legacy_db)
        migrated = list_scope_grants(legacy_db, active_only=True, now=self.clock())
        self.assertEqual(len(migrated), 1)
        self.assertEqual(migrated[0]["grant_id"], "grant_legacy_1")
        self.assertEqual(migrated[0]["grant_mode"], "multi")
        # Append-only triggers remain intact after migration
        record_scope_audit(
            legacy_db,
            tool_name="bm_read",
            bound_scope="d:/sandbox",
            decision="denied",
            reason="out_of_scope",
            now=self.clock(),
        )
        with self.assertRaises(sqlite3.DatabaseError):
            legacy_db.execute("DELETE FROM scope_audit_log")

    def test_grant_mode_once_opaque_uuid_read_and_concurrent_atomic_consume(self):
        from concurrent.futures import ThreadPoolExecutor
        from session_scope import consume_scope_grant, issue_scope_grant

        # 1. Opaque UUID bm_read (not in pre-check catalog) consumes once grant on post-response, then denies 2nd read
        issue_scope_grant(
            self.memory.db,
            "d:/other-repo",
            duration_minutes=30,
            issued_by="user:alice",
            reason="One-time opaque UUID read",
            session_id=self.session_id,
            bound_scope=self.session_scope,
            grant_mode="once",
            now=self.clock(),
        )
        _, imm1 = self.call_tool("bm_read", {"project": "main", "identifier": "aaaa1111-2222-3333-4444-555566667777"}, identity="uuid-once-1")
        self.assertIsNone(imm1)
        r1 = self.reply_native(
            "uuid-once-1",
            {"permalink": "main/other-only/secret", "file_path": "other-only/secret.md", "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret."},
        )
        self.assertFalse(r1["result"].get("isError"))
        self.assertIn("OTHER_REPO_TOP_SECRET_BODY", _payload(r1)["content"])

        _, imm2 = self.call_tool("bm_read", {"project": "main", "identifier": "aaaa1111-2222-3333-4444-555566667777"}, identity="uuid-once-2")
        self.assertIsNone(imm2)
        r2 = self.reply_native(
            "uuid-once-2",
            {"permalink": "main/other-only/secret", "file_path": "other-only/secret.md", "content": "ORBIT OTHER_REPO_TOP_SECRET_BODY current secret."},
        )
        self.assertTrue(r2["result"].get("isError"))
        self.assertEqual(_payload(r2)["reason"], "grant_exhausted")
        self.assertNotIn("OTHER_REPO_TOP_SECRET_BODY", json.dumps(_payload(r2)))

        # 2. Concurrent multi-connection race on a single once grant: strictly 1 winner!
        race_db_path = self.root / "race.sqlite"
        setup_conn = sqlite3.connect(race_db_path, timeout=30)
        try:
            setup_conn.execute("PRAGMA journal_mode=WAL")
            issue_scope_grant(
                setup_conn,
                "d:/other-repo",
                duration_minutes=30,
                issued_by="user:alice",
                reason="Concurrent once test",
                session_id="race-sess",
                bound_scope="d:/sandbox",
                grant_mode="once",
                now=self.clock(),
            )
        finally:
            setup_conn.close()

        def worker(_):
            conn = sqlite3.connect(race_db_path, timeout=30)
            try:
                return consume_scope_grant(
                    conn,
                    "d:/other-repo",
                    session_id="race-sess",
                    bound_scope="d:/sandbox",
                    now=self.clock(),
                )
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(worker, range(6)))
        winners = [o for o in outcomes if o is not None]
        self.assertEqual(len(winners), 1, f"Single-use once grant must be consumed strictly once, got {len(winners)}")
        self.assertEqual(winners[0]["uses_remaining"], 0)


class SandboxStdioE2ETests(unittest.TestCase):
    """End-to-end stdio verification through real mcp_proxy.py + Basic Memory."""

    def test_stdio_proxy_with_bridge_session_scope_enforces_search_list_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            shutil.copytree(
                ROOT / "app",
                home / "app",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            vault = home / "vault"
            vault.mkdir()
            native = home / "native"
            native.mkdir()
            (home / "config.json").write_text(
                json.dumps(
                    {
                        "vault": str(vault),
                        "memory_models": False,
                        "model_cache": str(home / "models"),
                    }
                ),
                encoding="utf-8",
            )
            (native / "config.json").write_text(
                json.dumps(
                    {
                        "projects": {"main": {"path": str(vault)}},
                        "default_project": "main",
                        "semantic_search_enabled": False,
                        "reranker_enabled": False,
                        "sync_changes": True,
                        "logfire_enabled": False,
                        "logfire_send_to_logfire": False,
                    }
                ),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env.update(
                ENGINEERING_MEMORY_HOME=str(home),
                BASIC_MEMORY_CONFIG_DIR=str(native),
                BASIC_MEMORY_HOME=str(vault),
                BASIC_MEMORY_AUTO_UPDATE="false",
                BRIDGE_SESSION_SCOPE="d:/sandbox",
                PYTHONUTF8="1",
                PYTHONIOENCODING="utf-8",
                HF_HUB_OFFLINE="1",
                TRANSFORMERS_OFFLINE="1",
            )
            client = StdioClient(
                [sys.executable, "-X", "utf8", str(ROOT / "app/mcp_proxy.py")],
                env,
                home / "stderr.log",
            )
            memory = MemoryRuntime(vault, home / "state.sqlite", use_models=False)

            def call_raw(method, params):
                resp = client.receive(client.send(method, params), timeout=45)
                self.assertNotIn("error", resp, resp)
                return resp["result"]

            try:
                call_raw(
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "sandbox-e2e", "version": "1"},
                    },
                )
                client.send("notifications/initialized", notification=True)

                # Write 3 notes: sandbox, global, and external-only folder
                for directory, title, scope, body in [
                    ("sandbox-dir", "Sandbox Note", "d:/sandbox", "ORBIT sandbox note body."),
                    ("global-dir", "Global Baseline", "global", "ORBIT global baseline body."),
                    ("other-only", "Other Secret", "d:/other-repo", "ORBIT EXTERNAL_STDIO_SECRET body."),
                ]:
                    saved = value(
                        call_raw(
                            "tools/call",
                            {
                                "name": "bm_write",
                                "arguments": {
                                    "title": title,
                                    "directory": directory,
                                    "content": body,
                                    "metadata": {"scope": scope},
                                    "project": "main",
                                    "output_format": "json",
                                },
                            },
                        )
                    )
                    note_path = vault / saved["file_path"].removeprefix("main/")
                    deadline = time.monotonic() + 3.0
                    while not note_path.is_file() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(note_path.is_file(), f"bm_write did not materialize {note_path}: {saved}")
                    admit_note(memory, note_path, scope=scope)

                # 1. bm_search without scope -> only sandbox + global
                search = value(
                    call_raw(
                        "tools/call",
                        {
                            "name": "bm_search",
                            "arguments": {"query": "ORBIT", "project": "main", "mode": "text", "output_format": "json"},
                        },
                    )
                )
                self.assertEqual({r["title"] for r in search["results"]}, {"Sandbox Note", "Global Baseline"})
                self.assertGreater(search["scope_filtered"], 0)
                self.assertNotIn("EXTERNAL_STDIO_SECRET", json.dumps(search))

                # 2. bm_search with include_history=True -> STILL excludes external note
                hist = value(
                    call_raw(
                        "tools/call",
                        {
                            "name": "bm_search",
                            "arguments": {
                                "query": "ORBIT",
                                "project": "main",
                                "mode": "text",
                                "include_history": True,
                                "output_format": "json",
                            },
                        },
                    )
                )
                self.assertNotIn("Other Secret", {r["title"] for r in hist["results"]})
                self.assertGreater(hist["scope_filtered"], 0)

                # 3. bm_list path="/" -> hides other-only folder
                listed = value(
                    call_raw(
                        "tools/call",
                        {
                            "name": "bm_list",
                            "arguments": {"path": "/", "project": "main", "output_format": "json"},
                        },
                    )
                )
                node_names = {n["name"] for n in listed["nodes"]}
                self.assertIn("sandbox-dir", node_names)
                self.assertIn("global-dir", node_names)
                self.assertNotIn("other-only", node_names)

                # 4. bm_read external note -> denied with out_of_scope
                denied = call_raw(
                    "tools/call",
                    {
                        "name": "bm_read",
                        "arguments": {
                            "identifier": "other-only/Other Secret.md",
                            "project": "main",
                            "output_format": "json",
                        },
                    },
                )
                self.assertTrue(denied["isError"])
                denied_data = denied["structuredContent"]["result"]
                self.assertEqual(denied_data["error_code"], "out_of_scope")
                self.assertNotIn("EXTERNAL_STDIO_SECRET", json.dumps(denied_data))

                # 5. bm_read global note -> succeeds without grant
                global_read = value(
                    call_raw(
                        "tools/call",
                        {
                            "name": "bm_read",
                            "arguments": {
                                "identifier": "global-dir/Global Baseline.md",
                                "project": "main",
                                "output_format": "json",
                            },
                        },
                    )
                )
                self.assertIn("ORBIT global baseline body.", global_read["content"])
                self.assertEqual(global_read["scope"], "global")
                self.assertIs(global_read["in_session_scope"], True)
            except BaseException as exc:
                client.log.flush()
                exc.add_note((home / "stderr.log").read_text(encoding="utf-8", errors="replace")[-5000:])
                raise
            finally:
                memory.close()
                client.close()


if __name__ == "__main__":
    unittest.main()
