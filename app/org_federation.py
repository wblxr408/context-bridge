"""Host-bound pull federation. Review signals and explicitly offered artifacts travel separately."""

import argparse
import base64
import binascii
import hashlib
import http.client
import json
import os
import re
import secrets
from urllib.parse import urlsplit

import org_access
from org_knowledge import enc, enum, fail, num, row, shape, text


SIZE = 32768
MAX = 16 * 1024 * 1024
ACTIONS = {"artifact-offer", "artifact-read", "events-page"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS org_exports(team TEXT,scope TEXT,peer TEXT,contract TEXT,rule TEXT,secret TEXT UNIQUE,
 PRIMARY KEY(team,scope,peer));
CREATE TABLE IF NOT EXISTS org_imports(team TEXT,scope TEXT,peer TEXT,endpoint TEXT,slot TEXT UNIQUE,binding TEXT UNIQUE,cursor INTEGER,
 PRIMARY KEY(team,scope,peer));
CREATE TABLE IF NOT EXISTS org_offers(team TEXT,scope TEXT,peer TEXT,artifact TEXT,generation INTEGER,
 manifest TEXT,body BLOB,PRIMARY KEY(team,scope,peer,artifact,generation));
CREATE TABLE IF NOT EXISTS org_incoming(binding TEXT,artifact TEXT,generation INTEGER,manifest TEXT,complete INTEGER,
 PRIMARY KEY(binding,artifact,generation));
CREATE TABLE IF NOT EXISTS org_chunks(binding TEXT,artifact TEXT,generation INTEGER,idx INTEGER,body BLOB,
 PRIMARY KEY(binding,artifact,generation,idx));
CREATE TABLE IF NOT EXISTS org_signals(id INTEGER PRIMARY KEY,team TEXT,scope TEXT,kind TEXT,rule TEXT,version INTEGER,contract TEXT);
CREATE INDEX IF NOT EXISTS scoped_signals ON org_signals(team,scope,id);
CREATE TABLE IF NOT EXISTS org_contracts(team TEXT,scope TEXT,rule TEXT,dest_team TEXT,dest_scope TEXT,contract TEXT,
 PRIMARY KEY(team,scope,rule,dest_team,dest_scope,contract));
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def bind_export(reg, team, scope, peer, contract, rule):
    args = tuple(text(x) for x in (team, scope, peer, contract, rule))
    secret = secrets.token_urlsafe(32)
    with reg.transaction() as db:
        existing = db.execute(
            "SELECT contract,rule FROM org_exports WHERE team=? AND scope=? AND peer=?",
            args[:3],
        ).fetchone()
        if existing and tuple(existing) != args[3:]:
            fail(409, "New contract requires a separate binding")
        db.execute(
            "INSERT OR REPLACE INTO org_exports VALUES(?,?,?,?,?,?)",
            (*args, digest(secret.encode())),
        )
    return secret


def bind_import(reg, team, scope, peer, url, slot):
    if not re.fullmatch(r"BRIDGE_[A-Z0-9_]{1,72}_TOKEN", slot):
        fail(400, "Use a dedicated host credential slot")
    key = tuple(text(x) for x in (team, scope, peer))
    from org_workflow_worker import endpoint

    url = endpoint(url)
    with reg.transaction() as db:
        old = db.execute(
            "SELECT endpoint,slot FROM org_imports WHERE team=? AND scope=? AND peer=?",
            key,
        ).fetchone()
        if old:
            if tuple(old) != (url, slot):
                fail(409, "Use a new peer name for another endpoint")
            return
        if db.execute("SELECT 1 FROM org_imports WHERE slot=?", (slot,)).fetchone():
            fail(409, "Credential slot already bound")
        db.execute(
            "INSERT INTO org_imports VALUES(?,?,?,?,?,?,0)",
            (*key, url, slot, secrets.token_hex(16)),
        )


def signal(db, t, s, kind, rule=None, version=None):
    db.execute(
        "INSERT INTO org_signals(team,scope,kind,rule,version) VALUES(?,?,?,?,?)",
        (t, s, kind, rule, version),
    )
    db.execute(
        """INSERT INTO org_signals(team,scope,kind,contract)
        SELECT dest_team,dest_scope,'review-required',contract FROM org_contracts
        WHERE team=? AND scope=? AND rule=?""",
        (t, s, rule),
    )


def events(db, t, s, after):
    return [
        {k: v for k, v in dict(r).items() if v is not None}
        for r in db.execute(
            "SELECT id,kind,rule,version,contract FROM org_signals WHERE team=? AND scope=? AND id>? ORDER BY id LIMIT 64",
            (t, s, num(after, 0)),
        )
    ]


def decode(value):
    if not isinstance(value, str) or len(value) > ((MAX + 2) // 3) * 4:
        fail(413, "Artifact exceeds 16 MiB")
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        fail(400, "Invalid base64 chunk")


def execute(db, t, m, role, action, d):
    s = text(d.get("scope"))
    org_access.require_scope(
        db, t, m, s, "write" if action == "artifact-offer" else "read"
    )
    if action == "events-page":
        return {"events": events(db, t, s, d.get("after", 0))}
    if role == "agent":
        fail(403, "Human artifact exchange required")
    peer = text(d.get("peer"))
    artifact = text(d.get("artifact"))
    generation = num(d.get("generation"))
    key = (t, s, peer)
    if action == "artifact-read":
        binding = row(
            db,
            "SELECT binding FROM org_imports WHERE team=? AND scope=? AND peer=?",
            key,
        )[0]
        local = (binding, artifact, generation)
        status = row(
            db,
            "SELECT complete FROM org_incoming WHERE binding=? AND artifact=? AND generation=?",
            local,
        )
        if not status[0]:
            fail(409, "Artifact is incomplete")
        content = b"".join(
            r[0]
            for r in db.execute(
                "SELECT body FROM org_chunks WHERE binding=? AND artifact=? AND generation=? ORDER BY idx",
                local,
            )
        )
        return {
            "artifact": artifact,
            "generation": generation,
            "content": base64.b64encode(content).decode(),
        }
    row(db, "SELECT 1 FROM org_exports WHERE team=? AND scope=? AND peer=?", key)
    body = decode(d.get("content"))
    if len(body) > MAX:
        fail(413, "Artifact exceeds limit")
    manifest = dict(
        artifact=artifact,
        generation=generation,
        size=len(body),
        digest=digest(body),
        chunks=[digest(body[i : i + SIZE]) for i in range(0, len(body), SIZE)],
    )
    args = (*key, artifact, generation)
    old = db.execute(
        "SELECT manifest FROM org_offers WHERE team=? AND scope=? AND peer=? AND artifact=? AND generation=?",
        args,
    ).fetchone()
    if old and old[0] != enc(manifest):
        fail(409, "Published generation is immutable")
    occupied = db.execute(
        "SELECT coalesce(sum(length(body)),0) FROM org_offers WHERE team=?", (t,)
    ).fetchone()[0]
    if not old and occupied + len(body) > 256 * 1024 * 1024:
        fail(429, "Team artifact quota exhausted")
    db.execute(
        "INSERT OR IGNORE INTO org_offers VALUES(?,?,?,?,?,?,?)",
        (*args, enc(manifest), body),
    )
    return manifest


def serve(reg, secret, d):
    with reg.transaction(False) as db:
        binding = db.execute(
            "SELECT * FROM org_exports WHERE secret=?", (digest(secret.encode()),)
        ).fetchone()
        if not binding:
            fail(401, "Peer credential unavailable")
        key = tuple(binding[k] for k in ("team", "scope", "peer"))
        if d.get("op") == "signals":
            after = num(d.get("after", 0), 0)
            records = db.execute(
                """SELECT id FROM org_signals WHERE team=? AND scope=? AND rule=? AND id>?
                AND kind IN ('publish','withdraw','conflict') ORDER BY id LIMIT 64""",
                (*key[:2], binding["rule"], after),
            )
            return {
                "signals": [
                    {"id": r[0], "contract": binding["contract"]} for r in records
                ]
            }
        artifact = text(d.get("artifact"))
        generation = num(d.get("generation"))
        args = (*key, artifact, generation)
        manifest = json.loads(
            row(
                db,
                "SELECT manifest FROM org_offers WHERE team=? AND scope=? AND peer=? AND artifact=? AND generation=?",
                args,
            )[0]
        )
        if d.get("op") == "manifest":
            return manifest
        enum(d.get("op"), {"chunk"})
        index = num(d.get("index"), 0)
        if index >= len(manifest["chunks"]):
            fail(400, "No such chunk")
        data = row(
            db,
            "SELECT substr(body,?,?) FROM org_offers WHERE team=? AND scope=? AND peer=? AND artifact=? AND generation=?",
            (index * SIZE + 1, SIZE, *args),
        )[0]
        return {"index": index, "content": base64.b64encode(data).decode()}


def fetch(cfg, d):
    credential = os.getenv(cfg["slot"])
    if not credential:
        fail(503, "Peer credential slot is empty")
    from org_workflow_worker import connect

    try:
        conn = connect(cfg["endpoint"])
    except (OSError, http.client.HTTPException):
        fail(503, "Peer unavailable")
    try:
        path = urlsplit(cfg["endpoint"]).path.rstrip("/") + "/federation"
        conn.request(
            "POST",
            path,
            enc(d).encode(),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + credential,
            },
        )
        res = conn.getresponse()
        raw = res.read(128 * 1024 + 1)
        if res.status != 200 or len(raw) > 128 * 1024:
            fail(502, "Peer rejected request or exceeded response limit")
        try:
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (UnicodeError, ValueError):
            fail(502, "Invalid node response")
    except (OSError, http.client.HTTPException):
        fail(503, "Interrupted peer delivery")
    finally:
        conn.close()


def config(reg, db, token, s, peer):
    if not isinstance(token, str) or not token or token.startswith(("lease.", "oidc:")):
        fail(403, "Local member credential required")
    t, m, role = reg.identity(db, token, None)
    if role == "agent":
        fail(403, "Member required")
    org_access.require_scope(db, t, m, s, "write")
    return row(
        db,
        "SELECT * FROM org_imports WHERE team=? AND scope=? AND peer=?",
        (t, s, peer),
    )


def pull_signals(reg, token, scope, peer):
    with reg.transaction(False) as db:
        cfg = config(reg, db, token, scope, peer)
    records = fetch(cfg, {"op": "signals", "after": cfg["cursor"]}).get("signals")
    if not isinstance(records, list) or len(records) > 64:
        fail(502, "Invalid signal page")
    with reg.transaction() as db:
        now = config(reg, db, token, scope, peer)
        if cfg["binding"] != now["binding"]:
            fail(409, "Peer changed")
        cursor = now["cursor"]
        for item in records:
            shape(item, "id contract")
            seq = num(item["id"])
            if seq <= cursor:
                continue
            db.execute(
                "INSERT INTO org_signals(team,scope,kind,contract) VALUES(?,?,'review-required',?)",
                (cfg["team"], scope, text(item["contract"])),
            )
            cursor = seq
        db.execute(
            "UPDATE org_imports SET cursor=? WHERE binding=?", (cursor, cfg["binding"])
        )
        return {"cursor": cursor}


def pull(reg, token, scope, peer, artifact, generation, limit=512):
    args = dict(artifact=text(artifact), generation=num(generation))
    limit = num(limit)
    with reg.transaction(False) as db:
        cfg = config(reg, db, token, scope, peer)
    manifest = fetch(cfg, {"op": "manifest", **args})
    shape(manifest, "artifact generation size digest chunks")
    size = num(manifest["size"], 0)
    chunks = manifest["chunks"]
    if (
        args["artifact"] != manifest["artifact"]
        or args["generation"] != manifest["generation"]
        or size > MAX
        or not isinstance(chunks, list)
        or len(chunks) != (size + SIZE - 1) // SIZE
        or not all(
            isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h)
            for h in [*chunks, manifest["digest"]]
        )
    ):
        fail(502, "Invalid immutable artifact manifest")
    key = (cfg["binding"], artifact, generation)

    def check(db):
        if config(reg, db, token, scope, peer)["binding"] != key[0]:
            fail(409, "Peer changed")

    with reg.transaction() as db:
        check(db)
        total = db.execute(
            """SELECT coalesce(sum(json_extract(i.manifest,'$.size')),0) FROM org_incoming i
            JOIN org_imports p USING(binding) WHERE p.team=? AND NOT (i.binding=? AND i.artifact=? AND i.generation=?)""",
            (cfg["team"], *key),
        ).fetchone()[0]
        if total + size > 256 * 1024 * 1024:
            fail(429, "Team incoming artifact quota exhausted")
        db.execute(
            "INSERT OR IGNORE INTO org_incoming VALUES(?,?,?,?,0)",
            (*key, enc(manifest)),
        )
        old = row(
            db,
            "SELECT manifest,complete FROM org_incoming WHERE binding=? AND artifact=? AND generation=?",
            key,
        )
        if old[0] != enc(manifest):
            fail(409, "Remote generation changed")
        if old[1]:
            return {"complete": True}
        have = {
            r[0]
            for r in db.execute(
                "SELECT idx FROM org_chunks WHERE binding=? AND artifact=? AND generation=?",
                key,
            )
        }
    missing = [idx for idx in range(len(chunks)) if idx not in have]
    for idx in missing[:limit]:
        with reg.transaction(False) as db:
            check(db)
        chunk = fetch(cfg, {"op": "chunk", "index": idx, **args})
        data = decode(chunk.get("content"))
        if (
            chunk.get("index") != idx
            or len(data) != min(SIZE, size - idx * SIZE)
            or digest(data) != chunks[idx]
        ):
            fail(422, "Chunk failed integrity validation")
        with reg.transaction() as db:
            check(db)
            db.execute(
                "INSERT OR IGNORE INTO org_chunks VALUES(?,?,?,?,?)", (*key, idx, data)
            )
    with reg.transaction() as db:
        check(db)
        count = db.execute(
            "SELECT count(*) FROM org_chunks WHERE binding=? AND artifact=? AND generation=?",
            key,
        ).fetchone()[0]
        if count != len(chunks):
            return {"complete": False, "remaining": len(chunks) - count}
        final = hashlib.sha256()
        for (data,) in db.execute(
            "SELECT body FROM org_chunks WHERE binding=? AND artifact=? AND generation=? ORDER BY idx",
            key,
        ):
            final.update(data)
        if final.hexdigest() != manifest["digest"]:
            fail(422, "Incomplete or conflicting artifact")
        db.execute(
            "UPDATE org_incoming SET complete=1 WHERE binding=? AND artifact=? AND generation=?",
            key,
        )
        return {"complete": True}


def cli():
    from org_rules import OrgRegistry

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True)
    commands = ap.add_subparsers(dest="cmd", required=True)
    for name, fields in {
        "bind-export": "team scope peer contract rule",
        "bind-import": "team scope peer url slot",
        "contract": "team scope rule dest_team dest_scope contract",
        "revoke-export": "team scope peer",
        "pull": "scope peer artifact generation",
        "signals": "scope peer",
    }.items():
        sub = commands.add_parser(name)
        for field in fields.split():
            sub.add_argument(field, type=int if field == "generation" else str)
    d = vars(ap.parse_args())
    reg = OrgRegistry(d.pop("db"))
    cmd = d.pop("cmd")
    if cmd == "bind-export":
        result = {"token": bind_export(reg, **d)}
    elif cmd == "bind-import":
        bind_import(reg, **d)
        result = {"bound": True}
    elif cmd in ("contract", "revoke-export"):
        with reg.transaction() as db:
            if cmd == "contract":
                db.execute(
                    "INSERT OR IGNORE INTO org_contracts VALUES(?,?,?,?,?,?)",
                    tuple(text(v) for v in d.values()),
                )
            else:
                key = tuple(d.values())
                db.execute(
                    "DELETE FROM org_exports WHERE team=? AND scope=? AND peer=?", key
                )
                db.execute(
                    "DELETE FROM org_offers WHERE team=? AND scope=? AND peer=?", key
                )
        result = {"updated": True}
    else:
        runner = pull if cmd == "pull" else pull_signals
        result = runner(reg, os.environ.get("BRIDGE_MEMBER_TOKEN"), **d)
    print(json.dumps(result))


if __name__ == "__main__":
    cli()
