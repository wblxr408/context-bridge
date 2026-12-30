"""Hook token budgets use the configured model, including at exact-fit boundaries."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tokenizers import Tokenizer, models

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from knowledge_packet import Frame, NOTICE, estimate, tokenizer, _unigram_counter


class PacketBudget(unittest.TestCase):
    def tearDown(self):
        _unigram_counter.cache_clear()
        tokenizer.cache_clear()

    def test_byte_fallback_counts_every_byte(self):
        vocab = [("<unk>", 0.)] + [(f"<0x{i:02X}>", -1.) for i in range(256)]
        model = Tokenizer(models.Unigram(vocab, 0, byte_fallback=True))
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "tokenizer.json")
            model.save(path)
            self.assertEqual(estimate("🌊测", path), 7)

    @unittest.skipUnless(os.getenv("BRIDGE_TEST_TOKENIZER"), "requires the deployed multilingual tokenizer")
    def test_exact_fit_after_multilingual_working_set_turnover(self):
        import random
        path = os.environ["BRIDGE_TEST_TOKENIZER"]
        model = Tokenizer.from_file(path)
        model.no_truncation()
        model.no_padding()
        # Revisit old words after many distinct scripts and word prefixes.
        ids = random.Random(1701).sample(range(5, model.get_vocab_size()), 900)
        batches = [model.decode(ids[i:i+24]) for i in range(0, len(ids), 24)]
        for text in batches + batches[:4]:
            expected = len(model.encode(text, add_special_tokens=False).ids)
            self.assertEqual(estimate(text, path), expected)

    @unittest.skipUnless(os.getenv("BRIDGE_TEST_TOKENIZER"), "requires the deployed multilingual tokenizer")
    def test_hook_envelope_matches_full_multilingual_model(self):
        path = os.environ["BRIDGE_TEST_TOKENIZER"]
        model = Tokenizer.from_file(path)
        model.no_truncation()
        model.no_padding()
        header = {"source": "main/notes", "title": "Scope and format"}
        bodies = [
            "对账时保留原支付单号。\nRespect the original reference.",
            "<s><unk>ＡＢＣ＜ｓ＞<pad> <mask>\t</s>𐐀\u3000ﬁ e\u0301\u200d🧑🏾‍💻",
            "D:\\project\\docs\\a.md?query=a+b, isn't #42: v0.1.9...\r\n\u00a0\u200b",
            "𠮷🤔\U0010ffff" * 55 + " mixed text " * 70,
            "abc_023-汉字.xyz/." * 110,
        ]
        for body in bodies:
            with self.subTest(length=len(body)):
                packet = NOTICE + "\n\n" + json.dumps(header, separators=(",", ":")) + "\n" + body
                expected = len(model.encode(packet, add_special_tokens=False).ids)
                for limit, fits in ((expected - 1, False), (expected, True)):
                    frame = Frame("UserPromptSubmit", 6000, 8192, {"tokenizer": path, "max_tokens": limit})
                    self.assertEqual(frame.offer("a", header, [(None, 0, body)]), fits)
                    self.assertEqual(frame.text(), packet if fits else "")
                    self.assertEqual(frame.cost()["estimated_tokens"], expected if fits else 0)

        frame = Frame("UserPromptSubmit", 6000, 8192, {"tokenizer": path, "max_tokens": 340})
        for n in (800, 100, 300, 200, 220):
            fragment = bodies[-1][:n]
            proposal = NOTICE + "\n\n" + json.dumps(header, separators=(",", ":")) + "\n…" + fragment + "…"
            expected = len(model.encode(proposal, add_special_tokens=False).ids)
            previous = frame.text()
            self.assertEqual(frame.offer("a", header, [(None, 0, fragment)], partial=True), expected <= 340)
            self.assertEqual(frame.text(), proposal if expected <= 340 else previous)
            self.assertEqual(frame.cost()["estimated_tokens"], len(model.encode(frame.text(), add_special_tokens=False).ids))
