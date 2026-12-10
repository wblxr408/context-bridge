"""Shared immutable content for catalog revisions, evidence excerpts and file revisions."""

import base64
import binascii
import hashlib
import json
import zlib
from functools import lru_cache

from org_knowledge import fail, text

SCHEMA = """
CREATE TABLE IF NOT EXISTS vc_content(
 id INTEGER PRIMARY KEY,team TEXT NOT NULL,oid BLOB NOT NULL,size INTEGER NOT NULL,inline BLOB,
 UNIQUE(team,oid));
CREATE TABLE IF NOT EXISTS vc_chunks(
 id INTEGER PRIMARY KEY,team TEXT NOT NULL,oid BLOB NOT NULL,payload BLOB NOT NULL,UNIQUE(team,oid));
CREATE TABLE IF NOT EXISTS vc_content_parts(
 object INTEGER REFERENCES vc_content,seq INTEGER,chunk INTEGER REFERENCES vc_chunks,
 PRIMARY KEY(object,seq)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS vc_attachments(
 team TEXT,key TEXT,revision INTEGER,name TEXT,version INTEGER,object INTEGER NOT NULL REFERENCES vc_content,
 author TEXT,at TEXT,PRIMARY KEY(team,key,revision,name,version),
 FOREIGN KEY(team,key,revision) REFERENCES vc_entries(team,key,revision));
"""

# Rolling Rabin polynomial, 64-byte window. Smaller cut sizes suit the local evidence workload.
POLYNOMIAL = 0x3DA3358B4DC173
WINDOW = 64
MIN_CHUNK, AVG_BITS, MAX_CHUNK = 8192, 15, 131072
FILE_LIMIT = 32 * 1024 * 1024


def remainder(value):
    while value.bit_length() >= POLYNOMIAL.bit_length():
        value ^= POLYNOMIAL << (value.bit_length() - POLYNOMIAL.bit_length())
    return value


@lru_cache(maxsize=1)
def rabin_tables():
    degree = POLYNOMIAL.bit_length() - 1
    reduce = [remainder(b << degree) ^ (b << degree) for b in range(256)]
    remove = [remainder(b << (8 * (WINDOW - 1))) for b in range(256)]
    return reduce, remove, degree - 8


def chunks(data):
    reduce, remove, shift = rabin_tables()
    start = 0
    while start < len(data):
        end = min(len(data), start + MAX_CHUNK)
        digest = 0
        window_start = start + MIN_CHUNK - WINDOW
        for i in range(window_start, end):
            if i >= window_start + WINDOW:
                digest ^= remove[data[i - WINDOW]]
            digest = ((digest << 8) | data[i]) ^ reduce[digest >> shift]
            if i + 1 >= start + MIN_CHUNK and digest & ((1 << AVG_BITS) - 1) == 0:
                end = i + 1
                break
        yield data[start:end]
        start = end


class ContentStore:
    def __init__(self, db, team):
        self.db = db
        self.team = team
        self.strings = {}
        self.ids = {}

    def save(self, body):
        # Git's SHA-256 blob framing makes content identity independent of path and revision.
        h = hashlib.sha256(b"blob " + str(len(body)).encode("ascii") + b"\0")
        h.update(body)
        oid = h.digest()
        prev = self.db.execute(
            "SELECT id FROM vc_content WHERE team=? AND oid=?", (self.team, oid)
        ).fetchone()
        if prev:
            return prev[0], 0
        small = len(body) <= MAX_CHUNK
        inline = zlib.compress(body) if small else None
        ident = self.db.execute(
            "INSERT INTO vc_content(team,oid,size,inline) VALUES(?,?,?,?)",
            (self.team, oid, len(body), inline),
        ).lastrowid
        if small:
            return ident, len(inline)
        written = 0
        for seq, part in enumerate(chunks(body)):
            digest = hashlib.sha256(part).digest()
            row = self.db.execute(
                "SELECT id FROM vc_chunks WHERE team=? AND oid=?", (self.team, digest)
            ).fetchone()
            if row:
                part_id = row[0]
            else:
                payload = zlib.compress(part)
                part_id = self.db.execute(
                    "INSERT INTO vc_chunks(team,oid,payload) VALUES(?,?,?)",
                    (self.team, digest, payload),
                ).lastrowid
                written += len(payload)
            self.db.execute(
                "INSERT INTO vc_content_parts VALUES(?,?,?)", (ident, seq, part_id)
            )
        return ident, written

    def read(self, ident):
        obj = self.db.execute(
            "SELECT inline FROM vc_content WHERE team=? AND id=?", (self.team, ident)
        ).fetchone()
        if obj is None:
            raise ValueError("修订引用的正文不可用")
        if obj[0] is not None:
            return zlib.decompress(obj[0])
        parts = self.db.execute(
            """SELECT c.payload FROM vc_content_parts p JOIN vc_chunks c ON c.id=p.chunk
                                   WHERE p.object=? AND c.team=? ORDER BY p.seq""",
            (ident, self.team),
        )
        return b"".join(zlib.decompress(r[0]) for r in parts)

    def decoded_text(self, ident):
        if ident not in self.strings:
            self.strings[ident] = self.read(ident).decode("utf-8")
        return self.strings[ident]

    def text_id(self, s):
        if s not in self.ids:
            self.ids[s] = self.save(s.encode("utf-8"))[0]
        return self.ids[s]

    def pack(self, data):
        doc = dict(data)
        doc["body_ref"] = self.text_id(doc.pop("text"))
        doc["evidence"] = []
        for source in data["evidence"]:
            item = dict(source)
            item["quote_ref"] = self.text_id(item.pop("quote"))
            doc["evidence"].append(item)
        return json.dumps(
            doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    def unpack(self, packed):
        data = json.loads(packed)
        if "body_ref" in data:
            data["text"] = self.decoded_text(data.pop("body_ref"))
            for item in data["evidence"]:
                item["quote"] = self.decoded_text(item.pop("quote_ref"))
        return data


def migrate(db):
    from vault_claims import index_card

    stores = {}
    rows = db.execute(
        "SELECT rowid,team,key,revision,project,source,data FROM vc_entries WHERE json_type(data,'$.body_ref') IS NULL"
    )
    for rowid, team, key, revision, project, source, raw in rows.fetchall():
        if team not in stores:
            stores[team] = ContentStore(db, team)
        doc = json.loads(raw)
        packed = stores[team].pack(doc)
        db.execute("UPDATE vc_entries SET data=? WHERE rowid=?", (packed, rowid))
        index_card(db, stores[team], team, key, revision, project, source, doc, {})


def attachments(db, key):
    return [
        dict(r)
        for r in db.execute(
            """SELECT a.name,a.version,a.author,a.at,c.size FROM vc_attachments a
        JOIN vc_content c ON c.id=a.object WHERE a.team=? AND a.key=? AND a.revision=? ORDER BY a.name,a.version DESC""",
            key,
        )
    ]


def file_action(store, key, action, p, member, at):
    name = text(p.get("name"), 180)
    if any(ord(c) < 32 or c in "/\\:" for c in name) or name in (".", ".."):
        fail(400, "文件名无效")
    db = store.db
    anchor = (*key, name)
    if action == "catalog-download":
        version = p.get("version")
        if type(version) is not int or version < 1:
            fail(400, "附件版本无效")
        obj = db.execute(
            "SELECT object FROM vc_attachments WHERE (team,key,revision,name,version)=(?,?,?,?,?)",
            (*anchor, version),
        ).fetchone()
        if not obj:
            fail(404, "找不到该附件版本")
        return {
            "name": name,
            "version": version,
            "content": base64.b64encode(store.read(obj[0])).decode("ascii"),
        }
    encoded = p.get("content")
    base = p.get("base")
    if (
        type(base) is not int
        or base < 0
        or not isinstance(encoded, str)
        or len(encoded) > 4 * ((FILE_LIMIT + 2) // 3)
    ):
        fail(400, "附件版本或大小无效")
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        fail(400, "附件编码无效")
    if len(body) > FILE_LIMIT:
        fail(413, "单个附件上限为 32 MiB")
    latest = db.execute(
        "SELECT version,object FROM vc_attachments WHERE (team,key,revision,name)=(?,?,?,?) "
        "ORDER BY version DESC LIMIT 1",
        anchor,
    ).fetchone()
    ident, _ = store.save(body)
    version = latest[0] if latest else 0
    if latest and latest[1] == ident and base in (version, version - 1):
        return {"name": name, "version": version, "written_bytes": 0}
    if base != version:
        fail(409, "附件已被更新，请重新打开该条目")
    db.execute(
        "INSERT INTO vc_attachments VALUES(?,?,?,?,?,?,?,?)",
        (*anchor, version + 1, ident, member, at),
    )
    # Report only reuse within this visible attachment lineage, never other members' file writes.
    inline = db.execute(
        "SELECT length(inline) FROM vc_content WHERE id=?", (ident,)
    ).fetchone()[0]
    if inline is not None:
        lineage_bytes = inline
    else:
        lineage_bytes = db.execute(
            """SELECT coalesce(sum(length(payload)),0) FROM vc_chunks WHERE id IN
            (SELECT chunk FROM vc_content_parts WHERE object=? EXCEPT
             SELECT p.chunk FROM vc_content_parts p JOIN vc_attachments a ON a.object=p.object
             WHERE (a.team,a.key,a.revision,a.name)=(?,?,?,?) AND a.version<?)""",
            (ident, *anchor, version + 1),
        ).fetchone()[0]
    return {"name": name, "version": version + 1, "written_bytes": lineage_bytes}
