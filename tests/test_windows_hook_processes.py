"""Count the full process tree of actual Windows CLI calls over stdin."""
import ctypes
import json
import os
import subprocess
import sys
import time
import unittest

from test_knowledge_delivery import DeliveryCase, ROOT, SCOPE, citations


@unittest.skipUnless(os.name == "nt", "Windows process accounting")
class WindowsHookProcesses(DeliveryCase):
    def setUp(self):
        super().setUp()
        (self.root / "config.json").write_text(
            json.dumps({"vault": str(self.vault), "memory_models": False}), encoding="utf-8")
        self.cli = [sys.executable, "-X", "utf8", str(ROOT / "app/memory_cli.py"),
                    "hook", "--kind", "codex", "--home", str(self.root)]

    def invoke(self, argv, data, split=False):
        from resource_limits import Accounting, JobBudget, resume_process
        job = JobBudget(cpu_percent=100)
        try:
            with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  creationflags=subprocess.CREATE_NO_WINDOW | 4) as child:
                try:
                    job.assign(child)
                    # Preload small events before resuming the suspended launcher.
                    n = 24 if split else min(1024, len(data))
                    child.stdin.write(data[:n])
                    child.stdin.flush()
                    resume_process(child)
                    if split:
                        time.sleep(.2)
                    out, err = child.communicate(data[n:], timeout=8)
                finally:
                    if child.poll() is None:
                        child.kill()
                self.assertEqual(child.returncode, 0, err[-400:])
                stats = Accounting()
                self.assertTrue(job.api.QueryInformationJobObject(
                    job.handle, 1, ctypes.byref(stats), ctypes.sizeof(stats), None))
                return json.loads(out), stats.total
        finally:
            job.close()

    def event(self, name, cmd, response=None, *, split=False, scope=SCOPE):
        payload = dict(session_id="test-hook", cwd=scope, hook_event_name=name,
                       tool_name="Bash", tool_input={"command": cmd}, tool_response=response)
        return self.invoke(self.cli, json.dumps(payload, ensure_ascii=False).encode(), split)

    def test_irrelevant_events_cost_no_more_processes_than_one_interpreter(self):
        # The reference includes any Python virtual environment launcher.
        _, baseline = self.invoke(
            [sys.executable, "-c", "import sys; sys.stdin.read(); print('{}')"], b"{}")
        for event, cmd, result in [
            ("PreToolUse", "git status --porcelain", None),
            ("PostToolUse", "pytest", {"exit_code": 0, "stdout": "E128"}),
        ]:
            with self.subTest(event=event):
                output, count = self.event(event, cmd, result)
                self.assertEqual(output, {})
                self.assertEqual(count, baseline, "unnecessary worker for empty tool context")

    def test_relevant_events_survive_complete_split_and_large_inputs(self):
        self.note("rule", "数据层", "invoice.py 修改前必须保留旧格式。")
        self.note("io", "I/O 故障", "遇到 E128 错误先排查磁盘。")
        self.note("other", "隐私", "内部备注需复核。")
        for split in (False, True):
            with self.subTest(split=split):
                output, _ = self.event("PreToolUse", "cat app/invoice.py", split=split)
                self.assertEqual(citations({"output": output}), ["main/rule"])
        for size in (1, 20000):
            with self.subTest(size=size):
                output, _ = self.event("PostToolUse", "pytest", dict(
                    exit_code=1, stderr="E128", stdout="内部备注" * size))
                self.assertEqual(citations({"output": output}), ["main/io"])
        output, _ = self.event("PreToolUse", "cat app/invoice.py", scope="D:/other")
        self.assertEqual(output, {})
