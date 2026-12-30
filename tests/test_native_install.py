"""Run both clients' generated commands in isolated profiles with a committed listener."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from test_knowledge_delivery import DeliveryCase, ROOT, SCOPE, citations

sys.path.insert(0, str(ROOT))
import deployment
import knowledge_deployment as kd
import runtime_deployment as rt
from resource_broker import ResourceBroker
from memory_runtime import MemoryRuntime


class NativeInstall(DeliveryCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.python = Path(sys.executable)
        self.home = self.root / "服务 A's"
        (self.home / "app").mkdir(parents=True)
        self.vault = self.home / "vault"
        self.vault.mkdir()
        self.runtime = MemoryRuntime(self.vault, self.home / "state.sqlite", use_models=False, catalog_events=True)
        self.addCleanup(self.runtime.close)
        self.user = self.root / "测试用户"
        self.user.mkdir()
        for key, value in dict(PYTHON=self.python, SERVICE=self.home, USER=self.user, ROOT=ROOT).items():
            self.enterContext(patch.object(kd.install, key, value))
        self.note("rule", "数据层", "invoice.py 修改前必须保留旧格式。")
        self.runtime.catalog_reconcile()
        broker = ResourceBroker(self.home, {})
        broker.attach_context(self.runtime)
        broker.start()
        self.addCleanup(broker.close)
        self.manual = {"type": "command", "command": "manual", "timeout": 3}
        self.before = {}
        for kind, path in kd.targets().items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if kind == "service":
                initial = {"vault": str(self.vault), "memory_models": False, "resource_manager": {"enabled": True}}
            else:
                legacy = deployment.hook_command(self.python, self.home, None if kind == "codex" else kind)
                item = {"type": "command", "command": legacy, "timeout": 27}
                if kind == "codex" and os.name == "nt":
                    item["commandWindows"] = deployment.windows_commands(self.python, self.home)[legacy]
                initial = {"hooks": {"UserPromptSubmit": [
                    {"hooks": [self.manual, item]}, {"hooks": [self.manual]}]}}
            self.before[kind] = initial
            rt.atomic_json(path, initial)

    def test_upgrade_keeps_one_joint_start_and_refuses_parallel_window_owners(self):
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        for kind in ('codex','claude'):
            profile = selected[kind]
            entries = profile['hooks']['SessionStart']
            original = deepcopy(entries)
            command = [deployment.native_binary(self.home).as_posix(), '--home', self.home.as_posix(),
                       '--client',kind,'--binding','rail-'+'f'*32,'--',self.python.as_posix(),
                       'entry.py','host-hook','--bridge-home',self.home.as_posix()]
            hook = entries[0]['hooks'][0]
            if kind == 'claude':
                hook.update(command=command[0],args=command[1:])
            else:
                hook.update(command=shlex.join(command))
            self.assertEqual(deployment.native_hooks(profile,self.python,self.home,kind), profile)
            entries.extend(original)
            with self.assertRaises(ValueError):
                deployment.native_hooks(profile,self.python,self.home,kind)

    def invoke(self, kind, hook, sid, event_name="UserPromptSubmit", *, legacy=False, source="startup"):
        args = [hook["command"], *hook["args"]] if "args" in hook else shlex.split(hook["command"])
        if legacy:
            args.extend(["--home", str(self.home)])
        if kind == "codex" and os.name == "nt":
            suffix = " --home '" + str(self.home).replace("'", "''") + "'" if legacy else ""
            args = ["powershell.exe", "-NonInteractive", "-NoProfile", "-Command", hook["commandWindows"] + suffix]
        event = {"hook_event_name": event_name, "session_id": sid, "cwd": SCOPE}
        if event_name == "SessionStart":
            event["source"] = source
        else:
            event["prompt"] = "修改 invoice.py 有哪些兼容性要求？"
        env = dict(os.environ, USERPROFILE=str(self.user), HOME=str(self.user))
        result = subprocess.run(args, input=json.dumps(event, ensure_ascii=False).encode(),
                                capture_output=True, env=env, timeout=10, check=True)
        return citations({"output": json.loads(result.stdout)})

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    def test_busy_session_start_deduplicates_and_resets_during_capture(self):
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        managed = selected["claude"]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
        managed["command"], *managed["args"] = shlex.split(managed["command"])
        for source in ('startup', 'compact'):
            with self.runtime.db:
                self.runtime.db.execute("BEGIN IMMEDIATE")
                self.invoke("claude", managed, "busy-open", "SessionStart", source=source)
            self.assertEqual(self.invoke("claude", managed, "busy-open"), ["main/rule"])
            self.assertEqual(self.invoke("claude", managed, "busy-open"), [])
        self.assertEqual(self.invoke("claude", managed, "busy-open"), [])
        self.invoke("claude", managed, "busy-open", "SessionStart", source="resume")
        self.assertEqual(self.invoke("claude", managed, "busy-open"), [])
        # A longer write can still be active at the time of delivery.
        with self.runtime.db:
            self.runtime.db.execute("BEGIN IMMEDIATE")
            self.invoke("claude", managed, "during", "SessionStart")
            self.assertEqual(self.invoke("claude", managed, "during"), ["main/rule"])
            self.assertEqual(self.invoke("claude", managed, "during"), [])
        self.assertEqual(self.invoke("claude", managed, "during"), [])

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    def test_transient_busy_does_not_lose_first_turn_or_duplicate_delivery(self):
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        hook = selected["claude"]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
        hook["command"], *hook["args"] = shlex.split(hook["command"])
        self.invoke("claude", hook, "busy", "SessionStart")
        recall = MemoryRuntime.recall
        error = sqlite3.OperationalError("source unavailable during catalog update")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        attempts = []
        def read(owner, *args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise error
            return recall(owner, *args, **kwargs)
        with patch.object(MemoryRuntime, "recall", read):
            self.assertEqual(self.invoke("claude", hook, "busy"), ["main/rule"])
            self.assertEqual(self.invoke("claude", hook, "busy"), [])
        with patch.object(MemoryRuntime, "recall", side_effect=error) as unavailable:
            self.assertEqual(self.invoke("claude", hook, "unavailable"), [])
            self.assertLessEqual(unavailable.call_count, 3)
        self.assertEqual(self.invoke("claude", hook, "unavailable"), ["main/rule"])

    @skipUnless(shutil.which("go") and os.name == "nt", "Requires Windows process accounting and local Go")
    def test_windows_single_process_delivery_and_powershell_stdio(self):
        from test_windows_hook_processes import WindowsHookProcesses
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        for client in ("codex", "claude"):
            managed = selected[client]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
            with self.subTest(client=client, route="stdin"):
                if client == "claude":
                    managed["command"], *managed["args"] = shlex.split(managed["command"])
                self.assertEqual(self.invoke(client, managed, "stdio-" + client), ["main/rule"])
            with self.subTest(client=client, route="process budget"):
                argv = ([managed["command"], *managed["args"]] if client == "claude"
                        else shlex.split(managed["command"]))
                data = json.dumps(dict(hook_event_name="UserPromptSubmit", session_id="budget-" + client,
                                       cwd=SCOPE, prompt="修改 invoice.py 有哪些兼容性要求？")).encode()
                output, cost = WindowsHookProcesses().measure(argv, data)
                self.assertEqual(citations({"output": output}), ["main/rule"])
                self.assertEqual(cost["processes"], 1, cost)

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    def test_dual_client_upgrade_and_undo(self):
        receipt = Path(rt.activate(self.home, ROOT)["receipt"])
        before, after = kd.planned({"enabled": True})
        kd.write(before, after)
        self.assertEqual(kd.planned({"enabled": True})[1], after)
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                current = after[client]
                groups = current["hooks"]["UserPromptSubmit"]
                self.assertEqual(len(groups), 2)
                first, managed = groups[0]["hooks"]
                self.assertEqual([first, groups[1]["hooks"][0]], [self.manual] * 2)
                self.assertEqual(managed["timeout"], 27)
                start = current["hooks"]["SessionStart"][0]["hooks"][0]
                self.assertEqual(self.invoke(client, start, client, "SessionStart"), [])
                self.assertEqual(self.invoke(client, managed, client), ["main/rule"])
                self.assertEqual(self.invoke(client, managed, client), [])
                delta = kd.changes(before[client], current)
                later = deepcopy(current)
                later["hooks"]["UserPromptSubmit"].insert(0, {"hooks": [self.manual]})
                later["hooks"]["UserPromptSubmit"][1]["hooks"][1]["timeout"] = 22
                expected = deepcopy(before[client])
                expected["hooks"]["UserPromptSubmit"].insert(0, {"hooks": [self.manual]})
                expected["hooks"]["UserPromptSubmit"][1]["hooks"][1]["timeout"] = 22
                restored = kd.undo(later, delta)
                self.assertEqual(restored, expected)
                self.assertEqual(kd.undo(restored, delta), expected)
        kd.write(after, {key: kd.undo(after[key], kd.changes(before[key], after[key])) for key in after})
        rt.rollback(self.home, receipt)
        self.assertEqual({k: kd.load(p) for k,p in kd.targets().items()}, self.before)

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    def test_claude_exec_form_survives_redeploy_and_undo(self):
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        config = selected["claude"]
        for groups in config["hooks"].values():
            for group in groups:
                for hook in group["hooks"]:
                    if hook != self.manual:
                        hook["command"], *hook["args"] = shlex.split(hook["command"])
        groups = config["hooks"]["UserPromptSubmit"]
        managed = groups[0]["hooks"][1]
        other = dict(managed, args=["--home", "my own listener"])
        groups.append({"hooks": [other]})
        self.assertEqual(self.invoke("claude", managed, "exec"), ["main/rule"])
        for bound in (False, True):
            with self.subTest(bound=bound):
                if bound:
                    args = managed["args"]
                    home = self.home.as_posix()
                    managed["args"] = [*args[:4], "--binding", "rail-" + "a"*32, "--",
                                       self.python.as_posix(), "-u", "entry.py", "host-hook",
                                       "--registry", "registry.json", "--client", "claude", "--bridge-home", home]
                _, result = kd.planned({}, before=selected)
                self.assertEqual(result["claude"], config)
                delta = kd.changes(config, result["claude"], "claude")
                self.assertEqual(kd.undo(result["claude"], delta), config)
                duplicate = deepcopy(config)
                duplicate["hooks"]["UserPromptSubmit"].append({"hooks": [managed]})
                with self.assertRaises(ValueError):
                    deployment.native_hooks(duplicate, self.python, self.home, "claude")

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    @skipUnless(os.name == "nt", "Windows directory sharing")
    def test_transient_busy_app_switch_and_restore_continue_delivery(self):
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        managed = selected["claude"]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
        rename = Path.rename
        for operation in ("activate", "restore"):
            with self.subTest(operation=operation):
                denied = set()
                def busy_once(source, target):
                    if source not in denied and (source.name == "app" or target.name == "app"):
                        denied.add(source)
                        raise PermissionError(13, "busy", str(source), 5 if source.name == "app" else 32)
                    return rename(source, target)
                original = rt.pointer(self.home)
                receipt = None if operation == "activate" else rt.activate(self.home, ROOT)["receipt"]
                with patch.object(Path, "rename", busy_once):
                    try:
                        if operation == "activate":
                            rt.activate(self.home, ROOT)
                            self.assertNotEqual(rt.pointer(self.home), original)
                        else:
                            rt.rollback(self.home, receipt)
                            self.assertEqual(rt.pointer(self.home), original)
                    except rt.UpgradeFailure as exc:
                        self.fail(f"A momentary sharing conflict aborted {operation}: {exc}")
                self.assertEqual(self.invoke("claude", managed, operation), ["main/rule"])

    @skipUnless(shutil.which("go") and os.name == "nt", "Requires Windows and local Go")
    def test_busy_restore_is_resumable_after_permanent_denial(self):
        rt.activate(self.home, ROOT)
        _, selected = kd.planned({})
        managed = selected["claude"]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
        receipt = rt.activate(self.home, ROOT)["receipt"]
        with patch.object(Path, "rename", side_effect=PermissionError(13, "busy", "app", 5)):
            with self.assertRaises(rt.UpgradeFailure) as failed:
                rt.rollback(self.home, receipt)
        self.assertFalse(failed.exception.recovered)
        rt.rollback(self.home, receipt)
        self.assertEqual(self.invoke("claude", managed, "recovered"), ["main/rule"])

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    def test_runtime_without_compiler_keeps_active_launcher_and_manual_windows_handler(self):
        rt.activate(self.home, ROOT)
        original = deepcopy(self.before["codex"])
        original["hooks"]["UserPromptSubmit"][0]["hooks"][1]["commandWindows"] = "user managed"
        updated = deployment.native_hooks(original, self.python, self.home, "codex")
        self.assertEqual(updated["hooks"]["UserPromptSubmit"], original["hooks"]["UserPromptSubmit"])
        before, after = kd.planned({})
        kd.write(before, after)
        binding = after["claude"]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
        with patch.object(shutil, "which", return_value=None):
            receipt = Path(rt.activate(self.home, ROOT)["receipt"])
        self.assertEqual(self.invoke("claude", binding, "preserved"), ["main/rule"])
        rt.rollback(self.home, receipt)
        self.assertEqual(self.invoke("claude", binding, "restored"), ["main/rule"])

    def test_no_compiler_first_install_keeps_legacy_delivery(self):
        with patch.object(shutil, "which", return_value=None):
            rt.activate(self.home, ROOT)
        before, after = kd.planned({})
        # Legacy installs use the standard service location.
        for client in ("codex", "claude"):
            handler = after[client]["hooks"]["UserPromptSubmit"][0]["hooks"][1]
            self.assertEqual(handler, before[client]["hooks"]["UserPromptSubmit"][0]["hooks"][1])
            self.assertEqual(self.invoke(client, handler, client, legacy=True), ["main/rule"])
            self.assertEqual(kd.undo(after[client], kd.changes(before[client], after[client])), before[client])

    @skipUnless(shutil.which("go") and os.name == "nt", "Requires Windows writer lock and local Go")
    def test_managed_switch_and_restore_keep_concurrent_edits(self):
        def operate(*args):
            # The scheduler is the only external boundary. Use actual locks,
            # service generation switches, receipt persistence and client files.
            with (patch.object(kd.install, "powershell", return_value="Disabled"),
                  patch.object(sys, "argv", ["knowledge_deployment.py", *args]),
                  patch.object(sys, "stdin", io.StringIO('{"enabled":true}')),
                  patch.object(sys, "stdout", new_callable=io.StringIO) as output):
                kd.main()
                return json.loads(output.getvalue())

        applied = operate("--apply")
        for client in ("codex", "claude"):
            target = kd.targets()[client]
            config = kd.load(target)
            groups = config["hooks"]["UserPromptSubmit"]
            self.assertEqual(self.invoke(client, groups[0]["hooks"][1], client), ["main/rule"])
            groups.insert(0, {"hooks": [self.manual]})
            rt.atomic_json(target, config)
            self.before[client]["hooks"]["UserPromptSubmit"].insert(0, {"hooks": [self.manual]})
        operate("--restore", applied["receipt"])
        self.assertEqual({k: kd.load(p) for k,p in kd.targets().items()}, self.before)

    @skipUnless(shutil.which("go"), "Requires local Go toolchain")
    def test_ambiguous_replacement_is_refused(self):
        rt.activate(self.home, ROOT)
        before, after = kd.planned({})
        for client in ("codex", "claude"):
            original, installed = before[client], after[client]
            delta = kd.changes(original, installed)
            for config in (original, installed):
                groups = config["hooks"]["UserPromptSubmit"]
                groups.append(deepcopy(groups[0]))
            with self.assertRaises(ValueError):
                deployment.native_hooks(original, self.python, self.home, client)
            with self.assertRaises(ValueError):
                kd.undo(installed, delta)

    @skipUnless(shutil.which("go") and os.name == "nt", "Windows platform commands")
    def test_repair_missing_platform_command_is_reversible_after_reordering(self):
        rt.activate(self.home, ROOT)
        original = deployment.native_hooks({}, self.python, self.home, "codex")
        original["hooks"]["UserPromptSubmit"][0]["hooks"][0].pop("commandWindows")
        repaired = deployment.native_hooks(original, self.python, self.home, "codex")
        delta = kd.changes(original, repaired)
        for config in (original, repaired):
            config["hooks"]["UserPromptSubmit"].insert(0, {"hooks": [self.manual]})
        self.assertEqual(kd.undo(repaired, delta), original)
