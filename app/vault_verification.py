"""Select original evidence sentences before classifying a claim, retaining source anchors."""

import json
import math
import os
from pathlib import Path
import re
from difflib import SequenceMatcher

from org_fused_recall import tokens
from org_personal_runtime import host_module
from vault_claims import compare, extract, norm, SENTENCES


def shared_sources(query, project):
    try:
        response = host_module("resource_client").rpc(
            Path(
                os.environ.get(
                    "ENGINEERING_MEMORY_HOME",
                    Path.home() / ".codex/services/engineering-memory",
                )
            ),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "engineering/runtime",
                "params": {
                    "name": "recall",
                    "args": [query],
                    "kwargs": {
                        "scope": project,
                        "mode": "hybrid",
                        "limit": 12,
                        "graph_hops": 0,
                        "rerank_limit": 12,
                    },
                },
            },
            timeout=20,
        )
        hits = response["result"]["structuredContent"]["result"]["results"]
        return [r["permalink"] for r in hits if isinstance(r.get("permalink"), str)]
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        return []


def classify(query, passages):
    if not passages:
        return []
    unknown = {"label": "NOT_ENOUGH_INFO", "basis": "unavailable"}
    # Truncating a premise could remove a condition or a negation.
    valid = [
        i for i, s in enumerate(passages) if 0 < len(s) <= 1500 and len(query) <= 1200
    ]
    decisions = [unknown.copy() for _ in passages]
    if not valid:
        return decisions
    try:
        response = host_module("resource_client").rpc(
            Path(
                os.environ.get(
                    "ENGINEERING_MEMORY_HOME",
                    Path.home() / ".codex/services/engineering-memory",
                )
            ),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "engineering/runtime",
                "params": {
                    "name": "classify_evidence",
                    "args": [query, [passages[i] for i in valid]],
                    "kwargs": {},
                },
            },
            timeout=25,
        )
        results = response["result"]["structuredContent"]["result"]
        if not isinstance(results, list) or len(results) != len(valid):
            return decisions
        for i, probs in zip(valid, results):
            if set(probs) != {"entailment", "neutral", "contradiction"} or not all(
                type(p) in (float, int) and math.isfinite(p) and 0 <= p <= 1
                for p in probs.values()
            ):
                continue
            winner = max(probs, key=probs.get)
            label = {"entailment": "SUPPORTS", "contradiction": "REFUTES"}.get(
                winner, "NOT_ENOUGH_INFO"
            )
            decisions[i] = {
                "label": label if probs[winner] >= 0.8 else "NOT_ENOUGH_INFO",
                "confidence": round(probs[winner], 4),
                "basis": "local_nli",
            }
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        pass
    return decisions


def fact_rows(data, project, block):
    return [
        {
            "subject": sub,
            "predicate": norm(prop),
            "value": value,
            "qualifiers": ctx,
            "kind": kind,
        }
        for sub, prop, value, ctx, kind, _ in extract(data, {}, project, block)
        if kind != "free"
    ]


def verify(claim, data, project):
    target = fact_rows({"source_title": ""}, project, {"quote": claim})
    terms = set(tokens(norm(claim)))
    candidates = []
    for block in data["evidence"]:
        for pos, match in enumerate(SENTENCES.finditer(block["quote"])):
            quote = match.group().strip()
            if not quote:
                continue
            terms2 = set(tokens(norm(quote)))
            relevance = len(terms & terms2) / max(1, (len(terms) * len(terms2)) ** 0.5)
            line = block.get("line")
            candidates.append(
                (
                    relevance,
                    {
                        "source": block["source"],
                        "anchor": block["anchor"],
                        "line": line + block["quote"][: match.start()].count("\n")
                        if line
                        else None,
                        "sentence": pos,
                        "quote": quote,
                        "title": block["title"],
                    },
                )
            )
    candidates.sort(key=lambda row: -row[0])
    evidence = []
    undecided = []
    for _, item in candidates[:8]:
        quote = item["quote"]
        if norm(claim).rstrip("。.!！") == norm(quote).rstrip("。.!！"):
            evidence.append(dict(item, label="SUPPORTS", basis="exact"))
            continue
        observed = fact_rows(data, project, {"quote": quote})
        labels = []
        if target:
            for t in target:
                matches = {
                    compare(t, o) for o in observed if t["predicate"] == o["predicate"]
                }
                labels.append(matches)
            if any("contradiction" in r for r in labels):
                label = "REFUTES"
            elif all(r == {"agreement"} for r in labels):
                label = "SUPPORTS"
            else:
                label = "NOT_ENOUGH_INFO"
            evidence.append(dict(item, label=label, basis="qualified_statement"))
        elif re.search(r"\d", claim) or len(claim) > 1200:
            evidence.append(
                dict(item, label="NOT_ENOUGH_INFO", basis="missing_conditions")
            )
        else:
            undecided.append(item)
    if undecided:
        results = classify(claim, [i["quote"] for i in undecided])
        evidence.extend(
            dict(item, **result) for item, result in zip(undecided, results)
        )
    labels = {i["label"] for i in evidence} - {"NOT_ENOUGH_INFO"}
    label = next(iter(labels)) if len(labels) == 1 else "NOT_ENOUGH_INFO"
    return {
        "claim": claim,
        "label": label,
        "mixed": len(labels) > 1,
        "evidence": evidence,
    }


def revision_change(before, after, previous, project):
    if before["text"] == after["text"]:
        return {
            "kind": "metadata_revision",
            "previous": previous,
            "before": [],
            "after": [],
        }
    old = before["text"]
    new = after["text"]

    def facts(data):
        return {
            (f["predicate"], f["value"], json.dumps(f["qualifiers"], sort_keys=True))
            for b in data["evidence"]
            for f in fact_rows(data, project, b)
        }

    # VitaminC-style paired revisions: distinguish factual changes from edits of uncertain meaning.
    numbers = lambda s: re.findall(
        r"\d+(?:\.\d+)?[%％]?|不得|禁止|必须|无需|不再|不允许|不支持", norm(s)
    )
    changed = facts(before) != facts(after) or numbers(old) != numbers(new)
    old_spans = []
    new_spans = []
    for op, i, j, k, l in SequenceMatcher(None, old, new, autojunk=True).get_opcodes():
        if op != "equal":
            if i != j:
                old_spans.append(old[i:j])
            if k != l:
                new_spans.append(new[k:l])
    return {
        "kind": "factual_revision" if changed else "wording_to_review",
        "previous": previous,
        "before": old_spans,
        "after": new_spans,
    }


def statement_export(statements, rank):
    # Local Wikibase property vocabulary (not public Wikidata identifiers).
    def snak(prop, value):
        return {
            "snaktype": "value",
            "property": prop,
            "datatype": "string",
            "datavalue": {"type": "string", "value": str(value)},
        }

    exported = []
    for s in statements:
        q = {"P2": [snak("P2", s["subject"])], "P3": [snak("P3", s["predicate"])]}
        if s["qualifiers"]:
            q["P4"] = [snak("P4", k + "=" + str(v)) for k, v in s["qualifiers"].items()]
        ref = {
            "P5": [snak("P5", s["source"])],
            "P6": [snak("P6", s["anchor"])],
            "P7": [snak("P7", s["quote"])],
        }
        exported.append(
            {
                "type": "statement",
                "rank": rank,
                "mainsnak": snak("P1", s["value"] or s["quote"]),
                "qualifiers": q,
                "qualifiers-order": list(q),
                "references": [{"snaks": ref, "snaks-order": list(ref)}],
            }
        )
    return exported
