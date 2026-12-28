"""Reduce a closed project's reviewed procedure without retaining its execution log.

The owner ledger remembers only the scope-bound method. It is never a document
in the search catalog and can only support the same method as the original.
"""
from collections import Counter
from hashlib import sha256
import json

import admission
from checkpoint_lifecycle import safe_path
from knowledge_lifecycle import QUALIFIERS
from knowledge_transfer import bound_to_scope, portable_sources, reviewed_methods
from memory_runtime import parse_note


SCHEMA = """CREATE TABLE IF NOT EXISTS knowledge_compact_methods(
    operation_id TEXT PRIMARY KEY, retained TEXT, revoked_at REAL)"""
FIELDS = set(QUALIFIERS) | {
    "type", "status", "scope", "verified_at", "last_verified", "date", "review_after",
    "limitations", "constraints", "managed_by", "permalink", "title", "auto_inject",
}


def reduce_method(note, discard_numbers=None):
    """Exact paragraph accounting. Free text, tags and the archive UI cannot opt in."""
    meta = note["meta"]
    review = note["_admission"]
    proof = review["evidence"]
    if (review["decision"] != "accepted" or not isinstance(proof, dict)
            or proof.get("review_method") != "scoped_consumer_evidence"
            or meta.get("managed_by") != "engineering-memory" or meta.get("type") != "procedure"
            or set(meta) - FIELDS or set(note["_effective_meta"]) - FIELDS or note["links"]):
        return
    paragraphs = note["content"].strip().split("\n\n")
    keep, discard = proof.get("current_spans"), proof.get("archive_discard_spans", [])
    if discard_numbers is not None:
        if not all(type(i) is int and 1 <= i <= len(paragraphs) for i in discard_numbers):
            return
        discard = [paragraphs[i - 1] for i in discard_numbers]
    if (not isinstance(keep, list) or not keep or not isinstance(discard, list)
            or not all(isinstance(s, str) and s.strip() for s in keep + discard)
            or not discard or not proof.get("rule_roles") or set(keep).intersection(discard)):
        return
    remaining = [part for part in paragraphs if part not in keep]
    if Counter(remaining) != Counter(discard):
        return
    # Repeated steps can themselves be significant. Keep their exact order.
    kept = [part for part in paragraphs if part in keep]
    if kept != keep:
        return
    projection = {k: proof[k] for k in ("review_method", "current_spans", "rule_roles", "effective_metadata")}
    verification = proof["verification"]
    projection["verification"] = {"tests": sorted({
        sha256(t.strip().casefold().encode()).hexdigest() for t in verification["tests"]})}
    if verification.get("observed") in keep:
        projection["verification"]["observed"] = verification["observed"]
    if any(s in json.dumps([meta, projection], ensure_ascii=False) for s in discard):
        return
    return dict(meta=meta, proof=projection, discarded=discard_numbers)


def _note(record, reduced):
    meta, proof = reduced["meta"], reduced["proof"]
    return dict(path=record["path"], permalink=record["permalink"], scope=record["project_id"],
                title=meta.get("title") or record["path"].rsplit("/", 1)[-1][:-3], links=[],
                meta=meta, status=proof["effective_metadata"]["status"], content="\n\n".join(proof["current_spans"]),
                _compacted=True, _effective_meta=proof["effective_metadata"],
                _admission=dict(decision="accepted", review_id=record["review_id"], evidence=proof))


def with_retained(memory, notes, project=None):
    """Resolve only the exact retired revision. Never feed recall or restore a revoked source."""
    if memory.session_scope is not None or not memory.db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='knowledge_compact_methods'").fetchone():
        return notes
    rows = memory.db.execute("""SELECT q.*, c.retained FROM knowledge_compact_methods c
        JOIN knowledge_quarantine_records q USING(operation_id)
        JOIN admission_reviews a ON a.id=q.review_id AND a.path=q.path AND a.decision='accepted'
        WHERE q.state IN ('quarantined','purged') AND c.revoked_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM admission_reviews newer WHERE newer.path=q.path AND newer.id>q.review_id)
          AND NOT EXISTS (SELECT 1 FROM memory_catalog_notes WHERE path=q.path OR permalink=q.permalink)""")
    result = list(notes)
    for row in rows:
        if project is not None and row["project_id"] != project:
            continue
        if not safe_path(memory.vault, row["path"]).exists():
            result.append(_note(row, json.loads(row["retained"])))
    return result


def _owner_note(memory, note, kind, decision, review_method):
    if note["meta"].get("type") != kind or note["meta"].get("managed_by") != "engineering-memory":
        return False
    actual = parse_note(safe_path(memory.vault, note["path"]), memory.vault)
    if admission.document(actual) != admission.document(note):
        return False
    review = admission.attach(memory.db, [actual])[0]["_admission"]
    return (review["decision"] == decision and isinstance(review["evidence"], dict)
            and review["evidence"].get("review_method") == review_method)


def covered(memory, source, summary, notes, project, revision, discard_numbers=None, *, staging=False):
    """Read back both consumers and prove the reduction still yields an identical method."""
    from project_methods import OWNER, _archive_entries, _desired
    from project_lifecycle import COLD, project_status
    if not summary or not _owner_note(memory, summary, "project_retrospective", "history", "project_retrospective"):
        return
    review = source["_admission"]["review_id"]
    meta = summary["meta"]
    if (meta.get("project_id") != project or meta.get("lifecycle_revision") != revision
            or not any(dict(source=source["permalink"], review=review) in group
                       for group in meta.get("method_bindings", []))):
        return
    reduced = reduce_method(source, discard_numbers)
    if not reduced:
        return
    # A published card can lag new evidence by one listener cycle. Check the
    # current cross-project decision as well, inside the removal transaction.
    closed = {r["project_id"] for r in project_status(memory.db) if r["state"] in COLD}
    inputs = memory._source_view(reviewed_only=True)
    if staging:
        # The staging row already hides this revision from ordinary readers.
        # Compare with the verified copy while holding the owner transaction.
        inputs = [source if n["path"] == source["path"] else n for n in inputs]
    desired = _desired(memory, inputs, closed, _archive_entries(memory), dict(local_candidates=0))
    if not any(n["path"] in desired and n["scope"] == "global" and n["meta"].get("auto_inject") is False
               and _owner_note(memory, n, "reusable_method", "reference", OWNER)
               and review in n["_admission"]["evidence"].get("source_reviews", [])
               and review in desired[n["path"]][1]["source_reviews"] for n in notes):
        return
    record = dict(path=source["path"], permalink=source["permalink"], project_id=project, review_id=review)
    compact = _note(record, reduced)
    def verified(n):
        rows = list(reviewed_methods(memory, [n], project_states={project: "active"}))
        if rows:
            _, key, item = rows[0]
            if (item["standalone"] and bound_to_scope(memory, n, item) and portable_sources([item])
                    and all(s in summary["content"] for s in n["_admission"]["evidence"]["current_spans"])):
                return key, item
    before = verified(source)
    if before and before == verified(compact):
        return reduced


def validate(memory, record, original):
    """Recheck retention dependencies under the same writer lock as removal."""
    row = memory.db.execute("SELECT retained,revoked_at FROM knowledge_compact_methods WHERE operation_id=?",
                            (record["operation_id"],)).fetchone()
    if not row:
        if record.get("reason") == "reviewed_method":
            raise ValueError("retained evidence is missing")
        return
    notes = memory.notes()
    if any(n["permalink"] == record["permalink"] and n["path"] != record["path"] for n in notes):
        raise ValueError("another document now owns this identity")
    summary = next((n for n in notes if n["permalink"] == record["summary_permalink"]), None)
    if row["revoked_at"] is not None:
        raise ValueError("retained method was revoked")
    previous = json.loads(row["retained"])
    reduced = covered(memory, original, summary, notes, record["project_id"], record["lifecycle_revision"],
                      previous["discarded"], staging=record["state"] == "staging")
    if not reduced or reduced != previous:
        raise ValueError("retained method no longer supported")


def changed(memory, project, notes):
    """Keep unchanged projects incremental, but notice a hold or expired verification."""
    rows = memory.db.execute("""SELECT q.review_id FROM knowledge_compact_methods c
        JOIN knowledge_quarantine_records q USING(operation_id)
        WHERE project_id=? AND q.state IN ('quarantined','purged')""", (project,))
    reviews = {r[0] for r in rows}
    if not reviews:
        return False
    prior = {x["review"] for n in notes if n["meta"].get("type") == "project_retrospective"
             and n["meta"].get("project_id") == project
             for group in n["meta"].get("method_bindings", []) for x in group if isinstance(x, dict) and "review" in x}
    retained = with_retained(memory, [], project)
    live = {item["review"] for _, _, item in reviewed_methods(memory, retained)}
    return reviews.intersection(prior) != live
