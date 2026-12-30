"""Grounded memory features embedded in the existing listener and Basic Memory bridge.

Markdown in the configured vault is authoritative. SQLite tables below are rebuildable
retrieval/lifecycle caches inside the listener's existing state database, not another vault.
"""
from __future__ import annotations
from array import array
from collections import Counter, OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import chain
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import threading
import time
import unicodedata
from uuid import uuid4, uuid5, NAMESPACE_URL

import yaml
from canonical import canonical_path
from capture_sanitizer import sanitize_capture, require_safe_identity
from session_scope import ScopeDecision, SessionScopeGate, out_of_scope_payload, revalidate_authorization


class ConflictError(ValueError):
    pass


@dataclass(frozen=True)
class _ReadOperation:
    """Private to one call tree. The frozen decision owns the grant id and receipt."""
    operation_id: str
    tool: str
    requested_scope: str | None
    decision: ScopeDecision
    bound_mode: bool
    session_id: str | None
    clock: object

    @property
    def effective_scope(self):
        return self.decision.effective_scope

    def valid(self, db):
        decision = self.decision
        if not decision.allowed or not decision.grant_id:
            return decision.allowed
        receipt = decision.receipt
        return (receipt is not None and receipt.grant_id == decision.grant_id
                and revalidate_authorization(
                    db, receipt, operation_id=self.operation_id, target_scope=self.effective_scope,
                    bound_scope=decision.bound_scope, session_id=self.session_id,
                    now=self.clock() if self.clock is not None else None))

    def denied(self, **extra):
        return out_of_scope_payload(
            bound_scope=self.decision.bound_scope, tool_name=self.tool,
            requested_scope=str(self.requested_scope) if self.requested_scope is not None else None,
            reason=self.decision.reason if not self.decision.allowed else 'grant_no_longer_valid',
            extra=extra)


def normalize(text):
    text = unicodedata.normalize('NFKC', str(text)).lower()
    # Domain synonyms are query-independent; dense models handle broader paraphrases.
    for group in [('重试', '重放', '重复传输'),
                  ('去重', '幂等'), ('回收', '清理'), ('约定', '规则', '政策'),
                  ('后台', '监听器'), ('冒烟', '启动一下'), ('检查点', 'checkpoint')]:
        for word in group[1:]:
            text = text.replace(word, group[0])
    return text


_WORDS_RE = re.compile(r'[a-z0-9_][a-z0-9_.-]*')
_CJK_RE = re.compile(r'[\u3400-\u9fff]{2,}')
_SUPERSEDES_LINK_RE = re.compile(r'-\s*(?:supersedes|replaces)\s+\[\[')
_STOP = frozenset(('我们', '之前', '怎样', '如何', '什么', '现在', '哪些', '一下',
                   '是否', '需要', '可以', 'must', 'the', 'and', 'or'))


def tokens(text):
    text = normalize(text)
    result = [word for word in _WORDS_RE.findall(text) if word not in _STOP]
    runs = _CJK_RE.findall(text)
    # Repeated headings and boilerplate can reuse bigrams within this input.
    # Keep the straight comprehension for short or mostly distinct passages.
    if len(runs) > 16:
        unique = dict.fromkeys(runs)
        if len(unique) * 2 < len(runs):
            for run in unique:
                unique[run] = [pair for i in range(len(run)-1) if (pair := run[i:i+2]) not in _STOP]
            result.extend(chain.from_iterable(map(unique.__getitem__, runs)))
            return result
    result.extend([pair for run in runs for i in range(len(run)-1)
                   if (pair := run[i:i+2]) not in _STOP])
    return result


def _overlap_counter(terms):
    """Count distinct query tokens in FTS candidates without expanding every bigram."""
    # A two-character CJK token occurs exactly when its normalized substring
    # occurs. ASCII tokens still require the full tokenizer's word boundaries.
    # For long queries retain one linear scan rather than k substring scans.
    if len(terms) > 32:
        return lambda text: len(terms.intersection(tokens(text)))
    words = {t for t in terms if t.isascii()}
    pairs = terms - words

    def overlap(text):
        body = normalize(text)
        hits = len(words.intersection(_WORDS_RE.findall(body))) if words else 0
        return hits + sum(pair in body for pair in pairs)
    return overlap


_VECTOR_HEADER = struct.Struct('<4sII')


def vector_version(note, source_version):
    return json.dumps([source_version, note.get('_admission', {}).get('review_id'),
                       note['content'] if note['meta'].get('memory_event') else None], ensure_ascii=False)


def encode_vectors(vectors):
    """Pack rectangular model output. Keep unusual shapes readable as JSON."""
    dim = len(vectors[0]) if vectors else 0
    if any(len(row) != dim for row in vectors):
        return json.dumps(vectors, default=list)
    data = array('f')
    for row in vectors:
        data.extend(row)
    if sys.byteorder != 'little':
        data.byteswap()
    return _VECTOR_HEADER.pack(b'VEC1', len(vectors), dim) + data.tobytes()


def decode_vectors(raw):
    if isinstance(raw, str):
        return json.loads(raw)
    buf = memoryview(raw).cast('B')
    if buf[:4] != b'VEC1':
        return json.loads(raw if isinstance(raw, bytes) else buf.tobytes())
    if len(buf) < _VECTOR_HEADER.size:
        raise ValueError('Truncated VEC1 header')
    _, count, dim = _VECTOR_HEADER.unpack_from(buf)
    width = dim * 4
    if len(buf) != _VECTOR_HEADER.size + count * width or (not count and dim):
        raise ValueError('Invalid VEC1 dimensions')
    data = array('f')
    data.frombytes(buf[_VECTOR_HEADER.size:])
    if sys.byteorder != 'little':
        data.byteswap()
    if not dim:
        # Avoid allocating billions of arrays for a corrupt empty payload.
        if count > 1_000_000:
            raise ValueError('Too many empty vectors')
        return [array('f') for _ in range(count)]
    return [data[i:i+dim] for i in range(0, len(data), dim)]


def compact_vectors(db, batch_size=200):
    """Convert legacy matrices by rowid, committing each batch unless the caller owns it."""
    from knowledge_dedup import transaction
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError('batch_size must be positive')
    stats = dict(converted=0, skipped=0, bytes_before=0, bytes_after=0)
    last = None
    end = db.execute('SELECT max(rowid) FROM memory_vectors').fetchone()[0]
    while end is not None and last != end:
        with transaction(db):
            rows = db.execute('''SELECT rowid, CAST(vector AS BLOB) FROM memory_vectors
                                 WHERE rowid BETWEEN ? AND ? ORDER BY rowid LIMIT ?''',
                              (last+1 if last is not None else -(1 << 63), end, batch_size))
            # Drain the cursor before writing. Retain only compact payloads,
            # not an entire batch of potentially megabyte-sized JSON strings.
            changes = []
            seen = 0
            for last, raw in rows:
                seen += 1
                size = len(raw) if raw else 0
                stats['bytes_before'] += size
                stats['bytes_after'] += size
                if not raw or not raw.lstrip().startswith(b'['):
                    continue
                try:
                    vectors = decode_vectors(raw)
                    if not all(isinstance(row, list) and all(
                            type(v) in (int, float) and abs(v) <= 3.4028234663852886e38
                            for v in row) for row in vectors):
                        continue
                    encoded = encode_vectors(vectors)
                except (ValueError, OverflowError, RecursionError):
                    continue
                if isinstance(encoded, bytes):
                    changes.append((encoded, last))
                    stats['bytes_after'] += len(encoded) - size
            db.executemany('UPDATE memory_vectors SET vector=? WHERE rowid=?', changes)
            stats['converted'] += len(changes)
            stats['skipped'] += seen - len(changes)
            if seen < batch_size:
                break
    return stats


_IDENTIFIER = re.compile(r'^(?:[A-Z][A-Z0-9_-]*\d[A-Z0-9_-]*|ERR_[A-Z_]+|E[A-Z]{3,15}|0x[0-9a-fA-F]+|[0-9a-f]{8,40})$')
_FILENAME = re.compile(r'^[\w.-]+\.[a-zA-Z][a-zA-Z0-9]{0,9}$')
_COMMON_CODE = re.compile(r'^(?:http[1-5]\d{2}|err_[a-z_]+|e(?:acces|perm|noent|connreset|timedout))$', re.I)


def literal_anchors(query):
    """Preserve literal paths/codes in the shared lexical-first retrieval route."""
    anchors = []
    for word in query.split():
        word = word.strip("`\"'()[]{};,.:")
        if (("/" in word or "\\" in word) and len(word) > 2
                or _IDENTIFIER.fullmatch(word) or _FILENAME.fullmatch(word) or _COMMON_CODE.fullmatch(word)):
            anchors.append(word.replace("\\", "/").casefold())
    return tuple(dict.fromkeys(anchors))


def scope_key(scope):
    from admission import canonical_scope
    return canonical_scope(scope)

def concept_key(text):
    # Identity normalization must not equate different business operations such as debit and refund.
    return unicodedata.normalize('NFKC',str(text)).strip().casefold()


def scope_matches(note_scope, requested, *, bound=False):
    if not requested:
        return True
    from session_scope import note_in_scope
    return note_in_scope(note_scope, requested, allow_parent_inheritance=not bound)


def date_value(value):
    if not value:
        return ''
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError as exc:
        raise ValueError('Invalid ISO date: ' + str(value)) from exc


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def markdown(meta, body):
    return '---\n' + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + '---\n\n' + body


def parse_note(path, vault):
    raw = path.read_text(encoding='utf-8-sig')
    meta, body = {}, raw
    if raw.startswith('---\n'):
        parts = raw.split('\n---', 1)
        if len(parts) == 2:
            loaded = yaml.safe_load(parts[0][4:])
            if isinstance(loaded, dict):
                meta = loaded
            body = parts[1].lstrip('\r\n')
    name = str(path.relative_to(vault)).replace('\\', '/')
    permalink = str(meta.get('permalink') or 'main/' + name.removesuffix('.md')).strip('/')
    stamp = meta.get('date') or meta.get('updated') or meta.get('started')
    try:
        stamp = date_value(stamp)
    except ValueError:
        stamp = ''
    if not stamp:
        explicit = re.search(r'\d{4}-\d{2}-\d{2}', str(meta.get('title', '')))
        stamp = date_value(explicit.group()) if explicit else ''
    declared=next(((field,meta[field]) for field in ('date','updated','started') if meta.get(field)),None)
    time_info={'occurred_at':None,'state':'missing','source_date':None,'basis':'not_declared'}
    if declared:
        field,value=declared;raw_time=str(value)
        time_info.update(source_date=raw_time,basis=field)
        try:
            parsed=datetime.fromisoformat(raw_time.replace('Z','+00:00'))
            if len(raw_time)==10:time_info['state']='date_only'
            elif parsed.tzinfo is None:time_info['state']='ambiguous_timezone'
            else:time_info.update(occurred_at=parsed.astimezone(timezone.utc).isoformat(),state='provided')
        except (ValueError,OverflowError):time_info['state']='invalid'
    elif stamp:time_info.update(state='title_inferred_date',source_date=stamp,basis='title_not_event_time')
    return {'title': str(meta.get('title') or path.stem), 'permalink': permalink,
            'path': name, 'content': body, 'meta': meta, 'date': stamp,
            'scope': meta.get('project_scope') or meta.get('cwd') or meta.get('repository') or meta.get('scope') or 'unknown',
            'status': str(meta.get('status') or 'unknown'),'time_provenance':time_info,
            'links': re.findall(r'\[\[([^\]|]+)(?:\|[^\]]+)?\]\]', body)}


class LocalModels:
    def __init__(self, cache, embedding='sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2',
                 reranker='BAAI/bge-reranker-base'):
        self.cache, self.embedding_name, self.reranker_name = str(cache), embedding, reranker
        self._embedding = self._reranker = None
        self._embedding_type = self._reranker_type = None
        self.reranker_path = None
        self.embedding_path = None
        self.inference_lock=threading.RLock()

    def release_retrieval(self):
        if self._embedding is not None or self._reranker is not None:
            self._embedding = self._reranker = None
            # FastEmbed can retain cycles around its borrowed mapped session.
            import gc
            gc.collect()

    def load_dependencies(self):
        # Native numeric DLLs must be loaded on the owning main thread before
        # the stdio adapter accepts inference work on its executor thread.
        if self._embedding_type is None:
            os.environ.setdefault('HF_HOME',str(Path(self.cache)/'hf'))
            from fastembed import TextEmbedding
            from fastembed.rerank.cross_encoder import TextCrossEncoder
            self._embedding_type, self._reranker_type = TextEmbedding, TextCrossEncoder

    def embed(self, texts):
        with self.inference_lock:
            from claim_inference import load_model
            load_model.cache_clear()
            return self._embed(texts)

    def _embed(self, texts):
        if self._embedding is None:
            self.load_dependencies()
            if self.embedding_path:
                from compact_reranker import CompactEmbedding
                self._embedding=CompactEmbedding(self.embedding_name,self.embedding_path,self.cache)
            else:
                self._embedding = self._embedding_type(self.embedding_name, cache_dir=self.cache,
                                            threads=2, providers=['CPUExecutionProvider'],enable_cpu_mem_arena=False)
        # Bound activation memory while preserving every passage and its embedding.
        return [list(map(float, vector)) for vector in self._embedding.embed(texts, batch_size=2)]

    def rerank(self, query, texts):
        with self.inference_lock:
            from claim_inference import load_model
            load_model.cache_clear()
            return self._rank(query,texts)

    def _rank(self,query,texts):
        if self._reranker is None:
            self.load_dependencies()
            if self.reranker_path:
                from compact_reranker import CompactReranker
                self._reranker=CompactReranker(self.reranker_path)
            else:
                self._reranker = self._reranker_type(self.reranker_name, cache_dir=self.cache,
                                             threads=2, providers=['CPUExecutionProvider'],enable_cpu_mem_arena=False)
        return list(map(float, self._reranker.rerank(query, texts,batch_size=2)))


class MemoryRuntime:
    def classify_evidence(self, claim, premises):
        """Evaluate an authorized evidence shortlist on the existing CPU inference owner."""
        from claim_inference import REVISION, predict
        if not isinstance(claim,str) or not 0 < len(claim) <= 1500 or not isinstance(premises,list) or not 1 <= len(premises) <= 8:
            raise ValueError("Invalid claim or shortlist")
        if any(not isinstance(s,str) or not 0 < len(s) <= 2000 for s in premises):
            raise ValueError("Invalid evidence passage")
        if not self.models:
            raise ValueError("Local evidence inference unavailable")
        directory = self.state.parent/"models"/("claim-nli-"+REVISION)
        nli_cache = getattr(self, "_nli_cache", None)
        with self.models.inference_lock:
            def run_onnx(model_dir, c, missing):
                if isinstance(self.models, LocalModels):
                    self.models.release_retrieval()
                from claim_inference import _infer_onnx
                return _infer_onnx(model_dir, c, missing)
            return predict(directory, claim, premises, cache=nli_cache, infer_fn=run_onnx)

    def rank_task_passages(self, query, passages):
        """Score an already-authorized task shortlist on the existing numeric model owner."""
        if not isinstance(query,str) or not 0<len(query)<=4000 or not isinstance(passages,list) or not 1<=len(passages)<=16:
            raise ValueError("Invalid task shortlist")
        if any(not isinstance(p,str) or not 0<len(p)<=1024 for p in passages):
            raise ValueError("Invalid task passage")
        if not self.models:
            raise ValueError("Numeric memory inference is unavailable")
        first,*vectors=self.models.embed([query,*passages])
        length=math.sqrt(sum(v*v for v in first))
        dense=[sum(x*y for x,y in zip(first,v))/(length*math.sqrt(sum(y*y for y in v)) or 1) for v in vectors]
        return {"dense":dense,"reranker":self.models.rerank(query,passages)}

    def __init__(self, vault, state, use_models=True, cache=None, model_backend=None, *,
                 catalog_events=False, session_scope=None, session_id=None, clock=None):
        self.vault = canonical_path(vault)
        self.state = Path(state).absolute()
        if str(state) != ':memory:':
            self.state.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(':memory:' if str(state)==':memory:' else self.state, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS memory_events(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS memory_vectors(path TEXT, version TEXT, model TEXT, vector TEXT,
          PRIMARY KEY(path, version, model));
        CREATE TABLE IF NOT EXISTS memory_pages(name TEXT PRIMARY KEY, query TEXT, scope TEXT,
          generation TEXT, content TEXT, citations TEXT);
        ''')
        self.db.commit()
        from admission import SCHEMA
        self.db.executescript(SCHEMA)
        self.db.execute('CREATE TABLE IF NOT EXISTS admission_scope_aliases(alias TEXT PRIMARY KEY,identity TEXT NOT NULL,evidence TEXT NOT NULL)')
        from session_scope import ensure_scope_schema, canonicalize_scope
        ensure_scope_schema(self.db)
        from claim_inference import NliMemoCache
        self._nli_cache = NliMemoCache(db=self.db)
        self.db.commit()
        self.session_scope = canonicalize_scope(session_scope, strict=True) if session_scope is not None else None
        self.session_id = session_id
        self.clock = clock
        self.models = model_backend or (LocalModels(cache or self.state.parent / 'models') if use_models else None)
        from note_catalog import NoteCatalog
        self.catalog=NoteCatalog(self.db,self.vault,parse_note,tokens)
        self._catalog_events=catalog_events
        self._catalog_ready=False
        self._catalog_read_depth=0
        self._scope_aliases_rev=None
        self._scope_aliases=()
        self._scope_aliases_stamp=None
        self._events_revision=None
        self._selected_revision=None
        self._selected_cache=OrderedDict()
        self._prepared_views=None
        self._term_stats=None
        self._selected_bytes=0
        self.selected_cache_limit=8*1024*1024

    def close(self):
        self.catalog.cache.clear();self.catalog.cache_bytes=0
        self._term_stats=None
        self._selected_cache.clear();self._selected_bytes=0
        self.db.close()

    @contextmanager
    def _catalog_read(self):
        if self._catalog_read_depth==0:
            if not self._catalog_ready or not self._catalog_events:
                self.catalog.synchronize(verify=not self._catalog_ready)
                self._catalog_ready=True
            self.catalog.drain_notifications()
        self._catalog_read_depth+=1
        try:yield
        finally:self._catalog_read_depth-=1

    def catalog_changed(self, *paths):
        """Apply source events from the existing owner, including a move's two paths."""
        with self.lock:return self.catalog.synchronize(paths,verify=True)

    def catalog_notify(self, *paths, directory=False, limit=4096):
        """Persist source events without parsing files on the observer thread."""
        with self.lock:return self.catalog.notify(paths,directory=directory,limit=limit)

    def catalog_flush(self):
        with self.lock:return self.catalog.drain_notifications()

    def catalog_reconcile(self):
        """Owner reconciliation after startup, event loss, or an offline interval."""
        with self.lock:
            changed=self.catalog.synchronize(verify=True)
            self._catalog_ready=True
        if self.models:
            try:
                self.refresh_topics()
            except (RuntimeError, ValueError, ImportError, OSError) as exc:
                import logging
                logging.info("Topic inference deferred (%s)",type(exc).__name__)
        return changed

    def refresh_topics(self, limit=12):
        from knowledge_topics import refresh
        return refresh(self, limit)

    def source_bindings(self, citations=None):
        with self.lock,self._catalog_read():
            return self.catalog.bindings(citations)

    def validate_sources(self, bindings):
        """Recheck only cited originals before replaying a derived response."""
        with self.lock:
            if not isinstance(bindings,list) or any(not isinstance(b,dict) or
                not all(isinstance(b.get(k),str) and b[k] for k in ('path','source','version')) for b in bindings):return False
            for binding in bindings:
                path=self.vault/binding['path']
                if self.catalog._identity(path)!=binding['path']:return False
            self.catalog.synchronize([self.vault/b['path'] for b in bindings],verify=True)
            return all(self.catalog.source_version(b['path'])==b['version'] for b in bindings)

    def notes(self):
        return self._source_view(reviewed_only=False)

    def _source_view(self,*,reviewed_only,visibility_data=None,hashes=None):
        from admission import attach
        with self.lock,self._catalog_read():
            attached=attach(self.db,self.catalog.notes(reviewed_only=reviewed_only))
            # Resolve replacement targets against every identity, including
            # unreviewed documents with an ambiguous title or permalink.
            if reviewed_only and any(n["meta"].get("supersedes") or
                    _SUPERSEDES_LINK_RE.search(n["content"]) for n in attached):
                attached=attach(self.db,self.catalog.notes())
            from project_lifecycle import visibility
            from knowledge_lifecycle import source_hash
            from knowledge_dedup import attach_resolutions
            states,tombstones,held=visibility(self.db) if visibility_data is None else visibility_data
            if hashes is None:hashes={}
            self._refresh_scope_aliases()
            for note in attached:
                note['scope']=self._resolve_scope_loaded(note['scope'])
                state=states.get(scope_key(note['scope']))
                if state:note['_project_state']=state
                if held or tombstones:
                    identity=(note['permalink'],source_hash(note,hashes))
                    if identity in held:note['_retention_state']='quarantined'
                    if identity in tombstones:note['_retention_state']='tombstoned'
            attach_resolutions(self.db,attached,hashes=hashes)
            return attached

    def project_lifecycle_revision(self,scope):
        from project_lifecycle import project_status
        with self.lock:
            scope=scope_key(self.resolve_scope(scope,refresh=True))
            if scope in {'global','unknown'}:return 0
            return project_status(self.db,scope)['lifecycle_revision']

    def _build_view(self,notes,visibility_data=None,**kwargs):
        from knowledge_lifecycle import build_view
        from project_lifecycle import visibility
        states,tombstones,_=visibility(self.db) if visibility_data is None else visibility_data
        return build_view(notes,project_states=states,tombstones=tombstones,**kwargs)

    def _scope_alias_stamp(self):
        return (
            self.db.total_changes,
            self.db.in_transaction,
            self.db.execute('PRAGMA data_version').fetchone()[0],
        )

    def _refresh_scope_aliases(self, stamp=None, *, force=False):
        # Track local writes/rollbacks (total_changes, in_transaction) and
        # cross-connection commits (PRAGMA data_version) so standalone
        # resolve_scope() calls never observe stale aliases.
        if stamp is None:
            stamp = self._scope_alias_stamp()
        if getattr(self, 'catalog', None) is not None and not stamp[1]:
            # Read the trigger-maintained token without settling next_change.
            # catalog.revision() can load every unreviewed note when time_dirty.
            revision = self.db.execute(
                "SELECT namespace || ':' || revision FROM memory_catalog_state WHERE singleton=1"
            ).fetchone()[0]
        else:
            revision = stamp
        if force or revision != getattr(self, '_scope_aliases_rev', None):
            rows = self.db.execute('SELECT alias,identity FROM admission_scope_aliases ORDER BY length(alias) DESC')
            # Remote repository URLs are evidence, not workspace paths. Several
            # unrelated URLs collapse to 'unknown'. Never turn that sentinel
            # (or the reserved global scope) into a project-wide alias.
            self._scope_aliases = tuple((key, key+'/', identity)
                                        for key, identity in ((scope_key(a), i) for a,i in rows)
                                        if key not in {'unknown', 'global'}
                                        and scope_key(identity) not in {'unknown', 'global'})
            self._scope_aliases_rev = revision
        self._scope_aliases_stamp = stamp

    def _resolve_scope_loaded(self, scope):
        if not scope:return scope
        value=scope_key(scope)
        for alias,prefix,identity in self._scope_aliases:
            if value==alias or value.startswith(prefix):return identity
        return scope

    def resolve_scope(self,scope,*,refresh=False):
        if not scope:return scope
        with self.lock:
            stamp = self._scope_alias_stamp()
            if refresh or getattr(self,'_scope_aliases_stamp',None) != stamp:
                self._refresh_scope_aliases(stamp, force=refresh)
            return self._resolve_scope_loaded(scope)

    def _selected(self, scope, after, before, include_history, metadata, *, bound_mode=False, stats=None, as_of=None):
        from note_catalog import weight
        revision=self.catalog.revision()
        if self._selected_revision!=revision:
            self._term_stats=None
            self._selected_cache.clear();self._selected_bytes=0;self._selected_revision=revision
        # Only the attached Hook and internal Rail readers have a common
        # committed catalog. Session grants, uncommitted writes, history and
        # temporal queries must never populate or consume a peer's entry.
        shared = self._prepared_views
        if (not scope or bound_mode or self.session_scope is not None or include_history
                or any(v is not None for v in (after, before, metadata, as_of)) or self.db.in_transaction):
            shared = None
        resolved = self.resolve_scope(scope) if shared is not None else scope
        identity=json.dumps([scope_key(resolved) if resolved else None,after,before,include_history,metadata,bool(bound_mode),as_of],
                            ensure_ascii=False,sort_keys=True,default=str)
        if identity in self._selected_cache:
            self._selected_cache.move_to_end(identity)
            cached, _size, cached_stats = self._selected_cache[identity]
            if stats is not None:
                stats.update(cached_stats)
            return cached
        # An insertion may evict the view underpinning the BM25 statistics.
        self._term_stats=None
        key = (revision, identity)
        entry = shared.borrow(key) if shared is not None else None
        if entry is None:
            local_stats={'lifecycle_filtered':0}
            result=self._select_current(scope,after,before,include_history,metadata,bound_mode=bound_mode,stats=local_stats,as_of=as_of)
            size=weight(result)+weight(identity)
            entry=(result,size,local_stats)
        else:
            result,size,local_stats=entry
        if stats is not None:
            stats.update(local_stats)
        if size<=self.selected_cache_limit:
            while self._selected_cache and (len(self._selected_cache)>=4 or self._selected_bytes+size>self.selected_cache_limit):
                self._selected_bytes-=self._selected_cache.popitem(last=False)[1][1]
            if shared is not None and not self.db.in_transaction and self.catalog.revision()==revision:
                entry=shared.publish(key,entry)
            self._selected_cache[identity]=entry;self._selected_bytes+=size
        return result

    def _select_current(self, scope, after, before, include_history, metadata, *, bound_mode=False, stats=None, as_of=None):
        from project_lifecycle import visibility
        from temporal_answers import EffectiveTime, cutoff, recorded_before
        result = []
        after, before = date_value(after), date_value(before)
        visibility_data=visibility(self.db)
        hashes={}
        notes = self._source_view(reviewed_only=not include_history,visibility_data=visibility_data,hashes=hashes)
        scope=self.resolve_scope(scope)
        resolver = EffectiveTime((n for n in notes if scope_matches(n['scope'], scope, bound=bound_mode)), cutoff(as_of))
        if as_of is not None:
            notes = [n for n in notes if recorded_before(n, as_of)]
        notes = [resolver.project(n) for n in notes]
        governance = self._build_view(notes,visibility_data,now=as_of,deduplicate=False,hashes=hashes)
        fact_events={n['meta'].get('memory_event') for n in notes if n['meta'].get('memory_event') and n.get('_admission',{}).get('decision')=='accepted'}
        current = {}
        proofs = {}
        history = {}
        if fact_events:
            for row in self._observations(scope,as_of=as_of,include_history=include_history,resolver=resolver,
                                          visibility_data=visibility_data,hashes=hashes,bound_mode=bound_mode):
                evidence=row['current_evidence']
                if include_history:
                    for item in row['history']:
                        history.setdefault(item['event_id'], []).append(item)
                    for item in evidence:
                        current.setdefault(item['event_id'], []).append(item)
                    continue
                if evidence:
                    # One current observation, all independent source proofs retained.
                    selected=evidence[-1]
                    current.setdefault(selected['event_id'],[]).append(selected)
                    proofs.setdefault(selected['event_id'],set()).update(h['source'] for h in evidence)
        lifecycle_filtered=0
        for note in notes:
            note=dict(note,governance=governance[note['path']],
                evidence_sources=governance[note['path']]['evidence_sources'])
            if not scope_matches(note['scope'], scope, bound=bound_mode):
                continue
            if note['governance']['state'] in {'quarantined','tombstoned'}:
                lifecycle_filtered+=1
                continue
            if not include_history and not note['governance']['usable_as_current']:
                lifecycle_filtered+=1
                continue
            if not include_history:
                from admission import current_content
                note=dict(note,content=current_content(note),status=note.get('_effective_meta',{}).get('status',note['status']))
            if not include_history:
                from checkpoint_lifecycle import is_history
                if is_history(note['meta']):
                    lifecycle_filtered+=1
                    continue
            if note['meta'].get('automatic_capture') and note['meta'].get('source_event') in fact_events:
                continue  # One event's facts carry its source identity; avoid duplicate derived capture results.
            if not include_history and note['status'] in {'superseded', 'revoked', 'rejected', 'obsolete'}:
                lifecycle_filtered+=1
                continue
            event = note['meta'].get('memory_event')
            if event and (not include_history or event in fact_events):
                active = (history if include_history else current).get(event, [])
                if not active:
                    lifecycle_filtered+=1
                    continue
                from conclusions import fact_body
                note = dict(note,content=fact_body(active))
                if not include_history:
                    note['evidence_sources']=sorted(proofs[event])
                    # Each value and quote has already passed current_content on the
                    # original review. Deduplication must validate the projected spans
                    # against this body, not demand the expired part of a whole note.
                    admission = note['_admission']
                    proof = admission.get('evidence')
                    if isinstance(proof, dict) and proof.get('current_spans'):
                        note['_admission'] = dict(admission, evidence=dict(proof, current_spans=[note['content']]))
                elif event not in current:
                    note['governance']=dict(note['governance'],usable_as_current=False,
                                            state=active[-1].get('state','superseded'))
            if after and (not note['date'] or note['date'] < after):
                continue
            if before and (not note['date'] or note['date'] > before):
                continue
            if metadata and any({**note['meta'],**note.get('_effective_meta',{})}.get(k) != v for k, v in metadata.items()):
                continue
            result.append(note)
        if stats is not None:
            stats['lifecycle_filtered']=lifecycle_filtered
        if include_history:return result
        # Query scope/time/metadata eligibility comes before representative selection.
        eligible=self._build_view(result,visibility_data,now=as_of,hashes=hashes)
        kept = []
        for note in result:
            state = eligible[note['path']]
            if not state['usable_as_current']:continue
            if note['meta'].get('memory_event'):
                sources = sorted(set(state['evidence_sources']).union(note['evidence_sources']))
                state = dict(state, evidence_sources=sources)
            kept.append(dict(note, governance=state, evidence_sources=state['evidence_sources']))
        if stats is not None:
            stats['lifecycle_filtered']+=len(result)-len(kept)
        return kept

    def governance(self, identifier=None, refresh=False, *, deduplicate=True):
        """Current source-derived audit, also used by native search and explicit reads."""
        from knowledge_lifecycle import report
        from project_lifecycle import visibility
        with self.lock,self._catalog_read():
            if refresh:self._publish_observations()
            revision=self.catalog.revision() if identifier is not None else None
            visibility_data=visibility(self.db)
            hashes={}
            notes=self._source_view(reviewed_only=False,visibility_data=visibility_data,hashes=hashes)
            # Native search can see projections; enhanced recall never feeds them back.
            projections=[]
            for folder in ('engineering/observations','engineering/knowledge-pages'):
                for path in (self.vault/folder).rglob('*.md'):
                    if canonical_path(path).is_relative_to(self.vault):
                        try:projections.append(parse_note(path,self.vault))
                        except (OSError,ValueError,yaml.YAMLError):continue
            from admission import attach
            # Ordinary notes already carry the reviewed, resolved scope. A
            # second attach would replace that identity with its old alias.
            for projection in attach(self.db,projections):
                projection['scope']=self.resolve_scope(projection['scope'])
                notes.append(projection)
            view=self._build_view(notes,visibility_data,deduplicate=deduplicate,hashes=hashes)
            observations=self._observations(visibility_data=visibility_data,hashes=hashes)
            current_events={}
            for note in notes:
                state=view[note['path']]
                if state['state'] in {'tombstoned','quarantined','project_completed','project_retired'}:continue
                if note['meta'].get('memory_event'):
                    if identifier is not None and state['usable_as_current']:
                        current_events[note['path']]=note['meta']['memory_event']
                    state.update(state='source_evidence',usable_as_current=False,
                        reason='Use the current observation projection; exact source remains readable.')
                elif note['meta'].get('automatic_capture') and note['meta'].get('source_event') and any(n['meta'].get('memory_event')==note['meta'].get('source_event') and n.get('_admission',{}).get('decision')=='accepted' for n in notes):
                    state.update(state='source_evidence',usable_as_current=False)
                elif note['meta'].get('type')=='knowledge_page':
                    state.update(state='derived_requires_validation',usable_as_current=False,
                        reason='Read memory_knowledge_page to validate current source revisions.')
                elif note['meta'].get('type')=='observation' and note['meta'].get('managed_by')=='engineering-memory':
                    from knowledge_lifecycle import applicable
                    matching=[r for r in observations if scope_key(r['scope'])==scope_key(note['scope']) and
                        concept_key(r['subject'])==concept_key(note['meta'].get('subject')) and
                        concept_key(r['predicate'])==concept_key(note['meta'].get('predicate')) and
                        applicable((r['current_evidence'] or r['history'])[-1])==applicable(note['meta'])]
                    if len(matching)!=1 or matching[0]['current']!=note['meta'].get('value') or matching[0]['status']!=note['status']:
                        state.update(state='stale_projection',usable_as_current=False,reason='Observation source changed; await reconciliation.')
                    elif __import__('observation_projection').valid(note,matching[0]):
                        state.update(state='current',usable_as_current=True,
                            evidence_sources=[h['source'] for h in matching[0]['current_evidence']])
                    else:state.update(state='stale_projection',usable_as_current=False,reason='Projection body, identity or metadata does not match the canonical source-derived document.')
            from knowledge_scope import suggest
            candidates=suggest(self.db,notes,view)
            audit=report(notes,view)
            audit["scope_candidates"]=candidates
            audit["scope_review"]=sorted(({"source":r["source"],"project":r["scope_candidate"],"basis":r["scope_basis"]}
                for r in audit["records"] if "scope_candidate" in r),key=lambda r:(-len(r["basis"]),r["source"]))
            if identifier is not None:
                identity=str(identifier).removeprefix('memory://').strip('/')
                matches=[r for r in audit['records'] if identity in (r['path'],r['path'].removesuffix('.md'),r['source'],r['title'],'main/'+r['path'])]
                if len(matches)!=1:return {'state':'unknown_source','usable_as_current':False,'matches':len(matches)}
                record=matches[0]
                event=current_events.get(record['path'])
                if event:
                    # The event document remains historical. Only facts still
                    # selected from this review are applicable at read time.
                    record['current_observations']=[
                        dict(h,subject=row['subject'],predicate=row['predicate'],scope=row['scope'])
                        for row in observations if scope_key(row['scope'])==scope_key(record['scope'])
                        for h in row['current_evidence'] if h['source']==record['source'] and h['event_id']==event]
                if record['usable_as_current'] or event:
                    # Delivery and follow-up reads may straddle a review or a
                    # source edit that the directory watcher has yet to report.
                    sources=set(record['evidence_sources'])
                    bindings=self.catalog.bindings(sources)
                    if (not sources or {b['source'] for b in bindings}!=sources
                            or not self.validate_sources(bindings) or self.catalog.revision()!=revision):
                        return {'state':'source_changed','usable_as_current':False,'source':record['source']}
                return record
            return audit

    def _dense(self, query, notes, passages, revision, bound=None):
        # Bind every cached vector to the source used to select the reviewed
        # passage, even when another reader drains catalog changes during inference.
        with self.lock:
            if self.catalog.revision()!=revision:return []
            versions={note['path']:self.catalog.source_version(note['path']) for note in notes}
        q = self.models.embed([query])[0]
        ranked = []
        for note in notes:
            if bound is not None and (bound['passages'] >= 64 or time.monotonic() >= bound['deadline']):
                bound['limited'] = True
                break
            version = vector_version(note, versions[note['path']])
            model = getattr(self.models, 'embedding_name', type(self.models).__name__)
            with self.lock:
                row = self.db.execute('SELECT vector FROM memory_vectors WHERE path=? AND version=? AND model=?',
                                  (note['path'], version, model)).fetchone()
            vectors = None
            if row:
                try:
                    vectors = decode_vectors(row[0])
                except (ValueError, TypeError):
                    vectors = None
            if vectors is not None:
                if bound is not None:
                    cap = min(6, 64 - bound['passages'])
                    bound['limited'] |= len(vectors) > cap
                    vectors = vectors[:cap]
            else:
                # Paragraph windows keep deep evidence within the model's finite token window.
                positions = range(0, max(1, len(note['content'])), 280)
                if bound is not None:
                    cap = min(6, 64 - bound['passages'])
                    bound['limited'] |= len(positions) > cap
                    selected_positions = positions[:cap]
                else:
                    selected_positions = positions
                title = note['title'][:160] if bound is not None else note['title']
                chunks = [title + '\n' + note['content'][i:i+350] for i in selected_positions]
                vectors = self.models.embed(chunks)
                if len(vectors) != len(chunks):
                    raise ValueError('Embedding model returned incomplete results')
                # A bounded prefix must never masquerade as a complete document.
                if len(selected_positions) == len(positions) and title == note['title']:
                    with self.lock,self.db:
                        if self.catalog.revision()!=revision:return []
                        self.db.execute('DELETE FROM memory_vectors WHERE path=?', (note['path'],))
                        self.db.execute('INSERT INTO memory_vectors VALUES(?,?,?,?)',
                                        (note['path'], version, model, encode_vectors(vectors)))
            if bound is not None:
                bound['passages'] += len(vectors)
            def cosine(v):
                denom = math.sqrt(sum(x*x for x in q) * sum(x*x for x in v))
                return sum(a*b for a,b in zip(q,v)) / denom if denom else 0.0
            scores=[cosine(v) for v in vectors]
            best=max(range(len(scores)),key=scores.__getitem__) if scores else 0
            score=scores[best] if scores else 0
            passages[note['permalink']]=best*280
            if score >= 0.45:
                ranked.append((score, note['permalink']))
        return sorted(ranked, reverse=True)

    def _read_operation(self, tool, scope, bound_mode, *, session_scope=None, session_id=None, clock=None):
        operation_id = uuid4().hex
        if self.session_scope is not None:
            session_scope, session_id, clock = self.session_scope, self.session_id, self.clock
        if session_scope is None:
            decision = ScopeDecision(True, None, self.resolve_scope(scope))
        else:
            gate = SessionScopeGate(self, session_scope=session_scope, session_id=session_id, clock=clock)
            decision = gate.evaluate_query(tool, scope, operation_id=operation_id)
        return _ReadOperation(operation_id, tool, scope, decision,
                              bool(bound_mode or decision.bound_scope is not None), session_id, clock)

    def recall(self, query, *, scope=None, after=None, before=None, include_history=False, as_of=None,
               mode='hybrid', limit=5, page=1, metadata=None, graph_hops=2,rerank_limit=20,include_revision=False,
               allow_semantic=True,compact=True,session_scope=None,session_id=None,clock=None,bound_mode=False):
        return self._verified_recall(query,scope=scope,after=after,before=before,include_history=include_history,as_of=as_of,
            mode=mode,limit=limit,page=page,metadata=metadata,graph_hops=graph_hops,rerank_limit=rerank_limit,
            include_revision=include_revision,allow_semantic=allow_semantic,compact=compact,
            session_scope=session_scope,session_id=session_id,clock=clock,bound_mode=bound_mode)

    def _verified_recall(self, query, *, scope=None, after=None, before=None, include_history=False,
                         mode='hybrid', limit=5, page=1, metadata=None, graph_hops=2,rerank_limit=20,
                         include_revision=False,allow_semantic=True,compact=True,prepared=None,
                         session_scope=None,session_id=None,clock=None,bound_mode=False,operation=None,as_of=None):
        if type(compact) is not bool:raise ValueError('compact must be boolean')
        if type(include_revision) is not bool:raise ValueError('include_revision must be boolean')
        if type(allow_semantic) is not bool:raise ValueError('allow_semantic must be boolean')
        if not isinstance(query, str) or not query.strip():
            raise ValueError('A nonempty query is required')
        if mode=='adaptive' and len(query)>1024:
            raise ValueError('Adaptive query exceeds its bounded input size')
        if not isinstance(rerank_limit,int) or isinstance(rerank_limit,bool) or not 1<=rerank_limit<=100:
            raise ValueError('Rerank limit must be an integer from 1 to 100')
        if mode not in {'text', 'hybrid', 'vector', 'adaptive'} or not 1 <= limit <= 100 or page < 1:
            raise ValueError('Invalid search mode or pagination')
        if type(graph_hops) is not int or not 0<=graph_hops<=3:raise ValueError('Graph hops must be 0..3')
        if type(include_history) is not bool:raise ValueError('include_history must be boolean')
        if as_of is not None:
            from temporal_answers import cutoff
            as_of = cutoff(as_of)
        operation = operation or self._read_operation('memory_recall', scope, bound_mode,
            session_scope=session_scope, session_id=session_id, clock=clock)
        def denied():
            if prepared is not None:prepared.clear()
            return operation.denied(results=[], total=0, page=page, mode=mode, lifecycle_filtered=0)
        if not operation.decision.allowed:
            return denied()
        for _ in range(2):
            if prepared is not None:prepared.clear()
            revision,result=self._recall(query,scope=operation.effective_scope,after=after,before=before,include_history=include_history,
                mode=mode,limit=limit,page=page,metadata=metadata,graph_hops=graph_hops,
                rerank_limit=rerank_limit,allow_semantic=allow_semantic,compact=compact,prepared=prepared,
                bound_scope=operation.decision.bound_scope,grant_id=operation.decision.grant_id,
                bound_mode=operation.bound_mode,as_of=as_of)
            sources={r['permalink'] for r in result['results']}
            sources.update(s for r in result['results'] for s in r['evidence_sources'])
            with self.lock:
                self.catalog.drain_notifications()
                bindings=self.catalog.bindings(sources)
                if (set(b['source'] for b in bindings)==sources and self.validate_sources(bindings)
                    and self.catalog.revision()==revision):
                    if include_revision:result['catalog_revision']=self._query_revision_value(revision)
                    return result if operation.valid(self.db) else denied()
        if prepared is not None:prepared.clear()
        with self.lock:
            if not operation.valid(self.db):return denied()
            return {**result,'results':[],'total':0,'scope_filtered':0,'evidence_boundary':'Sources changed during retrieval; retry for current evidence.',
                    **({'catalog_revision':self._query_revision_value()} if include_revision else {})}

    def _local_counts(self, view, notes, *, reuse):
        """One current, scoped projection only. Never retain prompts or rankings."""
        if reuse and self._term_stats is not None and self._term_stats[0] is view:
            return self._term_stats[1]
        counters = {n['permalink']: Counter(tokens((n['title']+'\n') * 3 + n['content'])) for n in notes}
        df = Counter(t for c in counters.values() for t in c)
        lengths = {pid: sum(c.values()) for pid, c in counters.items()}
        stats = counters, df, lengths, sum(lengths.values()) / max(1, len(lengths)) or 1
        if reuse and any(view is entry[0] for entry in self._selected_cache.values()):
            # Stay inside the selected-view budget, even for diverse Unicode.
            available = min(512 * 1024, self.selected_cache_limit - self._selected_bytes)
            size = 1024 + sum(map(sys.getsizeof, (counters, lengths, df))) + 32 * (len(df) + len(lengths))
            for counter in counters.values():
                size += sys.getsizeof(counter) + len(counter) * 32 + sum(map(sys.getsizeof, counter))
                if size > available:
                    break
            if size <= available:
                self._term_stats = view, stats
        return stats

    def _recall(self, query, *, scope, after, before, include_history, mode, limit, page,
                metadata, graph_hops, rerank_limit, allow_semantic, compact=True, prepared=None,
                bound_scope=None, grant_id=None, bound_mode=False, as_of=None):
        passages={}
        select_stats={'scope_filtered':0,'lifecycle_filtered':0}
        effective_bound_mode = bool(bound_mode or bound_scope is not None)
        with self.lock,self._catalog_read():
            revision=self.catalog.revision()
            view = self._selected(scope, after, before, include_history, metadata, bound_mode=effective_bound_mode,
                                   stats=select_stats, as_of=as_of)
            # Deduplicate BEFORE ranking/pagination and prefer current/newest source versions.
            by_id = {}
            for note in sorted(view, key=lambda n: (n['date'], n['path'])):
                by_id[note['permalink']] = note
            notes = list(by_id.values())
            boolean = bool(re.search(r'\b(AND|OR|NOT)\b|"[^\"]+"', query))
            # Exact phrases and Boolean constraints have a lexical contract.
            if boolean and mode == 'vector':
                mode = 'text'
            anchors = literal_anchors(query) if mode == 'adaptive' and not boolean else ()
            # A short level code can precede another code in an enumeration
            # (L0/L1/L2). Keep file paths and longer identifiers exact.
            patterns = [re.compile(r'(?<![a-z0-9_.-])'+re.escape(anchor)+
                        (r'(?![a-z0-9_-]|\.[a-z0-9]|/(?![a-z]\d+\b))' if re.fullmatch(r'[a-z]\d+',anchor)
                         else r'(?![a-z0-9_/-]|\.[a-z0-9])')) for anchor in anchors]
            # For a small governed view, compute BM25 over only the visible
            # documents. Hidden history must not set the term frequencies for
            # the visible decisions, or cause a cold full-catalog FTS traversal.
            scoped_terms=bool(scope and not include_history and len(notes)<=64 and
                              sum(len(n['content']) for n in notes)<=131072)
            local_rank=boolean or scoped_terms
            counters = {}
            if local_rank:
                counters, df, lengths, avg = self._local_counts(view, notes, reuse=scoped_terms)
            terms = set(tokens(query))
            lexical = []
            overlap = {}
            expressions = re.findall(r'"([^"]+)"|\b(AND|OR|NOT)\b|([^\s"]+)', query)
            def literal_match(body):
                if anchors:
                    folded = body.replace('\\', '/').casefold()
                    return all(pattern.search(folded) for pattern in patterns)
                if not boolean:
                    return True
                # Explicit literal Boolean expressions use OR groups of AND/NOT terms.
                groups, current, negate = [], [], False
                for quoted, op, bare in expressions:
                    if op == 'OR':
                        groups.append(all(current)); current = []; negate = False
                    elif op == 'NOT':
                        negate = True
                    elif op != 'AND':
                        hit = (quoted or bare).casefold() in body.casefold()
                        current.append(not hit if negate else hit); negate = False
                return any(groups + [all(current)])
            for note in notes if local_rank else []:
                pid, body = note['permalink'], note['title'] + '\n' + note['content']
                if not literal_match(body):
                    continue
                counter = counters[pid]
                score = 0.0
                for term in terms:
                    count = counter.get(term, 0)
                    if count:
                        idf = math.log(1 + (len(notes)-df[term]+0.5)/(df[term]+0.5))
                        score += idf * count * 2.2 / (count + 1.2*(0.25+0.75*lengths[pid]/avg))
                if score or (boolean and literal_match(body)):
                    lexical.append((score or 0.001, pid))
            lexical.sort(reverse=True)
            if not local_rank:
                by_path={n['path']:n for n in notes}
                lexical=[]
                count_matches = _overlap_counter(terms)
                for path,score in self.catalog.lexical(terms,list(by_path),history=include_history):
                    note=by_path[path]
                    # Claims can have a narrower current projection than their raw
                    # event note; exact-token validation also guards FTS token limits.
                    matches = count_matches(note['title']+'\n'+note['content'])
                    if matches:
                        overlap[note['permalink']] = matches
                        lexical.append((score,note['permalink']))
            if anchors:
                # Match the approved projection, including literal separators that
                # are not preserved by FTS tokenization. Nearby spellings cannot win.
                scores = dict((pid, score) for score, pid in lexical)
                lexical = sorted(((scores.get(n['permalink'], 0.001), n['permalink']) for n in notes
                                  if literal_match(n['title']+'\n'+n['content'])), reverse=True)
        routing = None
        reviewed_ids = None
        novel_ids = set()
        if mode == 'adaptive':
            if scope and not include_history and not (anchors or boolean):
                from knowledge_route import reviewed_subject, ReviewMatcher
                question=unicodedata.normalize("NFKC",query).casefold()
                matcher=ReviewMatcher(question)
                reviewed_ids={pid for pid,note in by_id.items() if
                              reviewed_subject(note,question,note["content"],matcher=matcher)}
            lexical_ids = {pid for _, pid in lexical}
            def match_count(pid):
                if pid in overlap:return overlap[pid]
                if pid in counters:return len(terms.intersection(counters[pid]))
                return len(terms.intersection(tokens(by_id[pid]['title']+'\n'+by_id[pid]['content'])))
            strong = any(match_count(pid) >= 0.8 * len(terms) for _, pid in lexical[:5]) if terms else bool(lexical)
            routing = {'route':'lexical_exact' if boolean or anchors else 'lexical_sufficient',
                       'model_attempted':False, 'lexical_total':len(lexical), 'new_candidates':0,
                       'passages':0, 'semantic_limited':False}
            dense = []
            if not notes:
                routing['route'] = 'lexical_empty_scope'
            elif reviewed_ids and len(reviewed_ids)==1:
                routing['route'] = 'reviewed_subject'
            elif not (boolean or anchors or strong):
                if not allow_semantic:
                    routing['route'] = 'lexical_batch_limit'
                elif not self.models:
                    routing['route'] = 'lexical_model_unavailable'
                else:
                    routing.update(route='lexical_no_semantic_gain', model_attempted=True)
                    selected = [by_id[pid] for _, pid in lexical[:8]]
                    selected_ids = {n['permalink'] for n in selected}
                    selected += sorted((n for n in notes if n['permalink'] not in selected_ids),
                                       key=lambda n:(n['date'],n['permalink']), reverse=True)[:16-len(selected)]
                    bound = {'passages':0, 'limited':len(selected)<len(notes), 'deadline':time.monotonic()+6}
                    try:
                        recovered = self._dense(query, selected, passages, revision, bound)
                        novel_ids = {pid for _, pid in recovered} - lexical_ids
                        if novel_ids:
                            dense = recovered
                            routing.update(route='semantic_candidates_added', new_candidates=len(novel_ids))
                        else:
                            passages.clear()
                    except Exception:
                        passages.clear()
                        routing['route'] = 'lexical_model_unavailable'
                    routing.update(passages=bound['passages'], semantic_limited=bound['limited'])
        else:
            dense = self._dense(query, notes, passages, revision) if self.models and mode != 'text' and not boolean else []
        if mode == 'vector' and not self.models:
            raise ValueError('Vector retrieval requires the configured multilingual model')
        ranks, reasons = {}, {}
        for name, listing in [('keyword', lexical if mode != 'vector' else []), ('semantic', dense)]:
            for rank, (_, pid) in enumerate(listing, 1):
                ranks[pid] = ranks.get(pid, 0) + 1/(60+rank)
                reasons.setdefault(pid, {})[name] = rank
        # Graph expansion is constrained to the already scope/time/status-filtered corpus.
        with self.lock:
            adjacency = self.catalog.adjacency(notes, history=include_history)
        frontier=list(sorted(ranks,key=ranks.get,reverse=True)[:3]);visited=set(frontier)
        for hop in range(0 if boolean or anchors else graph_hops):
            next_frontier=[]
            for pid in frontier:
                for linked in sorted(adjacency[pid]):
                    if linked and linked not in visited and len(visited)<60:
                        ranks[linked]=ranks.get(linked,0)+1/((60+len(next_frontier)+1)*(hop+1))
                        reasons.setdefault(linked,{})['graph']=pid
                        visited.add(linked);next_frontier.append(linked)
            frontier=next_frontier
        order = sorted(ranks, key=lambda p: (ranks[p], by_id[p]['date'], p), reverse=True)
        adaptive_rerank = mode=='adaptive' and bool(dense) and time.monotonic()<bound['deadline']
        if mode=='adaptive' and dense and not adaptive_rerank:
            routing['semantic_limited'] = True
        fallback = False
        if self.models and mode != 'text' and order and (mode != 'adaptive' or adaptive_rerank):
            candidate_count=min(8,rerank_limit) if mode=='adaptive' else rerank_limit
            leading = order[:candidate_count]
            texts = [(by_id[p]['title'][:160] if mode=='adaptive' else by_id[p]['title'])
                     + '\n' + self._excerpt(by_id[p], terms, passages)[1] for p in leading]
            try:
                reranked = self.models.rerank(query, texts)
                if len(reranked) != len(leading):
                    raise ValueError('Reranker returned incomplete results')
                order = [p for _,p in sorted(zip(reranked, leading), key=lambda x: (x[0], ranks[x[1]]), reverse=True)] + order[candidate_count:]
            except Exception:
                if mode != 'adaptive':
                    raise
                fallback = True
                routing.update(route='lexical_model_unavailable', new_candidates=0)
        from knowledge_topics import memberships
        with self.lock:
            topics=memberships(self.db,notes)
        by_topic_path={}
        for (path,offset),labels in topics.items():
            by_topic_path.setdefault(path,set()).update(labels)
        if mode in {'adaptive','hybrid'} and not include_history and not (boolean or anchors):
            from knowledge_route import prioritize, RELATED
            if scope and any(word in query.casefold() for word in RELATED):
                from knowledge_evolution import related_topics
                with self.lock:
                    by_topic_path=related_topics(self.db,scope,notes,by_topic_path)
            order=prioritize(query,scope,by_id,order,ranks,reasons,by_topic_path,reviewed_ids)
        window = slice((page-1)*limit,page*limit)
        if routing and routing['route']=='semantic_candidates_added':
            visible = len(set(order[window]) & novel_ids)
            if not visible:
                fallback = True
                routing.update(route='lexical_no_semantic_gain', new_candidates=0)
            else:
                routing['new_visible'] = visible
        if fallback:
            order = [pid for _, pid in lexical]
            ranks = {pid:1/(60+rank) for rank,pid in enumerate(order,1)}
            reasons = {pid:{'keyword':rank} for rank,pid in enumerate(order,1)}
            passages.clear()
            if mode=='adaptive' and not include_history and not (boolean or anchors):
                order=prioritize(query,scope,by_id,order,ranks,reasons,by_topic_path,reviewed_ids)
        page_ids = order[window]
        from knowledge_lifecycle import governance_summary
        # Ranking uses bounded passages. Generation needs every current, scoped
        # span of the selected version, including exceptions far from a hit.
        excerpts = {p:(self._excerpt(by_id[p],terms,passages) if compact else
                       (0,sanitize_capture(by_id[p]['content'],'memory').value)) for p in page_ids}
        if prepared is not None and not compact:
            # Keep the approved input private. Only the sanitized text travels to
            # the consumer, and only this retrieval attempt can supply it.
            for p in page_ids:
                note=by_id[p]
                prepared[note['path']]=(self._evidence_identity(note),excerpts[p][1])
        from session_scope import annotate_record, build_history_hint
        results = [annotate_record({'title': by_id[p]['title'], 'permalink': p, 'path': by_id[p]['path'],
                    'excerpt': excerpts[p][1], 'excerpt_start': excerpts[p][0], 'date': by_id[p]['date'],
                    'status': by_id[p]['status'], 'scope': by_id[p]['scope'],
                    'governance':governance_summary(by_id[p]['governance']),'evidence_sources':list(by_id[p]['evidence_sources']),
                    'score': ranks[p], 'retrieval': reasons[p],
                    'time_provenance':deepcopy(by_id[p].get('time_provenance')),
                    'source_session':by_id[p]['meta'].get('session_id'),
                    'source_event':by_id[p]['meta'].get('source_event') or by_id[p]['meta'].get('memory_event')},
                    scope=by_id[p]['scope'],
                    bound_scope=bound_scope,
                    is_current=bool(by_id[p]['governance'].get('usable_as_current')),
                    grant_id=grant_id) for p in page_ids]
        for row in results:
            if row['path'] in by_topic_path:
                row['topics']=sorted(by_topic_path[row['path']])
            source = row['permalink']
            row['excerpt_complete'] = not compact or row['excerpt']==by_id[source]['content']
            if not row['excerpt_complete'] and not include_history:
                from native_lifecycle import readback
                row['readback'] = readback(source)
        hint = build_history_hint(
            total=len(order),
            scope_filtered=select_stats['scope_filtered'],
            lifecycle_filtered=select_stats['lifecycle_filtered'],
            bound_scope=bound_scope,
            include_history=include_history,
        )
        return revision, {'results': results, 'total': len(order), 'page': page, 'mode': mode,
                'model': None if routing and not routing['model_attempted'] else getattr(self.models, 'embedding_name', None),
                **({'routing':routing} if routing else {}),
                # Compatibility indicator for scoped hits, never a hidden corpus count.
                'scope_filtered': int(bool(order and scope)),
                'lifecycle_filtered': select_stats['lifecycle_filtered'],
                **({'bound_scope': bound_scope} if bound_scope is not None else {}),
                **({'history_hint': hint} if hint is not None else {}),
                'evidence_boundary': 'Retrieved history; verify applicability against current instructions.'}

    @staticmethod
    def _excerpt(note, terms, passages):
        if note['permalink'] in passages:
            start=max(0,passages[note['permalink']]-150)
        elif len(note['content']) <= 900:
            # The only candidate offset is zero.
            start=0
        else:
            offsets=range(0,max(1,len(note['content'])),900)
            start=max(offsets,key=lambda i:len(set(tokens(note['content'][i:i+1200])) & terms))
        return start,note['content'][start:start+1200]

    def _event_path(self, event_id):
        return self._managed_path('engineering/memory-facts',uuid5(NAMESPACE_URL,event_id).hex+'.md')

    def _managed_path(self,folder,name):
        path=self.vault/folder/name
        ancestor=path
        while not (ancestor.exists() or ancestor.is_symlink() or getattr(ancestor,'is_junction',lambda:False)()):
            ancestor=ancestor.parent
        if not canonical_path(ancestor).is_relative_to(self.vault):raise ValueError('Managed memory path escapes the configured vault')
        return path

    def published_sources_match(self, event_id, sources):
        from memory_integration import published_sources_match
        with self.lock:
            return published_sources_match(self.db, event_id, sources)

    def retain(self, event_id, claims, sources, occurred_at=None):
        if not isinstance(event_id, str) or not event_id.strip() or not isinstance(claims, list) or not claims:
            raise ValueError('Event identity and nonempty claims are required')
        require_safe_identity(event_id)
        for claim in claims:
            if not isinstance(claim,dict):raise ValueError('Invalid claim shape')
            require_safe_identity(claim.get('scope','global'))
            require_safe_identity(claim.get('source',''))
        processed=sanitize_capture({'claims':claims,'sources':sources},'memory')
        claims=processed.value['claims'];sources=processed.value['sources']
        source_time = str(occurred_at) if occurred_at is not None else datetime.now(timezone.utc).isoformat()
        occurred = date_value(source_time)
        for claim in claims:
            for field in ('subject', 'predicate', 'value', 'quote', 'source'):
                if not isinstance(claim.get(field), str) or not claim[field].strip():
                    raise ValueError('Missing claim field: ' + field)
            if claim['source'] not in {'user', 'final'} or claim['quote'] not in sources.get(claim['source'], ''):
                raise ValueError('Claim evidence is not present in the specified original source')
        if len({scope_key(c.get('scope')) for c in claims}) != 1:
            raise ValueError('A source event must use one trusted project scope')
        payload = {'claims': claims, 'sources': sources, 'occurred_at': occurred,
                   'source_time': source_time, '_capture':processed.provenance()}
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.lock,self._catalog_read():
            # Reject projection directories redirected outside the authoritative vault.
            for folder in ('engineering','engineering/memory-facts','engineering/observations'):
                target=self.vault/folder
                if target.exists() and not canonical_path(target).is_relative_to(self.vault):
                    raise ValueError('Memory source destination escapes the configured vault')
            self._reconcile_events()
            # Identity covers the supplied payload; default timestamp is reconciled on exact retry.
            row = self.db.execute('SELECT payload FROM memory_events WHERE id=?', (event_id,)).fetchone()
            if row and occurred_at is None:
                payload['occurred_at'] = json.loads(row[0])['occurred_at']
                payload['source_time'] = json.loads(row[0]).get('source_time', payload['occurred_at'])
                serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            if row and 'source_time' not in json.loads(row[0]):
                # An old exact event retry keeps its original payload identity;
                # upgrading cannot reconstruct precision already discarded.
                legacy = {k:v for k,v in payload.items() if k != 'source_time'}
                if json.loads(row[0]) == legacy:
                    payload = legacy
                    serialized = row[0]
            if row and row[0] != serialized:
                raise ConflictError('Event identity already binds a different payload')
            target=self._event_path(event_id)
            if target.is_file() and parse_note(target,self.vault)['meta'].get('memory_event')!=event_id:
                raise ConflictError('Managed event destination contains a human-authored note')
            raw = self._event_document(event_id,payload)
            # Publish authoritative source before caching; retry rebuilds a missing cache.
            existing = target.read_text(encoding='utf-8') if target.is_file() else None
            if existing != raw and not (row and existing == self._event_document(event_id,payload,legacy=True)):
                atomic_text(target, raw)
            self.catalog_changed(self._event_path(event_id))
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO memory_events VALUES(?,?)', (event_id, serialized))
            self._publish_observations()
            return {'status': 'retained', 'event_id': event_id, 'duplicate': bool(row),
                    'source': str(self._event_path(event_id))}

    def _reconcile_events(self):
        revision=self.catalog.revision()
        if self._events_revision==revision:return
        present = {}
        for note in self.catalog.notes(events_only=True):
            if Path(note['path']).parent.as_posix()!='engineering/memory-facts':continue
            try:
                event = note['meta'].get('memory_event')
                payload = note['meta'].get('memory_payload')
                if event and isinstance(payload, dict):
                    claims=payload.get('claims');sources=payload.get('sources')
                    if not isinstance(claims,list) or not claims or not isinstance(sources,dict):continue
                    if any(not isinstance(c,dict) or any(not isinstance(c.get(k),str) or not c[k].strip() for k in ('subject','predicate','value','quote','source')) or c['source'] not in {'user','final'} or not isinstance(sources.get(c['source']),str) or c['quote'] not in sources[c['source']] for c in claims):continue
                    if not isinstance(payload.get('occurred_at'),str) or not date_value(payload['occurred_at']):continue
                    present[event] = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            except (OSError, yaml.YAMLError,TypeError,ValueError):
                continue
        with self.db:
            # A matching upsert still requires SQLite's writer lock on a cold read.
            removed = []
            for event, payload in self.db.execute('SELECT id,payload FROM memory_events'):
                if event not in present:
                    removed.append(event)
                elif present[event] == payload:
                    del present[event]
            for event in removed:
                self.db.execute('DELETE FROM memory_events WHERE id=?', (event,))
            for event, payload in present.items():
                self.db.execute('INSERT INTO memory_events VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload WHERE payload!=excluded.payload', (event,payload))
        self._events_revision=revision

    def observations(self, scope=None, *, as_of=None, include_history=False, bound_mode=False):
        operation = self._read_operation('observations', scope, bound_mode)
        if not operation.decision.allowed:return []
        rows = self._observations(operation=operation, as_of=as_of, include_history=include_history)
        return rows if operation.valid(self.db) else []

    def _observations(self, scope=None, *, as_of=None, include_history=False, visibility_data=None, hashes=None,
                      bound_mode=False, operation=None, resolver=None, excluded=None):
        if operation is not None:
            scope, bound_mode = operation.effective_scope, operation.bound_mode
        if type(include_history) is not bool:raise ValueError('include_history must be boolean')
        from admission import current_content
        from project_lifecycle import visibility
        from temporal_answers import EffectiveTime, bitemporal_metadata, cutoff, event_time, time_interval
        from knowledge_lifecycle import applicability, temporal
        instant=resolver.instant if resolver is not None else cutoff(as_of)
        with self.lock,self._catalog_read():
            self._reconcile_events()
            if visibility_data is None:visibility_data=visibility(self.db)
            if hashes is None:hashes={}
            catalog=self._source_view(reviewed_only=True,visibility_data=visibility_data,hashes=hashes)
            scope=self.resolve_scope(scope)
            catalog=[n for n in catalog if scope_matches(n['scope'], scope, bound=bound_mode)]
            resolver = resolver or EffectiveTime(catalog, instant)
            catalog = [resolver.project(n) for n in catalog]
            source_view=self._build_view(catalog,visibility_data,now=instant,deduplicate=False,hashes=hashes)
            reviewed={n['meta']['memory_event']:n for n in catalog if n['meta'].get('memory_event')
                      and n['_admission']['decision']=='accepted'
                      and (source_view[n['path']]['usable_as_current'] or include_history and
                           source_view[n['path']]['state'] in {'expired','review_due','superseded','disputed','project_completed','project_retired'})}
            groups = {}
            for row in self.db.execute('SELECT id,payload FROM memory_events'):
                if row['id'] not in reviewed:continue
                payload = json.loads(row['payload'])
                source_time = event_time(payload.get('source_time', payload['occurred_at']))
                lower, upper = time_interval(source_time)
                if (source_time['time_precision'] == 'ambiguous_timezone' and as_of is not None
                        or source_time['time_precision'] != 'ambiguous_timezone' and upper > instant):continue
                approved=current_content(reviewed[row['id']])
                for claim in payload['claims']:
                    if claim['quote'] not in approved or claim['value'] not in approved:continue
                    claim_scope = reviewed[row['id']]['scope']
                    state = resolver.state(claim)
                    if state != 'current' and (not include_history or state == 'not_yet_valid'):
                        if excluded is not None:
                            excluded.append(' '.join(claim[k] for k in ('subject','predicate','value','quote')))
                        continue
                    key = (scope_key(claim_scope), concept_key(claim['subject']), concept_key(claim['predicate']),applicability(claim))
                    group = groups.setdefault(key, {'subject': claim['subject'], 'predicate': claim['predicate'], 'scope': claim_scope, 'history': []})
                    group['history'].append({'value': claim['value'], 'quote': claim['quote'], 'role': claim['source'],
                                             'authority': claim.get('authority',claim['source']=='user'),
                                             'kind':claim.get('kind','fact'),'version':claim.get('version'),
                                             'applicability':claim.get('applicability'),
                                             **bitemporal_metadata(claim), 'valid_until':claim.get('valid_until'),
                                             **({'invalidated_at':claim['invalidated_at']} if claim.get('invalidated_at') else {}),
                                             **({'state':state} if state != 'current' else {}),
                                             'review_after':claim.get('review_after'),'verified_at':claim.get('verified_at'),
                                             'event_id': row['id'], **source_time,
                                             'source': 'main/engineering/memory-facts/' + self._event_path(row['id']).stem})
            result = []
            for group in groups.values():
                group['history'].sort(key=lambda h: (*time_interval(h), h['event_id']))
                # Explicit user decisions prevail over unverified assistant-only claims.
                usable=[h for h in group['history'] if not h.get('state') and temporal({**h,'status':'accepted' if h['role']=='user' and h['authority'] else 'experimental','date':h.get('source_date') or h['occurred_at'],'type':h['kind']},instant)['usable_as_current']]
                authoritative = [h for h in usable if h['role']=='user' and h['authority']] or usable
                if not authoritative:
                    group.update(current='',current_evidence=[],status='review_due',proof_count=len({h['event_id'] for h in group['history']}))
                    result.append(group);continue
                latest = authoritative[-1]
                preference=all(h['kind']=='preference' and h['role']=='user' and h['authority'] for h in authoritative)
                latest_lower = max(time_interval(h)[0] for h in authoritative)
                competing=[h for h in authoritative if time_interval(h)[1]>=latest_lower] if preference else authoritative
                if len({concept_key(h['value']) for h in competing})>1:
                    group.update(current='',current_evidence=[],conflicting_evidence=competing,status='disputed',proof_count=len({h['event_id'] for h in group['history']}))
                    result.append(group);continue
                group['current'] = latest['value']
                after_change=max((i+1 for i,h in enumerate(authoritative) if h['value']!=latest['value']),default=0)
                group['current_evidence'] = authoritative[after_change:]
                group['proof_count'] = len({h['event_id'] for h in group['history']})
                group['status'] = 'accepted' if latest['role']=='user' and latest['authority'] else 'experimental'
                result.append(group)
            return result

    def _publish_observations(self):
        keep=set()
        for row in self.observations():
            from observation_projection import document
            name,meta,body=document(row)
            keep.add(name+'.md')
            target=self._managed_path('engineering/observations',name+'.md')
            if target.is_file() and parse_note(target,self.vault)['meta'].get('managed_by')!='engineering-memory':raise ConflictError('Observation destination contains a human-authored note')
            rendered=markdown(meta,body)
            if not target.is_file() or target.read_text(encoding='utf8')!=rendered:
                atomic_text(target, rendered)
        for path in self._managed_path('engineering/observations','.boundary').parent.glob('*.md'):
            if path.name not in keep and canonical_path(path).is_relative_to(self.vault) and parse_note(path,self.vault)['meta'].get('managed_by')=='engineering-memory':path.unlink()

    def _event_document(self, event_id, payload, *, legacy=False):
        from conclusions import fact_body
        claims=payload['claims']
        return markdown({'title': claims[0]['subject'] + '：' + claims[0]['predicate'],
                            'type': 'memory_fact', 'knowledge_kind':claims[0].get('kind','fact'), 'status': 'accepted' if all(c['source']=='user' and c.get('authority',True) for c in claims) else 'experimental',
                            'date': payload.get('source_time', payload['occurred_at']), 'scope': claims[0].get('scope', 'global'),
                            'permalink': 'main/engineering/memory-facts/' + self._event_path(event_id).stem,
                            'memory_event': event_id, 'memory_payload': payload,
                            'source_event':event_id,
                            'derived_from':list(dict.fromkeys(ref for c in claims for ref in c.get('derived_from',[]) if isinstance(ref,str)))[:32],
                            'history_origin':'retained_fact'},
                           fact_body(claims,legacy=legacy))

    def forget_event(self, event_id):
        with self.lock:
            target=self._event_path(event_id)
            if target.is_file():
                note=parse_note(target,self.vault)
                meta=note['meta']
                payload=meta.get('memory_payload')
                prior=self.db.execute('SELECT payload FROM memory_events WHERE id=?',(event_id,)).fetchone()
                if (meta.get('memory_event')!=event_id or not isinstance(payload,dict)
                        or prior and json.loads(prior[0])!=payload):
                    raise ConflictError('The original fact no longer owns this document')
                try:expected=self._event_document(event_id,payload)
                except (KeyError,IndexError,TypeError,AttributeError) as exc:
                    raise ConflictError('Fact evidence requires manual review') from exc
                actual=target.read_text(encoding='utf-8')
                if actual!=expected and actual!=self._event_document(event_id,payload,legacy=True):
                    raise ConflictError('The fact has been edited since publication')
                target.unlink()
            self.catalog_changed(target)
            with self.db:
                self.db.execute('DELETE FROM memory_events WHERE id=?', (event_id,))
            self._publish_observations()

    def reflect(self, query, scope=None, generator=None, *, as_of=None, history=False, bound_mode=False,
                include_history=None):
        if include_history is not None:history = include_history
        operation = self._read_operation('memory_reflect', scope, bound_mode)
        if operation.decision.allowed:
            result = self._reflect_authorized(query, operation, generator, as_of=as_of, history=history)
            if operation.valid(self.db):return result
        return operation.denied(status='out_of_scope', answer='', citations=[])

    def _reflect_authorized(self, query, operation, generator=None, *, as_of=None, history=False):
        scope = operation.effective_scope
        with self.lock:
            self.db.execute('''CREATE TABLE IF NOT EXISTS memory_derivation_attempts(
                id TEXT PRIMARY KEY,query TEXT,scope TEXT,status TEXT,candidate TEXT,report TEXT,created TEXT)''')
            candidate={};attempt=uuid4().hex;persisted_query=sanitize_capture(query,'memory').value
            def capture(evidence):
                response=generator(evidence)
                candidate['response']=sanitize_capture(response,'memory').value
                return candidate['response']
            try:
                from temporal_answers import answer
                result=answer(self,query,scope,as_of,history,operation=operation)
                if result is None:result=self._reflect_grounded(query,operation,capture if generator else None)
                from derived_pages import rule_inputs
                if not history and not as_of and rule_inputs(self.state,result.get("citations",[]))["blocked"]:
                    result={"status":"insufficient_evidence","answer":"所引规则已失效或暂时无法核对。","citations":[]}
            except Exception as exc:
                report=getattr(exc,'report',{'accepted':False,'problems':[{'kind':type(exc).__name__}]})
                with self.db:self.db.execute('INSERT INTO memory_derivation_attempts VALUES(?,?,?,?,?,?,?)',
                    (attempt,persisted_query,scope or 'global','rejected',json.dumps(candidate,ensure_ascii=False),json.dumps(report,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
                exc.derivation_attempt=attempt
                raise
            with self.db:self.db.execute('INSERT INTO memory_derivation_attempts VALUES(?,?,?,?,?,?,?)',
                (attempt,persisted_query,scope or 'global','accepted',json.dumps(candidate,ensure_ascii=False),json.dumps(result.get('validation',{}),ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
            return {**result,'derivation_attempt':attempt}

    @staticmethod
    def _evidence_identity(note):
        return (note['permalink'],note['scope'],note['_admission']['review_id'],
                note['content'],tuple(note['evidence_sources']))

    def _reflect_grounded(self, query, operation, generator=None):
        from fidelity import residue,validate
        scope, bound_mode = operation.effective_scope, operation.bound_mode
        prepared={}
        retrieved = self._verified_recall(query,limit=8,compact=False,prepared=prepared,operation=operation)
        if retrieved.get('out_of_scope'):return retrieved
        query_terms = set(tokens(query))
        def related_observations():
            return [row for row in self._observations(operation=operation) if row['current_evidence'] and
                    set(tokens(row['subject']+' '+row['predicate']+' '+row['current'])) & query_terms]
        observation_revision=self.catalog.revision()
        relevant=related_observations()
        citations = list(dict.fromkeys([h['source'] for row in relevant for h in row['current_evidence']] + [r['permalink'] for r in retrieved['results']]))
        from derived_pages import rule_inputs, scoped_inputs
        if not citations or rule_inputs(self.state,citations)["blocked"]:
            return {'status':'insufficient_evidence', 'answer':'没有足够的相关来源支持回答。', 'citations':[]}
        evidence = {'observations':relevant, 'sources':retrieved['results'], 'allowed_citations':citations, 'query':query}
        # The exact-quote gate must see the same admitted spans and current facts
        # as retrieval. Reading raw Markdown here would promote unreviewed text.
        with self._catalog_read():
            # A file can change during rule lookup before the watcher reports it.
            bindings = self.source_bindings(citations)
            if set(b['source'] for b in bindings)!=set(citations) or not self.validate_sources(bindings):
                raise ValueError('source_changed_during_generation')
            if generator:
                inputs = scoped_inputs(self,scope,bound_mode=bound_mode)
            selected=[]
            for note in self._selected(scope,None,None,False,None,bound_mode=bound_mode):
                if note['permalink'] not in citations:continue
                previous=prepared.pop(note['path'],None)
                if previous is None:
                    # Observation evidence may cite a source outside the ranked eight.
                    text=sanitize_capture(note['content'],'memory').value
                else:
                    identity,text=previous
                    if identity!=self._evidence_identity(note):
                        raise ValueError('source_changed_during_generation')
                selected.append({'source':note['permalink'],'text':text})
            if prepared:raise ValueError('source_changed_during_generation')
            # A fact can be a proof without being a ranked source. Refresh that
            # channel only if a review, time boundary or catalog edit intervened.
            if relevant and self.catalog.revision()!=observation_revision and related_observations()!=relevant:
                raise ValueError('source_changed_during_generation')
        for row in relevant:
            for h in row['current_evidence']:
                selected.append({'source':h['source'],'text':h['quote']})
        evidence['residue']=residue(selected)
        evidence['residue']['source_basis']='processed_note_body_utf8_not_raw_markdown_file'
        if generator:
            response = generator(evidence)
            if (set(b['source'] for b in bindings)!=set(citations) or
                    not self.validate_sources(bindings) or scoped_inputs(self,scope,bound_mode=bound_mode)!=inputs):
                raise ValueError('source_changed_during_generation')
            if response.get('status')=='insufficient_evidence':
                if response.get('citations') or response.get('support'):raise ValueError('Insufficient evidence response cannot claim supported citations')
                return {'status':'insufficient_evidence','answer':response.get('answer','没有足够证据。'),'citations':[]}
            if not isinstance(response.get('answer'), str) or not response.get('answer') or not response.get('citations'):
                raise ValueError('Reflection requires an answer with source citations')
            if any(c not in citations for c in response['citations']):
                raise ValueError('Reflection cites unavailable evidence')
            support = response.get('support',[])
            supported = set()
            for item in support:
                citation,quote = item.get('citation'),item.get('quote')
                # The model input and the validator can contain the same document.
                # A quotation cannot cross the boundary between those copies.
                if (citation not in response['citations'] or not isinstance(quote,str) or not quote.strip()
                        or not any(quote in s['text'] for s in selected if s['source']==citation)):
                    raise ValueError('Reflection support is not an exact quote of cited available evidence')
                supported.add(citation)
            if supported != set(response['citations']):
                raise ValueError('Each reflection citation requires exact supporting evidence')
            cited=[s for s in selected if s['source'] in response['citations']]
            required=[r['current'] for r in relevant if any(h['role']=='user' and h.get('authority') for h in r['current_evidence'])]
            quality=validate(response['answer'],cited,required=required,require_coverage=False,claims=response.get('claims'))
            if not quality['accepted']:
                error=ValueError('Reflection rejected by literal fidelity gate');error.report=quality;raise error
            return {**response,'status':'synthesized','validation':quality}
        # The local page has no synthesizer to recover a rule omitted here.
        parts = [row['subject']+'：'+row['current'] for row in relevant]
        parts.extend(r['excerpt'] for r in retrieved['results'])
        answer = '\n\n'.join(dict.fromkeys(parts))
        return {'status':'evidence_only', 'answer':answer, 'citations':citations, 'evidence':evidence}

    def _generation(self):
        with self.lock,self._catalog_read():return self.catalog.revision()

    def query_revision(self):
        """Existing catalog's revision for bound query reuse; never starts a model."""
        with self.lock:return {'revision':self._query_revision_value(),'scope':'main_catalog'}

    def _query_revision_value(self,revision=None):
        return json.dumps({'catalog':self._generation() if revision is None else revision,'retrieval_policy':'knowledge-lifecycle-temporal-v3',
            'embedding':getattr(self.models,'embedding_name',None),'reranker':getattr(self.models,'reranker_name',None)},ensure_ascii=False)

    def page(self, name, query, scope=None, refresh=False, generator=None, *, history=False, version=None,
             bound_mode=False, as_of=None, include_history=False):
        if not isinstance(name,str) or not name.strip() or any(c in name for c in '/\\:') or name in {'.','..'}:
            raise ValueError('Knowledge page name must be a simple nonempty label')
        if not isinstance(query,str) or not query.strip() or type(history) is not bool or type(refresh) is not bool:
            raise ValueError('Invalid knowledge page request')
        if version is not None and (not isinstance(version,str) or not version or len(version)>128):raise ValueError('Invalid page version')
        if sum((refresh,history,version is not None))>1:raise ValueError('Choose refresh, history, or exact version')
        if type(include_history) is not bool:raise ValueError('include_history must be boolean')
        if (include_history or as_of is not None) and (history or version):
            raise ValueError('Choose a page version or a historical evidence query')
        operation = self._read_operation('memory_knowledge_page', scope, bound_mode)
        from derived_pages import page
        if operation.decision.allowed:
            with self.lock:
                result = page(self,name,query,operation,refresh=refresh,generator=generator,
                              history=history,version=version,as_of=as_of,include_history=include_history)
                if operation.valid(self.db):return result
        return operation.denied(name=name, query=query, status='out_of_scope', content=None,
                                citations=[], source_bindings=[])


def runtime_from_config(config, home):
    if config.get('resource_manager',{}).get('enabled') and os.environ.get('ENGINEERING_MEMORY_WORKER')!='1':
        from resource_client import RemoteRuntime
        return RemoteRuntime(home)
    result= MemoryRuntime(config['vault'], Path(home)/'state.sqlite',
                         use_models=config.get('memory_models', True),
                         cache=config.get('model_cache') or Path(home)/'models',
                         catalog_events=os.environ.get('ENGINEERING_MEMORY_WORKER')=='1' and
                                        os.environ.get('ENGINEERING_MEMORY_CATALOG_EVENTS')=='1')
    from knowledge_signals import configure
    configure(result, config)
    if isinstance(result.models,LocalModels):
        result.models.embedding_name=config.get('memory_embedding_model',result.models.embedding_name)
        result.models.reranker_name=config.get('memory_reranker_model',result.models.reranker_name)
        result.models.reranker_path=config.get('memory_reranker_path')
        result.models.embedding_path=config.get('memory_embedding_path')
    return result
