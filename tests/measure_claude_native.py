"""Windows Claude Code -p, comparing native, scoped CLAUDE.md and Bridge.

Run with the Bridge Python environment. All invocations start with a fresh
client profile and synthetic state. The local Messages endpoint exercises
evidence delivery and one read-only tool. No model quality or paid usage is
inferred. The benchmark never saves client transcripts or request bodies.
"""
import argparse
import ctypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import shlex
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note
from memory_integration import append_hook_config
from resource_limits import Accounting, JobBudget, resume_process

DEFAULT_ARMS = ("native", "file", "bridge")
QUESTIONS = {
    "query": "发票校验需要哪些凭据？",
    "unrelated": "天空为什么是蓝色的？",
    "other": "发票校验需要哪些凭据？",
    "read": "请读取给定的示例文件并解释约束。",
    "empty": "请读取给定的示例文件并解释约束。",
}
NOTES = {
    "billing": "发票校验需要两个独立凭据，编号 QV721。",
    "format": "invoice.py 修改前必须保留旧格式，编号 LF384。",
}
OTHER = "发票校验需要三个独立凭据，编号 WR591。"
CODE = "sample_value = 43"
READ = {"read": "invoice.py", "empty": "sample.txt"}
TARGET = {"query": ["billing"], "read": ["format"]}


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, dict):
        yield from strings(list(value.values()))


class Messages(BaseHTTPRequestHandler):
    """A controlled Messages transport. Only evidence in the request counts."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path.partition("?")[0] != "/v1/messages":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        job = self.server.job
        inputs = [body.get("system"), body["messages"]]
        agent = self.headers.get("User-Agent", "").split(" ", 1)[0]
        job["client"] = agent if agent.startswith("claude-cli/") else "unknown"
        contents = list(strings(inputs))
        if not any(job["prompt"] in line for line in contents):
            self.send_error(400)
            return
        notes = sorted(k for k, value in NOTES.items() if any(value in line for line in contents))
        read_result = any(CODE in line for line in contents)
        job["calls"].append({
            "at_ms": round((time.perf_counter() - job["start"]) * 1000, 2),
            "input_bytes": len(compact(inputs)), "notes": notes,
            "foreign": any(OTHER in line or "WR591" in line for line in contents),
            "read_result": read_result,
        })
        call = len(job["calls"])
        if job["file"] and call == 1:
            block = {"type": "tool_use", "id": "toolu_read", "name": "Read",
                     "input": {"file_path": str(job["file"])}}
            base = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            reason = "tool_use"
        else:
            answer = {"evidence": notes, "read_result": read_result}
            block = {"type": "text", "text": compact(answer).decode()}
            base = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
            reason = "end_turn"
        msg = {"type": "message", "role": "assistant", "id": f"msg_replay_{call}",
               "model": body["model"], "usage": {"input_tokens": 1, "output_tokens": 1},
               "content": [], "stop_reason": None, "stop_sequence": None}
        if body.get("stream"):
            events = [
                ("message_start", {"message": msg}),
                ("content_block_start", {"index": 0, "content_block": base}),
                ("content_block_delta", {"index": 0, "delta": delta}),
                ("content_block_stop", {"index": 0}),
                ("message_delta", {"delta": {"stop_reason": reason, "stop_sequence": None},
                                   "usage": {"output_tokens": 1}}),
                ("message_stop", {}),
            ]
            data = b"".join(b"event: " + tag.encode() + b"\ndata: " +
                            compact({"type": tag, **fields}) + b"\n\n" for tag, fields in events)
            mime = "text/event-stream"
        else:
            data = compact({**msg, "content": [block], "stop_reason": reason})
            mime = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def client_env(root, url, git):
    system = Path(os.environ["SYSTEMROOT"])
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
                                      "PROCESSOR_ARCHITECTURE", "PROGRAMFILES") if k in os.environ}
    for name in ("home", "app", "local", "tmp", "config"):
        (root / name).mkdir()
    return {
        **env,
        "PATH": os.pathsep.join(map(str, (git / "cmd", git / "bin", system / "System32", system))),
        "USERPROFILE": str(root / "home"), "HOME": str(root / "home"),
        "TMP": str(root / "tmp"), "TEMP": str(root / "tmp"),
        "APPDATA": str(root / "app"), "LOCALAPPDATA": str(root / "local"),
        "CLAUDE_CONFIG_DIR": str(root / "config"),
        "CLAUDE_CODE_GIT_BASH_PATH": str(git / "bin/bash.exe"),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "ANTHROPIC_API_KEY": "local-synthetic-replay-only", "ANTHROPIC_BASE_URL": url,
        "NO_PROXY": "127.0.0.1,localhost", "HTTP_PROXY": url, "HTTPS_PROXY": url,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "PYTHONUTF8": "1",
    }


def fixture(root, arm, case, app):
    primary = root / "alpha"
    primary.mkdir()
    cwd = root / "bravo" if case == "other" else primary
    cwd.mkdir(exist_ok=True)
    if case in READ:
        (cwd / READ[case]).write_text(CODE, encoding="utf-8")
    config = {}
    if arm == "file":
        (primary / "CLAUDE.md").write_text("\n\n".join(NOTES.values()), encoding="utf-8")
        (root / "third").mkdir()
        (root / "third/CLAUDE.md").write_text(OTHER, encoding="utf-8")
    if arm in ("bridge", "baseline"):
        home = root / "service"
        vault = home / "vault"
        vault.mkdir(parents=True)
        (home / "config.json").write_bytes(compact({"vault": str(vault), "memory_models": False}))
        runtime = MemoryRuntime(vault, home / "state.sqlite", use_models=False)
        try:
            for name, data in {**NOTES, "other": OTHER}.items():
                scope = root / "third" if name == "other" else primary
                path = vault / f"{name}.md"
                path.write_text(markdown(dict(title=name, scope=scope.as_posix(),
                                             permalink="main/" + name), data), encoding="utf-8")
                admit_note(runtime, path)
        finally:
            runtime.close()
        command = shlex.join([Path(sys.executable).as_posix(), "-X", "utf8",
                              (app / "memory_cli.py").as_posix(), "hook", "--kind", "claude",
                              "--home", home.as_posix()])
        config = append_hook_config({}, command, client="claude")
    (root / "settings.json").write_bytes(compact(config))
    return cwd


def measure(root, args, server, arm, case):
    env = client_env(root, f"http://127.0.0.1:{server.server_port}", args.git)
    cwd = fixture(root, arm, case, args.baseline_app if arm == "baseline" else ROOT / "app")
    argv = [args.claude, "-p", QUESTIONS[case], "--setting-sources", "project",
            "--settings", root / "settings.json", "--strict-mcp-config",
            "--tools", "Read", "--allowedTools", "Read", "--max-turns", "3",
            "--model", "claude-sonnet-4-6", "--no-session-persistence", "--output-format", "json"]
    budget = JobBudget(cpu_percent=100)
    try:
        job = server.job = {"calls": [], "prompt": QUESTIONS[case], "start": time.perf_counter(),
                            "file": cwd / READ[case] if case in READ else None}
        with subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW | 4) as process:
            try:
                budget.assign(process)
                resume_process(process)
                raw, err = process.communicate(timeout=30)
                wall_ms = (time.perf_counter() - job["start"]) * 1000
            finally:
                if process.poll() is None:
                    budget.close()
                    process.kill()
            if process.returncode:
                raise RuntimeError(arm, case, job["calls"], err[-350:], raw[:400])
            stats = Accounting()
            if not budget.api.QueryInformationJobObject(budget.handle, 1, ctypes.byref(stats),
                                                         ctypes.sizeof(stats), None):
                raise ctypes.WinError(ctypes.get_last_error())
            cpu_ms = (stats.user + stats.kernel) / 10000
            peak = budget.peak_bytes() / 2**20
    finally:
        budget.close()
    calls = job["calls"]
    reply = json.loads(raw)
    final = json.loads(reply["result"])
    target = TARGET.get(case, [])
    expected = (sorted(NOTES) if arm == "file" and case != "other" else
                target if arm in ("bridge", "baseline") else [])
    expected_first = [] if case in READ and arm in ("bridge", "baseline") else expected
    good = (len(calls) == 1 + int(case in READ) and not reply["is_error"]
            and all(not call["foreign"] for call in calls)
            and calls[0]["notes"] == expected_first
            and calls[-1]["notes"] == expected and calls[-1]["read_result"] == (case in READ)
            and final == {"evidence": expected, "read_result": case in READ})
    return dict(arm=arm, case=case, client=job.get("client"), wall_ms=round(wall_ms, 2),
                cpu_ms=round(cpu_ms, 2),
                peak_job_mib=round(peak, 2), process_count=stats.total, calls=calls,
                input_bytes=sum(x["input_bytes"] for x in calls), passed=good)


def main():
    default_exe = (Path(os.environ["APPDATA"]) / "npm/node_modules/@anthropic-ai/claude-code"
                   / "node_modules/@anthropic-ai/claude-code-win32-x64/claude.exe")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", type=Path, default=default_exe)
    parser.add_argument("--git", type=Path, default=Path(os.environ["PROGRAMFILES"]) / "Git")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--cases", nargs="+", choices=QUESTIONS, default=list(QUESTIONS))
    parser.add_argument("--temp", type=Path, required=True,
                        help="Isolated parent for ephemeral profiles, outside the user home")
    parser.add_argument("--baseline-app", type=Path,
                        help="Optional trusted app/ from an earlier checkout with the same data schema")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("repeat must be positive")
    root = args.temp.resolve()
    arms = DEFAULT_ARMS
    if args.baseline_app:
        args.baseline_app = args.baseline_app.resolve()
        arms = (*DEFAULT_ARMS, "baseline")
    for folder in (root, *root.parents):
        if any((folder / file).exists() for file in ("CLAUDE.md", "CLAUDE.local.md", ".claude")):
            parser.error("Choose --temp with no ancestor Claude instructions or settings")
    rows = []
    with ThreadingHTTPServer(("127.0.0.1", 0), Messages) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for i in range(args.repeat):
                for j, case in enumerate(args.cases):
                    # Rotate arm order to spread client cache and clock effects.
                    for k in range(len(arms)):
                        arm = arms[(i + j + k) % len(arms)]
                        with tempfile.TemporaryDirectory(dir=root) as folder:
                            row = measure(Path(folder), args, server, arm, case)
                        rows.append(dict(round=i + 1, **row))
                        print(json.dumps(rows[-1]), flush=True)
        finally:
            server.shutdown()
            thread.join()
    summary = {}
    for arm in arms:
        group = [row for row in rows if row["arm"] == arm]
        metrics = {}
        for field in ("wall_ms", "cpu_ms", "peak_job_mib", "input_bytes", "process_count"):
            values = sorted(x[field] for x in group)
            metrics[field] = {"p50": statistics.median(values),
                              "p95": values[math.ceil(len(values) * .95) - 1]}
        positives = [x for x in group if x["case"] in TARGET]
        tp = sum(len(set(x["calls"][-1]["notes"]) & set(TARGET.get(x["case"], [])))
                 for x in group)
        extras = sum(len(set(x["calls"][-1]["notes"]) - set(TARGET.get(x["case"], [])))
                     for x in group)
        summary[arm] = dict(n=len(group), contract_passed=sum(x["passed"] for x in group),
                            relevant=tp, needed=len(positives), irrelevant=extras,
                            foreign=sum(any(c["foreign"] for c in x["calls"]) for x in group),
                            total_input_bytes=sum(x["input_bytes"] for x in group), **metrics)
    print(json.dumps(summary))
    if args.output:
        with args.output.open("w", encoding="utf-8") as out:
            out.write('{"summary": ' + json.dumps(summary, indent=2) + ', "rows": [\n')
            out.write(",\n".join(json.dumps(row) for row in rows) + "\n]}\n")
    return 0 if all(row["passed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
