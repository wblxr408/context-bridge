"""Exercise the actual launcher over pipes. Only the broker peer is scripted."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
EVENT = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "新任务",
         "tool_input": {"command": "git status --porcelain"}}
INPUT = json.dumps(EVENT, ensure_ascii=False).encode()


def receive(peer):
    def exact(length):
        parts = bytearray()
        while len(parts) < length:
            chunk = peer.recv(length - len(parts))
            if not chunk:
                raise EOFError("incomplete frame")
            parts.extend(chunk)
        return parts
    return json.loads(exact(struct.unpack("!I", exact(4))[0]))


def console_hosts(job, client_pid):
    """Windows may attach conhost even for CREATE_NO_WINDOW. Identify it by PID."""
    class Members(ctypes.Structure):
        _fields_ = [("assigned", wintypes.DWORD), ("active", wintypes.DWORD),
                    ("pids", ctypes.c_size_t * 16)]

    api = job.api
    processes = Members()
    if not api.QueryInformationJobObject(job.handle, 3, ctypes.byref(processes),
                                         ctypes.sizeof(processes), None):
        raise ctypes.WinError(ctypes.get_last_error())
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    count = 0
    for pid in processes.pids[:processes.active]:
        if pid == client_pid:
            continue
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            name = ctypes.create_unicode_buffer(4096)
            length = wintypes.DWORD(len(name))
            if not api.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(length)):
                raise ctypes.WinError(ctypes.get_last_error())
            if Path(name.value) == Path(os.environ["SystemRoot"]) / "System32" / "conhost.exe":
                count += 1
        finally:
            api.CloseHandle(handle)
    return count


def send(peer, msg):
    raw = json.dumps(msg, ensure_ascii=False).encode()
    peer.sendall(struct.pack("!I", len(raw)) + raw)


class Launcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.exe = Path(tmp.name) / "native hook.exe"
        subprocess.run(["go", "build", "-trimpath", "-o", str(cls.exe), "./native-hook/main.go", "./native-hook/mcp.go", "./native-hook/stdio.go"],
                       cwd=ROOT, check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="模拟 hook ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.listener = socket.socket()
        self.addCleanup(self.listener.close)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.listener.settimeout(3)
        self.endpoint = self.home / "resource-endpoint.json"
        self.endpoint.write_text(json.dumps({
            "port": self.listener.getsockname()[1], "token": "protected-local-token",
            "native_hook_version": 1,
        }), encoding="utf-8")

    def command(self, *args, client="codex"):
        return [self.exe, "--home", str(self.home), "--client", client, *args]

    @unittest.skipUnless(os.name == "nt", "Windows job accounting")
    def test_no_python_descendants(self):
        sys.path.insert(0, str(ROOT / "app"))
        try:
            from resource_limits import Accounting, JobBudget, resume_process
        finally:
            sys.path.pop(0)
        job = JobBudget(cpu_percent=100)
        self.addCleanup(job.close)

        with subprocess.Popen(
                self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW | 4) as child:
            try:
                job.assign(child)
                child.stdin.write(INPUT)
                child.stdin.close()
                resume_process(child)
                with self.listener.accept()[0] as peer:
                    peer.settimeout(3)
                    request = receive(peer)
                    host_count = console_hosts(job, child.pid)
                    send(peer, {"output": {}, "ack": False})
                self.assertEqual(child.wait(timeout=3), 0)
                self.assertEqual((json.load(child.stdout), child.stderr.read()), ({}, b""))
                stats = Accounting()
                self.assertTrue(job.api.QueryInformationJobObject(job.handle, 1, ctypes.byref(stats),
                                                                   ctypes.sizeof(stats), None))
                self.assertEqual(stats.total - host_count, 1, "a resident hook must not start interpreters")
                self.assertEqual(request, {
                    "token": "protected-local-token", "message": {
                        "method": "engineering/native_hook",
                        "params": {"client": "codex", "binding": "", "rail_only": False, "payload": EVENT}
                    }
                })
            finally:
                if child.poll() is None:
                    child.kill()

    def start(self, *args, **kwargs):
        child = subprocess.Popen(self.command(*args, **kwargs), stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup():
            if child.poll() is None:
                child.kill()
            child.wait()
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()
        self.addCleanup(cleanup)
        return child

    def exchange(self, *args, data=INPUT, client="codex", split=False):
        child = self.start(*args, client=client)
        if split:
            child.stdin.write(data[:20])
            child.stdin.flush()
            time.sleep(.06)
            data = data[20:]
        child.stdin.write(data)
        child.stdin.close()
        peer = self.listener.accept()[0]
        self.addCleanup(peer.close)
        peer.settimeout(3)
        return child, peer, receive(peer)

    def test_large_split_input_and_flush_before_ack(self):
        event = dict(EVENT, error="代码 " * 48000 + "E128", _context_hint=["untrusted"])
        data = json.dumps(event, ensure_ascii=False).encode()
        for rail_only in (False, True):
            args = ["--binding", "proj A"]
            if rail_only:
                args.append("--rail-only")
            child, peer, frame = self.exchange(*args, data=data, client="claude", split=True)
            self.assertEqual(frame["message"]["params"], {
                "client": "claude", "binding": "proj A", "rail_only": rail_only, "payload": event})
            output = {"hookSpecificOutput": {"additionalContext": "项目笔记" * 20000}}
            send(peer, {"output": output, "ack": True})
            # The output is larger than the pipe. Confirmation before any reader
            # drains the buffer could suppress evidence that was never delivered.
            peer.settimeout(.12)
            with self.assertRaises(socket.timeout):
                peer.recv(1)
            peer.settimeout(3)
            self.assertEqual(json.loads(child.stdout.readline()), output)
            self.assertEqual(receive(peer), {"flushed": True})
            send(peer, {"acknowledged": True})
            self.assertEqual(child.wait(timeout=3), 0)
            self.assertEqual((child.stdout.read(), child.stderr.read()), (b"", b""))

    def test_broken_stdout_never_acknowledges(self):
        child, peer, _ = self.exchange("--binding", "proj")
        child.stdout.close()
        send(peer, {"output": {"result": "important"}, "ack": True})
        self.assertNotEqual(child.wait(timeout=3), 0)
        self.assertEqual(peer.recv(1), b"")

    def test_unfinished_pipe_has_deadline(self):
        child = self.start()
        child.stdin.write(b'{"tool_input":')
        child.stdin.flush()
        self.assertEqual(child.wait(timeout=3), 0)
        self.assertEqual(json.load(child.stdout), {})

    @staticmethod
    def fallback():
        return ["--", sys.executable, "-c",
                "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]

    def test_fallback_preserves_bytes_only_before_execution(self):
        data = b"   " + INPUT + b"\r\n"
        child, peer, _ = self.exchange(*self.fallback(), data=data)
        send(peer, {"fallback": True})
        self.assertEqual(child.wait(timeout=3), 0)
        self.assertEqual(child.stdout.read(), data)
        large = json.dumps(dict(EVENT, body="&" * (1024 * 1024))).encode()
        for value, version in ((large, 1), (data, 0), (data, None)):
            if version == 0:
                self.endpoint.write_text("{}", encoding="utf-8")
            elif version is None:
                self.endpoint.unlink()
            result = subprocess.run(self.command("--binding", "proj", *self.fallback()),
                                    input=value, capture_output=True, check=True, timeout=5)
            self.assertEqual(result.stdout, value)

    def test_after_send_never_replay_or_expose_diagnostics(self):
        for reply in (None, {"broker_error": "protected-local-token", "fallback": True},
                      {"output": "invalid", "ack": True}, {"oversize": True}, {"timeout": True}):
            for binding in ("", "proj"):
                if reply == {"timeout": True} and binding:
                    continue
                with self.subTest(reply=reply, binding=binding):
                    args = ["--binding", binding] if binding else []
                    child, peer, _ = self.exchange(*args, *self.fallback())
                    if reply is None:
                        peer.close()
                    elif reply.get("oversize"):
                        peer.sendall(struct.pack("!I", 8 * 1024 ** 2 + 1))
                    elif not reply.get("timeout"):
                        send(peer, reply)
                    status = child.wait(timeout=3)
                    self.assertEqual(child.stderr.read(), b"")
                    if binding:
                        self.assertNotEqual(status, 0)
                        self.assertEqual(child.stdout.read(), b"")
                    else:
                        self.assertEqual((status, json.load(child.stdout)), (0, {}))

    def test_ack_loss_preserves_already_delivered_result(self):
        child, peer, _ = self.exchange("--binding", "proj", *self.fallback())
        send(peer, {"output": {"result": "delivered"}, "ack": True})
        self.assertEqual(receive(peer), {"flushed": True})
        peer.close()
        self.assertEqual((child.wait(timeout=3), json.load(child.stdout)), (0, {"result": "delivered"}))


if __name__ == "__main__":
    unittest.main()
