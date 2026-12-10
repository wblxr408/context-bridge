"""Reconcile a Basic Memory project into the existing workbench, in one host-side transaction."""

import argparse
from functools import lru_cache
import runpy
import json
import re
from pathlib import Path
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from vault_catalog import now
from vault_objects import ContentStore
import vault_claims


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def ref_key(*parts):
    return str(uuid5(NAMESPACE_URL, encoded(parts)))


def semantic_content(data):
    """Navigation offsets can move without changing the claim or its evidence."""
    return {
        **data,
        "evidence": [
            {
                k: v
                for k, v in block.items()
                if k not in {"anchor", "line", "source_updated"}
            }
            for block in data["evidence"]
        ],
    }


def resolve_project(e, meta, legacy, settings):
    source = e["permalink"] or e["file_path"]
    if source in settings.get("projects", {}):
        return settings["projects"][source]
    explicit = meta.get("project")
    if isinstance(explicit, str) and explicit.lower() not in ("", "main", "global"):
        name = explicit.lower().replace("\\", "/").rstrip("/").split("/")[-1]
        return settings.get("aliases", {}).get(name, name)
    for tag in meta.get("tags") or []:
        if isinstance(tag, str) and (
            value := settings.get("scope_tags", {}).get(legacy, {}).get(tag.casefold())
        ):
            return value
    if legacy not in {
        "global-decisions",
        "knowledge-pages",
        "memory-facts",
        "checkpoint-history",
        "global",
    }:
        if legacy.lower().startswith("codex checkpoint - ") or legacy.lower().endswith(
            ".md"
        ):
            return "历史交接"
        return settings.get("aliases", {}).get(legacy.casefold(), legacy.casefold())
    for tag in meta.get("tags") or []:
        if isinstance(tag, str) and tag.casefold() in settings.get("aliases", {}):
            return settings["aliases"][tag.casefold()]
    return "待定范围"


def paragraphs(markdown):
    body = markdown.splitlines()
    front = bool(body and body[0].strip() == "---")
    for index, line in enumerate(body, 1):
        if front:
            if index > 1 and line.strip() == "---":
                front = False
            continue
        if line.strip() and not line.startswith(
            ("#", "---", "- relates_to", "- supersedes", "![")
        ):
            yield index, line.strip()


def rebuild(reg, src, team, source_project, settings, clean):
    # Serialize snapshot selection with publication. A slower concurrent build cannot restore an older snapshot.
    with reg.transaction() as db:
        return reconcile(db, src, team, source_project, settings, clean)


def reconcile(db, src, team, source_project, settings, clean):
    src.row_factory = sqlite3.Row
    project = src.execute(
        "SELECT id FROM project WHERE name=?", (source_project,)
    ).fetchone()
    if not project:
        raise ValueError("Unknown Basic Memory project")
    pid = project[0]
    grouped = {}
    for o in src.execute(
        """SELECT o.* FROM observation o JOIN entity e ON e.id=o.entity_id
            WHERE e.project_id=? ORDER BY o.id""",
        (pid,),
    ):
        grouped.setdefault(o["entity_id"], []).append(o)
    sources = list(
        src.execute(
            """SELECT e.*,n.markdown_content AS md FROM entity e LEFT JOIN note_content n
        ON n.entity_id=e.id WHERE e.project_id=? ORDER BY e.id""",
            (pid,),
        )
    )
    if not sources:
        raise ValueError("Empty source snapshot; existing catalog retained")
    project_row=src.execute("SELECT * FROM project WHERE id=?",(pid,)).fetchone()
    vault_root=project_row["path"] if "path" in project_row.keys() else None
    links = list(
        src.execute(
            """SELECT coalesce(nullif(f.permalink,''),f.file_path),coalesce(nullif(t.permalink,''),t.file_path),r.relation_type FROM relation r
        JOIN entity f ON f.id=r.from_id JOIN entity t ON t.id=r.to_id
        WHERE f.project_id=? AND t.project_id=?""",
            (pid, pid),
        )
    )
    bindings = {}
    for row in db.execute(
        "SELECT rule,scope,version,status,source FROM rules WHERE team=? ORDER BY (status='active'),version",
        (team,),
    ):
        bindings[row["source"]] = row
    if not bindings:
        raise ValueError("No registered sources for this team")
    active = {
        r["key"]: r
        for r in db.execute(
            "SELECT * FROM vc_entries WHERE team=? AND invalid_at IS NULL", (team,)
        )
    }
    store = ContentStore(db, team)
    previous_blocks = {}
    for row in active.values():
        data = store.unpack(row["data"])
        previous_blocks.setdefault(
            (row["source"], data["category"], data["text"]), []
        ).append(row["key"])
    latest = dict(
        db.execute(
            "SELECT key,max(revision) FROM vc_entries WHERE team=? GROUP BY key",
            (team,),
        )
    )
    seen = set()
    stamp = now()
    created = 0

    def save(key, layer, scope, source, data):
        nonlocal created
        packed = store.pack(data)
        old = active.get(key)
        if key in seen:
            raise ValueError("Duplicate knowledge identity: " + key)
        seen.add(key)
        if old and (old["layer"], old["project"], old["source"], old["data"]) == (
            layer,
            scope,
            source,
            packed,
        ):
            return old["revision"]
        if (
            old
            and (old["layer"], old["project"], old["source"]) == (layer, scope, source)
            and semantic_content(store.unpack(old["data"])) == semantic_content(data)
        ):
            db.execute(
                "UPDATE vc_entries SET data=? WHERE team=? AND key=? AND revision=?",
                (packed, team, key, old["revision"]),
            )
            return old["revision"]
        if old:
            db.execute(
                "UPDATE vc_entries SET invalid_at=? WHERE team=? AND key=? AND invalid_at IS NULL",
                (stamp, team, key),
            )
        rev = latest.get(key, 0) + 1
        db.execute(
            "INSERT INTO vc_entries VALUES(?,?,?,?,?,?,?,?,NULL)",
            (team, key, rev, layer, scope, source, packed, stamp),
        )
        created += 1
        return rev

    documents = {}
    superseded = {
        target
        for source, target, kind in links
        if kind == "supersedes"
        and source in bindings
        and bindings[source]["status"] == "active"
    }
    methods = list(settings.get("methods", []))
    method_notes = set(settings.get("method_notes", []))
    for e in sources:
        if e["file_path"] not in method_notes:
            continue
        meta = json.loads(e["entity_metadata"] or "{}")
        spec = meta.get("catalog_synthesis") if isinstance(meta, dict) else None
        if not isinstance(spec, dict) or not {"id", "cues", "sources"} <= spec.keys():
            continue
        sections = re.split(r"(?m)^## (.+?)\s*$", e["md"] or "")
        body = dict(zip(sections[1::2], sections[2::2]))
        if not all(body.get(k, "").strip() for k in ("判断方法", "适用边界")):
            continue
        methods.append(
            {
                **spec,
                "title": clean(e["title"]),
                "procedure": clean(body["判断方法"].strip()),
                "boundary": clean(body["适用边界"].strip()),
                "origin": e["permalink"] or e["file_path"],
            }
        )
    method_refs = {s["source"] for m in methods for s in m["sources"]}
    for e in sources:
        ref = e["permalink"] or e["file_path"]
        meta = json.loads(e["entity_metadata"] or "{}")
        if not isinstance(meta, dict):
            meta = {}
        regrow = bindings.get(ref)
        guards = []
        if regrow is None:
            parts = Path(e["file_path"]).parts
            legacy = (
                parts[1]
                if len(parts) >= 3
                and parts[0] in ("decisions", "projects", "engineering", "codex")
                else parts[0]
            )
            legacy = "global-decisions" if legacy == "decisions" else legacy
            authored = str(meta.get("status", "")).lower()
            new_status = (
                "active"
                if authored in ("accepted", "verified", "user-stated", "implemented")
                else "proposed"
            )
            if authored in ("superseded", "withdrawn", "expired", "obsolete"):
                new_status = "withdrawn"
            regrow = {"scope": legacy, "status": new_status}
        else:
            guards = [
                [regrow["rule"], regrow["version"], regrow["status"], regrow["scope"]]
            ]
        scope = resolve_project(e, meta, regrow["scope"], settings)
        if vault_root:
            from org_memory_freshness import register_original
            register_original(db,team,scope,ref,vault_root,e["file_path"])
        title = clean(e["title"])
        acl = sorted({regrow["scope"], scope})
        authored = str(meta.get("status", "")).casefold()
        archived = (
            authored in ("superseded", "withdrawn", "obsolete", "expired", "rejected")
            or regrow["status"] in ("superseded", "withdrawn", "obsolete")
            or ref in superseded
            or "/versions/" in e["file_path"]
            or "checkpoint" in e["note_type"]
            or e["note_type"] == "codex_session"
        )
        source_state = (
            "historical"
            if archived
            else ("current" if regrow["status"] == "active" else "candidate")
        )
        if not archived and authored in (
            "experimental",
            "implemented-unverified",
            "draft",
            "proposed",
            "needs_review",
            "open",
            "in_progress",
        ):
            source_state = "candidate"
        md = e["md"] or ""
        blocks = grouped.get(e["id"], [])
        rows = [
            (o["category"] or "note", o["content"], "obs:" + str(o["id"]))
            for o in blocks
        ]
        extra = settings.get("extract", {}).get(ref, [])
        for part in extra:
            matching = next(
                ((n, line) for n, line in paragraphs(md) if part["contains"] in line),
                None,
            )
            if matching:
                rows.append((part["category"], matching[1], "line:" + str(matching[0])))
        if not rows:
            rows = [
                ("document", line, "line:" + str(n))
                for n, line in list(paragraphs(md))[:1]
            ]
        if not rows:
            rows = [("document", title, "title")]
        documents[ref] = {
            "scope": scope,
            "acl": acl,
            "guards": guards,
            "state": source_state,
            "title": title,
            "md": md if ref in method_refs else "",
            "blocks": [],
        }
        for cat, raw, anchor in rows:
            body = clean(raw)
            if not body:
                continue
            category = cat.casefold()
            is_rule = (
                category in {"requirement", "constraint", "preference"}
                or category == "decision"
                and any(
                    w in body
                    for w in (
                        "必须",
                        "不得",
                        "仅在",
                        "只在",
                        "不能",
                        "只优化",
                        "固定",
                        "用户明确",
                    )
                )
            )
            policy = next(
                (
                    p
                    for p in settings.get("rules", {}).get(ref, [])
                    if p["contains"] in body
                ),
                None,
            )
            layer = (
                "rules"
                if policy or is_rule
                else (
                    "project"
                    if category
                    in {
                        "decision",
                        "lesson",
                        "fact",
                        "finding",
                        "pitfall",
                        "remedy",
                        "scope",
                        "implementation",
                        "口径",
                    }
                    else "evidence"
                )
            )
            status = source_state
            if source_state != "current":
                layer = "evidence"
            if e["note_type"] == "knowledge_page" and not archived:
                status = "needs_review"
                layer = "evidence"
            card_scope = (policy or {}).get("project", scope)
            data = {
                "source_title": title,
                "title": title,
                "text": body,
                "category": category,
                "state": status,
                "acl": sorted(set(acl + [card_scope])),
                "guards": guards,
                "cues": (policy or {}).get("triggers", []),
                "triggers": (policy or {}).get("triggers", []),
                "applies_to": (policy or {}).get("applies_to", []),
            }
            start = md.find(raw)
            line = md[:start].count("\n") + 1 if start >= 0 else None
            block = {
                "source": ref,
                "title": title,
                "project": card_scope,
                "anchor": anchor,
                "line": line,
                "quote": body,
                "source_updated": str(e["updated_at"]),
            }
            data["evidence"] = [block]
            annotations = list(vault_claims.declared(meta, body))
            if annotations:
                import hashlib
                data["statement_revision"] = hashlib.sha256(encoded(annotations).encode()).hexdigest()
            key = ref_key(source_project, e["external_id"], anchor)
            matches = previous_blocks.get((ref, category, body), [])
            if key not in matches and len(matches) == 1 and matches[0] not in seen:
                key = matches[0]
            revision = save(key, layer, card_scope, ref, data)
            vault_claims.index_card(db, store, team, key, revision, card_scope, ref, data, meta)
            documents[ref]["blocks"].append((body, dict(block, category=category)))
    method_count = 0
    for schema in settings.get("schemas", []):
        supports = {}
        for ref, doc in documents.items():
            admissible = (
                {"current", "candidate"}
                if schema.get("allow_candidate")
                else {"current"}
            )
            if doc["state"] not in admissible or doc["scope"] in (
                "待定范围",
                "preferences",
                "knowledge-pages",
                "memory-facts",
            ):
                continue
            for body, block in doc["blocks"]:
                if (
                    schema.get("categories")
                    and block["category"] not in schema["categories"]
                ):
                    continue
                sentences = re.split(r"[。！？\n]", body.casefold())
                match = next(
                    (
                        s
                        for s in sentences
                        if len(s) <= 320
                        and all(
                            any(term.casefold() in s for term in options)
                            for options in schema["conditions"]
                        )
                    ),
                    None,
                )
                if match:
                    prev = supports.get(doc["scope"])
                    if prev is None or (
                        doc["state"] == "current"
                        and documents[prev["source"]]["state"] != "current"
                    ):
                        supports[doc["scope"]] = {"source": ref, "quote": body}
                    break
        if len(supports) >= 2:
            methods.append(
                dict(
                    schema, id="schema/" + schema["id"], sources=list(supports.values())
                )
            )
    for method in methods:
        evidence = []
        scopes = set()
        acl = set()
        guards = []
        origin = method.get("origin")
        if origin:
            declaring = documents.get(origin)
            if not declaring or declaring["state"] == "historical":
                continue
            acl.update(declaring["acl"])
            guards.extend(declaring["guards"])
        for support in method["sources"]:
            doc = documents.get(support["source"])
            if not doc or (
                doc["state"] == "historical" and not support.get("historical_case")
            ):
                break
            needle = support["quote"]
            block = next((b for body, b in doc["blocks"] if needle in body), None)
            if block is None:
                line = next(
                    ((n, s) for n, s in paragraphs(doc["md"]) if needle in s), None
                )
                if line:
                    block = {
                        "source": support["source"],
                        "title": doc["title"],
                        "project": doc["scope"],
                        "anchor": "line:" + str(line[0]),
                        "line": line[0],
                        "quote": clean(line[1])[:6000],
                    }
            if block is None:
                break
            evidence.append(dict(block, source_state=doc["state"]))
            scopes.add(doc["scope"])
            acl.update(doc["acl"])
            guards.extend(doc["guards"])
        else:
            if len(scopes) < 2 or "待定范围" in scopes:
                continue
            data = {
                "source_title": method["title"],
                "title": method["title"],
                "category": "method",
                "state": "candidate",
                "text": method["procedure"] + "\n适用边界：" + method["boundary"],
                "acl": sorted(acl),
                "guards": guards,
                "cues": method["cues"],
                "applies_to": sorted(scopes),
                "evidence": evidence,
            }
            uri = "method:" + method["id"]
            if origin:
                data["origin"] = origin
            save(uri, "methods", "跨项目", uri, data)
            method_count += 1
    for missing in active.keys() - seen:
        db.execute(
            "UPDATE vc_entries SET invalid_at=? WHERE team=? AND key=? AND invalid_at IS NULL",
            (stamp, team, missing),
        )
    db.execute("DELETE FROM vc_links WHERE team=?", (team,))
    # The old importer created these task labels from source IDs. Keep their identity
    # after an observation is edited or removed so its old use cannot become an adoption.
    import_keys = []
    for e in sources:
        ref = e["permalink"] or e["file_path"]
        if ref not in bindings:
            continue
        import_keys.append((team, ref, f"{e['note_type']} #{e['id']}", "document"))
        for obs in grouped.get(e["id"], []):
            label = f"{(obs['category'] or 'note').lower()} · #{obs['id']}"
            import_keys.append((team, ref, label, "observation"))
    db.executemany("INSERT OR IGNORE INTO vc_import_keys VALUES(?,?,?,?)", import_keys)
    db.executemany(
        "INSERT OR IGNORE INTO vc_links VALUES(?,?,?,?)",
        ((team, f, k, t) for f, t, k in links if f in documents and t in documents),
    )
    import org_task_bridge
    from org_memory_freshness import retire_note_imports
    retire_note_imports(db,team)
    terminal_tasks=org_task_bridge.sync(db,team,settings)
    return {
        "terminal_tasks":terminal_tasks,
        "documents": len(documents),
        "conclusions": len(seen),
        "methods": method_count,
        "new_revisions": created,
        "retired": len(active.keys() - seen),
    }


@lru_cache(maxsize=4)
def _sanitizer(path, modified):
    return runpy.run_path(path)["clean_text"]


def sync(reg, team, source_db, source_project, settings_path, sanitizer_dir):
    # Only the host configures file locations; none come from the member API.
    path = Path(sanitizer_dir).resolve() / "capture_sanitizer.py"
    clean_text = _sanitizer(str(path),path.stat().st_mtime_ns)

    settings = json.loads(Path(settings_path).read_text(encoding="utf-8-sig"))
    source = sqlite3.connect(Path(source_db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        source.execute("BEGIN")
        return rebuild(reg, source, team, source_project, settings, clean_text)
    finally:
        source.close()


class CatalogMonitor:
    """Use SQLite's connection-local data_version on the workbench's existing maintenance cadence."""
    def __init__(self, registry):
        self.registry = registry
        self.watched = {}

    def close(self):
        for _,connection,_ in self.watched.values():
            connection.close()
        self.watched.clear()

    def update(self):
        with self.registry.transaction(write=False) as db:
            bindings = list(db.execute("SELECT team,source_db,source_project,settings,sanitizer FROM vc_bindings"))
        updated=[]
        active={row[0] for row in bindings}
        for removed in set(self.watched)-active:
            self.watched.pop(removed)[1].close()
        for team,name,project,settings,sanitizer in bindings:
            path=Path(name).resolve()
            stat=path.stat()
            identity=(str(path),stat.st_dev,stat.st_ino)
            previous=self.watched.get(team)
            if previous is None or previous[0]!=identity:
                if previous:previous[1].close()
                connection=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,check_same_thread=False)
                previous=self.watched[team]=(identity,connection,None)
            _,connection,last=previous
            marker=(connection.execute("PRAGMA data_version").fetchone()[0],project,
                    settings,Path(settings).stat().st_mtime_ns,
                    sanitizer,(Path(sanitizer)/"capture_sanitizer.py").stat().st_mtime_ns)
            if last!=marker:
                updated.append(sync(self.registry,team,name,project,settings,sanitizer))
                self.watched[team]=(identity,connection,marker)
        return updated


def main():
    from org_rules import OrgRegistry

    parser = argparse.ArgumentParser(
        description="Reconcile the main vault with an existing workbench"
    )
    for arg in ("db", "source-db", "team", "settings", "sanitizer"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--source-project", default="main")
    p = parser.parse_args()
    registry = OrgRegistry(p.db)
    result = sync(
        registry, p.team, p.source_db, p.source_project, p.settings, p.sanitizer
    )
    with registry.transaction() as db:
        db.execute(
            "INSERT OR REPLACE INTO vc_bindings VALUES(?,?,?,?,?)",
            (
                p.team,
                str(Path(p.source_db).resolve()),
                p.source_project,
                str(Path(p.settings).resolve()),
                str(Path(p.sanitizer).resolve()),
            ),
        )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
