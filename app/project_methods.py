"""Owner-derived cross-project references. Source reviews stay in the private ledger."""
from collections import defaultdict
from hashlib import sha256
import json
import re

import admission
from checkpoint_lifecycle import safe_path
from knowledge_dedup import invalidate_dependents
from knowledge_facts import ROLES
from knowledge_transfer import independent_evidence, reviewed_methods
from memory_runtime import markdown, parse_note
from project_lifecycle import COLD, _PRIVATE, _scopes, project_status


FOLDER = "engineering/cross-project-methods/"
OWNER = "project_method_reference_v1"
_IDENTITY = re.compile(
    r"(?i)(?:[/\\@]|\[\[|://|[a-z0-9-]+\.(?:com|net|org|cn|local)\b|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|(?:姓名|用户名|客户名|邮箱|账号|密钥|口令|密码|令牌|电话|地址|项目名|仓库名)\s*[：:=]"
    r"|\b(?:account|project|repo|host|client|user|owner|name)\s*[:=]|[a-z0-9_-]{32,})"
)


def _publishable(item, names):
    from knowledge_index import _safe

    parts = [item["rule"], item["conditions"], sorted(item["tests"])]
    text = json.dumps(parts, ensure_ascii=False).casefold()
    return (_safe(parts) and not _PRIVATE.search(text) and not _IDENTITY.search(text)
            and not any(name in text if len(name) > 2 else
                        re.search(r"(?:项目|仓库|project|repo)\s*" + re.escape(name) + r"\b", text)
                        for name in names))


def _desired(memory, notes, closed):
    """Only identical reviewed clauses survive. Different verifications stay private."""
    # A source can change before the existing listener receives the event.
    # Recheck only paths involved in verified procedures, never rescan the vault.
    if memory._catalog_events:
        paths = [n["path"] for n in notes if isinstance(n["_admission"]["evidence"], dict)
                 and n["_admission"]["evidence"].get("review_method") == "scoped_consumer_evidence"]
        if paths and memory.catalog.synchronize(paths, verify=True):
            notes = memory._source_view(reviewed_only=True)
    by_path = {n["path"]: n for n in notes}
    originals = [json.loads(row[0]) for row in memory.db.execute(
        "SELECT note FROM memory_catalog_notes WHERE path GLOB ?", (FOLDER + "*.md",)
    )]
    authored = [admission.current_content(n) for n in admission.attach(memory.db, originals)
                if n["meta"].get("managed_by") != "engineering-memory"
                and n["_admission"]["decision"] in ("reference", "accepted")]
    groups = defaultdict(list)
    alternatives = defaultdict(set)
    live = {scope: "active" for scope in closed}
    for path, _, item in reviewed_methods(memory, notes, project_states=live):
        note = by_path[path]
        if _scopes(memory, note) != {item["scope"]}:
            continue
        rule = {k: v for k, v in item["rule"].items() if k != "verify"}
        context = json.dumps([rule["when"], item["conditions"]], sort_keys=True, ensure_ascii=False)
        key = json.dumps([rule, item["conditions"]], sort_keys=True, ensure_ascii=False)
        alternatives[context].add(key)
        groups[context, key].append(item)
    desired = {}
    for (context, key), candidates in groups.items():
        if len(alternatives[context]) != 1:
            continue
        names = {c["scope"].rsplit("/", 1)[-1].removeprefix("project:") for c in candidates}
        eligible = [c for c in candidates if _publishable(c, names)]
        support = independent_evidence(eligible, require_scope=closed)
        if not support:
            continue
        relative = FOLDER + "方法-" + sha256(key.encode()).hexdigest()[:24] + ".md"
        example = support[0]
        rule = example["rule"]
        terms = [text for role, values in rule.items() if role != "verify" for text in values]
        if any(all(text in original for text in terms) for original in authored):
            continue
        body = []
        for role in ("when", "plan", "diagnose", "action", "avoid"):
            body.extend("- [" + ROLES[role][0] + "] " + value for value in rule.get(role, []))
        for field, value in sorted(example["conditions"].items()):
            body.append("- " + field + " · " + str(value))
        checks = [v for v in rule["verify"] if all(v in c["rule"]["verify"] for c in support)]
        for check in checks or ["在目标项目中独立验证适用条件、实际结果和例外。"]:
            body.append("- [验收] " + check)
        meta = dict(type="reusable_method", title=rule["action"][0][:96],
                    scope="global", status="reference", auto_inject=False, managed_by="engineering-memory",
                    permalink="main/" + relative[:-3])
        proof = dict(review_method=OWNER, source_reviews=sorted(c["review"] for c in support))
        desired[relative] = (markdown(meta, "\n\n".join(body) + "\n"), proof)
    return desired


def reconcile(memory):
    """Keep exactly one non-authoritative card per independently corroborated method."""
    if memory.session_scope is not None:
        raise PermissionError("Owner maintenance only")
    result = dict(created=[], updated=[], withdrawn=[], blocked=[])
    db = memory.db
    with memory.lock, memory.catalog.transaction():
        closed = {row["project_id"] for row in project_status(db) if row["state"] in COLD}
        if not closed and not db.execute(
            "SELECT 1 FROM memory_catalog_notes WHERE path GLOB ? LIMIT 1", (FOLDER + "方法-*.md",)
        ).fetchone():
            return result
        with memory._catalog_read():
            desired = _desired(memory, memory._source_view(reviewed_only=True), closed) if closed else {}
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
                    if (review["decision"] != "reference" or not isinstance(proof, dict)
                            or proof.get("review_method") != OWNER or note["meta"].get("type") != "reusable_method"
                            or note["meta"].get("managed_by") != "engineering-memory"):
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
                admission.review(db, note, "reference", "global", "Independent project evidence", wanted[1])
                invalidate_dependents(db, [relative, note["permalink"]])
                memory.catalog_changed(target)
                result[action].append(relative)
    return result
