"""Versioned, project-scoped knowledge exposed through the existing member registry."""

from datetime import datetime, timezone
import json
import math
import re
from uuid import UUID, uuid5, NAMESPACE_URL

import org_access
import vault_objects
import vault_claims
import vault_verification
from org_knowledge import enum, fail, judge, num, shape, text

ACTIONS = {
    "catalog-browse",
    "catalog-detail",
    "catalog-adopt",
    "catalog-review",
    "catalog-pin",
    "catalog-attach", "catalog-download", "catalog-compare", "catalog-resolve", "catalog-verify", "catalog-related", "catalog-reconcile", "catalog-review-history",
}
LAYERS = {
    "rules",
    "project",
    "methods",
    "evidence",
    "frequent",
    "review",
    "comparisons",
    "source",
    "history",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS vc_entries(
 team TEXT NOT NULL, key TEXT NOT NULL, revision INTEGER NOT NULL,
 layer TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL, data TEXT NOT NULL,
 valid_at TEXT NOT NULL, invalid_at TEXT,
 PRIMARY KEY(team,key,revision));
CREATE UNIQUE INDEX IF NOT EXISTS vc_current ON vc_entries(team,key) WHERE invalid_at IS NULL;
CREATE INDEX IF NOT EXISTS vc_source ON vc_entries(team,source,invalid_at);
CREATE TABLE IF NOT EXISTS vc_links(team TEXT, parent TEXT, kind TEXT, target TEXT,
 PRIMARY KEY(team,parent,kind,target));
CREATE INDEX IF NOT EXISTS vc_backlinks ON vc_links(team,target);
CREATE TABLE IF NOT EXISTS vc_import_keys(team TEXT, source TEXT, task TEXT, kind TEXT,
 PRIMARY KEY(team,source,task,kind));
CREATE TABLE IF NOT EXISTS vc_adoptions(team TEXT,key TEXT,revision INTEGER,member TEXT,task TEXT,at TEXT,
 PRIMARY KEY(team,key,revision,member,task),
 FOREIGN KEY(team,key,revision) REFERENCES vc_entries(team,key,revision));
CREATE TABLE IF NOT EXISTS vc_reviews(team TEXT,key TEXT,revision INTEGER,member TEXT,last_review TEXT,
 stability REAL,rating TEXT,due TEXT,PRIMARY KEY(team,key,revision,member),
 FOREIGN KEY(team,key,revision) REFERENCES vc_entries(team,key,revision));
CREATE TABLE IF NOT EXISTS vc_bindings(team TEXT PRIMARY KEY, source_db TEXT, source_project TEXT, settings TEXT, sanitizer TEXT);
CREATE TABLE IF NOT EXISTS vc_pins(team TEXT,key TEXT,revision INTEGER,member TEXT,
 PRIMARY KEY(team,key,revision,member),FOREIGN KEY(team,key,revision) REFERENCES vc_entries(team,key,revision));
""" + vault_objects.SCHEMA + vault_claims.SCHEMA


def now():
    return datetime.now(timezone.utc).isoformat()


def describe_imports(db, team, view):
    """Identify source records in the legacy ledger using their original import keys."""
    imports = {
        (source, task, kind)
        for source, task, kind in db.execute(
            "SELECT source,task,kind FROM vc_import_keys WHERE team=?", (team,)
        )
    }
    if not imports:
        return view
    sources = {(r["rule"], r["version"]): r["source"] for r in view["rules"]}
    titles = {(r["scope"], r["rule"]): r["source"] for r in view["rules"]}
    associations = {
        (source, target): kind
        for source, target, kind in db.execute(
            "SELECT parent,target,kind FROM vc_links WHERE team=? AND kind IN ('relates_to','related_to')",
            (team,),
        )
    }
    for use in view["uses"]:
        source = sources.get((use["rule"], use["version"]))
        if (source, use["task"], "observation") in imports:
            use["origin"] = "imported_observation"
        elif re.fullmatch(r"[a-z_]+ · #[0-9]+", use["task"]):
            use["origin"] = "unverified_observation"
        else:
            use["origin"] = "registered_use"
    for review in view["reviews"]:
        source = sources.get((review["rule"], review["version"]))
        result = titles.get((review["scope"], review["result"]))
        if (result, review["task"], "document") not in imports:
            continue
        if review["impact"] == "indirect" and (result, source) in associations:
            review["source_relation"] = associations[result, source]
        elif result == source and review["impact"] == "direct":
            review["origin"] = "imported_document"
            if review["note"] == "历史核验记录已确认结论有效。":
                review["note_origin"] = "import_template"
    return view


def words(s):
    s = s.casefold()
    latin = re.findall(r"[a-z0-9_.-]+", s)
    chars = re.findall(r"[\u3400-\u9fff]+", s)
    return set(
        latin
        + [part[i : i + 2] for part in chars for i in range(max(1, len(part) - 1))]
    )


def current_authority(db, team, data):
    """A live withdrawal/replacement takes precedence over an imported snapshot."""
    for guard in data.get("guards", []):
        if not db.execute(
            "SELECT 1 FROM rules WHERE team=? AND rule=? AND version=? AND status=? AND scope=?",
            (team, *guard),
        ).fetchone():
            return False
    return True


def portable_record(row, data, member):
    try:
        block_id = str(UUID(row["key"]))
    except ValueError:
        block_id = str(uuid5(NAMESPACE_URL, row["key"]))
    owner = re.sub(r"[^a-z0-9._-]+", "-", member.lower()).strip("-._")[:60] or str(
        uuid5(NAMESPACE_URL, member)
    )
    entity = {
        "apiVersion": "backstage.io/v1alpha1",
        "kind": "Resource",
        "metadata": {
            "name": "knowledge-" + block_id,
            "title": data["title"],
            "annotations": {"contextrail.local/revision": str(row["revision"])},
        },
        "spec": {"type": "knowledge-" + row["layer"], "owner": "user:default/" + owner},
    }
    lines = ["- " + data["text"].replace("\n", "\n  "), "  id:: " + block_id]
    for source in data["evidence"]:
        lines.append(
            "  - "
            + source["source"]
            + " · "
            + source["anchor"]
            + " · "
            + source["quote"].replace("\n", " ")
        )
    lines.append("- ((" + block_id + "))")
    return {"backstage": entity, "logseq": "\n".join(lines)}


def operations(db, team, member, role, action, p):
    if role == "agent":
        fail(403, "知识分层工作区仅向成员开放")
    store = vault_objects.ContentStore(db, team)
    allowed = {}
    authorities = {}

    def visible(data, mode="read"):
        for scope in data["acl"]:
            pair = (scope, mode)
            if pair not in allowed:
                allowed[pair] = org_access.allowed(db, team, member, scope, mode)
            if not allowed[pair]:
                return False
        return True

    def authoritative(data):
        key = tuple(tuple(g) for g in data["guards"])
        if key not in authorities:
            authorities[key] = current_authority(db, team, data)
        return authorities[key]

    comparison = vault_claims.Comparison(db, team, store, visible, authoritative)

    def state(row, data):
        if row["invalid_at"] is not None or not authoritative(data):
            return "historical"
        return comparison.state(row["key"], row["revision"], data["state"])

    if action == "catalog-reconcile":
        from vault_reconcile import batch
        shape(p,"project queries")
        return batch(comparison,text(p["project"],140),p["queries"])
    if action == "catalog-resolve":
        return comparison.resolve(p, member, role, now())

    if action == "catalog-browse":
        shape(p, "", "project query layer offset source")
        project = text(p["project"], 140) if p.get("project") else ""
        query = text(p["query"], 400) if p.get("query") else ""
        layer = enum(p.get("layer", "frequent"), LAYERS)
        offset = p.get("offset", 0)
        if type(offset) is not int or not 0 <= offset < 10_000_000:
            fail(400, "页码无效")
        source = text(p.get("source"), 1024) if layer == "source" else ""
        return browse(
            db, team, member, project, query, layer, offset, visible, state, source, store, comparison
        )

    shape(
        p,
        "key revision",
        {
            "catalog-adopt": "task",
            "catalog-review": "rating",
            "catalog-pin": "enabled",
            "catalog-detail": "",
            "catalog-compare": "offset",
            "catalog-review-history": "offset",
            "catalog-verify": "claim",
            "catalog-related": "query",
            "catalog-attach": "name base content",
            "catalog-download": "name version",
        }[action],
    )
    row = db.execute(
        "SELECT * FROM vc_entries WHERE team=? AND key=? AND revision=?",
        (team, text(p["key"], 260), num(p["revision"])),
    ).fetchone()
    if not row:
        fail(404, "找不到指定结论版本")
    data = store.unpack(row["data"])
    if not visible(data):
        fail(404, "找不到指定结论版本")
    current_state = state(row, data)
    base = (team, row["key"], row["revision"], member)
    if action == "catalog-verify":
        return vault_verification.verify(text(p.get("claim"),1200),data,row["project"])
    if action == "catalog-related":
        query = text(p["query"],1200) if p.get("query") else ""
        return comparison.related(row["key"],row["revision"],query)
    if action in ("catalog-compare","catalog-review-history"):
        offset = p.get("offset", 0)
        if type(offset) is not int or not 0 <= offset < 10_000_000:
            fail(400, "页码无效")
        if action=="catalog-review-history":
            return comparison.history(row["key"],row["revision"],offset)
        return comparison.report(row["key"], row["revision"], offset)
    if action in ("catalog-download", "catalog-attach"):
        if action == "catalog-attach" and (not visible(data, "write") or current_state == "historical"):
            fail(403, "附件需要当前版本的写入权限")
        return vault_objects.file_action(store, base[:3], action, p, member, now())
    if action == "catalog-detail":
        relations = []
        edges = db.execute(
            """SELECT kind,target AS peer,'out' AS direction FROM vc_links WHERE team=? AND parent=?
            UNION ALL SELECT kind,parent,'in' FROM vc_links WHERE team=? AND target=?""",
            (team, row["source"], team, row["source"]),
        )
        for edge in edges if row["invalid_at"] is None else ():
            other = db.execute(
                "SELECT data FROM vc_entries WHERE team=? AND source=? AND invalid_at IS NULL LIMIT 1",
                (team, edge["peer"]),
            ).fetchone()
            if other:
                peer = json.loads(other["data"])
                if visible(peer):
                    relations.append(dict(edge, title=peer["source_title"]))
        revisions = [
            x["revision"]
            for x in db.execute(
                "SELECT revision,data FROM vc_entries WHERE team=? AND key=? ORDER BY revision DESC",
                base[:2],
            )
            if visible(json.loads(x["data"]))
        ]
        prior = next((n for n in revisions if n < row["revision"]),None)
        change = None
        if prior is not None:
            prior_raw = db.execute("SELECT data FROM vc_entries WHERE (team,key,revision)=(?,?,?)",
                                   (*base[:2],prior)).fetchone()[0]
            change = vault_verification.revision_change(store.unpack(prior_raw),data,prior,row["project"])
        statements = []
        for fact in db.execute("SELECT * FROM vc_statements WHERE (team,key,revision)=(?,?,?) ORDER BY position",base[:3]):
            item = dict(fact)
            item["qualifiers"] = json.loads(item["qualifiers"])
            statements.append(comparison.record(item | {"title":data["source_title"]}))
        body_ref = json.loads(row["data"]).get("body_ref")
        body_revisions = sum(1 for r in db.execute(
            "SELECT data FROM vc_entries WHERE team=? AND key=? AND json_extract(data,'$.body_ref')=?",
            (*base[:2], body_ref)) if visible(json.loads(r[0])))
        return {
            "storage": {"body_revisions": body_revisions},
            "change":change,
            "statement_export":vault_verification.statement_export(statements,
                 "deprecated" if current_state in ("historical","superseded_claim") else "normal"),
            "attachments": vault_objects.attachments(db,base[:3]),
            "can_attach": current_state != "historical" and visible(data, "write"),
            "can_review_comparisons": role == "reviewer" and visible(data,"review"),
            "evidence": data["evidence"],
            "relations": relations,
            "state": current_state,
            "pinned": bool(
                db.execute(
                    "SELECT 1 FROM vc_pins WHERE team=? AND key=? AND revision=? AND member=?",
                    base,
                ).fetchone()
            ),
            "exports": portable_record(row, data, member),
            "historical": current_state in ("historical","superseded_claim"),
            "revisions": revisions,
            "text": data["text"],
            "title": data["title"],
            "valid_at": row["valid_at"],
            "invalid_at": row["invalid_at"],
        }
    if action == "catalog-pin":
        if type(p.get("enabled")) is not bool:
            fail(400, "须指定置顶状态")
        if p["enabled"]:
            if (
                current_state not in ("current", "candidate")
                or row["layer"] == "evidence"
            ):
                fail(409, "仅可置顶当前工作知识")
            db.execute("INSERT OR IGNORE INTO vc_pins VALUES(?,?,?,?)", base)
        else:
            db.execute(
                "DELETE FROM vc_pins WHERE team=? AND key=? AND revision=? AND member=?",
                base,
            )
        return {"pinned": p["enabled"]}
    if not visible(data, "write"):
        fail(403, "无权登记该结论")
    if current_state not in ("current", "candidate"):
        fail(409, "该结论已失效或需要重新核对")
    at = now()
    if action == "catalog-adopt":
        task = text(p.get("task"), 300)
        db.execute(
            "INSERT OR IGNORE INTO vc_adoptions VALUES(?,?,?,?,?,?)", (*base, task, at)
        )
        return {"recorded": True}
    rating = enum(p.get("rating"), {"again", "good"})
    previous = db.execute(
        "SELECT stability FROM vc_reviews WHERE team=? AND key=? AND revision=? AND member=?",
        base,
    ).fetchone()
    # Keep scheduling separate from publication. Store stability in days; review at 90% retention.
    stability = (
        1.0 if rating == "again" else min(180, 2 * (previous[0] if previous else 1))
    )
    from datetime import timedelta

    due = (datetime.fromisoformat(at) + timedelta(days=stability)).isoformat()
    db.execute(
        "INSERT OR REPLACE INTO vc_reviews VALUES(?,?,?,?,?,?,?,?)",
        (*base, at, stability, rating, due),
    )
    return {"due": due, "rating": rating}


def browse(db, team, member, project, query, layer, offset, visible, state, source, store, comparison):
    moment = datetime.now(timezone.utc)
    ranking = {}
    for row in db.execute(
        """SELECT key,revision,task,max(at) AS at FROM vc_adoptions
            WHERE team=? AND member=? GROUP BY key,revision,task""",
        (team, member),
    ):
        age = max(
            0, (moment - datetime.fromisoformat(row["at"])).total_seconds() / 86400
        )
        if age <= 90:
            slot = ranking.setdefault((row["key"], row["revision"]), [])
            slot.append(2 ** (-math.floor(age / 30)))
    reviews = {
        (r["key"], r["revision"]): r
        for r in db.execute(
            "SELECT * FROM vc_reviews WHERE team=? AND member=?", (team, member)
        )
    }
    pins = set(
        map(
            tuple,
            db.execute(
                "SELECT key,revision FROM vc_pins WHERE team=? AND member=?",
                (team, member),
            ),
        )
    )
    projects = set()
    items = []
    tokens = words(query)
    sql = "SELECT * FROM vc_entries WHERE team=?"
    if layer != "history":
        sql += " AND invalid_at IS NULL"
    for row in db.execute(sql, (team,)):
        data = store.unpack(row["data"])
        if not visible(data):
            continue
        projects.add(row["project"])
        portable = (row["layer"] == "methods" and bool(query)) or (
            "*" in data.get("applies_to", [])
            and any(c.casefold() in query.casefold() for c in data["cues"])
        )
        if (
            project
            and project != row["project"]
            and project not in data.get("applies_to", [])
            and not portable
        ):
            continue
        if source and row["source"] != source:
            continue
        if (
            layer not in ("frequent", "review", "comparisons", "evidence", "source", "history")
            and row["layer"] != layer
        ):
            continue
        if layer == "comparisons" and not any(
            assessment in ("different_context","contradiction","unconfirmed_entity","possible_change") or decision
            for _,_,assessment,decision in comparison.pairs(row["key"],row["revision"])):
            continue
        status = state(row, data)
        archived = status in ("historical", "superseded_claim")
        if layer == "history":
            if not archived:
                continue
        elif layer == "evidence":
            if row["layer"] != "evidence" and not archived:
                continue
        elif archived and layer not in ("source","comparisons"):
            continue
        if (
            layer in ("project", "methods", "rules", "frequent")
            and status == "needs_review"
        ):
            continue
        key = (row["key"], row["revision"])
        uses = ranking.get(key, [])
        if layer == "frequent" and (
            (len(uses) < 2 and key not in pins) or row["layer"] == "evidence"
        ):
            continue
        review = reviews.get(key)
        if layer == "review" and not (
            status in ("candidate", "needs_review") or review
        ):
            continue
        if layer == "review" and review and review["due"] > moment.isoformat():
            continue
        cues = data["cues"]
        exact = (
            any(cue.casefold() in query.casefold() for cue in cues) if query else False
        )
        # Explicit scoped conditions, when present, use the same evaluator as the published policy workbench.
        if layer == "rules" and query and data.get("triggers"):
            facts = {
                "project": row["project"] if portable else (project or row["project"]),
                "operation": "match"
                if any(t.casefold() in query.casefold() for t in data["triggers"])
                else "other",
            }
            outcome, _ = judge(
                {
                    "default": "skip",
                    "clauses": [
                        {
                            "when": {"operation": "match", "project": row["project"]},
                            "outcome": "show",
                        }
                    ],
                },
                facts,
            )
            if outcome != "show":
                continue
        overlap = 0
        if tokens and not exact:
            overlap = len(
                tokens
                & words(data["title"] + " " + data["text"] + " " + row["project"])
            )
            if not overlap:
                continue
        heat = min(15, sum(uses))
        # FSRS-4.5/5 retention curve (R=0.9 at t=S) prioritizes overdue personal reviews.
        urgency = 0.0
        if layer == "review" and review:
            elapsed = max(
                0,
                (moment - datetime.fromisoformat(review["last_review"])).total_seconds()
                / 86400,
            )
            retention = (1 + (19 / 81) * elapsed / review["stability"]) ** -0.5
            urgency = 1 - retention
        score = (
            int(exact),
            overlap,
            int(key in pins),
            urgency,
            heat,
            int(data["category"] == "preference"),
        )
        items.append(
            (
                score,
                {
                    "key": key[0],
                    "revision": key[1],
                    "title": data["title"],
                    "text": data["text"],
                    "project": row["project"],
                    "layer": row["layer"],
                    "state": status,
                    "uses": len(uses),
                    "source": row["source"],
                    "category": data["category"],
                    "pinned": key in pins,
                    "due": review["due"] if review else None,
                },
            )
        )
    items.sort(
        key=lambda pair: (tuple(-n for n in pair[0]), pair[1]["title"], pair[1]["key"])
    )
    return {
        "projects": sorted(projects),
        "total": len(items),
        "offset": offset,
        "items": [i for _, i in items[offset : offset + 25]],
    }
