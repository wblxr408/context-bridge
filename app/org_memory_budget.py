"""Budget external organization inference against the personal listener's atomic ledger."""

from contextlib import closing, ExitStack
import org_model_budget
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from urllib import request


@lru_cache(maxsize=4)
def load_ledger(module_path):
    spec = importlib.util.spec_from_file_location(
        "org_shared_model_ledger", module_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def send(url, body, headers, *, owner, timeout):
    with ExitStack() as pending:
        ticket = org_model_budget.reserve(body, output="max_tokens" in body)
        pending.callback(org_model_budget.settle, ticket, sent=False)
        return _dispatch(url, body, headers, owner, timeout, pending, ticket)


def _dispatch(url, body, headers, owner, timeout, pending, ticket):
    from org_knowledge import fail

    installed = Path.home() / ".codex" / "services" / "engineering-memory"
    home = Path(os.environ.get("ENGINEERING_MEMORY_HOME", installed))
    module_path = Path(
        os.environ.get(
            "BRIDGE_MEMORY_LEDGER_MODULE", installed / "app" / "model_synthesis.py"
        )
    )
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    outbound = request.Request(url, data=data, headers=headers)
    try:
        ledger = load_ledger(module_path)
        limits = json.loads((home / "config.json").read_text(encoding="utf-8-sig"))
        db = sqlite3.connect(
            (home / "state.sqlite").resolve().as_uri() + "?mode=rw",
            uri=True,
            timeout=10,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        fail(503, "Shared model budget is unavailable: " + type(exc).__name__)
    with closing(db):
        try:
            call = ledger.reserve_call(
                db, limits, len(data) + body.get("max_tokens", 0), owner=owner
            )
        except ledger.BudgetExceeded:
            fail(429, "Shared inference budget exhausted")
        try:
            org_model_budget.settle(ticket, sent=True)
            pending.pop_all()
            with request.urlopen(outbound, timeout=timeout) as response:
                result = json.loads(response.read(1024 * 1024))
            usage = result.get("usage") or {}
            ledger.settle_call(
                db,
                call,
                {
                    "input_tokens": usage.get("prompt_tokens"),
                    "output_tokens": usage.get(
                        "completion_tokens", 0 if "input" in body else None
                    ),
                },
            )
        except Exception as exc:
            ledger.settle_call(db, call, error=exc)
            raise
        return result
