"""Owner-derived cross-project references. Source reviews stay in the private ledger."""
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

import admission
from checkpoint_lifecycle import safe_path
from knowledge_dedup import invalidate_dependents
from knowledge_facts import ROLES, LABEL, rule as read_rule
from knowledge_transfer import (bound_to_scope, independent_evidence, method_conditions,
                                portable_sources, reviewed_methods, single_source)
from memory_runtime import markdown, parse_note
from method_equivalence import clause_key, method_key
from project_lifecycle import COLD, project_status


FOLDER = "engineering/cross-project-methods/"
OWNER = "project_method_reference_v1"


def _archive_entries(memory):
    """Read the viewer's classifications as review triggers, never as permissions."""
    try:
        path = safe_path(memory.state.parent, "archive-classification.json")
        if path.stat().st_size > 16 * 1024 * 1024:
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
                or not isinstance(data.get("vault"), str) or Path(data["vault"]) != memory.vault
                or not isinstance(data.get("entries"), dict)):
            return {}
    except (OSError, ValueError, RecursionError):
        return {}
    return {k: v for k, v in data["entries"].items()
            if isinstance(v, dict) and v.get("archived") is True and v.get("memory_scope") == "project"
            and v.get("archive_kind") in (None, "stage", "snapshot", "project")}


def _matches_archive(memory, note, entry, item):
    if not entry:
        return False
    raw = entry.get("project_key")
    if not isinstance(raw, str) or ".." in raw.replace("\\", "/").split("/"):
        return False
    if admission.canonical_scope(memory.resolve_scope(raw)) != item["scope"]:
        return False
    if "review" in entry and (type(entry["review"]) is not int or entry["review"] != item["review"]):
        return False
    if "catalog_version" in entry and entry["catalog_version"] != memory.catalog.source_version(note["path"]):
        return False
    try:
        stamp = safe_path(memory.vault, note["path"]).stat()
    except (OSError, ValueError):
        return False
    return (type(entry.get("mtime_ns")) is int and entry["mtime_ns"] == stamp.st_mtime_ns
            and type(entry.get("size")) is int and entry["size"] == stamp.st_size)


def _covered(note, item, key):
    """A curated lesson already covering this whole rule wins over another generated copy."""
    if method_conditions(note) != item["conditions"]:
        return False
    body = admission.current_content(note)
    parsed = read_rule(body, note=note)
    if parsed and parsed.get("when") and parsed.get("action"):
        return method_key(parsed, item["conditions"]) == key
    fragments = [LABEL.sub("", t.strip()) for t in re.split(r"\n|(?<=。)|(?<=\.)\s+", body) if t.strip()]
    # The owner may keep antecedent and consequence on one line.
    parts = []
    for text in fragments:
        parts.extend(re.split(r"(?<=[时前后])[，,]\s*", text, maxsplit=1))
    parts = [clause_key(part) for part in parts if part]
    terms = [clause_key(v) for role, values in item["rule"].items() if role != "verify" for v in values]
    return any(parts[i:i+len(terms)] == terms for i in range(len(parts)))


def _desired(memory, notes, closed, archived, result):
    """Use a portable verified result directly, or corroborate an archived method."""
    # A source can change before the existing listener receives the event.
    # Recheck only paths involved in verified procedures, never rescan the vault.
    if memory._catalog_events:
        paths = [n["path"] for n in notes if isinstance(n["_admission"]["evidence"], dict)
                 and n["_admission"]["evidence"].get("review_method") == "scoped_consumer_evidence"]
        if paths and memory.catalog.synchronize(paths, verify=True):
            notes = memory._source_view(reviewed_only=True)
    from archive_methods import with_retained
    notes = with_retained(memory, notes)
    by_path = {n["path"]: n for n in notes}
    originals = [json.loads(row[0]) for row in memory.db.execute(
        """SELECT note FROM memory_catalog_notes WHERE path GLOB ? OR path IN (
             SELECT path FROM admission_reviews WHERE scope='global' AND decision IN ('accepted','reference')
               AND id IN (SELECT max(id) FROM admission_reviews GROUP BY path))""", (FOLDER + "*.md",)
    )]
    authored = [n for n in admission.attach(memory.db, originals)
                if n["meta"].get("managed_by") != "engineering-memory"
                and admission.canonical_scope(n["scope"]) == "global"
                and n["_admission"]["decision"] in ("reference", "accepted")]
    known = {n["path"] for n in originals}
    groups = defaultdict(list)
    alternatives = defaultdict(set)
    live = {scope: "active" for scope in closed}
    for path, (key, limits), item in reviewed_methods(memory, notes, project_states=live):
        note = by_path[path]
        if not bound_to_scope(memory,note,item):
            continue
        item["archived"] = item["scope"] in closed or _matches_archive(memory, note, archived.get(path), item)
        context = method_key({"when": item["rule"]["when"]}, item["conditions"])
        alternatives[context].add((key, limits))
        groups[context, key].append(item)
    desired = {}
    for (context, key), candidates in groups.items():
        if len(alternatives[context]) != 1:
            continue
        eligible = portable_sources(candidates)
        anchors = {c["scope"] for c in eligible if c["archived"]}
        single = single_source(eligible)
        if not anchors and not single:
            continue
        result["local_candidates"] += len(anchors)
        # An earlier, active copy in the same project must not displace an archived proof.
        eligible = [c for c in eligible if c["archived"] or c["scope"] not in anchors]
        support = independent_evidence(eligible, require_scope=anchors or None) or single
        if not support:
            continue
        relative = FOLDER + "方法-" + sha256(key.encode()).hexdigest()[:24] + ".md"
        # Keep a published identity when upgrading the former literal-only grouping.
        for c in eligible:
            raw = {k: v for k, v in c["rule"].items() if k != "verify"}
            old = json.dumps([raw, c["conditions"]], sort_keys=True, ensure_ascii=False)
            legacy = FOLDER + "方法-" + sha256(old.encode()).hexdigest()[:24] + ".md"
            if relative not in known and legacy in known:
                relative = legacy
        example = support[0]
        rule = example["rule"]
        if any(_covered(note, example, key) for note in authored):
            continue
        body = []
        for role in ("when", "plan", "diagnose", "action", "avoid"):
            body.extend("- [" + ROLES[role][0] + "] " + value for value in rule.get(role, []))
        for field, value in sorted(example["conditions"].items()):
            body.append("- " + field + " · " + str(value))
        common = set.intersection(*({clause_key(v) for v in c["rule"]["verify"]} for c in support))
        checks = []
        for check in rule["verify"]:
            if clause_key(check) in common:
                checks.append(check)
                common.remove(clause_key(check))
        for check in checks or ["在目标项目中独立验证适用条件、实际结果和例外。"]:
            body.append("- [验收] " + check)
        meta = dict(type="reusable_method", title=rule["action"][0][:96],
                    scope="global", status="reference", auto_inject=False, managed_by="engineering-memory",
                    permalink="main/" + relative[:-3])
        proof = dict(review_method=OWNER, source_reviews=sorted(c["review"] for c in support),
                     basis="verified_transferable_result" if len(support)==1 else "independent_project_evidence")
        desired[relative] = (markdown(meta, "\n\n".join(body) + "\n"), proof)
    return desired


def owned_reference(db, note):
    """Only the method owner can refresh a source-bound derived reference."""
    review = note["_admission"]
    proof = review.get("evidence")
    if (review["decision"] != "reference" or note["scope"] != "global"
            or not isinstance(proof, dict) or note["meta"].get("type") != "reusable_method"
            or note["meta"].get("managed_by") != "engineering-memory"):
        return False
    if proof.get("review_method") == OWNER:
        return True
    # Older listeners qualified derived methods as if they were raw event notes.
    # Only recover that one automatic transition on the identical source version.
    checks = ["source_version_bound", "original_authority_missing"]
    if (proof.get("review_method") != "original_source_qualification_v1"
            or proof.get("checks") != checks or type(proof.get("original_review_id")) is not int
            or review["reason"] != "Automatic source qualification: " + "; ".join(checks)):
        return False
    prior = db.execute(
        "SELECT id,document,decision,scope,evidence FROM admission_reviews "
        "WHERE path=? AND id<? ORDER BY id DESC LIMIT 1", (note["path"], review["review_id"])
    ).fetchone()
    if (not prior or prior["id"] != proof["original_review_id"] or prior["decision"] != "reference"
            or prior["scope"] != "global" or prior["document"] != admission.document(note)):
        return False
    previous = json.loads(prior["evidence"])
    return isinstance(previous, dict) and previous.get("review_method") == OWNER


def reconcile(memory):
    """Keep one non-authoritative reference for each supported method."""
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    result = dict(created=[], updated=[], withdrawn=[], blocked=[], local_candidates=0)
    db = memory.db
    archived = _archive_entries(memory)
    with memory.lock, memory.catalog.transaction():
        closed = {row["project_id"] for row in project_status(db) if row["state"] in COLD}
        with memory._catalog_read():
            desired = _desired(memory, memory._source_view(reviewed_only=True), closed, archived, result)
            existing = {path for (path,) in db.execute(
                "SELECT path FROM memory_catalog_notes WHERE path GLOB ?", (FOLDER + "方法-*.md",)
            ) if re.fullmatch(r"方法-[0-9a-f]{24}\.md", path[len(FOLDER):])}
            for relative in sorted(existing | desired.keys()):
                target = safe_path(memory.vault, relative)
                wanted = desired.get(relative)
                if target.exists():
                    note = admission.attach(db, [parse_note(target, memory.vault)])[0]
                    review = note["_admission"]
                    proof = review.get("evidence")
                    if not owned_reference(db, note):
                        result["blocked"].append(relative)
                        continue
                    if not wanted:
                        invalidate_dependents(db, [relative, note["permalink"]])
                        target.unlink()
                        memory.catalog_changed(target)
                        result["withdrawn"].append(relative)
                        continue
                    # Identity includes all transferable claims and exceptions. An
                    # evidence change can change the common verification only.
                    if target.read_text(encoding="utf8") != wanted[0]:
                        from memory_runtime import atomic_text
                        atomic_text(target, wanted[0])
                    elif proof == wanted[1]:
                        continue
                    action = "updated"
                elif wanted:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("x", encoding="utf8") as stream:
                        stream.write(wanted[0])
                    action = "created"
                else:
                    continue
                note = parse_note(target, memory.vault)
                admission.review(db, note, "reference", "global", "Reviewed transferable method", wanted[1])
                invalidate_dependents(db, [relative, note["permalink"]])
                memory.catalog_changed(target)
                result[action].append(relative)
    return result
