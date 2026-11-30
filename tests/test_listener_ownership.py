"""A scheduled listener must process its work without reclaiming other apps."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("listener_entry", ROOT / "app/engineering_memory_lifecycle_entry.py")
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)

LISTENER = '''
from pathlib import Path
import json
import sys
import maintenance_probe

class Service:
    def run(self):
        ready = getattr(self, '_on_memory_ready', None)
        if ready:
            ready()
            maintenance_probe.polled.wait(4)
        job = Path(__file__).with_name('job.json')
        value = json.loads(job.read_text())
        value['state'] = 'completed'
        value['result'] = value['input'].upper()
        value['arguments'] = sys.argv[1:]
        job.write_text(json.dumps(value))

def main():
    Service().run()

if __name__ == '__main__':
    main()
'''


class ListenerOwnershipTests(unittest.TestCase):
    def test_listener_completes_job_without_global_reclaim_side_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            user = Path(directory)
            listener = user / ".codex/services/engineering-memory/app/listener.py"
            listener.parent.mkdir(parents=True)
            listener.write_text(LISTENER)
            job = listener.with_name("job.json")
            job.write_text(json.dumps({"state": "queued", "input": "retained memory"}))
            effects = []
            polled = threading.Event()
            class Maintenance:
                def poll(self):
                    effects.append("reclaimed another application's MCP process")
                    polled.set()
            shim = types.ModuleType("mcp_idle_maintenance")
            shim.LegacyMcpIdleMaintenance = Maintenance
            probe = types.ModuleType("maintenance_probe")
            probe.polled = polled
            original_path = sys.path[:]
            try:
                with patch.object(Path, "home", return_value=user), patch.object(sys, "argv", ["entry", str(listener), "watch"]), \
                        patch.dict(sys.modules, {"mcp_idle_maintenance": shim, "maintenance_probe": probe}):
                    entry.main()
            finally:
                sys.path[:] = original_path
            result = json.loads(job.read_text())
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["result"], "RETAINED MEMORY")
            self.assertEqual(result["arguments"], ["watch"])
            self.assertEqual(effects, [], "Listener delivery must not reclaim unrelated processes.")

    def test_other_listener_is_rejected_before_executing_its_work(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "other.py"
            result = Path(directory) / "result.txt"
            other.write_text("from pathlib import Path\nPath(" + repr(str(result)) + ").write_text('executed')")
            with patch.object(sys, "argv", ["entry", str(other), "watch"]):
                with self.assertRaises(ValueError):
                    entry.main()


if __name__ == "__main__":
    unittest.main()
