"""Behavior and SQL budgets for the private bridge runtime."""
from array import array
import json
import math
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

import admission
import knowledge_dedup as dedup
from knowledge_lifecycle import build_view
from knowledge_route import prioritize
import memory_runtime as runtime
import project_lifecycle


def note(name, body=None, **meta):
    return dict(path=name + ".md", permalink="main/" + name, title=name, scope="alpha",
                content=body or name, meta=dict(status="accepted", **meta),
                _admission={"decision": "accepted"})


class Vectors(unittest.TestCase):
    def test_interrupted_batch_rolls_back_and_restarts(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE memory_vectors(vector TEXT);
            INSERT INTO memory_vectors VALUES('[[1]]'), ('[[2]]'), ('[[3]]'), ('[[4]]');
            CREATE TRIGGER fail_last BEFORE UPDATE ON memory_vectors WHEN old.rowid=4
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            runtime.compact_vectors(db, 2)
        self.assertEqual([t for t, in db.execute("SELECT typeof(vector) FROM memory_vectors ORDER BY rowid")],
                         ["blob", "blob", "text", "text"])
        db.execute("DROP TRIGGER fail_last")
        self.assertEqual(runtime.compact_vectors(db, 2)["converted"], 2)
        self.assertEqual([runtime.decode_vectors(v)[0][0] for v, in db.execute(
            "SELECT vector FROM memory_vectors ORDER BY rowid")], [1, 2, 3, 4])

    def test_float32_and_legacy(self):
        vectors = [[0.123456789, -0.8], [0.0, 1.25]]
        raw = runtime.encode_vectors(vectors)
        self.assertEqual(raw, struct.pack("<4sII4f", b"VEC1", 2, 2, *vectors[0], *vectors[1]))
        for data in (raw, memoryview(raw)):
            rows = runtime.decode_vectors(data)
            self.assertEqual(len(rows), 2)
            for before, after in zip(vectors, rows):
                self.assertEqual(len(after), 2)
                self.assertLess(max(abs(x-y) for x, y in zip(before, after)), 1e-6)
        for legacy in (json.dumps(vectors), json.dumps(vectors).encode()):
            self.assertEqual(runtime.decode_vectors(legacy), vectors)
        for bad in (raw[:-1], raw + b"X", b"VEC1"):
            with self.assertRaises(ValueError):
                runtime.decode_vectors(bad)

    def test_empty_and_ragged(self):
        self.assertEqual(runtime.encode_vectors([]), b"VEC1" + bytes(8))
        self.assertEqual(runtime.decode_vectors(runtime.encode_vectors([])), [])
        self.assertEqual([list(v) for v in runtime.decode_vectors(runtime.encode_vectors([[], []]))],
                         [[], []])
        ragged = [[1, 2], [3]]
        raw = runtime.encode_vectors(ragged)
        self.assertEqual(json.loads(raw), ragged)
        self.assertEqual(runtime.decode_vectors(raw), ragged)

    def test_mixed_compaction_is_lossless_for_model_floats_and_resumable(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE memory_vectors(path TEXT, version TEXT, model TEXT, vector TEXT)")
        rows = [array("f", (math.sin(i+j) for i in range(384))).tolist() for j in range(2)]
        raw = json.dumps(rows)
        skipped = ["[[1],[]]", "invalid", "[1]", None, b"VEC1bad"]
        with db:
            db.executemany("INSERT INTO memory_vectors VALUES(?, 'v', 'm', ?)",
                           enumerate([raw, raw.encode(), *skipped]))
        def cosine(a, b):
            return sum(x*y for x, y in zip(a, b)) / (math.hypot(*a)*math.hypot(*b))
        def size():
            return db.execute("SELECT sum(length(cast(vector AS blob))) FROM memory_vectors").fetchone()[0]
        before = size()
        report = runtime.compact_vectors(db, batch_size=2)
        self.assertEqual(report, dict(converted=2, skipped=len(skipped), bytes_before=before,
                                      bytes_after=size()))
        self.assertGreater(before, 4 * size())
        saved = [r[0] for r in db.execute("SELECT vector FROM memory_vectors ORDER BY rowid")]
        self.assertEqual(saved[2:], skipped)
        for blob in saved[:2]:
            self.assertIsInstance(blob, bytes)
            self.assertEqual(cosine(*runtime.decode_vectors(blob)), cosine(*rows))
        self.assertEqual(runtime.compact_vectors(db)["converted"], 0)
        db.execute("UPDATE memory_vectors SET vector=? WHERE rowid=1", (raw,))
        self.assertEqual(runtime.compact_vectors(db)["converted"], 1)
        db.rollback()
        self.assertEqual(db.execute("SELECT vector FROM memory_vectors WHERE rowid=1").fetchone()[0], saved[0])
        with self.assertRaises(ValueError):
            runtime.compact_vectors(db, 0)


class Bridge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.rt = runtime.MemoryRuntime(self.vault, self.root / "state.sqlite", use_models=False)
        self.addCleanup(self.rt.close)
        self.db = self.rt.db

    def add(self, name, body, accepted=True, **fields):
        path = self.vault / (name + ".md")
        path.write_text(runtime.markdown(dict(title=name, scope="alpha", status="accepted", **fields),
                                         body), encoding="utf8")
        if accepted:
            admission.review(self.db, runtime.parse_note(path, self.vault), "accepted", "alpha",
                             "isolated", {"current_spans": [body]})

    def test_dense_writes_and_reads_blob(self):
        class Model:
            def embed(self, texts):
                return [[0.5, 1.0] for _ in texts]
        self.add("cache", "evidence")
        self.rt.models = Model()
        notes = self.rt.notes()
        rev = self.rt.catalog.revision()
        self.assertEqual(self.rt._dense("query", notes, {}, rev), [(1.0, "main/cache")])
        raw = self.db.execute("SELECT vector FROM memory_vectors").fetchone()[0]
        self.assertIsInstance(raw, bytes)
        self.assertEqual(self.rt._dense("query", notes, {}, rev), [(1.0, "main/cache")])

    def test_cli_compacts_without_model(self):
        with self.db:
            self.db.execute("INSERT INTO memory_vectors VALUES('x','v','m','[[0.25,0.5]]')")
        result = subprocess.run([sys.executable, str(Path(runtime.__file__).with_name("memory_cli.py")),
                                 "compact-vectors", "--home", str(self.root), "--batch-size", "1"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["converted"], 1)
        self.assertEqual(self.db.execute("SELECT vector FROM memory_vectors").fetchone()[0],
                         struct.pack("<4sIIff", b"VEC1", 1, 2, 0.25, 0.5))

    def test_alias_updates_prefix_priority_and_warm_sql(self):
        resolve = self.rt.resolve_scope
        self.assertEqual(resolve("D:/Repo/Lib"), "D:/Repo/Lib")
        with self.db:
            self.db.execute("INSERT INTO admission_scope_aliases VALUES('d:/repo','base','r')")
            self.assertEqual(resolve("D:/Repo/Lib"), "base")
            self.db.execute("INSERT INTO admission_scope_aliases VALUES('D:/Repo/lib','one','r')")
            self.assertEqual(resolve("d:/repo/lib/test"), "one")
            self.db.execute("UPDATE admission_scope_aliases SET identity='two' WHERE identity='one'")
            self.assertEqual(resolve("d:/repo/lib"), "two")
            self.db.execute("DELETE FROM admission_scope_aliases WHERE identity='two'")
            self.assertEqual(resolve("d:/repo/lib"), "base")
        self.assertEqual(resolve("D:/Repo2"), "D:/Repo2")
        sql = []
        self.db.set_trace_callback(sql.append)
        for i in range(32):
            self.assertEqual(resolve(f"D:/Repo/{i}"), "base")
        self.db.set_trace_callback(None)
        self.assertEqual([s for s in sql if "admission_scope_aliases" in s], [])
        self.db.execute("DELETE FROM admission_scope_aliases")
        self.assertEqual(resolve("d:/repo"), "d:/repo")
        self.db.rollback()
        self.assertEqual(resolve("d:/repo"), "base")

    def test_external_alias_change_reaches_next_selection(self):
        self.add("a", "proof")
        self.assertEqual(self.rt.notes()[0]["scope"], "alpha")
        db = sqlite3.connect(self.rt.state)
        self.addCleanup(db.close)
        with db:
            db.execute("INSERT INTO admission_scope_aliases VALUES('alpha','beta','r')")
        self.assertEqual(self.rt.resolve_scope("alpha"), "beta")
        self.assertEqual(self.rt.notes()[0]["scope"], "beta")
        with db:
            db.execute("UPDATE admission_scope_aliases SET identity='gamma' WHERE alias='alpha'")
        self.assertEqual(self.rt.resolve_scope("alpha"), "gamma")
        with db:
            db.execute("DELETE FROM admission_scope_aliases WHERE alias='alpha'")
        self.assertEqual(self.rt.resolve_scope("alpha"), "alpha")

    def test_dense_self_heals_corrupt_cached_vector_blob(self):
        calls = []
        class Model:
            def embed(self, texts):
                calls.append(list(texts))
                return [[0.5, 1.0] for _ in texts]
        self.add("cache", "evidence")
        self.rt.models = Model()
        notes = self.rt.notes()
        rev = self.rt.catalog.revision()
        version = runtime.vector_version(notes[0], self.rt.catalog.source_version("cache.md"))
        with self.db:
            self.db.execute("INSERT INTO memory_vectors VALUES(?,?,?,?)",
                            ("cache.md", version, "Model", b"VEC1\x00"))
        self.assertEqual(self.rt._dense("query", notes, {}, rev), [(1.0, "main/cache")])
        self.assertEqual(len(calls), 2)
        healed = self.db.execute("SELECT vector FROM memory_vectors WHERE path='cache.md'").fetchone()[0]
        self.assertEqual(runtime.decode_vectors(healed), [array("f", [0.5, 1.0])])

    def test_reviewed_only_does_not_trigger_temporal_full_scan(self):
        self.add("new", "This supersedes the earlier prose.")
        self.add("other", "unreviewed", False)
        sql = []
        self.db.set_trace_callback(sql.append)
        self.assertEqual([n["path"] for n in self.rt._source_view(reviewed_only=True)], ["new.md"])
        self.db.set_trace_callback(None)
        self.assertNotIn("SELECT path,version,note FROM memory_catalog_notes ORDER BY path", sql)

    def test_reviewed_only_prose_relations_and_ambiguity(self):
        self.add("old", "old proof")
        self.add("other", "not admitted", False, permalink="old")
        for body, meta, count in [
            ("This supersedes and replaces a proposal.", {}, 2),
            ("- supersedes [[old]]", {}, 3),
            ("-  replaces  [[old|ref]]", {}, 3),
            ("new proof", {"supersedes": "old"}, 3),
        ]:
            with self.subTest(body=body):
                self.add("new", body, **meta)
                notes = self.rt._source_view(reviewed_only=True)
                self.assertEqual(len(notes), count)
                self.assertTrue(build_view(notes)["old.md"]["usable_as_current"])

    def test_visibility_read_once(self):
        self.add("a", "approved")
        project_lifecycle.ensure_schema(self.db)
        sql = []
        self.db.set_trace_callback(sql.append)
        with self.rt._catalog_read():
            result = self.rt._selected("alpha", None, None, False, None)
        self.db.set_trace_callback(None)
        self.assertEqual([n["path"] for n in result], ["a.md"])
        self.assertEqual(sum("FROM project_lifecycle_registry" in s for s in sql), 1)

    def test_scan_reads_mixed_bound_vectors(self):
        self.add("a", "slow transaction")
        self.add("b", "slow storage")
        self.add("c", "different topic")
        self.add("d", "unrelated model")
        with self.db:
            for n in self.rt.notes():
                path = n["path"]
                version = json.dumps([self.rt.catalog.source_version(path),
                                      n["_admission"]["review_id"], None])
                if path == "c.md":
                    version = "stale"
                data = "[[1,0]]" if path == "a.md" else struct.pack("<4sIIff", b"VEC1", 1, 2, 1, 0)
                model = "other" if path == "d.md" else "m"
                self.db.execute("INSERT INTO memory_vectors VALUES(?,?,?,?)", (path, version, model, data))
        counts = dedup.scan_duplicates(self.rt)["counts"]
        self.assertEqual(counts.get("REVIEW_CANDIDATE"), 1, counts)

    def test_candidate_handles_float_views_and_encoded_passages(self):
        self.add("a", "first topic")
        self.add("b", "related topic")
        a, b = self.rt.notes()
        for vector in (memoryview(array("f", [1, 0])), runtime.encode_vectors([[1, 0], [1, 0]])):
            with self.subTest(kind=type(vector)):
                result = dedup.resolve_candidate(self.db, a, [b], vectors={"a.md": vector, "b.md": [1, 0]})
                self.assertEqual(result["action"], "REVIEW_CANDIDATE")


class Semantics(unittest.TestCase):
    def test_tokens(self):
        cases = [
            ("The Cat, CAT and a.b-c! foo_2 OR must", ["cat", "cat", "a.b-c", "foo_2"]),
            ("如何重放，重复传输。幂等！", ["何重", "重试", "重试", "去重"]),
            ("记忆库 Ａ_1 中 SQLite3. 数据库", ["a_1", "sqlite3.", "记忆", "忆库", "数据", "据库"]),
            ("... /。A+B !!! 中", ["a", "b"]),
            ("词汇表，如何。A！" * 20, ["a"] * 20 + ["词汇", "汇表"] * 20),
        ]
        for text, expected in cases:
            self.assertEqual(runtime.tokens(text), expected)

    def test_clean_cycle_and_cascade(self):
        a, b = note("a", "same"), note("b", "same")
        view = build_view([a, b])
        self.assertEqual(view["a.md"]["canonical"], "main/b")
        self.assertEqual(view["b.md"]["evidence_sources"], ["main/b", "main/a"])
        self.assertTrue(all(v["usable_as_current"] for v in build_view([a,b], deduplicate=False).values()))
        cycle = [note("a", "- replaces [[b]]"), note("b", supersedes="a")]
        self.assertEqual([v["state"] for v in build_view(cycle).values()], ["disputed"]*2)
        cascade = [note("a", fact_key="one", value="1", supersedes="c"),
                   note("b", fact_key="one", value="2"),
                   note("c", fact_key="two", value="3", supersedes="e"),
                   note("d", fact_key="two", value="4"), note("e")]
        for order in (cascade, cascade[::-1]):
            view = build_view(order)
            self.assertEqual(view["c.md"]["conflicting_sources"], ["main/d"])
            self.assertEqual(view["e.md"]["state"], "current")
            self.assertTrue(all(view[p+".md"]["state"]=="disputed" for p in "abcd"))

    def test_routing_boundaries_and_rank(self):
        reviewed = note("r", "reviewed span")
        reviewed["_admission"]["evidence"] = dict(review_method="scoped_consumer_evidence",
            current_spans=["reviewed span"], lookup_terms=[
                dict(span=0, when=[["ＳＱＬ", "请求用量"], ["用量"]])])
        notes = {"a": note("a", "default"), "r": reviewed,
                 "b": note("b", "已采用 sqlite 的索引"), "w": dict(note("w", "alpha 开发"), scope="global")}
        for query, expected in [("SQL 用量", "rabw"), ("nosql 用量", "abrw"),
                                ("请求用量", "abrw"), ("请求用量 用量", "rabw"),
                                ("有哪些开源数据库", "barw"), ("开发", "wabr"),
                                ('"SQL" 用量', "abrw")]:
            order = list("abrw")
            actual = prioritize(query, "alpha", notes, order, dict(a=4,b=3,r=2,w=1), {}, {})
            self.assertEqual(actual, list(expected), query)
