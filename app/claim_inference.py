"""Local multilingual premise/hypothesis classification for source-grounded claim review.

Includes P4 content-addressed SQLite/LRU NLI memoization cache keyed by
(claim_sha256, evidence_sha256, model_id, template_version). Only SHA-256 keys
and three probability floats are stored; no plaintext claim or evidence text is
persisted in the cache table.
"""

from collections import OrderedDict
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import threading
import time

MODEL = "Xenova/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7"
REVISION = "0864ced79bf1ef851bfaf9dd9de0aa54d735d9d0"
DEFAULT_MODEL_ID = f"{MODEL}@{REVISION}"
TEMPLATE_VERSION = "nli-premise-hypothesis-v1-maxlen384"

_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS nli_memo_cache (
    claim_sha256 TEXT NOT NULL,
    evidence_sha256 TEXT NOT NULL,
    model_id TEXT NOT NULL,
    template_version TEXT NOT NULL,
    scores_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_accessed REAL NOT NULL,
    PRIMARY KEY (claim_sha256, evidence_sha256, model_id, template_version)
);
CREATE INDEX IF NOT EXISTS nli_memo_lru ON nli_memo_cache(last_accessed);
"""


def cache_key(
    claim: str,
    evidence: str,
    model_id: str = DEFAULT_MODEL_ID,
    template_version: str = TEMPLATE_VERSION,
) -> tuple[str, str, str, str]:
    """Return deterministic content-addressed key for an NLI (claim, evidence) pair."""
    return (
        sha256(claim.encode("utf-8")).hexdigest(),
        sha256(evidence.encode("utf-8")).hexdigest(),
        str(model_id),
        str(template_version),
    )


class NliMemoCache:
    """Thread-safe bounded LRU + optional SQLite content-addressed NLI cache."""

    def __init__(
        self,
        *,
        db: sqlite3.Connection | None = None,
        db_path: str | Path | None = None,
        max_entries: int = 4096,
        max_sqlite_entries: int = 16384,
    ):
        if db is not None and db_path is not None:
            raise ValueError("Pass either db or db_path, not both")
        self._lock = threading.RLock()
        self._lru: OrderedDict[tuple[str, str, str, str], dict[str, float]] = OrderedDict()
        self._touches = OrderedDict()
        self.max_entries = max(1, int(max_entries))
        self.max_sqlite_entries = max(1, int(max_sqlite_entries))
        # MemoryRuntime owns the caller connection and may close it without
        # closing the cache. Keep only its filename. Anonymous databases have
        # no independent persistence, so they use the memory tier alone.
        self._db: sqlite3.Connection | None = None
        self._path = None
        if db is not None:
            self._path = next((r[2] for r in db.execute("PRAGMA database_list")
                               if r[1] == "main" and r[2]), None)
        elif db_path is not None:
            path = Path(db_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, timeout=0.05, check_same_thread=False)
        self._ready = False
        with self._persistence():
            pass
        self._hits = 0
        self._misses = 0
        self._sqlite_hits = 0

    @contextmanager
    def _persistence(self):
        """Only cold operations use SQLite. Never borrow a caller transaction."""
        conn = self._db
        try:
            try:
                if self._path:
                    conn = sqlite3.connect(self._path, timeout=0.05)
                if conn is not None and not self._ready:
                    conn.executescript(_CACHE_SCHEMA)
                    self._ready = True
            except sqlite3.OperationalError:
                yield None
                return
            try:
                yield conn
            except sqlite3.OperationalError:
                # Retry after contention or concurrent schema maintenance.
                self._ready = False
        finally:
            if conn is not None and self._path:
                conn.close()

    def _put_lru_locked(self, key: tuple[str, str, str, str], scores: dict[str, float]) -> None:
        self._lru[key] = dict(scores)
        self._lru.move_to_end(key)
        while len(self._lru) > self.max_entries:
            self._lru.popitem(last=False)

    def get(
        self,
        claim: str,
        evidence: str,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        template_version: str = TEMPLATE_VERSION,
    ) -> dict[str, float] | None:
        key = cache_key(claim, evidence, model_id, template_version)
        with self._lock:
            cached = self._lru.get(key)
            if cached is not None:
                self._lru.move_to_end(key)
                self._hits += 1
                if self._db is not None or self._path:
                    self._touches[key] = time.time()
                    self._touches.move_to_end(key)
                    if len(self._touches) > 64:
                        self._touches.popitem(last=False)
                return dict(cached)
            with self._persistence() as conn:
                if conn is not None:
                    row = conn.execute(
                        """SELECT scores_json FROM nli_memo_cache
                           WHERE claim_sha256=? AND evidence_sha256=?
                             AND model_id=? AND template_version=?""",
                        key,
                    ).fetchone()
                    if row is not None:
                        scores = {str(k): float(v) for k, v in json.loads(row[0]).items()}
                        self._put_lru_locked(key, scores)
                        self._hits += 1
                        self._sqlite_hits += 1
                        try:
                            with conn:
                                conn.execute(
                                    """UPDATE nli_memo_cache SET last_accessed=?
                                       WHERE claim_sha256=? AND evidence_sha256=?
                                         AND model_id=? AND template_version=?""",
                                    (time.time(), *key),
                                )
                        except sqlite3.OperationalError:
                            pass  # Disk recency is best effort.
                        return dict(scores)
            self._misses += 1
            return None

    def put(
        self,
        claim: str,
        evidence: str,
        scores: dict[str, float],
        *,
        model_id: str = DEFAULT_MODEL_ID,
        template_version: str = TEMPLATE_VERSION,
    ) -> None:
        key = cache_key(claim, evidence, model_id, template_version)
        clean = {str(k): float(v) for k, v in scores.items()}
        with self._lock:
            self._put_lru_locked(key, clean)
            with self._persistence() as conn:
                if conn is None:
                    return
                now = time.time()
                payload = json.dumps(clean, sort_keys=True)
                with conn:
                    if self._touches:
                        conn.executemany(
                            """UPDATE nli_memo_cache SET last_accessed=max(last_accessed, ?)
                               WHERE claim_sha256=? AND evidence_sha256=?
                                 AND model_id=? AND template_version=?""",
                            ((stamp, *touched) for touched, stamp in self._touches.items()),
                        )
                    conn.execute(
                        """INSERT INTO nli_memo_cache(
                               claim_sha256, evidence_sha256, model_id, template_version,
                               scores_json, created_at, last_accessed
                           ) VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(claim_sha256, evidence_sha256, model_id, template_version)
                           DO UPDATE SET scores_json=excluded.scores_json, last_accessed=excluded.last_accessed""",
                        (*key, payload, now, now),
                    )
                    # Limit eviction work even on a previously larger DB.
                    conn.execute(
                        """DELETE FROM nli_memo_cache WHERE rowid IN (
                               SELECT rowid FROM nli_memo_cache
                               ORDER BY last_accessed DESC, rowid DESC LIMIT 64 OFFSET ?
                           )""",
                        (self.max_sqlite_entries,),
                    )
                self._touches.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "sqlite_hits": self._sqlite_hits,
                "lru_size": len(self._lru),
            }

    def clear(self, *, clear_sqlite: bool = False) -> None:
        with self._lock:
            self._lru.clear()
            self._touches.clear()
            self._hits = 0
            self._misses = 0
            self._sqlite_hits = 0
            if clear_sqlite:
                with self._persistence() as conn:
                    if conn is not None:
                        with conn:
                            conn.execute("DELETE FROM nli_memo_cache")

    def close(self) -> None:
        with self._lock:
            self._lru.clear()
            self._touches.clear()
            self._path = None
            if self._db is not None:
                self._db.close()
                self._db = None


_DEFAULT_CACHE = NliMemoCache(max_entries=4096)


@lru_cache(maxsize=1)
def load_model(directory):
    from tokenizers import Tokenizer
    import onnxruntime as ort

    directory = Path(directory)
    labels = json.loads((directory / "config.json").read_text(encoding="utf-8"))[
        "id2label"
    ]
    labels = [labels[str(i)].lower() for i in range(len(labels))]
    if set(labels) != {"entailment", "neutral", "contradiction"}:
        raise ValueError("Unsupported NLI labels")
    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.no_truncation()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.add_session_config_entry("session.disable_prepacking", "1")
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    source = directory / "model_quantized.onnx"
    graph = directory / "claim_mapped.onnx"
    buffers = []
    if graph.is_file():
        import numpy as np

        # Keep the borrowed immutable arrays alive for the session lifetime.
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
        for name, dtype, shape, offset in json.loads(
            (directory / "claim_weights.json").read_text("utf-8")
        ):
            array = np.memmap(
                source, mode="r", dtype=dtype, shape=tuple(shape), offset=offset
            )
            value = ort.OrtValue.ortvalue_from_numpy(array)
            options.add_initializer(name, value)
            buffers.append((array, value))
    else:
        graph = source
    session = ort.InferenceSession(
        str(graph), options, providers=["CPUExecutionProvider"]
    )
    return tokenizer, session, labels, buffers


def _infer_onnx(directory, claim, premises):
    import numpy as np

    tokenizer, session, labels, _buffers = load_model(directory)
    outputs = []
    for premise in premises:
        encoded = tokenizer.encode(premise, claim)
        if len(encoded.ids) > 384:
            outputs.append({"entailment": 0.0, "neutral": 1.0, "contradiction": 0.0})
            continue
        arrays = {
            "input_ids": encoded.ids,
            "attention_mask": encoded.attention_mask,
            "token_type_ids": encoded.type_ids,
        }
        inputs = {
            i.name: np.array([arrays[i.name]], dtype=np.int64)
            for i in session.get_inputs()
        }
        logits = session.run(None, inputs)[0][0]
        probabilities = np.exp(logits - logits.max())
        probabilities /= probabilities.sum()
        outputs.append(dict(zip(labels, map(float, probabilities))))
    return outputs


def predict(
    directory,
    claim,
    premises,
    *,
    cache: NliMemoCache | None = None,
    cache_db: sqlite3.Connection | str | Path | None = None,
    model_id: str | None = None,
    template_version: str = TEMPLATE_VERSION,
    infer_fn=None,
):
    effective_model_id = model_id or DEFAULT_MODEL_ID
    owns_cache = False
    if cache is not None:
        memo = cache
    elif cache_db is not None:
        memo = (
            NliMemoCache(db=cache_db)
            if isinstance(cache_db, sqlite3.Connection)
            else NliMemoCache(db_path=cache_db)
        )
        owns_cache = True
    else:
        memo = _DEFAULT_CACHE

    try:
        results: list[dict[str, float] | None] = [None] * len(premises)
        missing_premises: list[str] = []
        missing_positions: dict[str, list[int]] = {}
        for idx, premise in enumerate(premises):
            if premise in missing_positions:
                missing_positions[premise].append(idx)
                continue
            cached = memo.get(
                claim,
                premise,
                model_id=effective_model_id,
                template_version=template_version,
            )
            if cached is not None:
                results[idx] = cached
            else:
                missing_premises.append(premise)
                missing_positions[premise] = [idx]

        if missing_premises:
            runner = infer_fn if infer_fn is not None else _infer_onnx
            computed = runner(directory, claim, missing_premises)
            if len(computed) != len(missing_premises):
                raise ValueError("NLI inference returned mismatched output count")
            for premise, score in zip(missing_premises, computed):
                memo.put(
                    claim,
                    premise,
                    score,
                    model_id=effective_model_id,
                    template_version=template_version,
                )
                for idx in missing_positions[premise]:
                    results[idx] = dict(score)
        return results
    finally:
        if owns_cache:
            memo.close()


def install(root):
    """Stage the three pinned public artifacts and publish the complete model directory."""
    import shutil
    import tempfile
    import urllib.request

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    dest = root / ("claim-nli-" + REVISION)
    if dest.is_dir():
        return dest
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "model"
        stage.mkdir()
        for name in ("config.json", "tokenizer.json", "onnx/model_quantized.onnx"):
            url = (
                "https://huggingface.co/"
                + MODEL
                + "/resolve/"
                + REVISION
                + "/"
                + name
                + "?download=true"
            )
            request = urllib.request.Request(
                url, headers={"User-Agent": "ContextRail-model-installer"}
            )
            with (
                urllib.request.urlopen(request, timeout=90) as reader,
                (stage / Path(name).name).open("wb") as writer,
            ):
                shutil.copyfileobj(reader, writer)
                length = reader.headers.get("Content-Length")
                if length and writer.tell() != int(length):
                    raise OSError("Incomplete model download")
        try:
            stage.rename(dest)
        except FileExistsError:
            if not dest.is_dir():
                raise
    return dest


if __name__ == "__main__":
    import argparse

    cli = argparse.ArgumentParser()
    cli.add_argument("--install", type=Path, required=True, metavar="MODEL_CACHE")
    print(install(cli.parse_args().install))
