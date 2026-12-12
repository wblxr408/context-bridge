"""Task capabilities issued by a human sponsor and claimed by the registered actor."""

import hashlib
import json
import secrets
import time

import org_access
from org_knowledge import enc, enum, fail, num, row, seq, shape, text

CAPS = {
    "rule-read",
    "knowledge_evaluate",
    "recall",
    "native_read",
    "coevo_recall",
    "coevo_begin",
    "record",
    "cite",
    "coevo_finish",
    "exposure_ack",
    "delegate",
    "board-read",
    "board-write",
    "events",
}
ACTIONS = {
    "lease-issue",
    "lease-claim",
    "lease-revoke",
    "delegate",
    "board-read",
    "board-write",
    "lease-maintain",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS org_leases(
 id TEXT PRIMARY KEY, team TEXT, scope TEXT, task TEXT, actor TEXT, sponsor TEXT, parent TEXT,
 root TEXT, version TEXT, caps TEXT, expires INTEGER, calls INTEGER, tokens INTEGER,
 identity_epoch TEXT, sponsor_epoch TEXT, secret TEXT UNIQUE, revoked INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS lease_resource ON org_leases(team,scope,task,actor);
CREATE TABLE IF NOT EXISTS org_model_holds(
 id TEXT, lease TEXT, tokens INTEGER, PRIMARY KEY(id,lease));
CREATE TABLE IF NOT EXISTS org_actor_caps(team TEXT,actor TEXT,caps TEXT,PRIMARY KEY(team,actor));
CREATE TABLE IF NOT EXISTS org_board(id INTEGER PRIMARY KEY, root TEXT, actor TEXT, body TEXT);
"""


def epoch(db, team, actor):
    found = db.execute(
        "SELECT token FROM members WHERE team=? AND member=?", (team, actor)
    ).fetchone()
    return found[0] if found else None


def chain(db, lease):
    path = []
    while lease:
        if (
            lease["revoked"]
            or lease["expires"] <= time.time()
            or lease["identity_epoch"] != epoch(db, lease["team"], lease["actor"])
            or lease["sponsor_epoch"] != epoch(db, lease["team"], lease["sponsor"])
        ):
            fail(401, "Task credential has expired or was revoked")
        path.append(lease)
        if len(path) > 8:
            fail(403, "Delegation depth exceeded")
        lease = (
            db.execute(
                "SELECT * FROM org_leases WHERE id=?", (lease["parent"],)
            ).fetchone()
            if lease["parent"]
            else None
        )
    return path


def lookup(db, token):
    found = db.execute(
        "SELECT * FROM org_leases WHERE secret=?",
        (hashlib.sha256(token.encode()).hexdigest(),),
    ).fetchone()
    if not found:
        fail(401, "Unknown task credential")
    chain(db, found)
    return found


def charge(db, lease, calls, tokens):
    for ancestor in chain(db, lease):
        if ancestor["calls"] < calls or ancestor["tokens"] < tokens:
            fail(429, "Task chain budget exhausted")
        db.execute(
            "UPDATE org_leases SET calls=calls-?,tokens=tokens-? WHERE id=?",
            (calls, tokens, ancestor["id"]),
        )


def authorize(db, token, action, d, consume=False):
    lease = lookup(db, token)
    scope = lease["scope"]
    if action == "knowledge_evaluate":
        target = db.execute(
            "SELECT scope FROM rules WHERE team=? AND rule=? AND version=?",
            (lease["team"], text(d.get("rule")), num(d.get("version"))),
        ).fetchone()
        actual = target[0] if target else None
    else:
        actual = d.get("scope")
    cap = {
        "org-policy-check": "knowledge_evaluate",
        "expose-rule": "rule-read",
        "expose-memory": "recall",
        "events-page": "events",
    }.get(action, action)
    if action == "knowledge_memory":
        cap = d.get("op")
    if actual != scope or cap not in json.loads(lease["caps"]):
        fail(403, "Operation outside this task capability")
    if (
        action
        in (
            "delegate",
            "board-write",
            "board-read",
            "exposure_ack",
            "expose-rule",
            "expose-memory",
        )
        or cap == "cite"
    ):
        if d.get("task") != lease["task"]:
            fail(403, "Different task")
    org_access.require_scope(
        db,
        lease["team"],
        lease["actor"],
        scope,
        "write"
        if cap
        in {
            "record",
            "cite",
            "coevo_begin",
            "coevo_finish",
            "board-write",
            "delegate",
            "exposure_ack",
        }
        else "read",
    )
    if consume:
        charge(db, lease, 1, len(enc(d).encode()))
    return lease


def reclaim(db, team):
    # Invalidate whole trees when an ancestor expires, rotates or is revoked.
    db.execute(
        """WITH RECURSIVE dead(id) AS (
        SELECT l.id FROM org_leases l JOIN members a ON (a.team,a.member)=(l.team,l.actor)
        JOIN members s ON (s.team,s.member)=(l.team,l.sponsor)
        WHERE l.team=? AND (l.revoked=1 OR l.expires<=? OR a.token IS NOT l.identity_epoch OR s.token IS NOT l.sponsor_epoch)
        UNION SELECT l.id FROM org_leases l JOIN dead ON l.parent=dead.id)
        UPDATE org_leases SET revoked=1,secret=NULL WHERE id IN dead""",
        (team, int(time.time())),
    )
    db.execute(
        """INSERT OR IGNORE INTO kn_memory_records
        SELECT r.team,r.scope,'coevo_close',r.id,json_object('input',json_object('op','lease-expired'),
        'result',json_object('cancelled',json('true'))) FROM kn_memory_records r JOIN org_leases l
        ON l.team=r.team AND l.scope=r.scope AND l.revoked=1 AND l.id=
          CASE WHEN json_valid(r.id) THEN json_extract(r.id,'$[0]') END
        WHERE r.team=? AND r.kind='coevo_open'""",
        (team,),
    )
    db.execute("DELETE FROM org_model_holds WHERE lease IN (SELECT id FROM org_leases WHERE team=? AND revoked=1)", (team,))
    db.execute(
        "DELETE FROM org_board WHERE root IN (SELECT id FROM org_leases WHERE team=? AND revoked=1)",
        (team,),
    )


def execute(db, t, m, role, action, d, lease=None):
    scope = text(d.get("scope"))
    org_access.require_scope(
        db, t, m, scope, "read" if action in {"lease-claim", "board-read"} else "write"
    )
    if action == "lease-maintain":
        if role != "reviewer":
            fail(403, "Reviewer required")
        org_access.require_scope(db, t, m, scope, "review")
        reclaim(db, t)
        from org_lifecycle import overdue

        return {"overdue_reviews": overdue(db, t, scope)}
    task = text(d.get("task"))
    if action == "lease-claim":
        if role != "agent" or lease:
            fail(403, "Registered actor credential required")
        lr = row(
            db,
            """SELECT * FROM org_leases WHERE team=? AND scope=? AND task=? AND actor=?
                     AND revoked=0 AND expires>? ORDER BY rowid DESC LIMIT 1""",
            (t, scope, task, m, int(time.time())),
        )
        chain(db, lr)
        token = "lease." + secrets.token_urlsafe(32)
        db.execute(
            "UPDATE org_leases SET secret=? WHERE id=?",
            (hashlib.sha256(token.encode()).hexdigest(), lr["id"]),
        )
        return {"token": token, "lease": lr["id"], "expires": lr["expires"]}
    if action == "lease-revoke":
        if role == "agent":
            fail(403, "Human sponsor required")
        db.execute(
            "UPDATE org_leases SET revoked=1 WHERE team=? AND scope=? AND task=? AND sponsor=?",
            (t, scope, task, m),
        )
        reclaim(db, t)
        return {"revoked": True}
    if action.startswith("board-"):
        if not lease:
            fail(403, "Task credential required")
        if action == "board-write":
            if (
                db.execute(
                    "SELECT count(*) FROM org_board WHERE root=?", (lease["root"],)
                ).fetchone()[0]
                >= 256
            ):
                fail(429, "Task board is full")
            db.execute(
                "INSERT INTO org_board(root,actor,body) VALUES(?,?,?)",
                (lease["root"], m, text(d.get("text"), 4000)),
            )
        entries = db.execute(
            "SELECT actor,body AS text FROM org_board WHERE root=? ORDER BY id",
            (lease["root"],),
        )
        return {"entries": [dict(r) for r in entries]}
    shape(
        d,
        "scope task actor version ttl calls tokens capabilities",
        "child_task" if lease else "",
    )
    if (action == "delegate") != bool(lease) or (not lease and role == "agent"):
        fail(403, "Delegation authority required")
    sponsor = lease["sponsor"] if lease else m
    actor = text(d["actor"])
    reg = db.execute(
        "SELECT sponsor FROM agent_grants WHERE team=? AND scope=? AND member=?",
        (t, scope, actor),
    ).fetchone()
    actor_epoch = epoch(db, t, actor)
    if not reg or reg[0] != sponsor or not actor_epoch:
        fail(403, "Actor must be registered to this sponsor and scope")
    requested = {enum(c, CAPS) for c in seq(d["capabilities"], 1, len(CAPS))}
    calls, tokens, ttl = (num(d[k]) for k in ("calls", "tokens", "ttl"))
    if ttl > 86400 or calls > 100000 or tokens > 100000000:
        fail(400, "Lease exceeds host limits")
    now = int(time.time())
    expires = now + ttl
    if lease:
        ancestors = chain(db, lease)
        child = text(d.get("child_task", task))
        if child != task:
            cycle = db.execute(
                """WITH RECURSIVE edges(src,dst) AS (
                SELECT p.task,c.task FROM org_leases c JOIN org_leases p ON c.parent=p.id
                WHERE c.root=? AND c.revoked=0 AND c.expires>? AND p.task!=c.task),
                reachable(task) AS (VALUES(?) UNION SELECT e.dst FROM edges e JOIN reachable r ON e.src=r.task)
                SELECT 1 FROM reachable WHERE task=?""",
                (lease["root"], now, child, task),
            ).fetchone()
            if cycle:
                fail(409, "Subtask dependency would close a cycle")
        task = child
        if len(ancestors) >= 8 or actor in {r["actor"] for r in ancestors}:
            fail(409, "Delegation cycle or depth limit")
        if (
            not requested <= set(json.loads(lease["caps"]))
            or expires > lease["expires"]
            or calls > lease["calls"]
            or tokens > lease["tokens"]
        ):
            fail(403, "Delegation must fit parent capability and budget")

    version = text(d["version"])
    registered = db.execute(
        "SELECT version FROM org_actor_versions WHERE team=? AND actor=?", (t, actor)
    ).fetchone()
    if not registered or registered[0] != version:
        fail(403, "Unregistered actor version")
    ceilings = db.execute(
        "SELECT caps FROM org_actor_caps WHERE team=? AND actor=?", (t, actor)
    ).fetchone()
    if not ceilings or not requested <= set(json.loads(ceilings[0])):
        fail(403, "Capability not registered for actor")
    reclaim(db, t)
    if (
        db.execute(
            "SELECT count(*) FROM org_leases WHERE team=? AND revoked=0", (t,)
        ).fetchone()[0]
        >= 256
    ):
        fail(429, "Team lease capacity reached")
    if db.execute(
        "SELECT 1 FROM org_leases WHERE team=? AND scope=? AND actor=? AND task=? AND revoked=0",
        (t, scope, actor, task),
    ).fetchone():
        fail(409, "Actor already has this task")
    identity = secrets.token_hex(16)
    root = lease["root"] if lease else identity
    db.execute(
        """INSERT INTO org_leases(id,team,scope,task,actor,sponsor,parent,root,version,caps,expires,calls,
                  tokens,identity_epoch,sponsor_epoch) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            identity,
            t,
            scope,
            task,
            actor,
            sponsor,
            lease["id"] if lease else None,
            root,
            version,
            enc(sorted(requested)),
            expires,
            calls,
            tokens,
            actor_epoch,
            epoch(db, t, sponsor),
        ),
    )
    from org_workflow import audit

    audit(
        db,
        t,
        m,
        "lease-issue",
        dict(
            scope=scope,
            task=task,
            actor=actor,
            lease=identity,
            root=root,
            sponsor=sponsor,
            parent=lease["id"] if lease else None,
        ),
    )
    return {
        "lease": identity,
        "root": root,
        "actor": actor,
        "expires": expires,
        "capabilities": sorted(requested),
    }
