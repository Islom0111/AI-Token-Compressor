import logging
import tempfile
import unittest
from pathlib import Path

from ai_compressor.config import Options, Source
from ai_compressor.runner import decompress, run_job


LOGGER = logging.getLogger(__name__)


class RunnerTests(unittest.TestCase):
    def test_named_shared_blocks_preserve_per_file_repeat_counts(self):
        unit = ("inventory summary: available parts and estimated restocking time\n"
                "warehouse sections: receiving, storage, dispatch and returns")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {"a.txt": "\n".join([unit] * 3), "b.txt": "\n".join([unit] * 5), "c.txt": unit}
            for name, content in files.items():
                (root / name).write_text(content, encoding="utf-8")
            result = run_job(Source(path=root), Options(mode="brutal", use_dict=False, write=False), LOGGER)
        self.assertEqual(result.text.count("[BLOCK #1]"), 3)
        self.assertEqual(result.text.count("[/BLOCK]"), 1)
        self.assertIn("[REPEAT ×3]", result.text)
        self.assertIn("[REPEAT ×5]", result.text)
        self.assertEqual(decompress(result.text), "\n".join(
            f"=== [FILE: {name}] ===\n{content}" for name, content in files.items()
        ))

    def test_tree_round_trip_in_both_languages(self):
        tree = (
            "project\n├── src\n│   ├── first.py\n│   ├── second.py\n"
            "│   ├── third.py\n│   └── fourth.py\n└── tests\n    ├── test_a.py\n"
            "    ├── test_b.py\n    └── test_c.py"
        )
        for lang, label in (("en", "TREE"), ("ru", "ДЕРЕВО")):
            with self.subTest(lang=lang):
                result = run_job(Source(text=tree), Options(mode="brutal", lang=lang, write=False), LOGGER)
                self.assertIn(f"[{label}:", result.text)
                self.assertEqual(decompress(result.text), tree)

    def test_literal_control_lines_are_escaped_even_inside_fences(self):
        original = ("[DICT] ж\n~~~\n[TEXT]\n[BLOCK #1]\n[/BLOCK]\n"
                    "[TREE: literal]\n\\[/TREE]\nline [REPEAT ×4]\n~~~")
        result = run_job(Source(text=original), Options(mode="brutal", write=False), LOGGER)
        self.assertEqual(decompress(result.text), original)

    def test_duplicate_line_pack_is_reversible(self):
        line = "generated report row"
        original = "\n".join([line] * 6 + ["end"])
        result = run_job(Source(text=original), Options(mode="max", use_dict=False, write=False), LOGGER)
        self.assertIn("[REPEAT ×6]", result.text)
        self.assertEqual(decompress(result.text), original)

    def test_invalid_expansion_fails_clearly(self):
        for text in ("[TEXT]\n[BLOCK #99]", "[TEXT]\n[TREE: depth]\n7+ folder\n[/TREE]",
                     "[DICT] §\n§0=hello\n[TEXT]\n§1"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                decompress(text)

    def test_ordinary_plain_text_looks_the_same_after_expand(self):
        plain = "a normal line\n[REPEAT ×4]\nanother normal line"
        self.assertEqual(decompress(plain), plain)
