"""Local assertion ledger. Only source-bound decisions can change current knowledge."""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import re
from uuid import uuid4

from admission import canonical_scope, current_content, attach
from knowledge_lifecycle import applicability, instant, intervals_overlap, key, recorded_at, source_hash

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS knowledge_assertion_revisions(
        revision_id INTEGER PRIMARY KEY AUTOINCREMENT, fact_key TEXT NOT NULL, scope TEXT NOT NULL,
        applicability_json TEXT NOT NULL, subject TEXT, predicate TEXT, value_text TEXT NOT NULL,
        polarity TEXT NOT NULL, valid_from TEXT, valid_until TEXT, recorded_from TEXT NOT NULL,
        recorded_until TEXT, status TEXT NOT NULL, predecessor_id INTEGER, source_permalink TEXT NOT NULL,
        source_hash TEXT NOT NULL, review_id INTEGER, authority_class TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS knowledge_assertion_evidence(
        revision_id INTEGER NOT NULL, source_permalink TEXT NOT NULL, source_hash TEXT NOT NULL,
        span_text TEXT, added_at TEXT NOT NULL, PRIMARY KEY(revision_id,source_permalink))""",
    """CREATE TABLE IF NOT EXISTS knowledge_dedup_candidates(
        candidate_id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, source_path TEXT NOT NULL,
        target_path TEXT NOT NULL, tier TEXT NOT NULL, similarity REAL, proposed_action TEXT NOT NULL,
        reason TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
        UNIQUE(scope,source_path,target_path,tier))""",
    """CREATE INDEX IF NOT EXISTS assertion_source ON knowledge_assertion_evidence(source_permalink,source_hash)""",
    """CREATE INDEX IF NOT EXISTS assertion_scope ON knowledge_assertion_revisions(scope,fact_key,recorded_until)""",
)


_json = json.JSONEncoder(ensure_ascii=False, sort_keys=True, default=str, allow_nan=False).encode


def ensure_schema(db, schema=SCHEMA):
    for sql in schema:
        db.execute(sql)


@contextmanager
def transaction(db):
    """Acquire the writer before checking an identity. Preserve the caller's transaction."""
    nested = db.in_transaction
    name = "lifecycle_" + uuid4().hex
    db.execute("SAVEPOINT " + name if nested else "BEGIN IMMEDIATE")
    try:
        yield
        if nested:
            db.execute("RELEASE " + name)
        else:
            db.commit()
    except BaseException:
        if nested:
            db.execute("ROLLBACK TO " + name)
            db.execute("RELEASE " + name)
        else:
            db.rollback()
        raise


def tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def invalidate_dependents(db, paths_or_permalinks):
    names = tables(db)
    targets = set(paths_or_permalinks)
    if not targets:
        return
    if "memory_catalog_state" in names:
        db.execute("UPDATE memory_catalog_state SET revision=revision+1")
    if "memory_catalog_notes" in names:
        for target in list(targets):
            for path, link in db.execute(
                "SELECT path,permalink FROM memory_catalog_notes WHERE path=? OR permalink=?",
                (target, target),
            ):
                targets.update((path, link))
    targets.discard(None)

    def affected(raw):
        if not raw:
            return True  # legacy cache without source bindings
        return any(
            json.dumps(t, ensure_ascii=ascii_only) in raw for t in targets for ascii_only in (False, True)
        )

    if "memory_page_current" in names:
        if "memory_page_versions" in names:
            pages = db.execute("""SELECT c.name,v.payload FROM memory_page_current c
                LEFT JOIN memory_page_versions v ON c.name=v.name AND c.version=v.id""").fetchall()
            db.executemany(
                "UPDATE memory_page_current SET invalid_reason='stale' WHERE name=?",
                [(name,) for name, payload in pages if affected(payload)],
            )
        else:
            db.execute("UPDATE memory_page_current SET invalid_reason='stale'")
    if "memory_hook_deliveries" in names:
        rows = db.execute("SELECT receipt,bindings,output FROM memory_hook_deliveries").fetchall()
        expired = [(r,) for r, b, o in rows if affected(b) or (o and affected(o))]
        if "memory_hook_spans" in names:
            db.executemany("DELETE FROM memory_hook_spans WHERE receipt=?", expired)
        db.executemany("DELETE FROM memory_hook_deliveries WHERE receipt=?", expired)
    if {"memory_topic_points", "memory_topic_dirty"} <= names:
        db.executemany(
            """INSERT OR IGNORE INTO memory_topic_dirty
            SELECT partition FROM memory_topic_points WHERE path=?""",
            [(p,) for p in targets],
        )


def _time(value=None):
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    return instant(value).isoformat()


def normalize_typed_value(text):
    raw = " ".join(str(text).split())
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*([a-zA-Z]*)", raw)
    if not match:
        return ("literal", raw)
    value, unit = match.groups()
    number = Decimal(value)
    durations = {
        "ms": Decimal(".001"),
        "s": 1,
        "sec": 1,
        "secs": 1,
        "second": 1,
        "seconds": 1,
        "min": 60,
        "mins": 60,
        "minute": 60,
        "minutes": 60,
        "h": 3600,
        "hour": 3600,
        "hours": 3600,
    }
    if not unit:
        return ("number", number)
    if unit in durations:
        return ("seconds", number * durations[unit])
    # Explicit KB is the legacy 1024-byte spelling. kB and SI multiples use 1000.
    sizes = {
        "B": 1,
        "byte": 1,
        "bytes": 1,
        "KB": 1024,
        "kB": 1000,
        "MB": 10**6,
        "GB": 10**9,
        "KiB": 1024,
        "MiB": 1024**2,
        "GiB": 1024**3,
    }
    if unit in sizes:
        return ("bytes", number * sizes[unit])
    return ("literal", raw)


def extract_polarity(text):
    return (
        "negative"
        if re.search(
            r"禁止|不得|不允许|不能|\b(?:not|never|cannot|forbid(?:s|den)?|prohibited)\b|n't\b",
            str(text),
            re.I,
        )
        else "positive"
    )


def query_assertions(db, *, scope, effective_at=None, known_at=None):
    ensure_schema(db)
    effective, known = _time(effective_at), _time(known_at)
    cursor = db.execute(
        """SELECT * FROM knowledge_assertion_revisions WHERE scope=?
        AND (valid_from IS NULL OR valid_from<=?) AND (valid_until IS NULL OR ?<valid_until)
        AND recorded_from<=? AND (recorded_until IS NULL OR ?<recorded_until)
        ORDER BY revision_id""",
        (canonical_scope(scope), effective, effective, known, known),
    )
    return [dict(zip((d[0] for d in cursor.description), r)) for r in cursor]


def _claim(note, hashes=None):
    m = {**note["meta"], **note.get("_effective_meta", {})}
    proof = note.get("_admission", {})
    body = current_content(note)
    subject, predicate = m.get("subject"), m.get("predicate")
    fact = m.get("fact_key") or (
        json.dumps([key(subject), key(predicate)]) if subject and predicate else None
    )
    value = str(m["value"]) if m.get("value") is not None else body
    if not fact:
        directive = re.fullmatch(r"(?:禁止|不得|不允许|不能|允许)([^。！？\n]+)[。]?", value.strip())
        if directive:
            fact = "directive/" + directive[1]
    status = key(m.get("status"))
    authority = "ordinary"
    if m.get("automatic_capture") or status == "experimental":
        authority = "capture"
    elif status == "verified" and (
        m.get("type") in ("decision", "correction", "user_decision") or m.get("authority") == "user"
    ):
        authority = "decision"
    start, end = m.get("valid_from"), m.get("valid_until") or m.get("valid_to")
    if start and end and instant(start) >= instant(end):
        raise ValueError("empty validity interval")
    return dict(
        note=note,
        meta=m,
        scope=canonical_scope(note["scope"]),
        app=applicability(m),
        fact=key(fact),
        subject=subject,
        predicate=predicate,
        value=value,
        typed=("version", value) if key(predicate) == "version" else normalize_typed_value(value),
        polarity=extract_polarity(value + " " + body),
        start=_time(start) if start else None,
        end=_time(end) if end else None,
        link=note["permalink"],
        digest=source_hash(note, hashes),
        review=proof.get("review_id"),
        authorized=proof.get("decision") == "accepted"
        and bool(body)
        and not note.get("_retention_state")
        and canonical_scope(note["scope"]) != "unknown",
        authority=authority,
        event=m.get("source_event") or m.get("memory_event"),
    )


def _find(db, claim):
    row = db.execute(
        """SELECT r.revision_id,r.status,r.recorded_from FROM knowledge_assertion_revisions r
        JOIN knowledge_assertion_evidence e USING(revision_id) WHERE e.source_permalink=? AND e.source_hash=?
        AND r.scope=? AND r.recorded_until IS NULL ORDER BY r.revision_id DESC LIMIT 1""",
        (claim["link"], claim["digest"], claim["scope"]),
    ).fetchone()
    return row


def _evidence(db, rev, c, now):
    db.execute(
        """INSERT OR IGNORE INTO knowledge_assertion_evidence
        VALUES(?,?,?,NULL,?)""",
        (rev, c["link"], c["digest"], now),
    )


def _insert(db, c, now, status="ACTIVE", predecessor=None):
    rid = db.execute(
        """INSERT INTO knowledge_assertion_revisions(
        fact_key,scope,applicability_json,subject,predicate,value_text,polarity,valid_from,valid_until,
        recorded_from,status,predecessor_id,source_permalink,source_hash,review_id,authority_class)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            c["fact"] or c["link"],
            c["scope"],
            c["app"],
            c["subject"],
            c["predicate"],
            c["value"],
            c["polarity"],
            c["start"],
            c["end"],
            now,
            status,
            predecessor,
            c["link"],
            c["digest"],
            c["review"],
            c["authority"],
        ),
    ).lastrowid
    _evidence(db, rid, c, now)
    return rid


def _passage_vector(raw):
    """Use the same whole-document pooling as topic navigation."""
    from memory_runtime import decode_vectors
    if isinstance(raw, memoryview) and raw.format in ("f", "d"):
        return raw
    try:
        rows = decode_vectors(raw)
        if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
            return None
        if len(rows) == 1:
            return rows[0] if math.isfinite(math.hypot(*rows[0])) else None
        from array import array
        from knowledge_navigation import document_vector
        from knowledge_topics import _unit
        units = [_unit(row) for row in rows]
        if all(units):
            return array("f", document_vector(units))
    except (TypeError, ValueError, OverflowError, KeyError, RecursionError):
        return None


def _similarity(vectors, a, b):
    if not vectors or a.get("vector_model") != b.get("vector_model"):
        return None
    x, y = (vectors.get(c["note"]["path"], vectors.get(c["link"])) for c in (a, b))
    if x is None or y is None or len(x) != len(y):
        return None
    norm = math.hypot(*x) * math.hypot(*y)
    if not norm or not math.isfinite(norm):
        return None
    return sum(i * j for i, j in zip(x, y)) / norm


def _action(a, b, score):
    same_fact = a["fact"] and a["fact"] == b["fact"]
    similar = score is not None and score >= 0.94
    same_value = a["typed"] == b["typed"] and a["polarity"] == b["polarity"]
    exact = same_value and (
        same_fact
        or (
            not a["fact"]
            and not b["fact"]
            and key(current_content(a["note"])) == key(current_content(b["note"]))
        )
    )
    if a["scope"] != b["scope"]:
        return "TRANSFER_CANDIDATE" if exact or similar else None
    if not (same_fact or exact or similar):
        return "REVIEW_CANDIDATE" if score is not None and score >= 0.86 else None
    if a["app"] != b["app"]:
        return "SPLIT"
    if not intervals_overlap(a["meta"], b["meta"]):
        return None
    if same_value and (a["link"] == b["link"] or a["event"] and a["event"] == b["event"]):
        return "NOOP"
    if (
        not same_fact
        and not exact
        and not (
            similar
            and same_value
            and not (a["fact"] and b["fact"])
            and a["meta"].get("value") is not None
            and b["meta"].get("value") is not None
        )
    ):
        return "REVIEW_CANDIDATE"
    from project_lifecycle import machine_managed

    if not machine_managed(b["note"]["meta"]):
        return "PROPOSE"
    if same_value:
        if (a["start"], a["end"]) != (b["start"], b["end"]):
            return "SPLIT"
        return "MERGE"
    dates = recorded_at(a["meta"]), recorded_at(b["meta"])
    newer = all(dates) and dates[0] > dates[1]
    if a["authority"] == "decision" and (b["authority"] != "decision" or newer):
        return "SUPERSEDE"
    return "CONFLICT"


def _close(db, row, old, new, stamp):
    if stamp < row[2]:
        raise ValueError("out of order correction")
    db.execute(
        "UPDATE knowledge_assertion_revisions SET recorded_until=? WHERE revision_id=?", (stamp, row[0])
    )
    # Preserve what was known before the correction. Carry the unaffected effective
    # interval(s) forward in the new recorded-time slice.
    fragments = []
    if new["start"] and (not old["start"] or old["start"] < new["start"]):
        fragments.append(dict(old, end=new["start"]))
    if new["end"] and (not old["end"] or old["end"] > new["end"]):
        fragments.append(dict(old, start=new["end"]))
    for fragment in fragments:
        rid = _insert(db, fragment, stamp, predecessor=row[0])
        db.execute(
            """INSERT OR IGNORE INTO knowledge_assertion_evidence
            SELECT ?,source_permalink,source_hash,span_text,added_at FROM knowledge_assertion_evidence
            WHERE revision_id=?""",
            (rid, row[0]),
        )


def _resolve(db, a, existing, vectors, stamp):
    if not a["authorized"]:
        return {"action": "PROPOSE", "reason": "admission_required"}
    prior = _find(db, a)
    if prior:
        return {"action": "NOOP", "revision_id": prior[0]}
    matches = []
    for b in existing:
        if not b["authorized"]:
            continue
        score = _similarity(vectors, a, b)
        action = _action(a, b, score)
        if action in {"SUPERSEDE", "CONFLICT", "MERGE"}:
            prior = _find(db, b)
            if prior:
                slices = db.execute(
                    """SELECT valid_from,valid_until FROM knowledge_assertion_revisions r
                    JOIN knowledge_assertion_evidence e USING(revision_id) WHERE e.source_permalink=?
                    AND e.source_hash=? AND r.scope=? AND r.recorded_until IS NULL""",
                    (b["link"], b["digest"], b["scope"]),
                ).fetchall()
                if not any(
                    intervals_overlap(a["meta"], dict(valid_from=s, valid_until=e)) for s, e in slices
                ):
                    continue
            elif db.execute(
                """SELECT 1 FROM knowledge_assertion_evidence e
                    JOIN knowledge_assertion_revisions r USING(revision_id)
                    WHERE e.source_permalink=? AND e.source_hash=? AND r.scope=?""",
                (b["link"], b["digest"], b["scope"]),
            ).fetchone():
                continue
        if action:
            matches.append((action, b, score))
    priority = (
        "NOOP",
        "PROPOSE",
        "CONFLICT",
        "SUPERSEDE",
        "MERGE",
        "REVIEW_CANDIDATE",
        "TRANSFER_CANDIDATE",
        "SPLIT",
    )
    action, b, score = min(matches, key=lambda m: priority.index(m[0]), default=("ADD", None, None))
    result = {"action": action}
    if action == "NOOP":
        if not _find(db, b):
            _insert(db, b, stamp)
        return result
    if action in {"PROPOSE", "REVIEW_CANDIDATE", "TRANSFER_CANDIDATE"}:
        tier = {"PROPOSE": "owner", "REVIEW_CANDIDATE": "semantic", "TRANSFER_CANDIDATE": "transfer"}[action]
        db.execute(
            """INSERT OR IGNORE INTO knowledge_dedup_candidates
            (scope,source_path,target_path,tier,similarity,proposed_action,reason,created_at)
            SELECT ?,?,?,?,?,?,?,? WHERE (SELECT count(*) FROM knowledge_dedup_candidates
            WHERE scope=? AND state='pending')<512""",
            (
                a["scope"],
                a["note"]["path"],
                b["note"]["path"],
                tier,
                score,
                action,
                "owner review required",
                stamp,
                a["scope"],
            ),
        )
        return result
    if action in {"ADD", "SPLIT"}:
        if b and not _find(db, b):
            _insert(db, b, stamp)
        result["revision_id"] = _insert(db, a, stamp)
        return result
    row = _find(db, b)
    if not row:
        old_time = recorded_at(b["meta"])
        _insert(db, b, min(stamp, _time(old_time)) if old_time else stamp)
        row = _find(db, b)
    if action == "MERGE":
        _evidence(db, row[0], a, stamp)
        result["revision_id"] = row[0]
        result["evidence_sources"] = [
            r[0]
            for r in db.execute(
                "SELECT source_permalink FROM knowledge_assertion_evidence WHERE revision_id=?", (row[0],)
            )
        ]
    else:
        if action == "SUPERSEDE":
            _close(db, row, b, a, stamp)
            result["revision_id"] = _insert(db, a, stamp, predecessor=row[0])
        else:
            if row[1] != "DISPUTED":
                if stamp < row[2]:
                    raise ValueError("out of order dispute")
                db.execute(
                    "UPDATE knowledge_assertion_revisions SET recorded_until=? WHERE revision_id=?",
                    (stamp, row[0]),
                )
                disputed = _insert(db, b, stamp, "DISPUTED", row[0])
                db.execute(
                    """INSERT OR IGNORE INTO knowledge_assertion_evidence
                    SELECT ?,source_permalink,source_hash,span_text,added_at FROM knowledge_assertion_evidence
                    WHERE revision_id=?""",
                    (disputed, row[0]),
                )
            result["revision_id"] = _insert(db, a, stamp, "DISPUTED")
        invalidate_dependents(db, [a["link"], b["link"], a["note"]["path"], b["note"]["path"]])
    return result


def resolve_candidate(db, incoming_note, existing_notes, *, vectors=None, now=None):
    ensure_schema(db)
    with transaction(db):
        notes = [incoming_note, *existing_notes]
        if "admission_reviews" in tables(db):
            # Never accept an earlier in-memory review after withdrawal or a scope change.
            fresh = attach(db, notes)
            for old, note in zip(notes, fresh):
                if old.get("_admission", {}).get("review_id") != note["_admission"]["review_id"]:
                    note["_admission"]["decision"] = "candidate"
            notes = fresh
        if vectors:
            vectors = {k: _passage_vector(v) if isinstance(v, (str, bytes, memoryview)) else v
                       for k, v in vectors.items()}
        return _resolve(db, _claim(notes[0]), map(_claim, notes[1:]), vectors, _time(now))


def scan_duplicates(memory, *, scope=None, now=None):
    """Use already indexed local vectors. No inference or generation on the scan path."""
    from array import array
    from memory_runtime import vector_version

    db = memory.db
    with memory.lock, memory._catalog_read(), transaction(db):
        ensure_schema(db)
        vectors = {}
        names = tables(db)
        if "memory_document_topics" in names:
            for path, blob in db.execute("""SELECT d.path,d.vector FROM memory_document_topics d
                    JOIN memory_catalog_notes n USING(path,version)"""):
                vectors[path] = array("f", blob)
        hashes = {}
        notes = memory._source_view(reviewed_only=False, hashes=hashes)
        requested = canonical_scope(memory.resolve_scope(scope)) if scope else None
        notes.sort(key=lambda n: n["_admission"].get("review_id") or 0)
        claims = [
            _claim(n, hashes)
            for n in notes
            if n["_admission"]["decision"] == "accepted"
            and not n.get("_retention_state")
            and not n["meta"].get("historical")
        ]
        # Prefer existing document topics. Only compare passage caches from
        # the same model and the exact source and review used for this scan.
        if "memory_vectors" in names:
            missing = {c["note"]["path"]: c for c in claims if c["note"]["path"] not in vectors}
            paths = list(missing)
            for start in range(0, len(paths), 128):
                chunk = paths[start:start+128]
                params = ",".join("?" for _ in chunk)
                for path, source, version, model, raw in db.execute(f"""
                        SELECT v.path,n.version,v.version,v.model,v.vector FROM memory_vectors v
                        JOIN memory_catalog_notes n USING(path) WHERE v.path IN ({params})""", chunk):
                    claim = missing.get(path)
                    if not claim or not model or version != vector_version(claim["note"], source):
                        continue
                    vector = _passage_vector(raw)
                    if vector is not None:
                        vectors[path] = vector
                        claim["vector_model"] = model
                        del missing[path]
        existing = [c for c in claims if requested and c["scope"] != requested]
        counts = Counter()
        stamp = _time(now)
        for c in claims:
            if requested and c["scope"] != requested:
                continue
            result = _resolve(db, c, existing, vectors, stamp)
            counts[result["action"]] += 1
            existing.append(c)
        return {"scope": requested, "counts": dict(counts)}


def attach_resolutions(db, notes, *, hashes=None):
    """Bind suppressions to exact originals. An unrelated edit cannot inherit them."""
    if "knowledge_assertion_revisions" not in tables(db):
        return
    active, closed, disputed = set(), set(), set()
    now = _time()
    for scope, link, digest, end, start, until, status in db.execute(
        """SELECT r.scope,e.source_permalink,
            e.source_hash,r.recorded_until,r.valid_from,r.valid_until,r.status FROM knowledge_assertion_revisions r
            JOIN knowledge_assertion_evidence e USING(revision_id) WHERE r.recorded_from<=?""",
        (now,),
    ):
        if (not start or start <= now) and (not until or now < until):
            (closed if end and end <= now else active).add((scope, link, digest))
            if status == "DISPUTED" and (not end or end > now):
                disputed.add((scope, link, digest))
    suppressed = closed - active
    if suppressed or disputed:
        for n in notes:
            identity = canonical_scope(n["scope"]), n["permalink"], source_hash(n, hashes)
            if identity in suppressed:
                n["_assertion_state"] = "superseded"
            elif identity in disputed:
                n["_assertion_state"] = "disputed"


def remove_evidence(db, link, digest):
    """Drop a purged source from every time slice, retaining independent evidence."""
    if "knowledge_assertion_revisions" not in tables(db):
        return
    ids = db.execute(
        """SELECT revision_id FROM knowledge_assertion_evidence
                        WHERE source_permalink=? AND source_hash=?""",
        (link, digest),
    ).fetchall()
    db.execute(
        "DELETE FROM knowledge_assertion_evidence WHERE source_permalink=? AND source_hash=?", (link, digest)
    )
    for (rid,) in ids:
        other = db.execute(
            """SELECT source_permalink,source_hash FROM knowledge_assertion_evidence
            WHERE revision_id=? ORDER BY added_at,source_permalink LIMIT 1""",
            (rid,),
        ).fetchone()
        if other:
            db.execute(
                """UPDATE knowledge_assertion_revisions SET source_permalink=?,source_hash=?,review_id=NULL
                WHERE revision_id=? AND source_permalink=? AND source_hash=?""",
                (*other, rid, link, digest),
            )
        else:
            db.execute("DELETE FROM knowledge_assertion_revisions WHERE revision_id=?", (rid,))
