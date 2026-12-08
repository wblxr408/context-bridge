"""Charge delegated model calls to every live ancestor before network dispatch."""

from contextlib import contextmanager
from contextvars import ContextVar
import json

current = ContextVar("organization_model_budget", default=None)


@contextmanager
def task(registry, token, scope, operation):
    marker = current.set(
        (registry, token, scope, operation) if token.startswith("lease.") else None
    )
    try:
        yield
    finally:
        current.reset(marker)


def reserve(payload, *, output=False):
    binding = current.get()
    if not binding:
        return
    import org_leases
    from org_knowledge import fail

    registry, token, scope, op = binding
    size = len(json.dumps(payload, ensure_ascii=False).encode()) + 32
    with registry.transaction() as db:
        grant = org_leases.authorize(
            db, token, "knowledge_memory", {"scope": scope, "op": op}
        )
        available = min(r["tokens"] for r in org_leases.chain(db, grant)) - size
        if output and available < 1:
            fail(429, "Insufficient model budget")
        completion = min(1024, available) if output else 0
        org_leases.charge(db, grant, 1, size + completion)
    if output:
        payload["max_tokens"] = completion
