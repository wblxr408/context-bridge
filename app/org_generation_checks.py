"""Independent generation checks use frozen holdout evidence and later shadow feedback."""

import ast

import memory_evolution as evo
from org_knowledge import fail
import org_native_evolution as native


def static(program, kind):
    if kind == "generation":
        if not evo.valid(program):
            fail(422, "Unrecognized memory operators")
        return
    if (
        not program.get("configuration")
        and program.get("provider") not in native.PROVIDERS
    ):
        fail(422, "Unknown native provider")
    for cfg in [*program.get("ancestors", []), program.get("configuration")]:
        if not cfg:
            continue
        source = cfg["provider_code"]["code"]
        if len(source) > native.SOURCE_LIMIT:
            fail(422, "Oversized generated provider")
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            fail(422, "Invalid generated module")
        for node in ast.walk(tree):
            imports = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            if any(
                i.split(".")[0]
                in {
                    "os",
                    "sys",
                    "subprocess",
                    "socket",
                    "ctypes",
                    "sqlite3",
                    "importlib",
                    "pickle",
                    "shutil",
                }
                for i in imports
            ):
                fail(422, "Generated provider requests a restricted module")
            if isinstance(node, ast.Name) and node.id in {
                "open",
                "exec",
                "eval",
                "compile",
                "__import__",
                "globals",
                "breakpoint",
            }:
                fail(422, "Generated provider requests a restricted builtin")


def compare(c, kind, doc, parent, shadow):
    from org_lifecycle import blocked

    c.excluded = blocked(c.db, c.key)
    static(doc["program"], kind)
    if not shadow:
        # The persisted finalists were scored on the second, held-out partition.
        scores = {s["id"]: s["quality"] for s in doc["finalists"]}
        before = scores.get(doc["parent"])
        if before is None and kind == "native_generation":
            before = next(
                (
                    v["quality"]
                    for v in doc.get("holdout", [])
                    if v["id"] == doc["parent"]
                ),
                None,
            )
        after = scores.get(doc["winner"])
        if kind == "generation":
            fusion = doc.get("fusion") or {}
            events = fusion.get("validation_events")
            if not events or not all(isinstance(fusion.get(k), (int,float)) for k in ("baseline","challenger")):
                fail(422, "Missing fused holdout evidence")
            selected = fusion["challenger"] if fusion["promoted"] else fusion["baseline"]
            if selected < fusion["baseline"] or (fusion["promoted"] and selected == fusion["baseline"]):
                fail(422,"Fused holdout regression")
            return {"metric":"NDCG@3", "events":events, "samples":len(events),
                    "parent":fusion["baseline"], "candidate":selected,
                    "challenger":fusion["challenger"], "promoted":fusion["promoted"],
                    "training":fusion["training_events"], "inference":fusion["inference"],
                    "provider":{"parent":before, "candidate":after}}
        if before is None or after is None or after < before:
            fail(422, "Holdout regression or missing comparison")
        return {"parent": before, "candidate": after}
    mark = c.db.execute(
        "SELECT rowid FROM kn_memory_records WHERE team=? AND scope=? AND kind=? AND id=?",
        (*c.key, kind, str(doc["generation"])),
    ).fetchone()[0]
    events = {
        r[0]
        for r in c.db.execute(
            "SELECT id FROM kn_memory_records WHERE team=? AND scope=? AND kind='feedback' AND rowid>?",
            (*c.key, mark),
        )
    }
    cases = [
        item
        for item in c.all("feedback")
        if item["event"] in events and (kind == "native_generation" or item["relevant"])
    ]
    if not cases:
        fail(409, "Shadow comparison needs newly observed feedback")
    if kind == "native_generation":
        baseline = (
            parent["program"]
            if parent
            else doc.get("baseline", {"provider": "agent_kb"})
        )
        score = lambda p: native.score(p, c.all("raw"), cases)["quality"]
    else:
        import org_fused_recall as fused
        rows = fused.grounded(c.rows())
        valid = {row["step"] for row in rows}
        cases = [case for case in cases if set(case["relevant"]) <= valid]
        if not cases:
            fail(409,"No current shadow samples")
        metric, cache = fused.scorer(rows, cases, c.decayed)
        def score_fusion(snapshot):
            policy = snapshot.get("fusion", {})
            return metric(cases, snapshot.get("program",evo.BASE), policy.get("weights",fused.BASE),
                          policy.get("graph_utilities",{}), policy.get("native_examples",[]))
        before, after = score_fusion(parent or {}), score_fusion(doc)
        if after < before:
            fail(422, "Candidate regressed on shadow feedback")
        return {"metric":"NDCG@3", "events":[case["event"] for case in cases],
                "samples":len(cases), "parent":before, "candidate":after,
                "inference":sorted({state for _,state in cache.values()})}
    before, after = score(baseline), score(doc["program"])
    if after < before:
        fail(422, "Candidate regressed on shadow feedback")
    return {"parent": before, "candidate": after, "events": [r["event"] for r in cases]}
