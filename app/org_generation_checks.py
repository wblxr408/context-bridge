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
        baseline = parent["program"] if parent else evo.BASE
        rows = [r for r in c.rows() if r["compilation"]]
        score = lambda p: evo.evaluate(p, rows, cases)["quality"]
    before, after = score(baseline), score(doc["program"])
    if after < before:
        fail(422, "Candidate regressed on shadow feedback")
    return {"parent": before, "candidate": after, "events": [r["event"] for r in cases]}
