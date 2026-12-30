"""Optional ranking signals. Only score facts already visible in the current personal view."""
from contextlib import closing
from datetime import datetime, timezone
from importlib import import_module
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from admission import canonical_scope


def _prefer_rail(release):
    # The Basic Memory tool may be installed separately from the managed Rail release.
    # Only the host deployment may bind this path. No prompt/cwd paths are imported.
    if not release:
        return None
    configured = Path(release)
    if not configured.is_absolute():
        return None
    root = configured.resolve()
    aliases = {root, Path(os.path.normpath(configured))}
    sys.path[:] = [p for p in sys.path if not isinstance(p, (str, Path))
                   or Path(os.path.normpath(p)) not in aliases]
    sys.path.insert(0, str(root))
    return root


def configure(memory, config):
    settings = config.get("knowledge_context", {})
    memory.knowledge_config = settings
    _prefer_rail(settings.get("rail_release"))


def _manifest(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"Invalid ContextRail manifest at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid ContextRail manifest at {path}")
    return data


def _rail_selection(root):
    """Return the release metadata and the directory expected to own the package."""
    data = _manifest(root / "runtime-release.json")
    if root.parent.name == "releases" and root.parent.parent.name == ".context-rail":
        # A pinned directory may outlive selection of a newer managed generation.
        pointer = _manifest(root.parent.parent / "runtime.json")
        target = pointer.get("release_root")
        selected = Path(target).resolve() == root if target else pointer.get("release_id") == root.name
        if selected and (not data.get("revision") or not pointer.get("revision")
                         or data["revision"] == pointer["revision"]):
            data = {**pointer, **data}
    elif not data:
        data = _manifest(root / ".context-rail/runtime.json")
        if data.get("release_root"):
            root = Path(data["release_root"]).resolve()
        elif data.get("release_id"):
            root = (root / ".context-rail/releases" / data["release_id"]).resolve()
    return data, root


def _revision(value):
    return (value.strip() or None) if isinstance(value, str) else None


def _imported_revision(package, root):
    # Never look up a global distribution by name: it can describe a shadowed wheel.
    revision = _revision(getattr(package, "__revision__", None))
    if revision:
        return revision
    data, selected = _rail_selection(root)
    if selected == root and _revision(data.get("revision")):
        return _revision(data["revision"])
    if (root / ".git").exists():
        import subprocess
        try:
            return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                           text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
        except (OSError, subprocess.SubprocessError):
            return None
    origins = list(root.glob("contextrail-*.dist-info/direct_url.json"))
    if len(origins) == 1:
        return _revision(_manifest(origins[0]).get("vcs_info", {}).get("commit_id"))
    return None


def _interface_errors(package_dir):
    for name, symbol in (("contextrail.receipt_verify", "verify_receipt"),
                         ("contextrail.bundle_integrity", "verify_bundle")):
        try:
            api = import_module(name)
            if not callable(getattr(api, symbol, None)):
                yield f"{name}.{symbol} is missing or not callable in {package_dir}"
            elif not Path(api.__file__).resolve().is_relative_to(package_dir):
                yield f"{name}.{symbol} is shadowed by {api.__file__}"
        except Exception as exc:
            yield f"cannot load {name}.{symbol} in {package_dir}: {exc}"


def resolve_active_rail_provenance(config):
    """Inspect real imports on demand. Never replace modules in a running reader."""
    release = config.get("knowledge_context", {}).get("rail_release")
    info = dict(rail_configured_path=None, rail_configured_revision=None, rail_configured_generation=None,
                rail_imported_path=None, rail_imported_revision=None, rail_compatibility_verified=False)
    errors = []
    try:
        root = _prefer_rail(release)
        if release and root is None:
            raise ValueError("knowledge_context.rail_release must be an absolute path")
        if root:
            info["rail_configured_path"] = str(root)
            data, expected = _rail_selection(root)
            info["rail_configured_revision"] = _revision(data.get("revision"))
            generation = data.get("generation")
            if type(generation) is int and generation >= 0:
                info["rail_configured_generation"] = generation

        package = import_module("contextrail")
        path = Path(package.__file__).resolve()
        info["rail_imported_path"] = str(path)
        imported = _imported_revision(package, path.parent.parent)
        info["rail_imported_revision"] = imported
        if root:
            if path.parent != expected / "contextrail":
                errors.append(f"configured {expected} is shadowed by {path}")
            configured = info["rail_configured_revision"]
            if not configured:
                errors.append(f"no valid ContextRail revision in the release manifest at {root}")
            elif configured != imported:
                errors.append(f"configured revision {configured!r} at {root}, imported {imported!r} at {path}")
        errors.extend(_interface_errors(path.parent))
    except Exception as exc:
        errors.append(f"cannot resolve contextrail for {release!r}: {exc}")
    info["rail_compatibility_verified"] = not errors
    if errors:
        info["rail_compatibility_error"] = "; ".join(errors)
    return info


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
    # Only the resident adapter can report an already rejected task binding.
    # Older or standalone installations always perform the ordinary selection.
    unbound = getattr(sys.modules.get("contextrail.resident"), "unbound_personal_turn", None)
    if unbound is not None and unbound(registry, payload):
        return {}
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
