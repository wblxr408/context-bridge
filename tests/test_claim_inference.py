import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from memory_runtime import MemoryRuntime


class ChineseEvidenceInference(unittest.TestCase):
    def test_claim_supported_or_contradicted_by_its_chinese_premise(self):
        from types import SimpleNamespace
        from threading import RLock

        owner = SimpleNamespace(
            models=SimpleNamespace(inference_lock=RLock()),
            state=Path.home() / ".codex/services/engineering-memory/state.sqlite",
        )
        score = MemoryRuntime.classify_evidence(
            owner,
            "小王现在住在北京。",
            ["小王目前居住在北京市。", "小王从未住过北京，他一直住在上海。"],
        )
        self.assertEqual(
            [max(s, key=s.get) for s in score], ["entailment", "contradiction"]
        )
        long_premise = (
            "小王现在住在北京。" * 80 + "以上记录均已撤回，最新住址无从核实。"
        )
        result = MemoryRuntime.classify_evidence(
            owner, "小王现在住在北京。", [long_premise]
        )[0]
        self.assertEqual(result["neutral"], 1.0, "模型无法读完整条证据时应弃权")
