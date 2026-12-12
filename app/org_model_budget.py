"""Charge delegated model calls to every live ancestor before network dispatch."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
from uuid import uuid4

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
        amount = size + completion
        org_leases.charge(db, grant, 1, amount)
        ticket = uuid4().hex
        db.executemany("INSERT INTO org_model_holds VALUES(?,?,?)",
                       ((ticket, item["id"], amount) for item in org_leases.chain(db, grant)))
    if output:
        payload["max_tokens"] = completion
    return registry, ticket


def settle(ticket, *, sent):
    """Only release known pre-dispatch failures. A consumed ticket cannot refund twice."""
    if not ticket:
        return
    registry, identity = ticket
    with registry.transaction() as db:
        if not sent:
            for lease, amount in db.execute("SELECT lease,tokens FROM org_model_holds WHERE id=?", (identity,)):
                db.execute("UPDATE org_leases SET calls=calls+1,tokens=tokens+? WHERE id=?", (amount,lease))
        db.execute("DELETE FROM org_model_holds WHERE id=?", (identity,))
