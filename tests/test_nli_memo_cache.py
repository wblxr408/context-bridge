"""Unit tests for Content-Addressed NLI Memoization Cache (P4-Bridge).

Uses a deterministic counting stub inference function (zero model downloads).
"""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import claim_inference


class NliMemoCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "nli_cache.sqlite"
        self.calls = []

    def stub_infer(self, directory, claim, premises):
        self.calls.append((claim, list(premises)))
        outputs = []
        for premise in premises:
            if "entails" in premise:
                outputs.append({"entailment": 0.91, "neutral": 0.06, "contradiction": 0.03})
            elif "contradicts" in premise:
                outputs.append({"entailment": 0.02, "neutral": 0.05, "contradiction": 0.93})
            else:
                outputs.append({"entailment": 0.10, "neutral": 0.80, "contradiction": 0.10})
        return outputs

    def test_exact_hit_avoids_repeated_inference_and_preserves_order(self):
        cache = claim_inference.NliMemoCache(db_path=self.db_path, max_entries=64)
        self.addCleanup(cache.close)

        claim = "Refunds must be idempotent."
        premises = ["Policy entails idempotent refunds.", "Statement contradicts idempotency."]

        first = claim_inference.predict(
            Path(self.temp.name), claim, premises, cache=cache, infer_fn=self.stub_infer
        )
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.calls[0][1]), 2)
        self.assertEqual(cache.stats()["misses"], 2)
        self.assertEqual(cache.stats()["hits"], 0)

        # Mutating returned dict must not poison cached values
        first[0]["entailment"] = -999.0

        second = claim_inference.predict(
            Path(self.temp.name), claim, premises, cache=cache, infer_fn=self.stub_infer
        )
        self.assertEqual(len(self.calls), 1, "Unchanged (claim, premises) must hit cache without inference")
        self.assertEqual(second[0]["entailment"], 0.91)
        self.assertEqual(second[1]["contradiction"], 0.93)
        self.assertEqual(cache.stats()["hits"], 2)

    def test_partial_batch_hit_and_in_batch_dedup(self):
        cache = claim_inference.NliMemoCache(db_path=self.db_path, max_entries=64)
        self.addCleanup(cache.close)

        claim = "Cache keys include model_id."
        p1 = "Design entails model_id in cache key."
        p2 = "Unrelated note."

        # Duplicate p1 in the same batch should only invoke inference once
        out1 = claim_inference.predict(
            Path(self.temp.name), claim, [p1, p1], cache=cache, infer_fn=self.stub_infer
        )
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], [p1])
        self.assertEqual(len(out1), 2)
        self.assertEqual(out1[0], out1[1])

        # Second call with [p2, p1] should only infer p2 and preserve output order
        out2 = claim_inference.predict(
            Path(self.temp.name), claim, [p2, p1], cache=cache, infer_fn=self.stub_infer
        )
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][1], [p2])
        self.assertEqual(out2[0]["neutral"], 0.80)
        self.assertEqual(out2[1]["entailment"], 0.91)

    def test_model_id_and_template_version_partition_cache_keys(self):
        cache = claim_inference.NliMemoCache(db_path=self.db_path, max_entries=64)
        self.addCleanup(cache.close)

        claim = "Versioned key check."
        premise = "Evidence entails versioned key check."

        claim_inference.predict(
            Path(self.temp.name),
            claim,
            [premise],
            cache=cache,
            model_id="model-v1",
            template_version="tpl-v1",
            infer_fn=self.stub_infer,
        )
        self.assertEqual(len(self.calls), 1)

        # Different model_id -> cache miss
        claim_inference.predict(
            Path(self.temp.name),
            claim,
            [premise],
            cache=cache,
            model_id="model-v2",
            template_version="tpl-v1",
            infer_fn=self.stub_infer,
        )
        self.assertEqual(len(self.calls), 2)

        # Different template_version -> cache miss
        claim_inference.predict(
            Path(self.temp.name),
            claim,
            [premise],
            cache=cache,
            model_id="model-v1",
            template_version="tpl-v2",
            infer_fn=self.stub_infer,
        )
        self.assertEqual(len(self.calls), 3)

    def test_sqlite_persistence_across_restart_and_no_plaintext_stored(self):
        claim = "Secret claim text MUST_NOT_APPEAR_IN_SQLITE."
        premise = "Evidence entails MUST_NOT_APPEAR_PREMISE."

        cache1 = claim_inference.NliMemoCache(db_path=self.db_path, max_entries=64)
        try:
            claim_inference.predict(
                Path(self.temp.name), claim, [premise], cache=cache1, infer_fn=self.stub_infer
            )
        finally:
            cache1.close()
        self.assertEqual(len(self.calls), 1)

        # Confirm SQLite stores content-addressed SHA-256 keys only, no plaintext text
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM nli_memo_cache").fetchall()
            self.assertEqual(len(rows), 1)
            serialized = str(rows)
            self.assertNotIn("MUST_NOT_APPEAR_IN_SQLITE", serialized)
            self.assertNotIn("MUST_NOT_APPEAR_PREMISE", serialized)
        finally:
            conn.close()

        # Fresh cache instance hits SQLite without calling stub_infer
        cache2 = claim_inference.NliMemoCache(db_path=self.db_path, max_entries=64)
        self.addCleanup(cache2.close)
        restored = claim_inference.predict(
            Path(self.temp.name), claim, [premise], cache=cache2, infer_fn=self.stub_infer
        )
        self.assertEqual(len(self.calls), 1, "Restarted cache must hit SQLite without re-running ONNX")
        self.assertEqual(restored[0]["entailment"], 0.91)
        self.assertEqual(cache2.stats()["sqlite_hits"], 1)

    def test_lru_eviction_bounds_memory_and_sqlite(self):
        cache = claim_inference.NliMemoCache(db_path=self.db_path, max_entries=2, max_sqlite_entries=2)
        self.addCleanup(cache.close)

        claim_inference.predict(Path(self.temp.name), "c", ["p1", "p2"], cache=cache, infer_fn=self.stub_infer)
        self.assertEqual(len(self.calls), 1)
        # Touch p1 so p2 becomes LRU
        claim_inference.predict(Path(self.temp.name), "c", ["p1"], cache=cache, infer_fn=self.stub_infer)
        self.assertEqual(len(self.calls), 1)
        # Insert p3 -> evicts p2
        claim_inference.predict(Path(self.temp.name), "c", ["p3"], cache=cache, infer_fn=self.stub_infer)
        self.assertEqual(len(self.calls), 2)
        # p1 still hits; p2 misses
        claim_inference.predict(Path(self.temp.name), "c", ["p1"], cache=cache, infer_fn=self.stub_infer)
        self.assertEqual(len(self.calls), 2)
        claim_inference.predict(Path(self.temp.name), "c", ["p2"], cache=cache, infer_fn=self.stub_infer)
        self.assertEqual(len(self.calls), 3)


if __name__ == "__main__":
    unittest.main()
