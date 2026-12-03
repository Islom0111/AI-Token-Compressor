import hashlib
import io
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokzip.cli import _report, cli_parser, main
from tokzip.clipboard import copy_file_to_clipboard, copy_text_to_clipboard
from tokzip.config import Result
from tokzip.version import __version__


PROJECT = Path(__file__).resolve().parents[2]


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {
            **os.environ,
            "PYTHONPATH": str(PROJECT),
            "LOCALAPPDATA": str(self.root / "state"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "HOME": str(self.root / "home"),
            "PATH": "",
        }

    def cli(self, *args, data=""):
        return subprocess.run(
            [sys.executable, "-S", "-m", "tokzip", *args], input=data,
            encoding="utf-8", cwd=self.root, env=self.env, capture_output=True, timeout=20,
        )

    def test_explicit_and_implicit_stdin_write_only_result_to_stdout(self):
        for flag in ("-", "--stdin", None):
            args = ["--stdout", "--no-dict", "--no-clip"]
            if flag:
                args.append(flag)
            with self.subTest(flag=flag):
                result = self.cli(*args, data="# Сводка\n\n**Summary**    goes here")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "# Сводка\n\nSummary goes here")
                self.assertIn("Tokens", result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_pipe_without_arguments_does_not_open_gui(self):
        result = self.cli(data="Piped input from another program")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.root / "compressed_files" / "stdin_compressed-max.txt"
        self.assertEqual(output.read_text(encoding="utf-8"), "Piped input from another program")

    def test_budget_parsing_and_status_under_gemini(self):
        self.assertEqual(cli_parser().parse_args(["--budget", "32k"]).budget, 32000)
        self.assertEqual(cli_parser().parse_args(["--budget", "128000"]).budget, 128000)
        self.assertEqual(cli_parser().parse_args(["--diff"]).diff, "")
        self.assertEqual(cli_parser().parse_args(["--diff", "HEAD~1"]).diff, "HEAD~1")
        options = ("--stdin", "--stdout", "--no-dict", "--tokenizer", "gemini", "--budget")
        fit = self.cli(*options, "10", data="1234567890")
        self.assertEqual(fit.returncode, 0, fit.stderr)
        self.assertEqual(fit.stdout, "1234567890")
        self.assertIn("10 / 10 · met", fit.stderr)
        self.assertIn("Gemma 3 SentencePiece, estimate", fit.stderr)
        missed = self.cli(*options, "9", data="1234567890")
        self.assertIn("10 / 9 · exceeded", missed.stderr)
        invalid = self.cli(*options, "0")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("positive token count", invalid.stderr)

    def test_skeleton_cli_and_gui_arguments(self):
        source = self.root / "example.py"
        source.write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
        result = self.cli(str(source), "--skeleton", "--stdout", "--no-dict")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "def greet() -> str:\n    ...")
        with patch("tokzip.gui.run_gui") as run_gui:
            self.assertEqual(main([str(source), "--gui", "--skeleton", "--tokenizer", "gemini"]), 0)
            run_gui.assert_called_once_with(str(source), lang=None, tokenizer="gemini", skeleton=True)

    def test_language_flags_and_budget(self):
        source = "hello hello hello hewllo. In order to depart, we commenced our journey; we started, started, started."
        result = self.cli("--stdin", "--stdout", "--fix-typos", "--prose", "--synonyms", "--budget", "100", data=source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("hello hello hello hello. To depart, we started", result.stdout)
        self.assertIn("100 · met", result.stderr)

    def test_ai_flags_enable_transport_and_are_forwarded_to_gui(self):
        phrase = "We asked that the workshop remain closed for the whole afternoon."
        with patch.multiple(sys, stdin=io.StringIO(phrase), stdout=io.StringIO(), stderr=io.StringIO()), \
                patch("tokzip.ai._open", return_value=io.BytesIO(b'{"response":"Keep the workshop closed this afternoon."}')) as fetch:
            result = main(["--stdin", "--stdout", "--ai", "--ai-url", "http://localhost:11434/api/generate",
                           "--ai-model", "test", "--ai-key", "test-key", "--ai-mode", "prune"])
            self.assertEqual(result, 0, sys.stderr.getvalue())
            self.assertEqual(sys.stdout.getvalue(), "Keep the workshop closed this afternoon.")
            fetch.assert_called_once()
        with patch("tokzip.gui.run_gui") as gui:
            self.assertEqual(main(["--gui", "--fix-typos", "--prose", "--synonyms", "--ai-model", "test"]), 0)
            gui.assert_called_once_with(None, lang=None, fix_typos=True, prose=True, synonyms=True, ai_model="test")

    def test_frozen_launch_without_console_opens_gui(self):
        with patch.object(sys, "frozen", True, create=True), \
             patch.multiple(sys, stdin=None, stdout=None, stderr=None), \
             patch("tokzip.gui.run_gui") as run_gui:
            self.assertEqual(main([]), 0)
        run_gui.assert_called_once_with(None, lang=None)

    def test_cli_arguments_without_console_exit_cleanly(self):
        for flag, code in (("--help", 0), ("--version", 0), ("--stdin", 2), ("--stdout", 2)):
            with self.subTest(flag=flag), patch.multiple(sys, stdin=None, stdout=None, stderr=None):
                with self.assertRaises(SystemExit) as exit_status:
                    main([flag])
                self.assertEqual(exit_status.exception.code, code)

    @unittest.skipIf(sys.version_info < (3, 14), "argparse help color requires Python 3.14")
    def test_help_uses_argparse_colors_and_respects_no_color(self):
        cases = ((("-h",), {"PYTHON_COLORS": "1"}, True),
                 (("--no-color", "-h"), {"PYTHON_COLORS": "1"}, False),
                 (("-h", "--no-color"), {"PYTHON_COLORS": "1"}, False),
                 (("-h",), {"NO_COLOR": "1"}, False),
                 (("-h",), {}, False))
        for flags, environment, color in cases:
            with self.subTest(flags=flags, environment=environment), \
                 patch.dict(os.environ, environment, clear=True), patch("sys.stdout", new_callable=io.StringIO) as output:
                with self.assertRaises(SystemExit) as exit_status:
                    main(list(flags))
                self.assertEqual(exit_status.exception.code, 0)
                help_text = output.getvalue()
                if color:
                    self.assertIn("\x1b[1;34moptions:", help_text)
                    self.assertIn("\x1b[1;34mpositional arguments:", help_text)
                    self.assertIn("\x1b[1;36m--verbose", help_text)
                else:
                    self.assertIn("-v, --verbose", help_text)
                    self.assertNotIn("\x1b", help_text)

    def test_dry_run_writes_neither_output_nor_log(self):
        target = self.root / "missing" / "out.txt"
        result = self.cli("--stdin", "--dry-run", "--clip-text", "-o", str(target), data="some text")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dry run", result.stdout)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_russian_summary_is_plain_when_redirected(self):
        result = self.cli("--stdin", "--dry-run", "--lang", "ru", data="Пример текста")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Токены", result.stdout)
        self.assertIn("Пробный запуск", result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_terminal_summary_uses_palette_and_respects_plain_output(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        cases = (([], {}, True), (["--no-color"], {}, False),
                 ([], {"NO_COLOR": "1"}, False), ([], {"TERM": "dumb"}, False))
        for flags, environment, color in cases:
            with self.subTest(flags=flags, environment=environment):
                args = cli_parser().parse_args(["--dry-run", *flags])
                terminal = Terminal()
                with patch("tokzip.cli.sys.stdout", terminal), patch("tokzip.cli.sys.platform", "linux"), \
                     patch("tokzip.cli.os.environ", environment):
                    _report(Result(tok_before=60, tok_after=40), args)
                output = terminal.getvalue()
                self.assertIn("Dry run", output)
                if color:
                    self.assertIn("\x1b[38;2;169;176;229m40\x1b[0m", output)
                else:
                    self.assertNotIn("\x1b", output)

    def test_output_path_defaults_to_working_directory(self):
        source = self.root / "notes.md"
        source.write_text("# Notes", encoding="utf-8")
        result = self.cli(str(source), "-q", "--no-clip")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = self.root / "compressed_files" / "notes_compressed-max.md"
        self.assertEqual(Path(result.stdout.strip()), expected)
        self.assertEqual(expected.read_text(encoding="utf-8"), "# Notes")

    def test_expand_flags_round_trip_russian_output(self):
        original = "\n".join(
            f"Запись {i}: обновление конфигурации серверного приложения для тестовой среды"
            for i in range(30)
        )
        packed = self.cli("--stdin", "--stdout", "--lang", "ru", "-q", data=original)
        self.assertEqual(packed.returncode, 0, packed.stderr)
        self.assertTrue(packed.stdout.startswith("[СЛОВАРЬ]"))
        for flag in ("--expand", "--decompress"):
            with self.subTest(flag=flag):
                expanded = self.cli(flag, "--stdin", "--stdout", "-q", data=packed.stdout)
                self.assertEqual(expanded.returncode, 0, expanded.stderr)
                self.assertEqual(expanded.stdout, original)

    def test_large_file_expands_to_stdout_from_a_small_packed_file(self):
        source, packed = self.root / "drive.md", self.root / "packed.md"
        row = "project/generated/path/file-description.md " + "directory inventory " * 8
        batch = ((row.rstrip() + "\n") * 2048).encode()
        digest = hashlib.sha256()
        with source.open("wb") as stream:
            for _ in range(42):
                stream.write(batch)
                digest.update(batch)
        compressed = self.cli(str(source), "-o", str(packed), "-q", "--no-clip")
        self.assertEqual(compressed.returncode, 0, compressed.stderr)
        self.assertLess(packed.stat().st_size, 1000)
        result = self.cli("--expand", str(packed), "--stdout", "-q", "--no-clip")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Text cleanup trims the input's final newline.
        self.assertEqual(hashlib.sha256(result.stdout.encode() + b"\n").digest(), digest.digest())

    def test_include_secrets_cli(self):
        (self.root / "report.txt").write_text("public fixture", encoding="utf-8")
        (self.root / ".env.test").write_text("SENSITIVE_PLACEHOLDER=yes", encoding="utf-8")
        for flags in ((), ("--include-secrets",)):
            with self.subTest(flags=flags):
                result = self.cli(".", "--stdout", "-q", "--no-dict", *flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("SENSITIVE_PLACEHOLDER" in result.stdout, bool(flags))

    def test_workers_flag_was_removed(self):
        result = self.cli("--workers", "2", "--stdout", data="test")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)

    def test_help_only_loads_console_modules(self):
        command = (
            "import sys; from tokzip import cli; "
            "assert not {'tkinter', 'tokzip.gui', 'tokzip.ai', 'symspellpy', 'pymorphy3'}.intersection(sys.modules); "
            "raise SystemExit(cli.main(['--version']))"
        )
        result = subprocess.run([sys.executable, "-S", "-c", command], cwd=self.root, env=self.env,
                                encoding="utf-8", capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"tokzip {__version__}")

    def test_linux_clipboard_discovers_tools_without_running_which(self):
        with patch("tokzip.clipboard.platform.system", return_value="Linux"), \
                patch("tokzip.clipboard.shutil.which", side_effect=[None, "/usr/bin/xclip"]) as which, \
                patch("tokzip.clipboard.subprocess.run") as run:
            self.assertTrue(copy_text_to_clipboard("Привет", logging.getLogger(__name__)))
            self.assertEqual([call.args[0] for call in which.call_args_list], ["wl-copy", "xclip"])
            self.assertEqual(run.call_args.args[0][0], "/usr/bin/xclip")
            self.assertEqual(run.call_args.kwargs["input"], "Привет".encode("utf-8"))

    def test_macos_clipboard_quotes_path(self):
        with patch("tokzip.clipboard.platform.system", return_value="Darwin"), \
                patch("tokzip.clipboard.Path") as path, \
                patch("tokzip.clipboard.shutil.which", return_value="/usr/bin/osascript"), \
                patch("tokzip.clipboard.subprocess.run") as run:
            path.return_value.resolve.return_value = '/path/a"b\\c.md'
            self.assertTrue(copy_file_to_clipboard("result.md", logging.getLogger(__name__)))
            self.assertEqual(run.call_args.args[0][-1], 'set the clipboard to POSIX file "/path/a\\"b\\\\c.md"')
