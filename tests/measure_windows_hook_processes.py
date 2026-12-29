"""Time actual Bridge hook commands in Windows Jobs with isolated, model-free vaults.

Run using the installed Basic Memory Python, e.g.
python tests/measure_windows_hook_processes.py --baseline 6c8a468 --rounds 20
This measures the CLI and descendants, including launch and Job assignment.
It excludes host startup and model calls. Job commit is not resident memory.
"""
import argparse
from contextlib import ExitStack
import io
import json
import math
from pathlib import Path
import statistics
import subprocess
import zipfile

from test_windows_hook_processes import ROOT, SCOPE, WindowsHookProcesses, citations


def cases():
    empty = {"hook_event_name": "PreToolUse", "tool_input": {"command": "git status --porcelain"}}
    yield "codex", "pre_empty", empty, None
    yield "claude", "pre_empty", empty, None
    yield "codex", "post_empty", dict(hook_event_name="PostToolUse",
                                     tool_response={"exit_code": 0, "stdout": "E128"}), None
    yield "claude", "post_empty", dict(hook_event_name="PostToolUseFailure", error="test failed"), None
    yield "codex", "pre_hit", dict(hook_event_name="PreToolUse",
                                  tool_input={"command": "cat invoice.py"}), "main/rule"
    yield "claude", "post_hit", dict(hook_event_name="PostToolUseFailure", error="E128"), "main/io"


def fixture(stack, revision):
    case = WindowsHookProcesses()
    stack.callback(case.doCleanups)
    case.setUp()
    case.note("rule", "数据层", "invoice.py 修改前必须保留旧格式。")
    case.note("io", "I/O 故障", "遇到 E128 错误先排查磁盘。")
    case.note("foreign", "其他项目", "invoice.py 和 E128", scope="D:/other")
    if revision:
        archive = subprocess.check_output(
            ["git", "archive", "--format=zip", revision, "--", "app"], cwd=ROOT)
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            source.extractall(case.root)
        case.cli[3] = str(case.root / "app/memory_cli.py")
    return case


def measure(baseline, rounds):
    with ExitStack() as stack:
        arms = {"worktree": fixture(stack, None)}
        if baseline:
            arms["baseline"] = fixture(stack, baseline)
        samples = {}
        for n in range(rounds + 1):  # Exclude one validated warm-up per arm and input.
            for client, scenario, fields, expected in cases():
                key = f"{client}_{scenario}"
                payload = dict(session_id=f"measure-{key}-{n}", cwd=SCOPE,
                               tool_name="Bash", tool_input={"command": "pytest"})
                payload.update(fields)
                data = json.dumps(payload, ensure_ascii=False).encode()
                for arm in (list(arms) if n % 2 else reversed(arms)):
                    case = arms[arm]
                    out, metrics = case.measure(case.cli + ["--kind", client], data)
                    if expected:
                        case.assertEqual(citations({"output": out}), [expected], (arm, key, n))
                        case.assertEqual(out["hookSpecificOutput"]["hookEventName"],
                                         payload["hook_event_name"], (arm, key, n))
                    else:
                        case.assertEqual(out, {}, (arm, key, n))
                    if n:
                        samples.setdefault(key, {}).setdefault(arm, []).append(metrics)
    return samples


def summary(samples):
    def stats(rows):
        result = {}
        for name in rows[0]:
            values = sorted(row[name] for row in rows)
            result[name] = [round(x, 3) for x in (
                statistics.median(values), values[math.ceil(len(values) * .95) - 1], max(values))]
        return result
    return {key: {arm: stats(rows) for arm, rows in arms.items()} for key, arms in samples.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", help="Trusted local Git revision to compare against")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--output", type=Path, help="Save the summary and per-trial samples")
    args = parser.parse_args()
    if args.rounds <= 0:
        parser.error("rounds must be positive")
    samples = measure(args.baseline, args.rounds)
    result = dict(baseline=args.baseline, rounds=args.rounds, statistics=["median", "p95", "max"],
                  summary=summary(samples))
    print(json.dumps(result))
    if args.output:
        args.output.write_text(json.dumps(dict(result, samples=samples), indent=2), encoding="utf-8")
