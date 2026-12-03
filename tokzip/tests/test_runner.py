import io
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokzip.config import Options, Source
from tokzip.runner import decompress, run_job
from tokzip.streaming import CHUNK_SIZE, MAX_LINE
from tokzip.tokens import count_tokens


LOGGER = logging.getLogger(__name__)


class RunnerTests(unittest.TestCase):
    def test_real_medium_file_uses_dictionary_across_word_windows(self):
        phrase = "The synchronization coordinator reconciled configuration differences across regional inventory records."
        original = "\n".join(f"{i}: {phrase}" for i in range(11_000))
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "story.txt"
            source.write_bytes(original.encode())
            self.assertGreater(source.stat().st_size, 1_048_576)
            self.assertGreater(len(original.split()), 100_000)
            result = run_job(Source(path=source), Options(mode="high", write=False), LOGGER)
        self.assertFalse(result.streamed)
        self.assertGreater(result.dict_entries, 0)
        self.assertGreater(result.dict_uses, 9_000)
        self.assertLess(result.tok_after, result.tok_before * .7)
        self.assertEqual(decompress(result.text), original)

    def test_v3_width_headers_literals_and_legacy_escaped_text(self):
        legacy = "[TEXT]\n\\[DICT] § 3\n\\[TEXT 3]\n\\[TEXT STREAM 3]"
        self.assertEqual(decompress(legacy), legacy.split("\n", 1)[1])
        legacy_stream = "[TEXT STREAM]\n[DICT] § 3\n\\[TEXT STREAM 3]"
        self.assertEqual(decompress(legacy_stream), legacy_stream.split("\n", 1)[1])
        for literal in ("[DICT] § 3", "\\[DICT] § 3", "[TEXT 3]", "[TEXT STREAM 3]"):
            result = run_job(Source(text=literal), Options(use_dict=False, write=False), LOGGER)
            self.assertEqual(decompress(result.text), literal)
        source_text = "[DICT] § 3\n§000=overwhelm\n[TEXT]\n§000ing §000ed"
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "packed.txt"
            source.write_bytes(source_text.encode())
            with patch("tokzip.runner.STREAM_THRESHOLD", 1):
                expanded = run_job(Source(path=source), Options(write=False), LOGGER, expand=True)
        self.assertEqual(expanded.text, "overwhelming overwhelmed")
        self.assertEqual(decompress(source_text), expanded.text)
        self.assertEqual(decompress("[TEXT STREAM]\n[DICT] §\n§00=overwhelm\n[TEXT STREAM]\n§00ing"), "overwhelming")

    def test_streams_word_prefixes_inside_lines(self):
        base = "antidisestablishmentarianistic"
        suffixes = "ing ed er ers al als ally ful less s es ize ized izing ify ified ism isms ist ists".split()
        original = "\n".join(f"{i:03d} uses {base}{suffix} here" for i, suffix in enumerate(suffixes))
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "story.txt"
            source.write_bytes(original.encode())
            with patch("tokzip.runner.STREAM_THRESHOLD", 1), patch("tokzip.dictionary.get_encoder", return_value=None), \
                    patch("tokzip.tokens.get_encoder", return_value=None):
                result = run_job(Source(path=source), Options(write=False), LOGGER)
        self.assertIn("[DICT] § 3", result.text)
        self.assertIn("§000ing", result.text)
        self.assertEqual(decompress(result.text), original)

    def test_streamed_expansion_keeps_a_split_fixed_width_tag(self):
        prefix = "x" * (CHUNK_SIZE - 2)
        packed = f"[DICT] § 3\n§000=overwhelm\n[TEXT]\n{prefix}§000ing [REPEAT ×3]\nend"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "packed.txt"
            path.write_bytes(packed.encode())
            output = io.StringIO()
            with patch("tokzip.runner.STREAM_THRESHOLD", 1):
                run_job(Source(path=path), Options(write=False), LOGGER, expand=True, output_stream=output)
        self.assertEqual(output.getvalue(), (prefix + "overwhelming\n") * 3 + "end")

    def test_streamed_language_passes_preserve_literals_and_counts(self):
        original = ("---\ntitle: helloooo\n---\nhello hello hello helloooo in order to leave.\n"
                    "````\nhelloooo in order to leave.\n````\n"
                    "`helloooo  in order to leave` https://example.com/helloooo $P")
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "story.md"
            source.write_bytes(original.encode())
            with patch("tokzip.runner.STREAM_THRESHOLD", 1), patch("tokzip.runner.STREAM_FILE_LIMIT", 1):
                result = run_job(Source(path=source), Options(prose=True, fix_typos=True, use_dict=False,
                                                            write=False, budget=1000), LOGGER)
        self.assertTrue(result.streamed)
        self.assertTrue(result.budget_met)
        self.assertEqual(result.orig_bytes, len(original.encode()))
        self.assertEqual(decompress(result.text), original.replace("hello hello hello helloooo in order to", "hello hello hello hello to"))

    def test_large_file_uses_bounded_reads_and_expands(self):
        original = "```md\n  # Preserve    this\n```\n" + "report row\n" * 80 + "[TEXT]\nlast"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, packed, expanded = (root / name for name in ("dump.md", "packed.md", "expanded.md"))
            source.write_bytes(original.encode("utf-8"))
            with patch("tokzip.runner.STREAM_THRESHOLD", 128, create=True), \
                    patch("tokzip.runner.read_text_file", side_effect=AssertionError("unbounded read")):
                result = run_job(Source(path=source), Options(output=str(packed), use_dict=False), LOGGER)
                run_job(Source(path=packed), Options(output=str(expanded)), LOGGER, expand=True)
            self.assertFalse(result.exact_tokens)
            self.assertIn("[REPEAT ×80]", packed.read_text(encoding="utf-8"))
            self.assertEqual(expanded.read_text(encoding="utf-8"), original)

    def test_streaming_dictionary_and_literal_lines_round_trip(self):
        phrase = "Directory listing exported from the project source workspace"
        literal = "я" * (CHUNK_SIZE + 33) + " [REPEAT ×7]"
        rows = ["§ is already present", "[TEXT STREAM]", "[LITERAL]", "\\[LITERAL]",
                "~~~md", "  **inside**   fence", literal, "~~~"]
        rows = [row for index in range(30) for row in (f"D:/folder/{index}", phrase)] + rows
        original = "\n".join(rows)
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "tree.md"
            source.write_bytes(b"\xef\xbb\xbf" + original.replace("\n", "\r\n").encode("utf-8"))
            compressed = io.StringIO()
            with patch("tokzip.runner.STREAM_THRESHOLD", 128):
                result = run_job(Source(path=source), Options(write=False), LOGGER, output_stream=compressed)
            self.assertEqual(result.dict_entries, 1)
            self.assertEqual(result.dict_uses, 30)
            self.assertNotEqual(result.dict_marker, "§")
            self.assertEqual(decompress(compressed.getvalue()), original)
            self.assertEqual(result.new_bytes, len(compressed.getvalue().encode("utf-8")))

    def test_streaming_tree_windows_expand_in_order(self):
        original = "\n".join([f"├── source-file-{i}.py" for i in range(305)] + ["└── last.py"])
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "tree.md"
            source.write_bytes(original.encode("utf-8"))
            with patch("tokzip.runner.STREAM_THRESHOLD", 128):
                result = run_job(Source(path=source), Options(mode="brutal", write=False), LOGGER)
        self.assertGreater(result.text.count("[TREE:"), 1)
        self.assertEqual(decompress(result.text), original)

    def test_streaming_dictionary_compresses_shared_prefixes_beyond_the_first_sample(self):
        intro = "x" * (CHUNK_SIZE + 11) + "\n"
        prefix = "│ " * 14 + "├── "
        tree_rows = [f"{prefix}{i:08x}.txt" for i in range(20_000)]
        literal = "§00" + "z" * MAX_LINE + " [TEXT STREAM]"
        original = intro + "\n".join([*tree_rows[:16_000], literal, "§00 remains text",
                                      "[DICT] §", "[TEXT STREAM]", *tree_rows[16_000:]])
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "tree.md"
            source.write_text(original, encoding="utf-8")
            compressed = io.StringIO()
            with patch("tokzip.runner.STREAM_THRESHOLD", 128):
                result = run_job(Source(path=source), Options(write=False), LOGGER, output_stream=compressed)
            self.assertGreater(result.token_saved_pct, 30)
            self.assertGreater(result.saved_pct, 30)
            self.assertGreater(compressed.getvalue().count("\n[DICT] "), 1)
            packed = Path(temp) / "packed.md"
            packed.write_text(compressed.getvalue(), encoding="utf-8")
            expanded = io.StringIO()
            run_job(Source(path=packed), Options(write=False), LOGGER, expand=True, output_stream=expanded)
            self.assertEqual(expanded.getvalue(), original)

    def test_large_bundle_uses_aggregate_size_and_keeps_file_boundaries(self):
        files = {"a.md": "# A\n" + "first row\n" * 8, "b.md": "# B\n" + "second row\n" * 8}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, original in files.items():
                (root / name).write_bytes(original.encode("utf-8"))
            with patch("tokzip.runner.STREAM_THRESHOLD", 100):
                out = run_job(Source(path=root), Options(write=False, use_dict=False), LOGGER)
            self.assertEqual(out.files, 2)
            self.assertTrue(out.streamed)
            self.assertEqual(decompress(out.text),
                             "\n".join(f"=== [FILE: {name}] ===\n{content.rstrip()}"
                                       for name, content in files.items()))

    def test_streamed_expansion_reads_legacy_dictionary_and_structures(self):
        packed = ("[DICT] §\n§0=example row\n[TEXT]\n[BLOCK #1]\n[TREE: depth]\n"
                  "0+ foo|bar\n[/TREE]\n[/BLOCK]\n[REPEAT ×2]\n[BLOCK #1]\n"
                  "[/REPEAT]\n§0 [REPEAT ×3]")
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "legacy.txt"
            source.write_bytes(packed.encode())
            with patch("tokzip.runner.STREAM_THRESHOLD", 1):
                output = run_job(Source(path=source), Options(write=False), LOGGER, expand=True)
        self.assertEqual(output.text, decompress(packed))

    def test_streamed_folder_cleans_each_small_code_json_and_chat_file(self):
        samples = {
            "app.js": "const re = /[//']/; // JS noise\n",
            "app.py": 'def f() -> int:\n    """Python noise"""\n    return 1\n',
            "raw.json": '{ "x": [ 1, 2 ], "message": "a  b" }\n',
            "log.txt": "[01.04.2026 14:03:29] Ava: **Hello**\n",
            "notes.md": "---\ntitle: **Metadata**\n---\n## Keep me\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, source in samples.items():
                (root / name).write_bytes(source.encode())
            with patch("tokzip.runner.STREAM_THRESHOLD", 100):
                result = run_job(Source(path=root), Options(write=False, use_dict=False), LOGGER)
            ordinary = run_job(Source(path=root), Options(write=False, use_dict=False), LOGGER)
        self.assertTrue(result.streamed)
        self.assertEqual(result.types, {"code": 2, "json": 1, "chat": 1, "text": 1})
        self.assertEqual(decompress(result.text), ordinary.text)
        self.assertIn('"message":"a  b"', ordinary.text)
        self.assertIn("14:03:29 U0: Hello", ordinary.text)

    def test_an_oversized_single_code_file_uses_normalized_streaming(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "large.js"
            source.write_bytes(b"// comment\r\nlet x = 1;\r\n")
            with patch.multiple("tokzip.runner", STREAM_THRESHOLD=10, STREAM_FILE_LIMIT=10):
                result = run_job(Source(path=source), Options(write=False, use_dict=False), LOGGER)
        self.assertTrue(result.streamed)
        self.assertEqual(decompress(result.text), "// comment\nlet x = 1;\n")

    def test_expand_reads_legacy_stream_dictionary_with_variable_width_tags(self):
        packed = "[DICT] §\n§a1=old entry\n[TEXT STREAM]\n§a1\n\\[DICT] §\n\\[TEXT STREAM]"
        self.assertEqual(decompress(packed), "old entry\n[DICT] §\n[TEXT STREAM]")

    def test_tokenizer_skips_long_runs_and_large_inputs(self):
        with patch("tokzip.tokens.get_encoder") as encoder:
            self.assertFalse(count_tokens("a" * MAX_LINE)[1])
            encoder.return_value.encode_ordinary.assert_not_called()
            encoder.reset_mock()
            self.assertFalse(count_tokens("word " * 800_000)[1])
            encoder.assert_not_called()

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
