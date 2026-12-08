"""Executable scoped memory providers. Mutate the active parent's write, index, read
and management stages; compare candidates on recorded cases and retain the lineage."""

import hashlib
import json
import math
import random
import re
from collections import Counter

FIELDS = ("task", "analysis", "guideline", "applicability", "raw", "result")
BASE = {
    "write": ["task", "guideline"],
    "index": "words",
    "manage": "all",
    "read": [["task", 1.0], ["guideline", 1.0]],
    "limit": 3,
}
INDEX = ("words", "bigrams", "both")
MANAGE = ("all", "unique", "success-first", "failure-first")


def ident(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:24]


def terms(text, index="words"):
    words = re.findall(r"[^\W_]+", text.casefold())
    chars = "".join(words)
    pairs = [chars[i : i + 2] for i in range(len(chars) - 1)]
    return Counter(
        words if index == "words" else pairs if index == "bigrams" else words + pairs
    )


def cosine(left, right):
    dot = sum(n * right.get(w, 0) for w, n in left.items())
    return dot / (
        math.sqrt(
            sum(n * n for n in left.values()) * sum(n * n for n in right.values())
        )
        or 1
    )


def valid(p):
    if not isinstance(p, dict) or set(p) != set(BASE):
        return False
    w, r = p["write"], p["read"]
    return (
        isinstance(w, list)
        and 1 <= len(w) <= len(FIELDS)
        and all(x in FIELDS for x in w)
        and len(set(w)) == len(w)
        and p["index"] in INDEX
        and p["manage"] in MANAGE
        and type(p["limit"]) is int
        and 1 <= p["limit"] <= 12
        and isinstance(r, list)
        and 1 <= len(r) <= 12
        and all(
            isinstance(x, list)
            and len(x) == 2
            and x[0] in w
            and type(x[1]) in (int, float)
            and 0.01 <= x[1] <= 16
            for x in r
        )
    )


def fields(row):
    doc = row.get("compilation") or {}
    return {
        "task": row["task"],
        "result": row["result"],
        "raw": json.dumps(row["turns"], ensure_ascii=False),
        "analysis": " ".join(x["claim"] for x in doc.get("analysis", [])),
        **{
            f: " ".join(x[f] for x in doc.get("insights", []))
            for f in ("guideline", "applicability")
        },
    }


def materialize(p, rows):
    records, seen = [], set()
    for row in rows:
        all_fields = fields(row)
        saved = {key: all_fields[key] for key in p["write"]}
        signature = tuple(saved.values())
        if p["manage"] == "unique" and signature in seen:
            continue
        seen.add(signature)
        records.append(
            (
                row["step"],
                row["outcome"],
                {k: terms(v, p["index"]) for k, v in saved.items()},
            )
        )
    return records


def select(p, records, query):
    q = terms(query, p["index"])
    scores = []
    for step, outcome, record in records:
        score = sum(weight * cosine(q, record[key]) for key, weight in p["read"])
        preferred = p["manage"] == outcome + "-first"
        scores.append((-score, not preferred, step))
    return [s for _, __, s in sorted(scores)[: p["limit"]]]


def mutate(parent, rng):
    p = json.loads(json.dumps(parent))
    for _ in range(rng.randint(1, 4)):
        axis = rng.choice(list(BASE))
        if axis == "write":
            key = rng.choice(FIELDS)
            if key not in p["write"]:
                p["write"].append(key)
                p["read"].append([key, 1])
            elif len(p["write"]) > 1:
                p["write"].remove(key)
                p["read"] = [r for r in p["read"] if r[0] != key] or [
                    [p["write"][0], 1]
                ]
        elif axis == "index":
            p[axis] = rng.choice(INDEX)
        elif axis == "manage":
            p[axis] = rng.choice(MANAGE)
        elif axis == "limit":
            p[axis] = rng.randint(1, 8)
        else:
            p["read"] = [
                [key, round(rng.uniform(0.05, 4), 2)]
                for key in rng.sample(p["write"], rng.randint(1, len(p["write"])))
            ]
    return p


def evaluate(program, rows, cases):
    bank = materialize(program, rows)
    quality = 0
    for case in cases:
        ranked = select(program, bank, case["query"])
        relevant = set(case["relevant"])
        ideal = sum(1 / math.log2(i + 2) for i in range(len(relevant)))
        quality += (
            sum(1 / math.log2(i + 2) for i, r in enumerate(ranked) if r in relevant)
            / ideal
        )
    return {
        "id": ident(program),
        "program": program,
        "quality": quality / len(cases),
        "index_terms": sum(
            sum(len(v) for v in record.values()) for _, __, record in bank
        ),
        "read_ops": len(bank) * len(program["read"]),
        "case_count": len(cases),
    }


def order(results):
    def dominates(x, y):
        xs = (-x["quality"], x["index_terms"], x["read_ops"])
        ys = (-y["quality"], y["index_terms"], y["read_ops"])
        return all(a <= b for a, b in zip(xs, ys)) and xs != ys

    return sorted(
        results,
        key=lambda x: (
            any(dominates(y, x) for y in results),
            -x["quality"],
            x["read_ops"],
            x["index_terms"],
            x["id"],
        ),
    )


def advance(parent, rows, cases, seed, proposals=()):
    rng = random.Random(seed)
    samples = list(cases)
    rng.shuffle(samples)
    split = max(1, len(samples) // 2)
    candidates = {ident(parent): parent}
    for program in proposals:
        if not valid(program):
            raise ValueError("Invalid memory provider program")
        candidates[ident(program)] = program
    while len(candidates) < 8:
        p = mutate(parent, rng)
        candidates[ident(p)] = p
    coarse = order([evaluate(p, rows, samples[:split]) for p in candidates.values()])
    finalists = {x["id"]: x["program"] for x in coarse[:3]}
    finalists[ident(parent)] = parent
    final = order(
        [evaluate(p, rows, samples[split:] or samples) for p in finalists.values()]
    )
    return {
        "parent": ident(parent),
        "candidates": coarse,
        "finalists": final,
        "winner": final[0]["id"],
        "program": final[0]["program"],
    }
