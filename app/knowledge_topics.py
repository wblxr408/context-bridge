"""Incremental, overlapping semantic groups in the source catalog, never a grant of access."""
import json
import math
from array import array
from uuid import uuid4

from admission import attach, canonical_scope, current_content

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_topic_queue(path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS memory_topic_dirty(partition TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS memory_topic_points(
 id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, offset INTEGER, partition TEXT,
 token TEXT NOT NULL UNIQUE, vector BLOB NOT NULL, UNIQUE(path, offset));
CREATE INDEX IF NOT EXISTS topic_partition ON memory_topic_points(partition,id);
CREATE TABLE IF NOT EXISTS memory_topic_members(
 point INTEGER, anchor INTEGER, similarity REAL, PRIMARY KEY(point,anchor));
CREATE INDEX IF NOT EXISTS topic_anchor ON memory_topic_members(anchor);
CREATE TRIGGER IF NOT EXISTS topic_remove AFTER DELETE ON memory_topic_points
BEGIN
 INSERT OR IGNORE INTO memory_topic_dirty VALUES(old.partition);
 DELETE FROM memory_topic_members WHERE point=old.id OR anchor=old.id;
END;
CREATE TRIGGER IF NOT EXISTS topic_remove_doc AFTER DELETE ON memory_catalog_notes
BEGIN
 DELETE FROM memory_topic_queue WHERE path=old.path;
 DELETE FROM memory_topic_points WHERE path=old.path;
END;
CREATE TABLE IF NOT EXISTS memory_topic_model(model TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS memory_document_topics(
    path TEXT PRIMARY KEY, version TEXT NOT NULL, vector BLOB NOT NULL);
CREATE TRIGGER IF NOT EXISTS document_topics_remove AFTER DELETE ON memory_catalog_notes
BEGIN DELETE FROM memory_document_topics WHERE path=old.path; END;
CREATE TRIGGER IF NOT EXISTS document_topics_replace AFTER UPDATE OF version ON memory_catalog_notes
BEGIN DELETE FROM memory_document_topics WHERE path=old.path; END;
"""
for _event in ("INSERT","UPDATE","DELETE"):
    SCHEMA+=f"""
    CREATE TRIGGER IF NOT EXISTS memory_topic_alias_{_event} AFTER {_event} ON admission_scope_aliases
    BEGIN
      INSERT OR IGNORE INTO memory_topic_queue SELECT path FROM memory_unit_index;
    END;
    """


def enqueue(db, path):
    db.execute("DELETE FROM memory_topic_points WHERE path=?", (path,))
    db.execute("INSERT OR IGNORE INTO memory_topic_queue VALUES(?)", (path,))


def _assign(rows):
    """Reassign only dirty partitions. No model calls during the membership update."""
    import numpy as np
    if not rows:
        return []
    vectors = np.stack([np.frombuffer(row[1], dtype=np.float32) for row in rows])
    # A representative covers close neighbours. The second pass allows a point
    # to belong to several topics, including topics discovered after that point.
    # Only adapt when at least four neighbours corroborate a local density.
    # Evaluate in blocks so a large partition never needs a full square matrix.
    coverage = np.full(len(rows), .68)
    if len(rows) >= 5:
        for start in range(0,len(rows),64):
            block = np.einsum("ij,kj->ik", vectors[start:start+64], vectors)
            for j, scores in enumerate(block):
                scores[start+j] = -1
                top = np.partition(scores,-4)[-4:]
                if min(top) >= .52:
                    density = float(np.median(top))
                    # Dense boilerplate (especially session snapshots) must
                    # not force an anchor per note. Shrink upward changes.
                    coverage[start+j] = (min(.74,.68+.25*(density-.68)) if density>.68
                                         else max(.575,density-.012))
    anchors = []
    covered = np.zeros(len(rows), dtype=bool)
    for i in range(len(rows)):
        if not covered[i]:
            anchors.append(i)
            covered |= np.einsum("ij,j->i", vectors, vectors[i]) >= np.maximum(coverage[i],coverage)
    leaders = vectors[anchors]
    links = []
    for start in range(0, len(rows), 64):
        scores = np.einsum("ij,kj->ik", vectors[start:start+64], leaders)
        for j, row in enumerate(scores):
            for col in row.argsort()[::-1][:3]:
                threshold = max(coverage[start+j], coverage[anchors[col]])
                if row[col] < min(.70, max(.57, threshold-.09)):
                    continue
                links.append((rows[start+j][0], rows[anchors[col]][0], float(row[col])))
    return links


def _group(memory, partition):
    db=memory.db
    with memory.lock:
        rows=db.execute("SELECT id,vector FROM memory_topic_points WHERE partition=? ORDER BY path,offset",
                        (partition,)).fetchall()
    # No lock while computing similarity. IDs are immutable, never reused, and
    # removing an anchor retracts its memberships immediately via the trigger.
    links=_assign(rows)
    with memory.lock,memory.catalog.transaction():
        live=db.execute("SELECT id FROM memory_topic_points WHERE partition=? ORDER BY path,offset",(partition,))
        if [r[0] for r in live]!=[r[0] for r in rows]:
            return
        if not db.execute("DELETE FROM memory_topic_dirty WHERE partition=?",(partition,)).rowcount:
            return
        db.execute("""DELETE FROM memory_topic_members WHERE point IN
                      (SELECT id FROM memory_topic_points WHERE partition=?)""", (partition,))
        db.executemany("INSERT INTO memory_topic_members VALUES (?,?,?)",links)


def _sample(pieces,items):
    """Sample distant observations without splitting a unit for delivery."""
    if len(pieces)==1:
        for start,size,kind in reversed(items):
            if kind not in {"fact","decision","finding","lesson","preference","result","observation",
                            "requirement","solution","constraint","结论","决定","事实","经验"}:
                continue
            if all(abs(start-at)>=280 for at,_,_ in pieces):
                pieces.append((start,size,kind))
            if len(pieces)>=3:
                break
    return pieces if len(pieces)<=12 else [pieces[j*(len(pieces)-1)//11] for j in range(12)]


def _document_samples(db,note,version,can_reuse):
    """None skips, [] reuses the same inputs, other lists encode the original in isolation."""
    from knowledge_navigation import _kind
    path=note["path"]
    if _kind(note)!="documents":
        db.execute("DELETE FROM memory_document_topics WHERE path=?",(path,))
        return None
    if db.execute("SELECT 1 FROM memory_document_topics WHERE path=? AND version=?",
                  (path,version)).fetchone():
        return None
    if can_reuse:
        return []
    from knowledge_facts import observations
    body=note["content"]
    parts=_sample([(0,len(body),None)],observations(body))
    return [note["title"][:120]+"\n"+body[start:start+min(size,350)] for start,size,_ in parts]


def _plan(memory, limit, model):
    db = memory.db
    if not db.execute("SELECT 1 FROM memory_topic_model WHERE model=?", (model,)).fetchone():
        db.execute("DELETE FROM memory_topic_model")
        db.execute("INSERT INTO memory_topic_model VALUES(?)", (model,))
        db.execute("DELETE FROM memory_topic_points")
        db.execute("DELETE FROM memory_document_topics")
        db.execute("INSERT OR IGNORE INTO memory_topic_queue SELECT path FROM memory_unit_index")
    rows = db.execute("""SELECT c.path,c.note,c.version,i.spans,i.review,o.items FROM memory_topic_queue q
             JOIN memory_catalog_notes c USING(path) JOIN memory_unit_index i USING(path)
             JOIN memory_observation_index o USING(path)
             WHERE i.version=c.version ORDER BY i.review IS NULL,c.path LIMIT ?""", (limit,)).fetchall()
    work = []
    for row, note in zip(rows, attach(db, [json.loads(r["note"]) for r in rows])):
        # A reference or a historical snapshot can help navigation only inside
        # its own partition. Never mix its vectors into a current topic.
        approved = note["_admission"]["decision"] == "accepted"
        bucket = canonical_scope(memory.resolve_scope(note["scope"]))
        content = current_content(note)
        pieces = json.loads(row["spans"]) if approved else [(0, len(content), None)]
        if note["meta"].get("memory_event"):
            # Historical evidence only. A live event may expose a strict subset.
            approved = "event-history"
            pieces = [(0, len(content), None)]
        partition = json.dumps([model, bucket, approved], ensure_ascii=False)
        identical=(content==note["content"] and len(pieces)==1 and pieces[0][0]==0
                   and pieces[0][1]==len(content))
        document=_document_samples(db,note,row["version"],identical)
        if approved!="event-history":
            pieces=_sample(pieces,json.loads(row["items"]))
        # Alias changes alter scope, never the underlying embedding. Retire old
        # links before publishing either the old or the new partition.
        displaced=db.execute("SELECT id,partition FROM memory_topic_points WHERE path=? AND partition<>?",
                             (row["path"],partition)).fetchall()
        for point,old in displaced:
            db.execute("DELETE FROM memory_topic_members WHERE point=? OR anchor=?",(point,point))
            db.execute("UPDATE memory_topic_points SET partition=?,token=? WHERE id=?",
                       (partition,uuid4().hex,point))
            db.executemany("INSERT OR IGNORE INTO memory_topic_dirty VALUES(?)",[(old,),(partition,)])
        indexed={r[0] for r in db.execute("SELECT offset FROM memory_topic_points WHERE path=?",(row["path"],))}
        samples = [(start, note["title"][:120] + "\n" + content[start:start+min(size,350)])
                   for start, size, _ in pieces if size > 0 and start not in indexed]
        work.append((row["path"], row["version"], row["review"], partition, samples, document))
    return work


def _unit(vector):
    norm = math.sqrt(sum(float(x)**2 for x in vector))
    if not norm or not math.isfinite(norm):
        return None
    return array("f", (float(x)/norm for x in vector)).tobytes()


def refresh(memory, limit=12):
    """Prepare embeddings outside the write transaction and publish against live versions."""
    if type(limit) is not int or not 1 <= limit <= 64:
        raise ValueError("Topic batch must contain 1 to 64 sources")
    if not memory.models:
        return {"processed": 0, "state": "model_unavailable"}
    db = memory.db
    model = getattr(memory.models, "embedding_name", type(memory.models).__name__)
    with memory.lock, memory._catalog_read():
        memory.catalog._index_pending()
        revision = memory.catalog.revision()
        with memory.catalog.transaction():
            work = _plan(memory, limit, model)
    texts=[]
    for *_,samples,document in work:
        texts.extend(s for _,s in samples)
        texts.extend(document or ())
    encoded = []
    for start in range(0, len(texts), 16):
        batch = memory.models.embed(texts[start:start+16])
        encoded.extend(_unit(v) for v in batch)
    if len(encoded) != len(texts):
        raise ValueError("Embedding result missing source units")
    values = iter(encoded)
    with memory.lock, memory.catalog.transaction():
        if memory.catalog.revision() != revision or not db.execute(
                "SELECT 1 FROM memory_topic_model WHERE model=?", (model,)).fetchone():
            return {"processed": 0, "state": "retry"}
        changed = 0
        for path, version, review, partition, samples, document in work:
            points = [(path, offset, partition, uuid4().hex, next(values)) for offset, _ in samples]
            originals=[next(values) for _ in document or ()]
            if not db.execute("""SELECT 1 FROM memory_unit_index
                WHERE path=? AND version=? AND review IS ?""", (path,version,review)).fetchone():
                continue
            if not db.execute("DELETE FROM memory_topic_queue WHERE path=?", (path,)).rowcount:
                continue
            db.executemany("""INSERT INTO memory_topic_points(path,offset,partition,token,vector)
                              VALUES(?,?,?,?,?)""", [p for p in points if p[-1]])
            if document is not None:
                if not document:
                    originals=[r[0] for r in db.execute(
                        "SELECT vector FROM memory_topic_points WHERE path=? ORDER BY offset",(path,))]
                if originals and all(originals):
                    from knowledge_navigation import document_vector
                    db.execute("INSERT OR REPLACE INTO memory_document_topics VALUES(?,?,?)",
                               (path,version,document_vector(originals)))
            if samples:
                db.execute("INSERT OR IGNORE INTO memory_topic_dirty VALUES(?)", (partition,))
            changed += 1
        dirty=db.execute("SELECT partition FROM memory_topic_dirty").fetchall()
    for row in dirty:
        _group(memory,row[0])
    with memory.lock:
        pending = db.execute("SELECT count(*) FROM memory_topic_queue").fetchone()[0]
        partitions=db.execute("SELECT count(*) FROM memory_topic_dirty").fetchone()[0]
        return {"processed":changed, "embedded":len(encoded), "pending":pending,"dirty":partitions,
                "state":"ready" if not pending and not partitions else "partial"}


def memberships(db, notes, *, history=False):
    """Only return opaque labels with both point and representative in the filtered corpus."""
    scopes = {n["path"]:canonical_scope(n["scope"]) for n in notes if history or not n["meta"].get("memory_event")}
    paths = list(scopes)
    result = {}
    for start in range(0, len(paths), 128):
        batch = paths[start:start+128]
        q = ",".join("?" for _ in batch)
        for path, offset, token, anchor, partition in db.execute(f"""SELECT p.path,p.offset,a.token,a.path,p.partition
            FROM memory_topic_points p JOIN memory_topic_members m ON m.point=p.id
            JOIN memory_topic_points a ON a.id=m.anchor WHERE p.path IN ({q})
            ORDER BY m.similarity DESC""", batch):
            if scopes.get(anchor) == scopes[path] == json.loads(partition)[1]:
                result.setdefault((path, offset), []).append(token)
    return result
