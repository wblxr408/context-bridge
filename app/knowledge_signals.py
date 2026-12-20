"""Optional ranking signals. Only score facts already visible in the current personal view."""
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import sys
import time

from admission import canonical_scope


def configure(memory, config):
    settings = config.get("knowledge_context", {})
    memory.knowledge_config = settings
    # The Basic Memory tool may be installed separately from the managed Rail release.
    # Only the host deployment may bind this path. No prompt/cwd paths are imported.
    release = settings.get("rail_release")
    if release and Path(release).is_absolute() and release not in sys.path:
        sys.path.append(release)


def _reader(path):
    conn = sqlite3.connect(Path(path).as_uri()+"?mode=ro", uri=True, timeout=.03)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    return conn


def warm_scopes(reader):
    """Materialize the governed views used by the configured workspaces before
    transcript catch-up. Never run a synthetic query or record a delivery.
    """
    config=reader.knowledge_config
    scopes=dict.fromkeys(path for cfg in config.get("workbenches",()) for path in cfg.get("projects",{}))
    if config.get("rail_registry"):
        try:
            _rail_api()
        except Exception as exc:
            logging.debug("Optional Rail initialization deferred (%s)",type(exc).__name__)
    if scopes:
        with reader.lock,reader._catalog_read():
            for scope in list(scopes)[:4]:
                reader._selected(scope,None,None,False,None)


def _workbench(cfg, payload, sources):
    """An adoption is a tie breaker, not an admission or a new source of body text."""
    workspace = canonical_scope(payload["cwd"])
    project = next((v for k,v in cfg["projects"].items() if canonical_scope(k) == workspace), None)
    if not project or cfg.get("client") and cfg["client"] != payload.get("_native_hook_client"):
        return {}
    member, team = cfg["member"], cfg["team"]
    with closing(_reader(cfg["database"])) as db:
        db.execute("BEGIN")
        actor = db.execute("SELECT role FROM members WHERE team=? AND member=? AND token IS NOT NULL",
                           (team, member)).fetchone()
        if not actor or actor[0] not in {"member", "reviewer"}:
            return {}
        if not db.execute("""SELECT 1 FROM vc_pins WHERE team=? AND member=?
                UNION ALL SELECT 1 FROM vc_adoptions WHERE team=? AND member=? LIMIT 1""",
                (team,member,team,member)).fetchone():
            return {}
        active = db.execute("""SELECT e.*, a.last_used, a.uses, p.key AS pinned FROM vc_entries e
            LEFT JOIN (SELECT team,key,revision,MAX(at) last_used,count(DISTINCT task) uses
                       FROM vc_adoptions WHERE team=? AND member=? GROUP BY team,key,revision) a
                       USING(team,key,revision)
            LEFT JOIN vc_pins p ON p.team=e.team AND p.key=e.key AND p.revision=e.revision AND p.member=?
            WHERE e.team=? AND e.project=? AND e.invalid_at IS NULL AND
              (p.key IS NOT NULL OR a.uses>0) ORDER BY pinned DESC,last_used DESC LIMIT 128""",
                            (team,member,member,team,project)).fetchall()
        if not active:
            return {}
        import org_access
        import vault_catalog
        from vault_objects import ContentStore
        from vault_claims import Comparison
        def visible(data, mode="read"):
            return bool(data["acl"]) and all(org_access.allowed(db, team, member, acl, mode) for acl in data["acl"])
        def valid(data):
            return vault_catalog.current_authority(db, team, data)
        store = ContentStore(db, team)
        compare = Comparison(db, team, store, visible, valid)
        result = {}
        for row in active:
            if row["source"] not in sources:
                continue
            data = json.loads(row["data"])
            if not visible(data) or not valid(data) or compare.state(row["key"], row["revision"], data["state"]) != "current":
                continue
            data = store.unpack(row["data"])
            score = 2 if row["pinned"] else 0
            if row["last_used"]:
                age = (datetime.now(timezone.utc)-datetime.fromisoformat(row["last_used"])).days
                if 0 <= age <= 90:
                    score += min(row["uses"], 3) * 2**(-(age//30))
            for proof in data["evidence"]:
                if proof["source"] == row["source"] and proof["quote"].strip():
                    result[(row["source"],proof["quote"].strip())] = score
        return result


def _rail_api():
    from contextrail import Store
    from contextrail.models import Scope, Lease
    from contextrail.native_assistance import selected
    from contextrail.evidence_memory import preload
    return Store,Scope,Lease,selected,preload


def _rail(registry, payload):
    # Bind to the registered reader, workspace, native session and task. The
    # regular Store constructor may migrate files, which an optional read must not do.
    Store,Scope,Lease,selected,preload=_rail_api()
    class ReadSnapshot(Store):
        def __init__(self, path):
            self.clock = time.time
            self.db = _reader(path)
    if payload.get("agent_id") not in (None, payload["session_id"]):
        return {}
    client=payload.get("_native_hook_client")
    binding, query = selected(registry, client, payload)
    # current_files lets a fresh session read scoped file history. Only a
    # session selected for this task may use its evidence as a ranking signal.
    if not binding or not query or (client,payload["session_id"]) not in query.native_sessions:
        return {}
    scope = Scope(**binding["scope"])
    with closing(ReadSnapshot(binding["store"])) as store:
        store._lease(scope, Lease(**binding["owner"]))
        result = preload(store, scope, binding["session"], payload["prompt"][:512],
                         form="compact", policy="outcome", budget=min(4096,binding["context_bytes"]))
        return {record["text"].strip():1/(rank+1) for rank,record in enumerate(result["evidence"])}


def boosts(memory, payload, sources):
    config = getattr(memory, "knowledge_config", {})
    ledger, rail = {}, {}
    for cfg in config.get("workbenches", ()):
        try:
            ledger.update(_workbench(cfg, payload, sources))
        except Exception as exc:
            # An unavailable or revoked optional ranking source must add no weight.
            logging.debug("Workbench context unavailable (%s)",type(exc).__name__)
    if config.get("rail_registry") and payload.get("_native_hook_client"):
        try:
            rail = _rail(config["rail_registry"], payload)
        except Exception as exc:
            logging.debug("Rail context unavailable (%s)",type(exc).__name__)
    return ledger, rail
