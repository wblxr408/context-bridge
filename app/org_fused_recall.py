"""Rank only grounded task episodes using the shared model owner and evaluated features."""

import math
import os
from pathlib import Path
import re
import sqlite3

import memory_evolution as evo
from org_personal_runtime import host_module

BASE = {
    "lexical": 1.0,
    "dense": 1.0,
    "reranker": 1.0,
    "provider": 0.4,
    "utility": 0.0,
    "native": 0.0,
}


def tokens(text):
    words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold())
    return [
        token
        for w in words
        for token in (
            [w]
            if w.isascii() or len(w) == 1
            else [w] + [w[n : n + 2] for n in range(len(w) - 1)]
        )
    ]


def grounded(rows):
    result = []
    for r in rows:
        compiled = r.get("compilation")
        if (
            r.get("task_case", {}).get("outcome") not in {"success", "failure"}
            or not compiled
        ):
            continue
        items = compiled.get("insights", [])
        if not items and not any(a.get("quote") for a in compiled.get("analysis", [])):
            continue
        if any(
            i.get("authority") != "derived_candidate" or not i.get("quote")
            for i in items
        ):
            continue
        # Keep unreviewed rewriting in the compilation. Production guidance is the
        # exact cited original, with the task and turn providing its context.
        safe = [
            {
                **i,
                "guideline": i["quote"],
                "title": r["task"],
                "applicability": r["task"],
                "authority": "source_excerpt",
            }
            for i in items
        ]
        analysis = [
            {**a, "claim": a["quote"]}
            for a in compiled.get("analysis", [])
            if a.get("quote")
        ]
        result.append(
            {**r, "compilation": {**compiled, "insights": safe, "analysis": analysis}}
        )
    return result


def lexical(rows, query):
    return lexical_batch(rows, [query])[query]


def lexical_batch(rows, queries):
    matches = dict.fromkeys(queries)
    if not rows:
        return {q: [] for q in matches}
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE passages USING fts5(id UNINDEXED,task,body)")
        db.executemany(
            "INSERT INTO passages VALUES(?,?,?)",
            (
                (r["step"], " ".join(tokens(r["task"])), " ".join(tokens(passage(r))))
                for r in rows
            ),
        )
        for query in matches:
            terms = list(dict.fromkeys(tokens(query)))[:48]
            matches[query] = [
                r[0] for r in db.execute(
                    "SELECT id FROM passages WHERE passages MATCH ? ORDER BY bm25(passages,0,3,1),id",
                    (" OR ".join('"' + term + '"' for term in terms),),
                )
            ] if terms else []
        return matches
    finally:
        db.close()


def passage(r):
    return (
        r["task"]
        + "\n"
        + r["result"]
        + "\n"
        + "\n".join(i["quote"] for i in r["compilation"]["insights"])
    )


def numeric(query, rows):
    if not rows:
        return {}, "empty"
    home = Path(
        os.getenv(
            "ENGINEERING_MEMORY_HOME",
            Path.home() / ".codex/services/engineering-memory",
        )
    )
    client = host_module("resource_client")
    try:
        response = client.rpc(
            home,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "engineering/runtime",
                "params": {
                    "name": "rank_task_passages",
                    "args": [query, [passage(r)[:1024] for r in rows]],
                    "kwargs": {},
                },
            },
            timeout=10,
        )
        result = response["result"]["structuredContent"]["result"]
        ranks = {}
        for channel in ("dense", "reranker"):
            scores = result[channel]
            if len(scores) != len(rows) or any(
                type(s) not in (float, int) or not math.isfinite(s) for s in scores
            ):
                raise ValueError("Invalid scores")
        supported = [
            n
            for n in range(len(rows))
            if result["dense"][n] > 0 and result["reranker"][n] >= 0
        ]
        for channel in ("dense", "reranker"):
            scores = result[channel]
            ranks[channel] = [
                rows[n]["step"]
                for n in sorted(supported, key=lambda n: (-scores[n], rows[n]["step"]))
            ]
        return ranks, "shared_minilm_bge"
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return {}, "lexical_fallback"


def channels(
    rows, query, program, utilities, models=True, examples=(), numeric_cache=None, lexical_cache=None
):
    literals = lexical_cache[query] if lexical_cache is not None else lexical(rows, query)
    ordered = {r["step"]: r for r in rows}
    pool = list(dict.fromkeys(literals + [r["step"] for r in reversed(rows)]))[:16]
    if models:
        if numeric_cache is not None and query in numeric_cache:
            numeric_ranks, state = numeric_cache[query]
        else:
            numeric_ranks, state = numeric(query, [ordered[i] for i in pool])
            if numeric_cache is not None:
                numeric_cache[query] = (numeric_ranks, state)
    else:
        numeric_ranks, state = {}, "offline"
    ranks = dict(numeric_ranks)
    ranks["lexical"] = literals
    eligible = set(literals) | set(ranks.get("dense", []))
    bank = evo.materialize(program, rows)
    proposed = evo.select(program, bank, query)
    ranks["provider"] = [s for s in proposed if s in eligible]
    ranks["utility"] = sorted(
        (s for s in eligible if s in utilities), key=lambda s: (-utilities[s], s)
    )
    native_scores = {}
    query_terms = evo.terms(query, "both")
    for example in examples:
        similarity = evo.cosine(query_terms, evo.terms(example["query"], "both"))
        if similarity <= 0:
            continue
        for i, s in enumerate(example["resolved"], 1):
            if s in eligible:
                native_scores[s] = max(native_scores.get(s, 0), similarity / i)
    ranks["native"] = sorted(native_scores, key=lambda s: (-native_scores[s], s))
    return ranks, state


def rank(channels, weights):
    scores = {}
    for k, ids in channels.items():
        if weights.get(k, 0) <= 0:
            continue
        for index, step in enumerate(ids, 1):
            scores[step] = scores.get(step, 0) + weights[k] / (60 + index)
    return sorted(scores, key=lambda i: (-scores[i], i))


def utilities(c):
    states = c.all("coevo_state")
    return (
        {s: node["q"] for s, node in states[-1]["graph"]["nodes"].items()}
        if states
        else {}
    )


def recall(c, d):
    import org_knowledge as k

    query = k.text(d.get("query"), 4000)
    limit = k.num(d.get("limit", 3))
    if limit > 32:
        k.fail(400, "Recall limit exceeds 32")
    rows = grounded(c.rows())
    generation = c.active.get("generation", 0)
    head = c.get("generation", str(generation)) if generation else {}
    policy = head.get("fusion", {})
    signals, mode = channels(
        rows,
        query,
        head.get("program", evo.BASE),
        policy.get("graph_utilities", {}),
        examples=policy.get("native_examples", []),
    )
    ids = rank(signals, policy.get("weights", BASE))
    ids = sorted(ids, key=lambda step: step in c.decayed)[:limit]
    by_id = {r["step"]: r for r in rows}
    selected = [by_id[i] for i in ids]
    packet = {
        "mode": "unified",
        "inference": mode,
        "policy_generation": head.get("generation", 0),
        "recommended": [
            {"step": r["step"], "task": r["task"], "outcome": r["outcome"],
             "decayed": r["step"] in c.decayed} for r in selected
        ],
        "insights": [
            {
                **item,
                "step": r["step"],
                "id": pos + 1,
                "insight_id": r["insight_ids"][pos],
                "outcome": r["outcome"],
                "decayed": r["step"] in c.decayed,
                "source": {
                    "step": r["step"],
                    "turn": item["turn"],
                    **(
                        r["locations"][item["turn"] - 1]
                        if r.get("locations")
                        else {"file": "trajectory.jsonl", "line": item["turn"]}
                    ),
                },
            }
            for r in selected
            for pos, item in enumerate(r["compilation"]["insights"])
        ],
    }
    if d.get("render"):
        from org_wikitrace_native import wiki

        try:
            packet["wiki"] = wiki(selected, ids, "wikitrace")
        except ImportError:
            documents = {
                i[
                    "insight_id"
                ]: f"{i['quote']}\n\nraw/{i['step']}/{i['source']['file']}:{i['source']['line']}"
                for i in packet["insights"]
            }
            packet["wiki"] = {
                "documents": documents,
                "index": "\n".join(documents),
                "injected": "\n\n".join(documents.values()),
                "recommendation": "\n".join(ids),
                "renderer": "local_source_excerpts",
            }
    return packet


def scorer(rows, cases, decayed):
    lexical_cache = lexical_batch(rows, (v["query"] for v in cases))
    numeric_cache = {}

    def metric(samples, program, weights, graph, hints):
        gains = []
        for case in samples:
            signals, _ = channels(rows, case["query"], program, graph, examples=hints,
                                  numeric_cache=numeric_cache, lexical_cache=lexical_cache)
            ranked = sorted(rank(signals, weights), key=lambda step: step in decayed)
            relevant = set(case["relevant"])
            gains.append(
                sum(1 / math.log2(i + 2) for i, step in enumerate(ranked[:3]) if step in relevant)
                / sum(1 / math.log2(i + 2) for i in range(min(3,len(relevant))))
            )
        return sum(gains) / len(gains)

    return metric, numeric_cache


def train(
    c,
    rows,
    training,
    validation,
    parent,
    baseline_program,
    challenger_program,
    previous=None,
):
    previous = previous or {}
    held_out = {v["query"].casefold().strip() for v in validation}
    exposed = [
        x["input"].get("query", "").casefold().strip() for x in c.all("coevo_open")
    ]
    utility = {} if held_out.intersection(exposed) else utilities(c)
    native = c.all("native_generation")
    # The native assessor contributes its measured quality/cost preference. A snapshot
    # that saw held-out events is ineligible. Missing evidence contributes no weight.
    allowed = {v["event"] for v in training}
    usable = [
        g
        for g in native
        if g.get("evaluation_events") and set(g["evaluation_events"]) <= allowed
    ]
    preference = 0.0
    examples = []
    if usable:
        finalists = usable[-1].get("finalists", [])
        if finalists:
            best = finalists[0]
            preference = max(0.0, min(1.0, best["quality"])) / (
                1 + max(0, best["tokens"]) / 10000 + max(0, best["elapsed"]) / 60
            )
            queries = {v["event"]: v["query"] for v in training}
            examples = [
                {"query": queries[x["event"]], "resolved": x["resolved"]}
                for x in best.get("details", [])
                if x.get("event") in queries and x.get("resolved")
            ]
    candidates = [
        parent,
        dict(BASE, provider=1 + preference, native=preference),
        dict(BASE, provider=0.75, utility=1.0, native=1 + preference),
    ]
    metric, cached = scorer(rows, [*training,*validation], c.decayed)

    trial = max(
        candidates,
        key=lambda w: metric(training, challenger_program, w, utility, examples),
    )
    before = metric(
        validation,
        baseline_program,
        parent,
        previous.get("graph_utilities", {}),
        previous.get("native_examples", []),
    )
    after = metric(validation, challenger_program, trial, utility, examples)
    promote = after > before
    return {
        "weights": trial if promote else parent,
        "promoted": promote,
        "baseline": before,
        "selected": after if promote else before,
        "challenger": after,
        "evaluation": "NDCG@3 on held-out queries",
        "inference": sorted({state for _, state in cached.values()}),
        "graph_utilities": utility if promote else previous.get("graph_utilities", {}),
        "native_examples": examples if promote else previous.get("native_examples", []),
        "native_quality_cost": preference,
        "training_events": [v["event"] for v in training],
        "validation_events": [v["event"] for v in validation],
    }
