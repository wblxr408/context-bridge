"""Rebuildable source catalog in the existing listener database.

Markdown and source-bound admission remain authoritative. An event-fed owner may
reuse the catalog between events; unwatched callers reconcile before each read.
"""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from copy import copy
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
import re
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

import yaml
from canonical import canonical_path

_WIKILINK_RE = re.compile(r'\[\[([^\]|]+)(?:\|[^\]]+)?\]\]')


class _SnapshotPath(type(Path())):
    """Give the path-based parser exactly the bytes bound to the catalog digest."""

    def read_text(self, encoding=None, errors=None, newline=None):
        with io.TextIOWrapper(io.BytesIO(self.raw_bytes), encoding=encoding,
                              errors=errors, newline=newline) as stream:
            return stream.read()


def utcnow():
    return datetime.now(timezone.utc)


def _entry_weight(value):
    if isinstance(value, dict):
        # Selected notes share nested metadata and evidence with the source view.
        return (sys.getsizeof(value) + sys.getsizeof(value.get('content')) +
                sys.getsizeof(value.get('meta')) + 1024)
    return sys.getsizeof(value)


def weight(value):
    """Estimate retained cache bytes without walking nested object graphs."""
    if isinstance(value, (list, tuple)):
        return sys.getsizeof(value) + sum(map(_entry_weight, value))
    return _entry_weight(value)


class NoteCatalog:
    def __init__(self, db, vault, parser, tokenizer):
        self.db, self.vault, self.parser, self.tokenizer = db, vault, parser, tokenizer
        self.cache = OrderedDict()
        self.cache_bytes, self.cache_limit = 0, 16 * 1024 * 1024
        db.executescript('''
          PRAGMA temp_store=MEMORY;
          CREATE TABLE IF NOT EXISTS memory_catalog_state(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), vault TEXT NOT NULL,
            namespace TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
            next_change TEXT, time_dirty INTEGER NOT NULL DEFAULT 1);
          CREATE TABLE IF NOT EXISTS memory_catalog_notes(
            path TEXT PRIMARY KEY, version TEXT NOT NULL, note TEXT NOT NULL,
            event_id TEXT,permalink TEXT,stamp TEXT,content_sha TEXT);
          CREATE INDEX IF NOT EXISTS memory_catalog_events ON memory_catalog_notes(event_id);
          CREATE TABLE IF NOT EXISTS memory_catalog_index_pending(path TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS memory_catalog_index_policy(name TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS memory_catalog_notifications(path TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS memory_catalog_links(
            path TEXT NOT NULL, target TEXT NOT NULL, history INTEGER NOT NULL,
            PRIMARY KEY(path,target,history));
          CREATE INDEX IF NOT EXISTS memory_catalog_link_targets ON memory_catalog_links(target);
          CREATE VIRTUAL TABLE IF NOT EXISTS memory_catalog_fts USING fts5(
            path UNINDEXED, original, current,
            tokenize="unicode61 remove_diacritics 0 tokenchars '._-'");
        ''')
        columns = {r[1] for r in db.execute('PRAGMA table_info(memory_catalog_notes)')}
        if 'permalink' not in columns:
            db.execute('ALTER TABLE memory_catalog_notes ADD COLUMN permalink TEXT')
            for row in db.execute('SELECT path,note FROM memory_catalog_notes').fetchall():
                db.execute('UPDATE memory_catalog_notes SET permalink=? WHERE path=?', (json.loads(row[1])['permalink'], row[0]))
        db.execute('CREATE INDEX IF NOT EXISTS memory_catalog_sources ON memory_catalog_notes(permalink)')
        if 'stamp' not in columns:
            db.execute('ALTER TABLE memory_catalog_notes ADD COLUMN stamp TEXT')
            db.execute('UPDATE memory_catalog_notes SET stamp=version')
        if 'content_sha' not in columns:
            db.execute('ALTER TABLE memory_catalog_notes ADD COLUMN content_sha TEXT')
        # Even a no-op INSERT needs the writer lock during a concurrent scan.
        owner = db.execute('SELECT vault FROM memory_catalog_state WHERE singleton=1').fetchone()
        if owner is None:
            with db:
                db.execute('INSERT OR IGNORE INTO memory_catalog_state(singleton,vault,namespace) VALUES(1,?,?)',
                           (str(vault), uuid4().hex))
                # Another initializer can win the first insert.
                owner = db.execute('SELECT vault FROM memory_catalog_state WHERE singleton=1').fetchone()
        if owner is None or owner[0] != str(vault):
            raise ValueError('The source catalog database belongs to a different vault')
        # Reviews and scope mappings can be changed by another connection/process.
        # Their committed revision travels with the authority change, not a timer.
        for table in ('admission_reviews', 'admission_scope_aliases'):
            for operation in ('INSERT', 'UPDATE', 'DELETE'):
                db.execute(f'''CREATE TRIGGER IF NOT EXISTS catalog_{table}_{operation.lower()}
                  AFTER {operation} ON {table} BEGIN
                    UPDATE memory_catalog_state SET revision=revision+1,time_dirty=1;
                  END''')
        for operation, references in (('INSERT', ('new',)), ('UPDATE', ('old', 'new')), ('DELETE', ('old',))):
            body = ''.join(f'INSERT OR IGNORE INTO memory_catalog_index_pending VALUES({ref}.path);' for ref in references)
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS catalog_admission_index_{operation.lower()}
              AFTER {operation} ON admission_reviews BEGIN {body} END''')
        if not db.execute("SELECT 1 FROM memory_catalog_index_policy WHERE name='nfkc-zh-bigram-v2'").fetchone():
            db.execute('DELETE FROM memory_catalog_fts')
            db.execute('INSERT OR IGNORE INTO memory_catalog_index_pending SELECT path FROM memory_catalog_notes')
            db.execute('DELETE FROM memory_catalog_index_policy')
            db.execute("INSERT INTO memory_catalog_index_policy VALUES('nfkc-zh-bigram-v2')")
            db.execute('UPDATE memory_catalog_state SET revision=revision+1')
        if not db.execute("SELECT 1 FROM memory_catalog_index_policy WHERE name='reviewed-relations-v1'").fetchone():
            db.execute('INSERT OR IGNORE INTO memory_catalog_index_pending SELECT path FROM memory_catalog_notes')
            db.execute("INSERT INTO memory_catalog_index_policy VALUES('reviewed-relations-v1')")
        from knowledge_units import install
        install(db)
        if not db.execute("SELECT 1 FROM memory_catalog_index_policy WHERE name='reviewed-conclusions-v1'").fetchone():
            db.execute("""INSERT OR IGNORE INTO memory_catalog_index_pending
                          SELECT path FROM admission_reviews WHERE decision='accepted'
                          AND id IN (SELECT max(id) FROM admission_reviews GROUP BY path)""")
            db.execute("INSERT OR IGNORE INTO memory_catalog_index_policy VALUES('reviewed-conclusions-v1')")
            db.execute('UPDATE memory_catalog_state SET revision=revision+1')
        db.commit()

    def _relative(self, path):
        if not isinstance(path, Path):
            path = Path(path)
        path = path.absolute()
        try:
            relative = path.relative_to(self.vault)
        except ValueError:
            return None
        if any(p.startswith('.') for p in relative.parts):
            return None
        if any(p in {'_templates', 'knowledge-pages', 'observations'} for p in relative.parts):
            return None
        return relative.as_posix()

    def _identity(self, path):
        if not isinstance(path, Path):
            path = Path(path)
        return self._relative(path) if path.suffix.lower() == '.md' else None

    def notify(self, paths, *, directory=False, limit=4096):
        """The existing watcher persists a bounded set; readers may drain it too."""
        names = {self._relative(p) if directory else self._identity(p) for p in paths}
        names.discard(None)
        if not names:return False
        limit = max(1, min(4096, int(limit)))
        with self.transaction():
            if self.db.execute("SELECT 1 FROM memory_catalog_notifications WHERE path='' ").fetchone():return True
            if directory:
                self.db.execute('DELETE FROM memory_catalog_notifications')
                self.db.execute("INSERT INTO memory_catalog_notifications VALUES('')")
            else:
                # Stop at the cap; an empty path is a full-reconciliation signal,
                # never an instruction to discard original notes or source events.
                count = self.db.execute('SELECT count(*) FROM memory_catalog_notifications').fetchone()[0]
                for name in names:
                    count += self.db.execute('INSERT OR IGNORE INTO memory_catalog_notifications VALUES(?)', (name,)).rowcount
                    if count > limit:
                        self.db.execute('DELETE FROM memory_catalog_notifications')
                        self.db.execute("INSERT INTO memory_catalog_notifications VALUES('')")
                        break
        return True

    def drain_notifications(self):
        if not self.db.execute('SELECT 1 FROM memory_catalog_notifications LIMIT 1').fetchone():return False
        with self.transaction():
            paths = [r[0] for r in self.db.execute('SELECT path FROM memory_catalog_notifications')]
            changed = self.synchronize(None if '' in paths else paths, verify=True)
            # Both synchronization and acknowledgement share the write transaction.
            # Later notifications cannot be lost behind this acknowledgement.
            self.db.execute('DELETE FROM memory_catalog_notifications')
        return changed

    @staticmethod
    def _version(path):
        stamp = path.stat()
        return f'[{stamp.st_mtime_ns}, {stamp.st_size}, {stamp.st_ctime_ns}]'

    def _evict(self, name):
        old = self.cache.pop(name, None)
        if old:
            self.cache_bytes -= old[2]

    def _remove(self, name):
        self._evict(name)
        if not self.db.execute('''SELECT 1 FROM memory_catalog_notes WHERE path=?
            UNION ALL SELECT 1 FROM memory_catalog_index_pending WHERE path=?
            UNION ALL SELECT 1 FROM memory_catalog_links WHERE path=? LIMIT 1''', (name, name, name)).fetchone():
            return False
        self.db.execute('DELETE FROM memory_catalog_fts WHERE rowid=(SELECT rowid FROM memory_catalog_notes WHERE path=?)', (name,))
        self.db.execute('DELETE FROM memory_catalog_index_pending WHERE path=?', (name,))
        self.db.execute('DELETE FROM memory_catalog_links WHERE path=?', (name,))
        return self.db.execute('DELETE FROM memory_catalog_notes WHERE path=?', (name,)).rowcount > 0

    @contextmanager
    def transaction(self, *, deferred=False):
        nested = self.db.in_transaction
        savepoint = 'catalog_' + uuid4().hex
        begin = 'BEGIN DEFERRED' if deferred else 'BEGIN IMMEDIATE'
        self.db.execute('SAVEPOINT ' + savepoint if nested else begin)
        try:
            yield
            if nested:
                self.db.execute('RELEASE ' + savepoint)
            else:
                self.db.commit()
        except BaseException:
            # SQLITE_INTERRUPT can roll back the entire transaction itself.
            if nested and self.db.in_transaction:
                self.db.execute('ROLLBACK TO ' + savepoint)
                self.db.execute('RELEASE ' + savepoint)
            else:
                self.db.rollback()
            raise

    def source_version(self, path):
        row = self.db.execute('SELECT version FROM memory_catalog_notes WHERE path=?', (path,)).fetchone()
        return row[0] if row else None

    def bindings(self, citations=None):
        if citations is None:
            rows = self.db.execute('SELECT path,permalink,version FROM memory_catalog_notes').fetchall()
        else:
            selected = list(set(citations));rows = []
            for start in range(0, len(selected), 128):
                chunk = selected[start:start+128];placeholders = ','.join('?' for _ in chunk)
                rows.extend(self.db.execute(f'SELECT path,permalink,version FROM memory_catalog_notes WHERE permalink IN ({placeholders})', chunk))
        return [{'path': r[0], 'source': r[1], 'version': r[2]} for r in rows]

    def _update(self, path, name, verify, *, existing=None, verified_dirs=None):
        try:
            if not canonical_path(path, verified_dirs=verified_dirs).is_relative_to(self.vault):
                return self._remove(name)
            stamp = self._version(path)
            prior = existing.get(name) if existing is not None else self.db.execute(
                'SELECT stamp,content_sha FROM memory_catalog_notes WHERE path=?', (name,)).fetchone()
            if not verify and prior and prior[0] == stamp:
                return False
            raw_bytes = path.read_bytes()
            if self._version(path) != stamp:
                return self._remove(name)
            raw_sha = sha256(raw_bytes).hexdigest()
            if prior and prior[1] == raw_sha:
                if prior[0] != stamp:
                    self.db.execute('UPDATE memory_catalog_notes SET stamp=? WHERE path=?', (stamp, name))
                return False
            snapshot = _SnapshotPath(path)
            snapshot.raw_bytes = raw_bytes
            note = self.parser(snapshot, self.vault)
            if self._version(path) != stamp:
                # Do not publish a torn read. A subsequent event/reconciliation retries.
                return self._remove(name)
            raw = json.dumps(note, ensure_ascii=False, default=str)
            previous = prior and self.db.execute(
                'SELECT note FROM memory_catalog_notes WHERE path=?', (name,)).fetchone()
            if previous and previous[0] == raw:
                # A migration or formatting-only edit keeps existing source bindings.
                self.db.execute('UPDATE memory_catalog_notes SET stamp=?,content_sha=? WHERE path=?',
                                (stamp, raw_sha, name))
                return False
            # File metadata is only a discovery hint. The source version changes
            # when the original parsed document changes, even with identical stats.
            self.db.execute('''INSERT INTO memory_catalog_notes(path,version,note,event_id,permalink,stamp,content_sha)
              VALUES(?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET version=excluded.version,note=excluded.note,
              event_id=excluded.event_id,permalink=excluded.permalink,stamp=excluded.stamp,content_sha=excluded.content_sha''',
                            (name, uuid4().hex, raw, str(note['meta']['memory_event']) if note['meta'].get('memory_event') else None,
                             note['permalink'], stamp, raw_sha))
            self.db.execute('INSERT OR IGNORE INTO memory_catalog_index_pending VALUES(?)', (name,))
            self._evict(name)
            return True
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            return self._remove(name)

    def synchronize(self, paths=None, *, verify=False):
        """One transaction for changed sources, including deletion and denied paths."""
        if self.db.in_transaction:
            # Notification acknowledgement and its updates share the outer writer.
            return self._sync_once(paths, verify, deferred=False)
        if paths is not None:
            paths = tuple(paths)
        try:
            return self._sync_once(paths, verify, deferred=True)
        except sqlite3.OperationalError as error:
            if getattr(error, 'sqlite_errorcode', None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY_SNAPSHOT):
                raise
        # The read snapshot could not become a writer. Re-read the sources under
        # the original writer lock, propagating any further contention to callers.
        return self._sync_once(paths, verify, deferred=False)

    def _sync_once(self, paths, verify, *, deferred):
        changed, verified_dirs = False, {}
        full = paths is None
        with self.transaction(deferred=deferred):
            existing = None
            if full:
                existing = {r[0]: (r[1], r[2]) for r in self.db.execute(
                    'SELECT path,stamp,content_sha FROM memory_catalog_notes')}
            for path in self.vault.rglob('*.md') if full else paths:
                if not isinstance(path, Path):
                    path = Path(path)
                if not path.is_absolute():
                    path = self.vault / path
                name = self._identity(path)
                if name is None:
                    continue
                changed = self._update(path, name, verify, existing=existing, verified_dirs=verified_dirs) or changed
                if full:
                    existing.pop(name, None)
            if full:
                for name in existing:
                    changed = self._remove(name) or changed
            if changed:
                self.db.execute('UPDATE memory_catalog_state SET revision=revision+1,time_dirty=1')
        return changed

    def notes(self, *, events_only=False, reviewed_only=False):
        query = 'SELECT path,version,note FROM memory_catalog_notes'
        filters=[]
        if events_only:filters.append("event_id IS NOT NULL")
        if reviewed_only:
            # Only a candidate shortlist. attach() must still verify the entire
            # original and latest proof before a source can be used as current.
            filters.append("""path IN (SELECT path FROM admission_reviews
              WHERE decision='accepted' AND id IN (SELECT max(id) FROM admission_reviews GROUP BY path))""")
        if filters:
            query += " WHERE "+" AND ".join(filters)
        found = []
        for row in self.db.execute(query + ' ORDER BY path'):
            name, version, raw = row
            cached = self.cache.get(name)
            if cached and cached[0] == version:
                self.cache.move_to_end(name)
                found.append(cached[1])
                continue
            self._evict(name)
            note = json.loads(raw)
            size = len(raw) * 2 + 512
            while self.cache and self.cache_bytes + size > self.cache_limit:
                self.cache_bytes -= self.cache.popitem(last=False)[1][2]
            if size <= self.cache_limit:
                self.cache[name] = (version, note, size)
                self.cache_bytes += size
            found.append(note)
        return found

    def idle_view(self, db):
        """Use the initialized catalog on a private connection, without running migrations."""
        view = copy(self)
        view.db = db
        view.cache = OrderedDict()
        view.cache_bytes = 0
        return view

    def _index_pending(self, *, check=None):
        if check:
            check()
        if not self.db.execute('SELECT 1 FROM memory_catalog_index_pending LIMIT 1').fetchone():
            return
        # Ordinary callers keep their original all-or-nothing transaction.
        with self.transaction() if check is None else nullcontext():
            self._index_pages(check)

    def _index_pages(self, check):
        from admission import attach, current_content
        from knowledge_units import index_note
        # Idle passes commit one bounded page at a time. A cancelled page keeps
        # its pending markers and never exposes half-built links or FTS rows.
        while True:
            if check:
                check()
            with self.transaction() if check else nullcontext():
                limit = 16 if check else 128
                pending = [r[0] for r in self.db.execute('SELECT path FROM memory_catalog_index_pending LIMIT ?', (limit,))]
                if not pending:
                    break
                placeholders = ','.join('?' for _ in pending)
                rows = self.db.execute(f'SELECT rowid,path,note,version FROM memory_catalog_notes WHERE path IN ({placeholders})', pending).fetchall()
                versions = {r['path']: r['version'] for r in rows}
                identities = {r['path']: r['rowid'] for r in rows}
                notes = [json.loads(r['note']) for r in rows]
                self.db.executemany('DELETE FROM memory_catalog_fts WHERE rowid=?', [(i,) for i in identities.values()])
                self.db.executemany('DELETE FROM memory_catalog_links WHERE path=?', [(p,) for p in pending])
                links, documents = [], []
                for note in attach(self.db, notes):
                    if check:
                        check()
                    path = note['path']
                    index_note(self.db, note, versions[path])
                    body, projection = note['content'], current_content(note)
                    targets = set(_WIKILINK_RE.findall(body))
                    current_targets = targets if projection == body else set(_WIKILINK_RE.findall(projection))
                    links.extend((path, target, 1) for target in targets)
                    links.extend((path, target, 0) for target in current_targets)
                    title = (note['title'] + '\n') * 3
                    original = ' '.join(self.tokenizer(title + body))
                    current = original if projection == body else ' '.join(self.tokenizer(title + projection))
                    documents.append((identities[path], path, original, current))
                if check:
                    check()
                self.db.executemany('INSERT OR IGNORE INTO memory_catalog_links VALUES(?,?,?)', links)
                self.db.executemany('INSERT INTO memory_catalog_fts(rowid,path,original,current) VALUES(?,?,?,?)', documents)
                self.db.executemany('DELETE FROM memory_catalog_index_pending WHERE path=?', [(p,) for p in pending])
                if check:
                    check()

    def adjacency(self, notes, *, history=False):
        """Resolve persisted source edges only inside the eligible query corpus.

        Raw targets remain source-bound, so deleting, moving or changing the
        scope of a target cannot leave a cached resolved link to that source.
        A human title shared by multiple current notes is not an exact identity.
        """
        self._index_pending()
        by_path = {note['path']: note['permalink'] for note in notes}
        identities = {note['permalink'] for note in notes}
        names = {}
        for note in notes:
            names.setdefault(note['title'], set()).add(note['permalink'])
        adjacency = {source: set() for source in identities}
        paths = list(by_path)
        for start in range(0, len(paths), 128):
            selected = paths[start:start + 128]
            placeholders = ','.join('?' for _ in selected)
            for source_path, target in self.db.execute(
                    f'SELECT path,target FROM memory_catalog_links WHERE history=? AND path IN ({placeholders})',
                    [int(history), *selected]):
                candidates = {target} if target in identities else names.get(target, set())
                if len(candidates) != 1:
                    continue
                source, resolved = by_path[source_path], next(iter(candidates))
                adjacency[source].add(resolved)
                adjacency[resolved].add(source)
        return adjacency

    def lexical(self, terms, paths, *, history=False):
        if not terms or not paths:
            return []
        self._index_pending()
        column = 'original' if history else 'current'
        expression = ' OR '.join('"' + term.replace('"', '""') + '"' for term in sorted(terms))
        # Scope/admission/time eligibility is applied in SQL before rank/pagination.
        # Original and reviewed projections have separate index columns.
        weights = '0,1,0' if history else '0,0,1'
        return [(row[0], row[1]) for row in self.db.execute(f'''
          SELECT path,-bm25(memory_catalog_fts,{weights}) AS score FROM memory_catalog_fts
          WHERE {column} MATCH ? AND path IN (SELECT value FROM json_each(?))
          ORDER BY score DESC,path DESC''', (expression, json.dumps(paths, ensure_ascii=False)))]

    def note_pages(self, check):
        check()
        cursor = self.db.execute('SELECT note FROM memory_catalog_notes ORDER BY path')
        while True:
            check()
            rows = cursor.fetchmany(32)
            if not rows:
                return
            page = []
            for row in rows:
                check()
                page.append(json.loads(row[0]))
            yield page

    def _next_change(self, now, *, check=None):
        from admission import attach
        from knowledge_lifecycle import instant, recorded_at, temporal
        pages = self.note_pages(check) if check else (self.notes(),)
        earliest = None
        for note in (note for page in pages for note in attach(self.db, page)):
            if check:
                check()
            entries = [{**note['meta'], **note.get('_effective_meta', {})}]
            payload = note['meta'].get('memory_payload', {})
            if isinstance(payload, dict) and isinstance(payload.get('claims'), list):
                entries.extend({**claim, 'date': payload.get('occurred_at'), 'type': claim.get('kind', 'fact'),
                                'status': 'accepted'} for claim in payload.get('claims', []) if isinstance(claim, dict))
            for meta in entries:
                values = [recorded_at(meta), meta.get('valid_from'), meta.get('valid_until') or meta.get('valid_to'), temporal(meta, now)['review_after']]
                for value in values:
                    try:
                        when = instant(value)
                        if when and when > now and (earliest is None or when < earliest):
                            earliest = when
                    except (TypeError, ValueError, OverflowError):
                        pass
        return earliest.isoformat() if earliest else None

    def revision(self, *, check=None):
        """Constant-size identity; ordinary warm reads only fetch one SQLite row."""
        now = utcnow()
        state = self.db.execute('SELECT * FROM memory_catalog_state').fetchone()
        due = state['next_change'] and state['next_change'] <= now.isoformat()
        if due or state['time_dirty']:
            # Calculate against a single WAL read snapshot before taking the
            # writer slot. Reviews, source events and expiry settlements update
            # this same row, so a superseded calculation cannot clear their mark.
            prepared = None
            if not self.db.in_transaction:
                with self.transaction(deferred=True):
                    snapshot = self.db.execute('SELECT * FROM memory_catalog_state').fetchone()
                    if snapshot['time_dirty'] or (snapshot['next_change'] and snapshot['next_change'] <= now.isoformat()):
                        prepared = tuple(snapshot), self._next_change(now, check=check)
            with self.transaction():
                state = self.db.execute('SELECT * FROM memory_catalog_state').fetchone()
                due = state['next_change'] and state['next_change'] <= now.isoformat()
                if due or state['time_dirty']:
                    # A concurrent catalog edit or an existing transaction
                    # retains the original serialized settlement guarantee.
                    boundary = (prepared[1] if prepared and tuple(state) == prepared[0]
                                else self._next_change(now, check=check))
                    self.db.execute('UPDATE memory_catalog_state SET revision=revision+?,next_change=?,time_dirty=0',
                                    (int(bool(due)), boundary))
            state = self.db.execute('SELECT * FROM memory_catalog_state').fetchone()
        return state['namespace'] + ':' + str(state['revision'])
