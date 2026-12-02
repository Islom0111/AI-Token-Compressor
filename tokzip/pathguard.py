from __future__ import annotations

import codecs
import io
import logging
import os
import stat
import tokenize
from contextlib import contextmanager
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterable, Iterator

from .config import OUTPUT_DIRECTORY

IGNORED_DIRS = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".idea", ".vscode", "dist", "build", "bin", "obj", ".pytest_cache", ".mypy_cache",
    OUTPUT_DIRECTORY, "logs",
}
IGNORED_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock", "pipfile.lock",
}
BINARY_EXTENSIONS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".obj", ".o", ".a", ".pyc", ".pyd", ".class", ".jar",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".iso", ".msi", ".pdb", ".lnk",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".bmp", ".psd",
    ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".mp4", ".mkv", ".avi", ".mov",
    ".pdf", ".docx", ".xlsx", ".pptx", ".sqlite", ".db", ".ttf", ".otf", ".woff", ".woff2",
}

SENSITIVE_PATTERNS = (
    ".env", ".env.*", ".envrc", "*.pem", "*.key", "*.p12", "*.pfx", "*.ppk", "*.jks",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_*_sk",
    "secrets.json", "secrets.*", "credentials", "credentials*.json",
    ".netrc", "_netrc", ".npmrc", ".pypirc", ".htpasswd", ".pgpass", "kubeconfig",
)
SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", ".azure", ".docker", "secrets", "credentials"}
IGNORE_FILE = ".compressignore"


def normalize_fs_path(raw: str) -> Path:
    clean = raw.strip().strip("'\"")
    return Path(os.path.expandvars(os.path.expanduser(clean))).absolute()


def _cyr_score(s: str) -> float:
    low = sum(1 for ch in s if "а" <= ch <= "я" or ch == "ё")
    up = sum(1 for ch in s if "А" <= ch <= "Я" or ch == "Ё")
    return (low - 1.5 * up) / max(low + up, 1) if (low + up) else -1.0


def decode_bytes(raw: bytes) -> str:
    """UTF-8 / UTF-16 (по BOM) / cp1251 / cp866 — файлы русскоязычного Windows бывают любыми."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    best, best_score = None, -9.0
    for enc in ("cp1251", "cp866"):
        try:
            s = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        sc = _cyr_score(s)
        if sc > best_score:
            best, best_score = s, sc
    return best if best is not None else raw.decode("utf-8", "replace")


def is_text_file(fp: Path) -> bool:
    if fp.suffix.lower() in BINARY_EXTENSIONS:
        return False
    try:
        with open(fp, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    if head.startswith((b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf")):
        return True
    return b"\x00" not in head


def read_text_file(fp: Path) -> str:
    raw = fp.read_bytes()
    if fp.suffix.lower() in {".py", ".pyw"}:
        try:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
            return raw.decode(encoding)
        except (SyntaxError, UnicodeError, LookupError):
            pass
    return decode_bytes(raw)


@contextmanager
def open_text_stream(path: Path, *, newline: str = "\n"):
    """Decode in bounded reads, including validation after an ASCII prefix."""
    with path.open("rb") as raw:
        prefix = raw.read(65536)
        encoding = "utf-8"
        if prefix.startswith(b"\xef\xbb\xbf"):
            encoding = "utf-8-sig"
        elif prefix.startswith((b"\xff\xfe", b"\xfe\xff")):
            encoding = "utf-16"
        else:
            if path.suffix.lower() in {".py", ".pyw"}:
                try:
                    encoding, _ = tokenize.detect_encoding(io.BytesIO(prefix).readline)
                except (SyntaxError, UnicodeError, LookupError):
                    pass
            if encoding == "utf-8":
                decoder = codecs.getincrementaldecoder("utf-8")()
                sample = prefix
                try:
                    while sample:
                        decoder.decode(sample)
                        sample = raw.read(65536)
                    decoder.decode(b"", final=True)
                except UnicodeDecodeError:
                    candidates = []
                    for legacy in ("cp1251", "cp866"):
                        try:
                            candidates.append((_cyr_score((sample or prefix).decode(legacy)), legacy))
                        except UnicodeDecodeError:
                            continue
                    encoding = max(candidates, key=lambda pair: pair[0])[1]
        raw.seek(0)
        with io.TextIOWrapper(raw, encoding=encoding, errors="replace", newline=newline) as stream:
            yield stream


def _ignore_patterns(root: Path) -> list[tuple[str, bool]]:
    path = root / IGNORE_FILE
    if path.is_symlink() or not path.is_file():
        return []
    patterns = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        rule = line.strip()
        if rule and not rule.startswith("#"):
            patterns.append((rule.rstrip("/"), rule.endswith("/")))
    return patterns


def _is_ignored(path: Path, root: Path, patterns: list[tuple[str, bool]], directory: bool) -> bool:
    relative = path.relative_to(root).as_posix()
    for pattern, dir_only in patterns:
        if dir_only and not directory:
            continue
        if "/" not in pattern:
            if fnmatchcase(path.name, pattern):
                return True
        elif _match_path(relative.split("/"), pattern.lstrip("/").split("/")):
            return True
    return False


def _match_path(parts: list[str], pattern: list[str]) -> bool:
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_match_path(parts[index:], pattern[1:]) for index in range(len(parts) + 1))
    return bool(parts and fnmatchcase(parts[0], pattern[0]) and _match_path(parts[1:], pattern[1:]))


def _is_link_or_special(path: Path, directory: bool) -> bool:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return (not expected(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def scan_files(root: Path, include_secrets: bool, logger: logging.Logger,
               *, candidates: Iterable[Path] | None = None) -> Iterator[Path]:
    patterns = _ignore_patterns(root)

    def allowed(path: Path, directory: bool) -> bool:
        name = path.name.lower()
        if directory:
            if name in SENSITIVE_DIRS:
                if not include_secrets:
                    return False
            elif name in IGNORED_DIRS or name.startswith("."):
                return False
        else:
            if name in IGNORED_FILES or name == IGNORE_FILE or name.endswith((".min.js", ".min.css")):
                return False
            if not include_secrets and any(fnmatchcase(name, rule) for rule in SENSITIVE_PATTERNS):
                return False
        if _is_ignored(path, root, patterns, directory):
            return False
        try:
            return not _is_link_or_special(path, directory)
        except OSError as error:
            logger.warning("Could not inspect %s: %s", path, error)
            return False

    def walk_error(error: OSError) -> None:
        logger.warning("Could not scan directory: %s", error)

    if candidates is not None:
        for path in sorted(set(candidates)):
            parents = reversed(list(path.relative_to(root).parents)[:-1])
            if (all(allowed(root / parent, True) for parent in parents)
                    and allowed(path, False) and is_text_file(path)):
                yield path
        return

    for current, dirs, files in os.walk(root, onerror=walk_error):
        parent = Path(current)
        dirs[:] = sorted(name for name in dirs if allowed(parent / name, True))
        for name in sorted(files):
            path = parent / name
            if allowed(path, False) and is_text_file(path):
                yield path


def validate_output(path: Path, source_paths: Iterable[Path]) -> None:
    resolved = path.resolve()
    try:
        output_stat = resolved.stat()
    except FileNotFoundError:
        output_stat = None
    for source in source_paths:
        if resolved == source.resolve():
            raise ValueError(f"Output would overwrite a source file: {path}")
        if output_stat is not None:
            try:
                source_stat = source.stat()
            except FileNotFoundError:
                continue
            if os.path.samestat(output_stat, source_stat):
                raise ValueError(f"Output would overwrite a source file: {path}")


def write_output(path: Path, text: str, source_paths: Iterable[Path]) -> None:
    with output_writer(path, source_paths) as stream:
        stream.write(text)


@contextmanager
def output_writer(path: Path, source_paths: Iterable[Path]):
    """Replace the destination only after writing a complete UTF-8 result."""
    if path.is_symlink() or (path.exists() and _is_link_or_special(path, directory=False)):
        raise ValueError(f"Output must be a regular file: {path}")
    validate_output(path, source_paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                dir=path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            yield temp
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
