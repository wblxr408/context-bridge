"""Import author-format compiled runs and export an explorable three-layer corpus."""

import base64
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import tempfile

MAX_BYTES = 64 * 1024 * 1024


def safe_name(name):
    from org_rules import RegistryError

    if (
        not isinstance(name, str)
        or not name
        or len(name) > 512
        or "\\" in name
        or ":" in name
        or PurePosixPath(name).is_absolute()
        or any(
            x in (".", "..", "")
            or x.endswith((" ", "."))
            or PureWindowsPath(x).is_reserved()
            or re.search(r'[<>"|?*\x00-\x1f]', x)
            for x in name.split("/")
        )
    ):
        raise RegistryError(400, "Invalid relative corpus filename")
    return name


def load(root):
    import org_knowledge as k
    from org_wikitrace import records, STEP

    root = Path(root).resolve(strict=True)
    result = []
    size = 0
    seen = set()
    for record in records(root, "compilation/compilations.jsonl"):
        if not isinstance(record, dict):
            k.fail(400, "Invalid compilation record")
        step = k.text(record.get("step_id"))
        if not STEP.fullmatch(step) or step in seen:
            k.fail(400, "Invalid or duplicate step")
        seen.add(step)
        size += len(k.enc(record).encode())
        folder = root / "raw" / step
        if not folder.resolve().is_relative_to(root) or not folder.is_dir():
            k.fail(400, "Missing raw trajectory")
        assets = {}
        for p in sorted(folder.rglob("*")):
            if p.is_symlink() or not p.resolve().is_relative_to(folder.resolve()):
                k.fail(400, "Corpus links are not supported")
            if not p.is_file():
                continue
            size += p.stat().st_size
            if size > MAX_BYTES:
                k.fail(413, "Corpus exceeds 64 MiB per import")
            assets[safe_name(p.relative_to(folder).as_posix())] = base64.b64encode(
                p.read_bytes()
            ).decode()
        result.append({"record": record, "files": assets})
    return result


def ingest(c, runs):
    import org_knowledge as k
    from org_memory_runtime import STEP

    for run in k.seq(runs, 1, 10000):
        k.shape(run, "record files")
        rec = run["record"]
        if not isinstance(rec, dict):
            k.fail(400, "Invalid compilation record")
        step = k.text(rec.get("step_id"))
        if not STEP.fullmatch(step):
            k.fail(400, "Invalid step ID")
        outcome = k.enum(rec.get("outcome"), {"success", "failure"})
        task = k.text(rec.get("question"), 16000)
        body = k.text(rec.get("body"), 1000000)
        if not isinstance(run["files"], dict):
            k.fail(400, "Invalid raw file map")
        turns = []
        locations = []
        for name, encoded in sorted(run["files"].items()):
            safe_name(name)
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                k.fail(400, "Invalid raw asset encoding")
            if name.endswith(".jsonl"):
                for number, line in enumerate(raw.splitlines(), 1):
                    if not line.strip():
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        k.fail(400, "Invalid raw JSONL turn")
                    turns.append(item if isinstance(item, dict) else {"value": item})
                    locations.append({"file": name, "line": number})
        source = {
            "step": step,
            "task": task,
            "outcome": outcome,
            "turns": turns,
            "result": str(rec.get("prediction", "")),
            "files": run["files"],
            "locations": locations,
            "task_case":{"id":step,"outcome":outcome,"outcome_source":"member_terminal_report"},
        }
        insights = []
        for s in k.seq(rec.get("insight_items"), 0, 256):
            if not isinstance(s, dict):
                k.fail(400, "Invalid native insight")
            insights.append(
                {
                    key: k.text(s.get(key), 16000)
                    if key != "applicability"
                    else str(s.get(key, ""))
                    for key in ("title", "guideline", "applicability")
                }
            )
        c.put("raw", step, source)
        c.put("source_compilation",step,rec)
        # Preserve a supplied ungrounded compilation as source material. Only the
        # same paragraph/turn admission gate as an interactive task can publish L2.
        if "grounded_compilation" in rec:
            from org_memory_runtime import compile_trace
            compile_trace(c,source,rec["grounded_compilation"])
    return {"steps": [r["record"]["step_id"] for r in runs]}


def export(rows, destination):
    from org_wikitrace_native import wiki
    from org_rules import RegistryError

    destination = Path(destination).absolute()
    if destination.exists():
        raise RegistryError(409, "Choose a new corpus directory")
    staging = Path(tempfile.mkdtemp(prefix="bridge-wiki-", dir=destination.parent))

    def write(path, data):
        p = staging / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())

    def enc(obj):
        return json.dumps(obj, ensure_ascii=False)

    try:
        complete = [r for r in rows if r["compilation"]]
        docs = wiki(complete, [], "wikitrace")
        write("insight/_index.md", docs["index"])
        for i, doc in docs["documents"].items():
            write("insight/" + i + ".md", doc)
        records = []
        for row in rows:
            step = row["step"]
            base = "raw/" + step + "/"
            if "files" in row:
                for name, value in row["files"].items():
                    write(
                        base + safe_name(name), base64.b64decode(value, validate=True)
                    )
            else:
                write(
                    base + "metadata.md", row["task"] + "\n\n" + row["outcome"] + "\n"
                )
                write(
                    base + "trajectory.jsonl",
                    "".join(enc(t) + "\n" for t in row["turns"]),
                )
                write(base + "result.txt", row["result"])
            comp = row["compilation"]
            if not comp:
                continue
            rec = comp.get("native") or {
                "step_id": step,
                "outcome": row["outcome"],
                "question": row["task"],
                "prediction": row["result"],
                "body": "\n\n".join(x["claim"] for x in comp["analysis"]),
                "insight_items": comp["insights"],
            }
            rec = dict(rec,grounded_compilation={key:[{k:v for k,v in item.items() if k!="authority"} for item in comp[key]]
                for key in ("analysis","insights")})
            records.append(enc(rec))
            write("compilation/" + step + ".md", rec["body"])
        write("compilation/compilations.jsonl", "\n".join(records) + "\n")
        write(
            "compilation/_index.md",
            "\n".join(
                f"- [{r['step']}]({r['step']}.md) · {r['outcome']} · {r['task']}"
                for r in complete
            ),
        )
        write(
            "raw/_index.md",
            "\n".join(f"- [{r['step']}]({r['step']}/metadata.md)" for r in rows),
        )
        write(
            "corpus.json",
            enc(
                {
                    "insight_items": len(docs["documents"]),
                    "steps": len(records),
                    "domain": "organization",
                }
            ),
        )
        from wikitrace.harness.terminal.docker import make_readonly

        make_readonly(staging)
        os.rename(staging, destination)
        return {
            "corpus": str(destination),
            "steps": len(rows),
            "insights": len(docs["documents"]),
        }
    except BaseException:
        if staging.exists():
            from wikitrace.harness.terminal.docker import make_writable

            make_writable(staging)
            shutil.rmtree(staging, ignore_errors=True)
        raise
