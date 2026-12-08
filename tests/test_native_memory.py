"""Behavior of the optional installed EvolveLab worker at the member API."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from org_rules import OrgRegistry


@unittest.skipUnless(
    os.environ.get("BRIDGE_TEST_NATIVE_MEMORY") == "1",
    "requires the built EvolveLab image",
)
class NativeMemory(unittest.TestCase):
    def test_generated_provider_can_inherit_the_previously_selected_python_provider(
        self,
    ):
        from org_native_evolution import generate, worker

        record = {
            "step": "step-0007",
            "task": "invoice routing",
            "result": "reviewed",
            "outcome": "success",
            "turns": [{"role": "tool", "content": "invoice matched"}],
        }
        first = {"provider": "dilu"}
        for prefix, base, module in (
            ("First", "DiluMemoryProvider", "dilu_memory_provider"),
            ("Second", "FirstProvider", "first_provider"),
        ):
            code = (
                f"from EvolveLab.providers.{module} import {base}\n"
                f"class {prefix}Provider({base}):\n"
                "    def provide_memory(self,request):\n"
                "        response=super().provide_memory(request)\n"
                f"        for item in response.memories: item.content='{prefix}: '+item.content\n"
                "        return response"
            )
            proposal = (
                f"**Class Name**: {prefix}Provider\n**Module Name**: {prefix.lower()}_provider\n"
                f"**Enum Name**: {prefix.upper()}\n**Enum Value**: {prefix.lower()}\n"
                + "\x60\x60\x60python\n"
                + code
                + "\n\x60\x60\x60"
            )
            with patch("org_memory_runtime.completion", return_value=(proposal, {})):
                first = generate(first, {"need": "retain evidence"}, 1)[0]
        with patch(
            "org_memory_runtime.completion", return_value=("invoice confirmed", {})
        ):
            recalled = worker(first, [record], [{"query": "invoice"}])["responses"][0]
        self.assertTrue(recalled[0]["content"].startswith("Second: First: "))

    def test_native_bank_survives_next_container_and_retrieves_prior_experience(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = OrgRegistry(Path(folder) / "org.db")
            token = registry.enroll("T", "member")["token"]

            def act(op, **p):
                return registry.execute(
                    token, "knowledge_memory", {"scope": "ops", "op": op, **p}
                )

            act(
                "record",
                step="step-0001",
                task="invoice routing",
                turns=[{"role": "tool", "content": "missing invoice"}],
                outcome="failure",
                result="invoice missing",
            )
            with patch(
                "org_memory_runtime.completion",
                return_value=("Invoice missing. Request the original.", {}),
            ):
                result = act("native_write", provider="dilu")
                self.assertEqual(result["ingested"], 1)
                recalled = act("native_read", provider="dilu", query="invoice routing")
            self.assertEqual(recalled["ingested"], 0)
            self.assertGreater(len(recalled["responses"][0]), 0)
            self.assertIn("invoice", recalled["responses"][0][0]["content"].lower())
