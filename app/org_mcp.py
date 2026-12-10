"""Organization MCP stdio transport and host completion hook, bound to one task."""

import hashlib
import json
import os
import re
import sys

from org_rules import OrgRegistry, RegistryError

S = {"type": "string"}
I = {"type": "integer", "minimum": 1}
O = {"type": "object"}
A = {"type": "array"}
TOOLS = {
    "org_read_rule": (
        "Read a pinned rule. Cite its exposure_id only when used.",
        "expose-rule",
        {"rule": S, "version": I},
        ["rule", "version"],
    ),
    "org_recall_memory": (
        "Recall scoped WikiTrace insights with per-item citation receipts.",
        "expose-memory",
        {"query": S, "mode": {"enum": ["wikitrace", "kinj", "provider"]}},
        ["query"],
    ),
    "org_policy_check": (
        "Evaluate the active rule in OPA before acting. Proceed only when allowed is true.",
        "knowledge_evaluate",
        {"rule": S, "version": I, "facts": O},
        ["rule", "version", "facts"],
    ),
    "org_record_trace": (
        "Record a bounded trajectory and the exact rules it depended upon.",
        "record",
        {
            "step": S,
            "task": S,
            "turns": A,
            "result": S,
            "outcome": {"enum": ["success", "failure"]},
            "rules": A,
            "receipts": A,
        },
        ["step", "task", "turns", "result", "outcome"],
    ),
    "org_register_use": (
        "Report receipts actually used by this result for human confirmation.",
        "exposure_ack",
        {"result": S, "receipts": {"type": "array", "items": S}},
        ["result", "receipts"],
    ),
    "org_native_read": (
        "Read from the approved native provider.",
        "native_read",
        {"query": S},
        ["query"],
    ),
    "org_coevo_recall": (
        "Read CoEvo memories.",
        "coevo_recall",
        {"query": S, "route": O},
        ["query"],
    ),
    "org_coevo_begin": (
        "Open an observed CoEvo interaction.",
        "coevo_begin",
        {"event": S, "query": S, "route": O},
        ["event", "query"],
    ),
    "org_coevo_finish": (
        "Record a CoEvo outcome.",
        "coevo_finish",
        {
            "event": S,
            "step": S,
            "success": {"type": "boolean"},
            "reward": {"type": "number"},
            "utilities": O,
        },
        ["event", "step", "success", "reward"],
    ),
    "org_board_read": ("Read the current task board.", "board-read", {}, []),
    "org_board_write": (
        "Append a scoped task update.",
        "board-write",
        {"text": S},
        ["text"],
    ),
    "org_delegate": (
        "Delegate to a separately registered actor.",
        "delegate",
        {
            "child_task": S,
            "actor": S,
            "version": S,
            "capabilities": A,
            "ttl": I,
            "calls": I,
            "tokens": I,
        },
        ["actor", "version", "capabilities", "ttl", "calls", "tokens"],
    ),
}


class Task:
    def __init__(self):
        self.scope, self.task = (
            os.environ[k] for k in ("BRIDGE_ORG_SCOPE", "BRIDGE_ORG_TASK")
        )
        self.reg = OrgRegistry(os.environ["BRIDGE_ORG_DB"])
        self.token = os.environ["BRIDGE_MEMBER_TOKEN"]

    def call(self, name, args):
        if name not in TOOLS:
            raise RegistryError(404, "Unknown organization tool")
        _, action, props, required = TOOLS[name]
        if (
            not isinstance(args, dict)
            or args.keys() - props.keys()
            or not set(required) <= args.keys()
        ):
            raise RegistryError(400, "Missing or unexpected tool fields")
        data = {**args, "scope": self.scope}
        if action == "knowledge_evaluate":
            # The target rule determines its scope. Both human and delegated clients must match the host binding.
            result = self.reg.execute(self.token, "org-policy-check", data)
            return {**result, "allowed": result["outcome"] == "allow"}
        if action in (
            "native_read",
            "coevo_recall",
            "coevo_begin",
            "coevo_finish",
            "record",
        ):
            data["op"] = action
            return self.reg.execute(self.token, "knowledge_memory", data)
        data["task"] = self.task
        return self.reg.execute(self.token, action, data)

    def guard(self, event):
        from pathlib import Path

        if not isinstance(event, dict) or event.get("hook_event_name") != "PreToolUse":
            raise RegistryError(403, "Expected a host pre-tool event")
        bindings = json.loads(
            Path(os.environ["BRIDGE_ORG_POLICY_MAP"]).read_text(encoding="utf-8")
        )
        name = event.get("tool_name")
        if (
            not isinstance(name, str)
            or not isinstance(bindings, dict)
            or name not in bindings
        ):
            raise RegistryError(403, "No host policy bound for this operation")
        decision = self.call("org_policy_check", bindings[name])
        if not decision["allowed"]:
            raise RegistryError(
                403,
                "Organization policy requires "
                + decision["outcome"]
                + "; action blocked",
            )

    def complete(self, event):
        if not isinstance(event, dict):
            raise RegistryError(400, "Expected a completion event")
        if (
            event.get("hook_event_name") not in ("Stop", "TaskCompleted")
            and event.get("type") != "agent-turn-complete"
        ):
            return
        message = event.get(
            "last_assistant_message", event.get("last-assistant-message", "")
        )
        if not isinstance(message, str):
            raise RegistryError(400, "Invalid completion message")
        refs = event.get(
            "citations",
            re.findall(r"\[\[org-cite:([0-9a-f]{32}\.[0-9a-f]{64})\]\]", message),
        )
        if refs:
            result = (
                event.get("result_id")
                or event.get("turn-id")
                or hashlib.sha256(message.encode()).hexdigest()
            )
            self.call("org_register_use", {"result": result, "receipts": refs})


def serve(task, source, sink):
    initialized = False
    for line in source:
        ident = None
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise ValueError
            if "id" not in msg:
                continue
            ident = msg["id"]
            method = msg.get("method")
            if method == "initialize":
                requested = msg.get("params", {}).get("protocolVersion")
                result = {
                    "protocolVersion": requested
                    if requested in ("2025-11-25", "2025-06-18", "2025-03-26")
                    else "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "context-bridge-org", "version": "1.0"},
                }
                initialized = True
            elif method == "ping":
                result = {}
            elif not initialized:
                raise RegistryError(-32002, "Initialize first")
            elif method == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": name,
                            "description": desc,
                            "inputSchema": {
                                "type": "object",
                                "properties": props,
                                "required": required,
                                "additionalProperties": False,
                            },
                        }
                        for name, (desc, _, props, required) in TOOLS.items()
                    ]
                }
            elif method == "tools/call":
                p = msg.get("params", {})
                try:
                    value = task.call(p.get("name"), p.get("arguments", {}))
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(value, ensure_ascii=False),
                            }
                        ]
                    }
                except RegistryError as exc:
                    result = {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"status": exc.status, "error": str(exc)}
                                ),
                            }
                        ],
                    }
            else:
                raise RegistryError(-32601, "Method unavailable")
            out = {"jsonrpc": "2.0", "id": ident, "result": result}
        except (AttributeError, TypeError, ValueError, RecursionError) as exc:
            code = exc.status if isinstance(exc, RegistryError) else -32600
            out = {
                "jsonrpc": "2.0",
                "id": ident,
                "error": {
                    "code": code,
                    "message": "Invalid request" if code == -32600 else str(exc),
                },
            }
        sink.write(json.dumps(out, ensure_ascii=True) + "\n")
        sink.flush()


if __name__ == "__main__":
    try:
        task = Task()
        if sys.argv[1:2] == ["guard"]:
            task.guard(json.load(sys.stdin))
        elif sys.argv[1:2] == ["complete"]:
            task.complete(
                json.loads(
                    sys.argv[2]
                    if len(sys.argv) > 2
                    else sys.stdin.buffer.read(2 * 1024 * 1024)
                )
            )
        else:
            serve(task, sys.stdin.buffer, sys.stdout)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2 if sys.argv[1:2] == ["guard"] else 1)
