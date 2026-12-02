import logging
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_compressor.config import Options, Source
from ai_compressor.logging_setup import log_directory
from ai_compressor.pathguard import read_text_file, scan_files
from ai_compressor.runner import run_job


LOGGER = logging.getLogger(__name__)


class PathGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def fixture(self, name, text="stand-in data"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_sensitive_paths_and_root_ignore_globs(self):
        sensitive = [".env", ".ENV.local", "config/server.PEM", "server.key", "cert.p12",
                     "cert.pfx", "id_rsa", "id_ed25519", "secrets.json", "credentials-prod.json",
                     ".aws/settings.ini", "secrets/config.txt"]
        ignored = ["drafts/tmp-1.md", "drafts/old/tmp-2.md", "generated/index.txt", "other/debug.log"]
        visible = ["report.txt", "drafts/final.md", "config/example.ini", "other/generated.txt"]
        for name in sensitive + ignored + visible:
            self.fixture(name)
        self.fixture(".compressignore", "# Local filters\n drafts/**/tmp-?.md \n generated/\n *.log \n")
        for include_secrets in (False, True):
            with self.subTest(include_secrets=include_secrets):
                files = {p.relative_to(self.root).as_posix()
                         for p in scan_files(self.root, include_secrets, LOGGER)}
                self.assertEqual(files, set(visible + (sensitive if include_secrets else [])))

    def test_output_refuses_direct_and_hardlink_aliases(self):
        source = self.fixture("original.txt")
        alias = self.fixture("alias.txt")
        original_stat = Path.stat

        def aliased_stat(path, *args, **kwargs):
            return original_stat(source if path == alias else path, *args, **kwargs)

        with patch.object(Path, "stat", aliased_stat):
            for target in (source, alias):
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, "overwrite a source"):
                    run_job(Source(path=source), Options(output=str(target)), LOGGER)
        self.assertEqual(source.read_text(encoding="utf-8"), "stand-in data")

    def test_directory_output_refuses_any_input_file(self):
        source = self.fixture("data.txt")
        with self.assertRaisesRegex(ValueError, "overwrite a source"):
            run_job(Source(path=self.root), Options(output=str(source)), LOGGER)
        self.assertEqual(source.read_text(encoding="utf-8"), "stand-in data")

    def test_directory_scan_does_not_follow_symlinks(self):
        self.fixture(".env", "private fixture")
        alias = self.fixture("innocent.txt")
        original_lstat = Path.lstat

        def linked_stat(path):
            if path == alias:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return original_lstat(path)

        with patch.object(Path, "lstat", linked_stat):
            self.assertEqual(list(scan_files(self.root, False, LOGGER)), [])

    def test_user_state_log_locations(self):
        with patch("ai_compressor.logging_setup.sys.platform", "win32"), \
                patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(log_directory(), self.root / "AI-Token-Compressor" / "logs")
        with patch("ai_compressor.logging_setup.sys.platform", "darwin"), \
                patch("ai_compressor.logging_setup.Path.home", return_value=self.root):
            self.assertEqual(log_directory(), self.root / "Library" / "Logs" / "AI-Token-Compressor")
        with patch("ai_compressor.logging_setup.sys.platform", "linux"), \
                patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)}):
            self.assertEqual(log_directory(), self.root / "ai-token-compressor" / "logs")

    def test_python_file_respects_declared_encoding(self):
        path = self.root / "sample.py"
        path.write_bytes('# coding: latin-1\nvalue = "café"\n'.encode("latin-1"))
        self.assertIn('"café"', read_text_file(path))
