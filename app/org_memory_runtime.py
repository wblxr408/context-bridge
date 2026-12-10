"""Persistent memory corpus and provider lineage behind authenticated governance actions."""

import json
import math
import os
import re
from urllib import error
import org_memory_budget
from org_personal_runtime import host_module

import memory_evolution as evo
import org_native_evolution as native
import org_coevo
import org_memory_freshness as freshness
import org_task_bridge

SCHEMA = """
CREATE TABLE IF NOT EXISTS kn_memory_records (
  team TEXT, scope TEXT, kind TEXT, id TEXT, body TEXT NOT NULL,
  PRIMARY KEY(team,scope,kind,id));
""" + freshness.SCHEMA + org_task_bridge.SCHEMA + ";"
READ = {
    "read",
    "recall",
    "history",
    "native_read",
    "native_catalog",
    "coevo_recall",
    "corpus_export",
}
OPS = (
    READ
    | {"record", "compile", "cite", "feedback", "evolve", "bind", "corpus_import"}
    | native.OPS
    | org_coevo.OPS
)
STEP = re.compile(r"step-[0-9]{4,12}\Z")


def completion(messages, structured=True, temperature=0):
    import org_knowledge as k
    from org_rules import RegistryError

    base = os.environ.get("BRIDGE_MEMORY_MODEL_URL", "").rstrip("/")
    model = os.environ.get("BRIDGE_MEMORY_MODEL")
    if not base or not model:
        k.fail(
            503,
            "Configure BRIDGE_MEMORY_MODEL_URL and BRIDGE_MEMORY_MODEL or supply structured compiler output",
        )
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("BRIDGE_MEMORY_MODEL_KEY")
    if token:
        headers["Authorization"] = "Bearer " + token
    body = {"model": model, "temperature": temperature, "messages": messages, "max_tokens":4096}
    if structured:
        body["response_format"] = {"type": "json_object"}
    try:
        result = org_memory_budget.send(base + "/chat/completions",body,headers,owner="org_completion",timeout=90)
        return result["choices"][0]["message"]["content"], result.get("usage", {})
    except RegistryError:
        raise
    except (ValueError, IndexError, KeyError, TypeError, error.URLError, TimeoutError):
        k.fail(502, "The configured memory model returned no usable structured result")


def chat(instruction, payload):
    import org_knowledge as k

    content, _ = completion(
        [
            {"role": "system", "content": instruction},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]
    )
    try:
        return json.loads(content)
    except (ValueError, TypeError):
        k.fail(502, "Model output is not a JSON document")


def embedding(text, name):
    import org_knowledge as k
    from org_rules import RegistryError

    base = os.environ.get("BRIDGE_MEMORY_MODEL_URL", "").rstrip("/")
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("BRIDGE_MEMORY_MODEL_KEY")
    if token:
        headers["Authorization"] = "Bearer " + token
    if not base:
        k.fail(503, "Configure the embedding endpoint with BRIDGE_MEMORY_MODEL_URL")
    data = {"model": name, "input": text}
    try:
        vec = org_memory_budget.send(base + "/embeddings",data,headers,owner="org_embedding",timeout=45)["data"][0]["embedding"]
    except RegistryError:
        raise
    except (OSError, ValueError, TypeError, IndexError, KeyError):
        k.fail(502, "Embedding service returned no vector")
    return vector(vec)


def vector(v):
    import org_knowledge as k

    if (
        not isinstance(v, list)
        or not 1 <= len(v) <= 8192
        or any(
            type(x) not in (int, float) or not math.isfinite(x) or abs(x) > 1e12
            for x in v
        )
    ):
        k.fail(400, "Invalid embedding")
    return v


class Corpus:
    def __init__(self, db, team, scope):
        self.db, self.key = db, (team, scope)
        self.stale = {r[0] for r in db.execute("SELECT step FROM kn_dirty_steps WHERE team=? AND scope=?", self.key)}
        self.insight_floor=0

    def get(self, kind, identity, required=True):
        import org_knowledge as k

        row = self.db.execute(
            """SELECT r.body FROM kn_memory_records r WHERE r.team=? AND r.scope=? AND r.kind=? AND r.id=?
            AND NOT EXISTS (SELECT 1 FROM kn_derived_retirement d WHERE (d.team,d.scope,d.kind,d.id)=(r.team,r.scope,r.kind,r.id))""",
            (*self.key, kind, identity),
        ).fetchone()
        if row:
            return json.loads(row[0])
        if required:
            k.fail(404, "The memory record is unavailable in this scope")

    def all(self, kind):
        return [
            json.loads(r[0])
            for r in self.db.execute(
                """SELECT r.body FROM kn_memory_records r WHERE r.team=? AND r.scope=? AND r.kind=?
                AND NOT EXISTS (SELECT 1 FROM kn_derived_retirement d WHERE (d.team,d.scope,d.kind,d.id)=(r.team,r.scope,r.kind,r.id))
                ORDER BY r.rowid""",
                (*self.key, kind),
            )
        ]

    def put(self, kind, identity, doc):
        import org_knowledge as k

        old = self.get(kind, identity, False)
        if old is not None:
            if old != doc:
                k.fail(409, "Memory identifier already has different contents")
            return old
        record=(*self.key,kind,identity,k.enc(doc))
        if self.db.execute("SELECT 1 FROM kn_derived_retirement WHERE (team,scope,kind,id)=(?,?,?,?)",record[:4]).fetchone():
            freshness.publish_record(self.db,record)
        else:
            self.db.execute("INSERT INTO kn_memory_records VALUES(?,?,?,?,?)",record)
        return doc

    def rows(self):
        docs = {c["step"]: c for c in self.all("compilation")}
        ids = {}
        for ref in self.all("insight_id"):
            ids.setdefault(ref["step"], []).append(ref["id"])
        return [
            {
                **r,
                "compilation": docs.get(r["step"]),
                "insight_ids": ids.get(r["step"], []),
            }
            for r in self.all("raw")
            if r["step"] not in self.stale
        ]


def compile_trace(c, raw, doc, confidence=True):
    native = None
    import org_knowledge as k

    if raw["step"] in c.stale:
        k.fail(409, "Cannot compile a task from a retired source")

    if doc is None:
        old = c.get("compilation", raw["step"], False)
        if old:
            return old
        from org_wikitrace_native import compile_native
        from org_rules import RegistryError

        try:
            if os.environ.get("BRIDGE_MEMORY_MODEL") and os.environ.get("BRIDGE_MEMORY_MODEL_URL"):
                doc, native = compile_native(raw, chat, confidence)
            else:
                doc=host_module("task_experience").extract_result(raw)
        except ImportError:
            doc=host_module("task_experience").extract_result(raw)
        except RegistryError:
            raise
        except ValueError:
            k.fail(502, "Compiler output could not be grounded in the trajectory")
    k.shape(doc, "analysis insights")
    output = {"step": raw["step"], "outcome": raw["outcome"]}
    for field, keys, low, high in (
        ("analysis", ["claim"], 0, 64),
        ("insights", ["title", "guideline", "applicability"], 0, 3),
    ):
        parsed = []
        for item in k.seq(doc[field], low, high):
            k.shape(item, " ".join(keys) + " turn", "quote")
            turn = k.num(item["turn"])
            if turn > len(raw["turns"]):
                k.fail(400, "Citation is outside the original trajectory")
            parsed_item = {**{key: k.text(item[key], 8000) for key in keys}, "turn": turn}
            quote = item.get("quote", item.get("claim"))
            try:
                parsed_item=host_module("task_experience").anchored_item(raw["turns"],turn,quote,parsed_item)
            except ValueError as exc:
                k.fail(400, str(exc))
            parsed.append(parsed_item)
        output[field] = parsed
    if native is not None:
        output["native"] = native
    return c.put("compilation", raw["step"], output)


def index_current(c, program=None):
    import org_fused_recall
    if program is None:
        history = c.all("generation")
        program = history[-1]["program"] if history else evo.BASE
    rows = org_fused_recall.grounded(c.rows())
    count=max([c.insight_floor]+[int(r["id"][8:]) for r in c.all("insight_id") if r["id"][8:].isdigit()])
    for row in sorted(rows, key=lambda row: row["step"]):
        for ordinal in range(
            len(row["insight_ids"]) + 1, len(row["compilation"]["insights"]) + 1
        ):
            count += 1
            identity = f"insight-{count:04d}"
            c.put(
                "insight_id",
                identity,
                {"id": identity, "step": row["step"], "ordinal": ordinal},
            )
    kind = "provider_index_" + evo.ident(program)
    for step, outcome, fields in evo.materialize(program, rows):
        c.put(kind, step, {"step": step, "outcome": outcome, "fields": fields})


def recall(c, d):
    import org_knowledge as k

    if d.get("mode","unified") == "unified":
        import org_fused_recall
        return org_fused_recall.recall(c,d)
    query = k.text(d.get("query"), 4000)
    mode = k.enum(d.get("mode", "wikitrace"), {"none", "kinj", "wikitrace", "provider"})
    packet = {"mode": mode, "insights": [], "recommended": []}
    if mode == "none":
        return packet
    import org_fused_recall
    rows = org_fused_recall.grounded(c.rows())
    if mode == "provider":
        history = c.all("generation")
        program = history[-1]["program"] if history else evo.BASE
        if "generation" in d:
            gen = k.num(d["generation"], 0)
            if gen > len(history):
                k.fail(404, "Memory generation unavailable")
            program = history[gen - 1]["program"] if gen else evo.BASE
        by_id = {r["step"]: r for r in rows}
        stored = c.all("provider_index_" + evo.ident(program))
        bank = (
            [(s["step"], s["outcome"], s["fields"]) for s in stored]
            if stored
            else evo.materialize(program, rows)
        )
        ids = evo.select(program, bank, query)
        rows = [by_id[s] for s in ids if s in by_id]
        packet["provider"] = evo.ident(program)
    for r in rows:
        for i, insight in enumerate(r["compilation"]["insights"], 1):
            packet["insights"].append(
                {
                    **insight,
                    "step": r["step"],
                    "id": i,
                    "insight_id": r["insight_ids"][i - 1],
                    "outcome": r["outcome"],
                }
            )
    if mode == "kinj" and not d.get("render"):
        return packet
    model = (
        os.environ.get("BRIDGE_MEMORY_EMBEDDING_MODEL") if mode == "wikitrace" else None
    )
    emb = (
        vector(d["embedding"])
        if "embedding" in d
        else embedding(query, model)
        if model
        else None
    )

    def key(r):
        if emb is None:
            return -evo.cosine(
                evo.terms(query, "both"), evo.terms(r["task"], "both")
            ), r["step"]
        rv = r.get("embedding")
        if model and "embedding" not in d and r.get("embedding_model") != model:
            rv = embedding(r["task"], model)
        if rv is None or len(emb) != len(rv):
            k.fail(409, "Supply compatible task embeddings for this corpus")
        norm = math.sqrt(sum(x * x for x in emb) * sum(y * y for y in rv)) or 1
        return -sum(a * b for a, b in zip(emb, rv)) / norm, r["step"]

    ordered = rows if mode == "provider" else sorted(rows, key=key)[:3]
    if mode != "kinj":
        packet["recommended"] = [
            {key: r[key] for key in ("step", "task", "outcome")} for r in ordered
        ]
    if d.get("render") is True:
        from org_wikitrace_native import wiki

        try:
            packet["wiki"] = wiki(rows, [r["step"] for r in ordered], mode)
        except ImportError:
            k.fail(503, "Install the pinned WikiTrace dependency in requirements.txt")
    return packet


def execute(db, team, member, d):
    import org_knowledge as k

    if not isinstance(d, dict):
        k.fail(400, "Provide a memory operation")
    op = k.enum(d.get("op"), OPS)
    scope = k.text(d.get("scope"))
    k.scope_access(db, team, member, scope, "read" if op in READ else "write")
    corpus = Corpus(db, team, scope)
    if op == "bind":
        import org_memory_review

        step = k.text(d.get("step"))
        turn = k.num(d.get("turn"))
        raw = corpus.get("raw", step)
        compiled = corpus.get("compilation", step)
        bundle, _ = k.get_bundle(
            db, team, member, k.text(d.get("rule")), k.num(d.get("version")), "write"
        )
        if bundle["scope"] != scope or turn > len(raw["turns"]):
            k.fail(400, "Choose a turn and rule in this scope")
        record = compiled.get("native") or {
            "step_id": step,
            "outcome": raw["outcome"],
            "body": "\n".join(v["claim"] for v in compiled["analysis"]),
            "insight_items": compiled["insights"],
        }
        return org_memory_review.bind(
            db,
            team,
            member,
            {
                "rule": d["rule"],
                "version": d["version"],
                "evidence": d.get("evidence"),
                "record": record,
                "raw_turn": {
                    **(
                        raw["locations"][turn - 1]
                        if "locations" in raw
                        else {"file": "trajectory.jsonl", "line": turn}
                    ),
                    "data": raw["turns"][turn - 1],
                },
            },
        )
    return operate(corpus, op, d)


def run_scoped(registry, token, external, d, *, direct_identity=None):
    import org_knowledge as k

    if d.get("op") not in ("evolve", "native_evolve") or "rounds" not in d:
        return scoped(registry, token, external, d, direct_identity=direct_identity)
    rounds = k.num(d["rounds"])
    if rounds > 64:
        k.fail(400, "At most 64 generations per request")
    start = k.num(d.get("generation"), 0)
    run = k.text(d.get("run"))
    results = []
    for index in range(rounds):
        payload = {key: value for key, value in d.items() if key != "rounds"}
        payload.update(generation=start + index, run=run)
        if "seed" in d:
            payload["seed"] = k.num(d["seed"], 0) + index
        principal = None
        if direct_identity is None and isinstance(token, str) and token.startswith("oidc:"):
            import org_access

            principal = org_access.introspect(token[5:])
        results.append(scoped(registry, token, principal, payload, direct_identity=direct_identity))
    return {
        "run": run,
        "generation": start + rounds,
        "generations": results,
        "winner": results[-1]["winner"],
    }


def scoped(registry, token, external, d, *, direct_identity=None):
    import sqlite3
    import org_access
    import org_knowledge as k

    scope = k.text(d.get("scope"))
    op = k.enum(d.get("op"), OPS)
    mode = "read" if op in READ else "write"

    def authorize(db, principal):
        team, member, role = registry.identity(db, token, principal, direct_identity=direct_identity)
        if role not in ("member", "reviewer"):
            k.fail(403, "Member credential required")
        k.scope_access(db, team, member, scope, mode)
        return team, member

    # Scope rows are append-only. Stage expensive model work outside a registry transaction.
    scratch = sqlite3.connect(":memory:")
    try:
        scratch.executescript(SCHEMA)
        with registry.transaction() as db:
            team, member = authorize(db, external)
            key = (team, scope)
            freshness.recheck(db,key)
            note_versions={}
            if op == "record":
                freshness.validate_bindings(db,team,scope,d.get("source_bindings",[]))
                note_versions=freshness.bind_notes(db,key,d.get("note_sources",[]))
            revision = freshness.clock(db, key)
            insight_floor=db.execute("""SELECT coalesce(max(n),0) FROM (
                SELECT CAST(substr(id,9) AS INTEGER) n FROM kn_derived_retirement WHERE team=? AND scope=? AND kind='insight_id'
                UNION ALL SELECT CAST(substr(id,9) AS INTEGER) FROM kn_retired_versions WHERE team=? AND scope=? AND kind='insight_id')""",(*key,*key)).fetchone()[0]
            records = freshness.visible_records(db, key)
            scratch.executemany(
                "INSERT INTO kn_memory_records VALUES(?,?,?,?,?)", records
            )
            scratch.executemany("INSERT INTO kn_dirty_steps VALUES(?,?,?,?,?)",
                db.execute("SELECT * FROM kn_dirty_steps WHERE team=? AND scope=?", key))
        version = scratch.execute("SELECT count(*) FROM kn_memory_records").fetchone()[
            0
        ]
        staging = Corpus(scratch, team, scope)
        staging.insight_floor=insight_floor
        checkpoint = None
        if op in ("evolve", "native_evolve") and "run" in d:
            run = k.text(d["run"])
            base = k.num(d.get("generation"), 0)
            previous = staging.get(
                "evolution_checkpoint", k.enc([op, run, base]), False
            )
            if previous and previous["input"] != d:
                k.fail(409, "Conflicting evolution continuation")
            checkpoint = previous
        if checkpoint:
            result = staging.get(
                "generation" if op == "evolve" else "native_generation", str(base + 1)
            )
        else:
            result = operate(staging, op, d)
            if op in ("evolve", "native_evolve") and "run" in d:
                staging.put(
                    "evolution_checkpoint", k.enc([op, run, base]), {"input": d}
                )
        fresh = org_access.introspect(token[5:]) if (direct_identity is None and external) else None
        with registry.transaction() as db:
            if authorize(db, fresh) != (team, member):
                k.fail(403, "Scope changed during operation")
            if op == "record":
                freshness.validate_bindings(db,team,scope,d.get("source_bindings",[]))
                if note_versions!=freshness.bind_notes(db,key,d.get("note_sources",[])):
                    k.fail(409,"Source note changed before publication")
            freshness.recheck(db,key)
            if freshness.clock(db,key) != revision:
                k.fail(
                    409,
                    "Memory changed while processing. Retry against the current corpus.",
                )
            for record in scratch.execute(
                    "SELECT * FROM kn_memory_records WHERE rowid>? ORDER BY rowid",
                    (version,),
                ):
                freshness.publish_record(db,record)
            if op=="record" and note_versions:
                db.executemany("INSERT OR IGNORE INTO kn_step_files VALUES(?,?,?,?,?)",
                    ((*key,d["step"],s,v) for s,v in note_versions.items()))
        return result
    finally:
        scratch.close()


def operate(c, op, d):
    import org_knowledge as k

    if op == "corpus_import":
        import org_corpus_io

        result = org_corpus_io.ingest(c, d.get("runs"))
        index_current(c)
        return result
    if op == "corpus_export":
        rows={r["step"]:r for r in c.rows()}
        return {"rows":[rows.get(r["step"],{**r,"compilation":None,"insight_ids":[]}) for r in c.all("raw")]}
    if op in org_coevo.OPS:
        return org_coevo.run(c, op, d)
    if op in native.OPS:
        return native.execute(c, op, d)
    if op == "record":
        k.shape(d, "scope op step task outcome turns result", "embedding source_bindings note_sources")
        step = k.text(d["step"])
        if not STEP.fullmatch(step):
            k.fail(400, "Use step- followed by at least four digits")
        turns = k.seq(d["turns"], 1, 10000)
        if any(not isinstance(t, dict) for t in turns) or len(k.enc(turns)) > 4_000_000:
            k.fail(400, "Invalid trajectory")
        raw = {
            "step": step,
            "task": k.text(d["task"], 16000),
            "turns": turns,
            "outcome": k.enum(d["outcome"], {"success", "failure"}),
            "result": k.text(d["result"], 64000),
        }
        raw["task_case"]={"id":step,"outcome":raw["outcome"],"outcome_source":"member_terminal_report"}
        host_module("task_experience").require_outcome(raw["task_case"])
        if d.get("source_bindings"):
            raw["source_bindings"] = d["source_bindings"]
        if d.get("note_sources"):
            raw["note_sources"]=sorted(set(d["note_sources"]))
        if "embedding" in d:
            raw["embedding"] = vector(d["embedding"])
        elif os.environ.get("BRIDGE_MEMORY_EMBEDDING_MODEL"):
            prior = c.get("raw", step, False)
            model = os.environ["BRIDGE_MEMORY_EMBEDDING_MODEL"]
            raw["embedding_model"] = model
            raw["embedding"] = (
                prior["embedding"]
                if prior and prior.get("embedding_model") == model
                else embedding(raw["task"], model)
            )
        return c.put("raw", step, raw)
    if op == "compile":
        k.shape(d, "scope op step", "compilation confidence")
        compiled = compile_trace(
            c,
            c.get("raw", k.text(d["step"])),
            d.get("compilation"),
            d.get("confidence") is not False,
        )
        index_current(c)
        return compiled
    if op == "recall":
        return recall(c, d)
    if op == "read":
        layer = k.enum(
            d.get("layer"),
            {"index", "actions", "raw", "files", "compilation", "insight"},
        )
        if layer == "insight" and "id" in d:
            ref = c.get("insight_id", k.text(d["id"]))
            doc = c.get("compilation", ref["step"])
            return {**ref, **doc["insights"][ref["ordinal"] - 1]}
        if layer == "index":
            return {
                "runs": [
                    {"step":r["step"],"task":r["task"],"outcome":r["outcome"] if r.get("task_case") else "unverified",
                     "reported_outcome":r["outcome"],"origin":r.get("task_case",{}).get("outcome_source","legacy_record")}
                    for r in c.all("raw")
                ]
            }
        doc = c.get(
            "raw" if layer in ("raw", "actions", "files") else "compilation",
            k.text(d.get("step")),
        )
        if layer == "files":
            import base64

            if "files" in doc:
                assets = doc["files"]
            else:
                value = {
                    "metadata.md": doc["task"] + "\n\n" + doc["outcome"] + "\n",
                    "result.txt": doc["result"],
                    "trajectory.jsonl": "".join(
                        k.enc(row) + "\n" for row in doc["turns"]
                    ),
                }
                assets = {
                    name: base64.b64encode(body.encode()).decode()
                    for name, body in value.items()
                }
            if "file" not in d:
                return {"step": doc["step"], "files": sorted(assets)}
            name = k.text(d["file"], 512)
            if name not in assets:
                k.fail(404, "Unknown raw asset")
            return {"step": doc["step"], "file": name, "base64": assets[name]}
        if layer == "actions":
            return {
                "step": doc["step"],
                "actions": [
                    {"turn": i, "action": t}
                    for i, t in enumerate(doc["turns"], 1)
                    if t.get("tool_calls")
                    or t.get("role") == "tool"
                    or t.get("type") in ("tool_call", "function_call", "action")
                    or t.get("name") == "action"
                ],
            }
        if layer == "insight":
            return {"step": doc["step"], "insights": doc["insights"]}
        if layer == "compilation":
            return doc
        if "native_start" in d:
            lo = k.num(d["native_start"], 0)
            hi = k.num(d.get("native_end", lo), 0)
            if hi < lo:
                k.fail(400, "Invalid native turn range")
            rows = []
            for pos, t in enumerate(doc["turns"]):
                loc = (
                    doc["locations"][pos]
                    if "locations" in doc
                    else {"file": "trajectory.jsonl", "line": pos + 1}
                )
                number = t.get("turn")
                if (
                    str(number).isdecimal()
                    and lo <= int(number) <= hi
                    and ("file" not in d or loc["file"] == d["file"])
                ):
                    rows.append({"location": loc, "turn": t})
            return {"step": doc["step"], "rows": rows}
        if not doc["turns"] and "start" not in d and "end" not in d:
            return {"step": doc["step"], "turns": [], "result": doc["result"]}
        lo = k.num(d.get("start", 1))
        hi = k.num(d.get("end", len(doc["turns"])))
        if not lo <= hi <= len(doc["turns"]):
            k.fail(400, "Invalid turn range")
        return {
            **{
                key: value
                for key, value in doc.items()
                if key not in ("files", "locations", "turns")
            },
            "start": lo,
            "end": hi,
            "turns": doc["turns"][lo - 1 : hi],
            **(
                {"locations": doc["locations"][lo - 1 : hi]}
                if "locations" in doc
                else {}
            ),
        }
    if op == "cite":
        task = k.text(d.get("task"))
        refs = d.get("references")
        if "citations" in d:
            citation = d["citations"]
            k.shape(citation, "", "R C I")
            refs = []
            for layer, ids in citation.items():
                for identity in k.seq(ids, 0, 256):
                    if layer == "I":
                        item = c.get("insight_id", k.text(identity))
                        refs.append(
                            {
                                "layer": "insight",
                                "step": item["step"],
                                "id": item["ordinal"],
                            }
                        )
                    else:
                        refs.append(
                            {
                                "layer": "raw" if layer == "R" else "compilation",
                                "step": identity,
                            }
                        )
        refs = k.seq(refs, 0, 256)
        for ref in refs:
            k.shape(ref, "step layer", "turn id")
            layer = k.enum(ref["layer"], {"raw", "compilation", "insight"})
            doc = c.get("raw" if layer == "raw" else "compilation", k.text(ref["step"]))
            if layer == "insight" and k.num(ref.get("id")) > len(doc["insights"]):
                k.fail(400, "Unknown insight")
            if "turn" in ref and (
                layer != "raw" or k.num(ref["turn"]) > len(doc["turns"])
            ):
                k.fail(400, "Unknown turn")
        return c.put("citation", task, {"task": task, "references": refs})
    if op == "feedback":
        event = k.text(d.get("event"))
        answers = [
            k.text(a, 16000) for a in k.seq(d.get("expected_answers", []), 0, 32)
        ]
        refs = [
            k.text(s) for s in k.seq(d.get("relevant", []), 0 if answers else 1, 128)
        ]
        for s in refs:
            c.get("raw", s)
        return c.put(
            "feedback",
            event,
            {
                "event": event,
                "query": k.text(d.get("query"), 4000),
                "relevant": sorted(set(refs)),
                **({"expected_answers": answers} if answers else {}),
                **(
                    {"context": k.text(d["context"], 16000)} if d.get("context") else {}
                ),
            },
        )
    generations = c.all("generation")
    if op == "history":
        return {"generations": generations, "citations": c.all("citation")}
    base = k.num(d.get("generation"), 0)
    if base != len(generations):
        k.fail(409, "Evolution must start at the current generation")
    import org_fused_recall
    rows=org_fused_recall.grounded(c.rows())
    compiled = {row["step"] for row in rows}
    cases = [
        v for v in c.all("feedback") if v["relevant"] and set(v["relevant"]) <= compiled
    ]
    if len(cases) < 2:
        k.fail(409, "Record at least two independent retrieval outcomes")
    parent = generations[-1]["program"] if generations else evo.BASE
    # Hold out complete query groups so repeating a query cannot train and validate itself.
    grouped={}
    for case in cases:
        grouped.setdefault(" ".join(case["query"].casefold().split()),[]).append(case)
    if len(grouped)<2:
        k.fail(409,"Evolution requires two distinct retrieval queries")
    keys=list(grouped)
    split=max(1,len(keys)//2)
    training=[c for name in keys[:split] for c in grouped[name]]
    validation=[c for name in keys[split:] for c in grouped[name]]
    proposals = k.seq(d.get("proposals", []), 0, 16)
    if d.get("model_generate") is True:
        traces = [
            {
                "query": case["query"],
                "expected": case["relevant"],
                "retrieved": evo.select(
                    parent, evo.materialize(parent, rows), case["query"]
                ),
            }
            for case in training
        ]
        generated = chat(
            "Diagnose memory write, indexing, management and recall failures. Design distinct descendants of the supplied program. Return programs as a JSON array under proposals; keep the schema and allowed operators.",
            {
                "parent": parent,
                "cases": traces,
                "fields": evo.FIELDS,
                "indexes": evo.INDEX,
                "management": evo.MANAGE,
            },
        )
        proposals = proposals + k.seq(
            generated.get("proposals") if isinstance(generated, dict) else None, 1, 16
        )
    try:
        run = evo.advance(
            parent, rows, training, k.num(d.get("seed", base + 1), 0), proposals
        )
    except (ValueError, TypeError):
        k.fail(400, "Invalid provider candidate")
    baseline=generations[-1].get("fusion",{}).get("weights",org_fused_recall.BASE) if generations else org_fused_recall.BASE
    run["fusion"]=org_fused_recall.train(c,rows,training,validation,baseline,parent,run["program"],
                                         generations[-1].get("fusion",{}) if generations else {})
    if not run["fusion"]["promoted"]:
        run["program"],run["winner"]=parent,evo.ident(parent)
    index_current(c, run["program"])
    return c.put("generation", str(base + 1), {"generation": base + 1, **run})
