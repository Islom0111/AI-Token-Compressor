import ast
import hashlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tokzip.cleaners.code import skeleton_code
from tokzip.config import Options, Source
from tokzip.deps import get_gemini_encoder
from tokzip.runner import run_job
from tokzip.tokens import count_tokens, est_tokens


LOGGER = logging.getLogger(__name__)


class TokenizerTests(unittest.TestCase):
    def test_prose_code_and_whitespace_calibration(self):
        # Reference counts measured with OpenAI o200k_base and Google's Gemma 3 .model.
        samples = (
            ("The application includes documentation, instructions, and configuration. Compression preserves headings, "
             "indentation, and formatting. It stores repeated phrases in the dictionary.", 27, 27),
            ("class Thing:\n    def run(self, value: int) -> str:\n        return self.format_value(value)\n\n"
             "    def stop(self):\n        return None\n", 31, 40),
            ("Привет, мир! Это проверка счётчика токенов.", 15, 12),
            ('{\n    "documentation": [1234567890, 20261202],\n    "count": 12,\n    "ok": true\n}\n', 30, 46),
        )
        for sample, o200k, gemini in samples:
            for profile, expected in (("o200k", o200k), ("gemini", gemini)):
                with self.subTest(profile=profile, sample=sample):
                    self.assertAlmostEqual(est_tokens(sample, profile), expected, delta=max(2, expected * 0.15))
        self.assertEqual(est_tokens("1234567890", "gemini"), 10)
        self.assertEqual(est_tokens("1234567890", "o200k"), 4)
        self.assertEqual(est_tokens("\n\n\n    hello"), 3)
        self.assertGreater(est_tokens("CamelCaseHTTPTokenizer"), est_tokens("configuration"))

    def test_sentencepiece_loader_checks_sha256_and_uses_local_model(self):
        model = b"model fixture"
        processor = Mock()
        processor.encode_as_ids.return_value = [5, 3, 5]
        factory = Mock(return_value=processor)
        fake_module = SimpleNamespace(SentencePieceProcessor=factory)
        with tempfile.TemporaryDirectory() as temp, patch.dict("sys.modules", sentencepiece=fake_module):
            path = Path(temp) / "tokenizer.model"
            with patch("tokzip.deps.os.environ", {**os.environ, "TOKZIP_GEMINI_MODEL": str(path)}), \
                    patch("tokzip.deps._GEMINI_SHA256", hashlib.sha256(model).hexdigest()):
                self.addCleanup(get_gemini_encoder.cache_clear)
                get_gemini_encoder.cache_clear()
                self.assertEqual(count_tokens("12345", "gemini"), (5, False))
                path.write_bytes(b"corrupt data")
                get_gemini_encoder.cache_clear()
                self.assertIsNone(get_gemini_encoder())
                factory.assert_not_called()
                path.write_bytes(model)
                get_gemini_encoder.cache_clear()
                self.assertEqual(count_tokens("12345", "gemini"), (3, True))
                factory.assert_called_once_with(model_proto=model)
                self.assertIs(get_gemini_encoder(), processor)


class SkeletonBudgetTests(unittest.TestCase):
    source = (
        "from collections.abc import Iterable\n\n"
        "class Service(Base):\n"
        "    count: int = 12\n"
        "    @decorate(1)\n"
        "    async def method(self, data: Iterable[str], /, *, flag: bool = True) -> str:\n"
        "        value = 'removable body content in the method'\n"
        "        return '; '.join(data) + value\n\n"
        "@register\n"
        "def process(x: int) -> int: return x + 10\n"
    )

    def test_python_outline_keeps_signatures_decorators_and_structure(self):
        outlined = skeleton_code(self.source, ".pyw")
        before, after = ast.parse(self.source), ast.parse(outlined)
        self.assertEqual(len(after.body), 3)
        self.assertIn("from collections.abc import Iterable", outlined)
        self.assertIn("class Service(Base):", outlined)
        self.assertIn("count: int = 12", outlined)
        for left, right in [(before.body[1].body[1], after.body[1].body[1]), (before.body[2], after.body[2])]:
            left.body = [ast.Expr(value=ast.Constant(value=Ellipsis))]
            self.assertEqual(ast.dump(left), ast.dump(right))
        self.assertEqual(skeleton_code(self.source, ".ts"), self.source)
        self.assertEqual(skeleton_code("def invalid(:", ".py"), "def invalid(:")

    def test_budget_selects_first_fit_then_optionally_outlines(self):
        src = Source(name="example.py", text=self.source)
        opts = Options(write=False, use_dict=False, tokenizer="gemini")
        gentle = run_job(src, Options(write=False, use_dict=False, mode="high", tokenizer="gemini"), LOGGER)
        fit = run_job(src, Options(write=False, use_dict=False, budget=gentle.tok_after,
                                   skeleton=True, tokenizer="gemini"), LOGGER)
        self.assertEqual((fit.mode, fit.skeleton, fit.budget_met), ("high", False, True))
        self.assertEqual(fit.text, gentle.text)
        self.assertEqual(fit.tokenizer, opts.tokenizer)

        outline = run_job(src, Options(write=False, use_dict=False, mode="brutal", skeleton=True,
                                       tokenizer="gemini"), LOGGER)
        out = io.StringIO()
        fit = run_job(src, Options(write=False, use_dict=False, budget=outline.tok_after,
                                   skeleton=True, tokenizer="gemini"), LOGGER, output_stream=out)
        self.assertEqual((fit.mode, fit.skeleton, fit.budget_met), ("brutal", True, True))
        self.assertEqual(out.getvalue(), outline.text)
        missed = run_job(src, Options(write=False, use_dict=False, budget=1), LOGGER)
        self.assertFalse(missed.budget_met)
        self.assertFalse(missed.skeleton)
        self.assertIn("removable body content", missed.text)

    def test_streamed_budget_writes_only_the_selected_candidate(self):
        body = "~~~\n# literal\n~~~\n" + "# Header\n" * 150
        with tempfile.TemporaryDirectory() as temp:
            source, output = (Path(temp) / name for name in ("notes.md", "selected.md"))
            source.write_bytes(body.encode())
            with patch("tokzip.runner.STREAM_THRESHOLD", 128):
                outcome = run_job(Source(path=source), Options(output=str(output), budget=40, use_dict=False), LOGGER)
            self.assertTrue(outcome.streamed)
            self.assertTrue(outcome.budget_met)
            self.assertEqual(outcome.mode, "max")
            self.assertEqual(output.read_text(encoding="utf-8"), outcome.text)


@unittest.skipUnless(shutil.which("git"), "Git is unavailable")
class GitDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.git("init", "-q")

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.root), "-c", "core.autocrlf=false",
                                 "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_changed_files_skip_deletions_binary_ignored_and_secret_paths(self):
        for name in ("old.md", "gone.txt", "same.txt", "blob.dat"):
            self.write(name, "base")
        self.write(".gitattributes", "blob.dat -diff\n")
        self.write(".compressignore", "skip/\n")
        self.write(".gitignore", "ignored.txt\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        self.write("old.md", "# Staged")
        self.git("add", "old.md")
        self.git("commit", "-qm", "change heading")
        self.write("old.md", "# Working tree")
        self.write("blob.dat", "binary as marked by Git attributes")
        (self.root / "gone.txt").unlink()
        self.write(".env", "TOP_SECRET=true")
        self.write("skip/ignored.txt", "ignored by tokzip")
        self.write("ignored.txt", "ignored by Git")
        self.write("sub/added file.txt", "new file")
        self.write("staged.txt", "staged file")
        self.git("add", "staged.txt")
        opts = Options(diff=base, write=False, use_dict=False)
        result = run_job(Source(path=self.root), opts, LOGGER)
        names = {path.relative_to(self.root).as_posix() for path in result.source_paths}
        self.assertEqual(names, {"old.md", "staged.txt", "sub/added file.txt"})
        self.assertIn("# Working tree", result.text)
        self.assertIn("new file", result.text)
        scoped = run_job(Source(path=self.root / "sub"), opts, LOGGER)
        self.assertEqual(scoped.text, "=== [FILE: added file.txt] ===\nnew file")

    def test_unborn_head_explicit_reference_error_and_clean_result(self):
        opts = Options(diff="", write=False, use_dict=False)
        self.write("one.txt", "one")
        self.git("add", "one.txt")
        self.assertEqual(run_job(Source(path=self.root), opts, LOGGER).files, 1)
        self.git("commit", "-qm", "initial")
        result = run_job(Source(path=self.root), opts, LOGGER)
        self.assertEqual((result.text, result.files), ("", 0))
        with self.assertRaisesRegex(ValueError, "could not be resolved"):
            run_job(Source(path=self.root), Options(diff="--unknown", write=False), LOGGER)
