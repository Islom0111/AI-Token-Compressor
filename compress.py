#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LLM Compressor — сжатие текстового контекста (чаты, код, логи, JSON, целые папки)
перед отправкой в нейросеть.

    python compress.py                       # графический интерфейс
    python compress.py <файл|папка> -m max   # консольный режим

Что делает:
  1. Чистит содержимое с учётом типа (чат / код / JSON / текст).
  2. Находит повторяющиеся фрагменты и заменяет их короткими метками.
  3. Проверяет, что словарь разворачивается обратно в очищенный текст.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
import heapq
import json
import logging
import math
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

# ───────────────────────────── Базовые настройки ─────────────────────────────

APP_NAME = "LLM Compressor"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
COMPRESSED_DIR = os.path.join(SCRIPT_DIR, "compressed_files")
LOGS_DIR = os.path.join(SCRIPT_DIR, "logs")


def ensure_dirs() -> None:
    os.makedirs(COMPRESSED_DIR, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)


IGNORED_DIRS = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".idea", ".vscode", "dist", "build", "bin", "obj", ".pytest_cache", ".mypy_cache",
    "compressed_files", "logs",
}
IGNORED_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Cargo.lock", "Pipfile.lock",
}
BINARY_EXTENSIONS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".obj", ".o", ".a", ".pyc", ".pyd", ".class", ".jar",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".iso", ".msi", ".pdb", ".lnk",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".bmp", ".psd",
    ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".mp4", ".mkv", ".avi", ".mov",
    ".pdf", ".docx", ".xlsx", ".pptx", ".sqlite", ".db", ".ttf", ".otf", ".woff", ".woff2",
}


# ───────────────────────────── Режимы сжатия ─────────────────────────────

@dataclass(frozen=True)
class ModeCfg:
    label: str
    desc: str
    # очистка
    strip_comments: int   # 0 — оставить, 1 — убрать комментарии, 2 — ещё и docstring'и
    strip_markup: bool    # убрать markdown-разметку (безопасно, идентификаторы не трогаем)
    strip_emoji: bool
    blank_text: int       # сколько пустых строк подряд разрешено в тексте
    blank_code: int       # то же в коде
    reindent: bool        # ужать отступы в коде
    flatten: bool         # убрать отступы там, где они не несут смысла
    collapse_dups: bool   # свернуть подряд идущие одинаковые строки
    # словарь
    min_count: int        # минимум повторов фрагмента
    min_gain: float       # минимальная чистая выгода записи, в токенах
    min_per_use: float    # минимальная экономия на одной замене, в токенах
    max_words: int        # максимальная длина фрагмента в словах
    max_entries: int      # страховочный потолок (не рабочий лимит)
    compact_tree: bool = False
    dense_dictionary: bool = False


MODES = {
    "high": ModeCfg(
        "Бережный", "Чистка пробелов и форматирования. Комментарии и разметка остаются. "
                    "Словарь — только для явно выгодных повторов.",
        0, False, False, 1, 1, False, False, False, 3, 20.0, 2.0, 10, 500),
    "max": ModeCfg(
        "Сильный", "Плюс: комментарии в коде, markdown-разметка, свёртка одинаковых строк, "
                   "более смелый словарь.",
        1, True, False, 1, 0, True, False, True, 2, 9.0, 1.0, 12, 2500),
    "brutal": ModeCfg(
        "Brutal", "Минимум токенов: компактные деревья каталогов, повторяющиеся блоки и короткие метки. "
                  "Очистка убирает оформление, эмодзи, docstring'и и время сообщений.",
        2, True, True, 0, 0, True, True, True, 2, 2.0, 0.5, 20, 12000,
        compact_tree=True, dense_dictionary=True),
}
DEFAULT_MODE = "max"


@dataclass
class Options:
    mode: str = DEFAULT_MODE
    ctype: str = "auto"          # auto | chat | code | json | text
    use_dict: bool = True
    hint: bool = False           # короткая нейтральная пометка про словарь в шапке
    output: Optional[str] = None


@dataclass
class Source:
    path: Optional[Path] = None
    text: Optional[str] = None
    name: str = "clipboard"


@dataclass
class SourceItem:
    name: str
    ext: str
    text: str


@dataclass
class Result:
    output_path: str = ""
    text: str = ""
    orig_bytes: int = 0
    new_bytes: int = 0
    tok_before: int = 0
    tok_after: int = 0
    exact_tokens: bool = False
    dict_entries: int = 0
    dict_uses: int = 0
    files: int = 1
    types: dict = field(default_factory=dict)
    seconds: float = 0.0
    dict_fallback: bool = False

    @property
    def size_ratio(self) -> float:
        return self.orig_bytes / max(self.new_bytes, 1)

    @property
    def saved_pct(self) -> float:
        if not self.orig_bytes:
            return 0.0
        return (1 - self.new_bytes / self.orig_bytes) * 100

    @property
    def token_saved_pct(self) -> float:
        if not self.tok_before:
            return 0.0
        return (self.tok_before - self.tok_after) * 100 / self.tok_before


def fmt_change(savings: float) -> str:
    delta = round(-savings, 1)
    return f"{delta:+.1f}%" if delta else "0.0%"


ProgressFn = Optional[Callable[[float, str], None]]


# ───────────────────────────── Логирование ─────────────────────────────

class UiLogHandler(logging.Handler):
    """Складывает записи лога в очередь — GUI забирает их из главного потока."""

    def __init__(self, q: "queue.Queue"):
        super().__init__(logging.INFO)
        self.q = q
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put(("log", record.levelno, self.format(record)))
        except Exception:
            pass


def setup_logging(console: bool = True, cleanup: bool = True,
                  extra: Optional[logging.Handler] = None) -> logging.Logger:
    ensure_dirs()
    log_file = os.path.join(LOGS_DIR, f"compress_{datetime.now():%Y-%m-%d}.log")
    logger = logging.getLogger("LLM_Compressor")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.propagate = False

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(fh)

    if console:
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(logging.INFO)
        ch.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(ch)
    if extra is not None:
        logger.addHandler(extra)
    if cleanup:
        cleanup_old_logs(logger, 90)
    return logger


def cleanup_old_logs(logger: logging.Logger, max_days: int = 90) -> None:
    cutoff = time.time() - max_days * 86400
    removed = 0
    try:
        for fname in os.listdir(LOGS_DIR):
            fp = os.path.join(LOGS_DIR, fname)
            if fname.startswith("compress_") and fname.endswith(".log") and os.path.isfile(fp) \
                    and os.path.getmtime(fp) < cutoff:
                try:
                    os.remove(fp)
                    removed += 1
                except OSError as e:
                    logger.warning(f"Не удалось удалить лог {fname}: {e}")
        if removed:
            logger.info(f"[*] Ротация логов: удалено {removed} файл(ов) старше {max_days} дней.")
    except OSError as e:
        logger.warning(f"Ошибка при очистке логов: {e}")


# ───────────────────────────── Буфер обмена (файл) ─────────────────────────────

def copy_file_to_clipboard(file_path: str, logger: logging.Logger) -> bool:
    """Кладёт ФАЙЛ в буфер обмена (чтобы вставить Ctrl+V в чат / проводник)."""
    abs_path = os.path.abspath(file_path)
    system = platform.system()
    try:
        if system == "Windows":
            ps_path = abs_path.replace("'", "''")
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"Set-Clipboard -LiteralPath '{ps_path}'"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, timeout=20)
            if res.returncode == 0:
                logger.info("[+] Файл скопирован в буфер обмена — можно вставлять через Ctrl+V.")
                return True
        elif system == "Darwin":
            script = f'set the clipboard to POSIX file "{abs_path}"'
            res = subprocess.run(["osascript", "-e", script],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            if res.returncode == 0:
                logger.info("[+] Файл скопирован в буфер обмена macOS.")
                return True
        else:
            uri = Path(abs_path).as_uri().encode("utf-8")
            for tool, args in (("xclip", ["-selection", "clipboard", "-t", "text/uri-list"]),
                               ("wl-copy", ["--type", "text/uri-list"])):
                if subprocess.call(["which", tool], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
                    subprocess.run([tool] + args, input=uri, check=True, timeout=20)
                    logger.info(f"[+] Путь к файлу скопирован через {tool}.")
                    return True
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Буфер обмена не сработал: {e}")
    logger.warning(f"[-] Автокопирование файла недоступно. Результат сохранён: {abs_path}")
    return False


# ───────────────────────────── Оценка токенов ─────────────────────────────

_PIECE_RE = re.compile(r"[A-Za-z]+|[0-9]+|[А-Яа-яЁё]+|[^\W\d_]+|\S")


@lru_cache(maxsize=300_000)
def _piece_cost(p: str, dense: bool = False) -> float:
    n = len(p)
    c = p[0]
    if c.isdigit():
        return float(math.ceil(n / 3))
    if p.isascii() and c.isalpha():
        return 1.0 if n <= 7 else float(math.ceil(n / 4))
    if "\u0400" <= c <= "\u04ff":
        if dense:
            return max(1.0, n / 4.5)
        return 1.0 if n <= 2 else float(math.ceil(n / 2.8))
    if c.isalpha():
        if "\u3040" <= c <= "\u9fff" or "\uac00" <= c <= "\ud7af":
            return float(n)
        return max(1.0, float(math.ceil(n / 2.5)))
    return 1.0


def phrase_cost(s: str, dense: bool = False) -> float:
    return sum(_piece_cost(p, dense) for p in _PIECE_RE.findall(s))


def est_tokens(text: str) -> int:
    if len(text) >= 4_000_000:
        return int(sum(_piece_cost(m[0]) for m in _PIECE_RE.finditer(text)) + text.count("\n"))
    cnt = Counter(_PIECE_RE.findall(text))
    return int(sum(_piece_cost(p) * n for p, n in cnt.items()) + text.count("\n"))


_ENC = None


def count_tokens(text: str) -> tuple[int, bool]:
    """(токены, точно_ли). Использует tiktoken, если он установлен; иначе — оценка."""
    global _ENC
    if _ENC is None:
        try:
            import tiktoken  # type: ignore
            _ENC = tiktoken.get_encoding("o200k_base")
        except Exception:  # noqa: BLE001
            _ENC = False
    if _ENC:
        try:
            if len(text) >= 1_000_000 and hasattr(_ENC, "encode_to_numpy"):
                try:
                    return len(_ENC.encode_to_numpy(text, disallowed_special=())), True
                except ImportError:
                    pass
            return len(_ENC.encode_ordinary(text)), True
        except Exception:  # noqa: BLE001
            pass
    return est_tokens(text), False


# ───────────────────────────── Чтение источников ─────────────────────────────

def normalize_fs_path(raw: str) -> Path:
    clean = raw.strip().strip("'\"")
    return Path(os.path.expandvars(os.path.expanduser(clean))).resolve()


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
    with open(fp, "rb") as f:
        return decode_bytes(f.read())


def load_source(src: Source, logger: logging.Logger, progress: ProgressFn = None) -> tuple[list, str]:
    """-> (список SourceItem, базовое имя)"""
    if src.path is None:
        return [SourceItem(src.name, ".txt", src.text or "")], src.name

    target = src.path
    if not target.exists():
        raise FileNotFoundError(f"Путь не найден: {target}")

    if target.is_file():
        logger.info(f"Файл: {target}")
        return [SourceItem(target.name, target.suffix, read_text_file(target))], target.stem

    logger.info(f"[*] Папка: {target} — собираю файлы…")
    skip_dirs = {os.path.abspath(COMPRESSED_DIR), os.path.abspath(LOGS_DIR)}
    found: list[Path] = []
    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs
                         if d not in IGNORED_DIRS and not d.startswith(".")
                         and os.path.abspath(os.path.join(root, d)) not in skip_dirs)
        for name in sorted(files):
            if name in IGNORED_FILES or name.endswith((".min.js", ".min.css")):
                continue
            fp = Path(root) / name
            if is_text_file(fp):
                found.append(fp)

    items = []
    for n, fp in enumerate(found, 1):
        try:
            text = read_text_file(fp)
        except OSError as e:
            logger.warning(f"Не удалось прочитать {fp}: {e}")
            continue
        if not text.strip():
            continue
        items.append(SourceItem(fp.relative_to(target).as_posix(), fp.suffix, text))
        if progress and n % 25 == 0:
            progress(0.02 + 0.08 * n / max(len(found), 1), f"Чтение файлов: {n}/{len(found)}")
    logger.info(f"[+] Текстовых файлов собрано: {len(items)}")
    if not items:
        raise ValueError("В папке не найдено текстовых файлов.")
    return items, f"{target.name}_bundle"


# ───────────────────────────── Очистка: общие утилиты ─────────────────────────────

_ZW_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")
_HRULE_RE = re.compile(r"(?m)^[ \t]*[-=_*~]{3,}[ \t]*$")
MD_EXTS = {"", ".md", ".markdown", ".txt"}


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _ZW_RE.sub("", text)


def strip_markdown_safe(s: str) -> str:
    """Убирает **жирный**, *курсив*, _курсив_ и заголовки #, не трогая snake_case, __init__, *.py и т.п."""
    s = re.sub(r"(?<![\w*])\*\*(?=\S)(.+?)(?<=\S)\*\*(?![\w*])", r"\1", s)
    s = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])", r"\1", s)
    s = re.sub(r"(?<![\w_])_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?![\w_])", r"\1", s)
    s = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+", "", s)
    return s


def _squeeze_blank(lines: list, max_blank: int) -> list:
    out, run = [], 0
    for ln in lines:
        if ln.strip():
            run = 0
            out.append(ln)
        else:
            run += 1
            if run <= max_blank:
                out.append("")
    return out


def _collapse_dups(lines: list) -> list:
    out, i, n = [], 0, len(lines)
    while i < n:
        j = i
        while j + 1 < n and lines[j + 1] == lines[i]:
            j += 1
        run = j - i + 1
        if run >= 3 and len(lines[i].strip()) >= 6:
            out.append(f"{lines[i]} [×{run}]")
        else:
            out.extend(lines[i:j + 1])
        i = j + 1
    return out


# ───────────────────────────── Очистка: обычный текст ─────────────────────────────

_FLATTEN_TEXT_EXTS = {"", ".txt", ".md", ".markdown", ".log"}
_TREE_ROW = r"((?: {4}|│ {3})*)([├└])── ([^\n]+)"
_TREE_BLOCK_RE = re.compile(rf"(?m)(?:^{_TREE_ROW}(?:\n|$))+")
_TREE_ROW_RE = re.compile(rf"(?m)^{_TREE_ROW}$")
_TREE_HEADER = "[ДЕРЕВО: число — глубина. + есть следующий сосед. - последний. | разделяет соседей.]"
_TREE_FOOTER = "[/ДЕРЕВО]"


def _compact_tree(block: str) -> str:
    guides = [""]
    rows = [_TREE_HEADER]
    prev = None
    for match in _TREE_ROW_RE.finditer(block):
        indent, branch, name = match.groups()
        depth = len(indent) // 4
        # The ancestor branches must reproduce the original guides exactly.
        if depth >= len(guides) or guides[depth] != indent or "|" in name:
            return block.rstrip("\n")
        guides[depth + 1:] = [indent + ("│   " if branch == "├" else "    ")]
        key = (depth, branch)
        if key == prev and len(rows[-1]) + len(name) < 1024:
            rows[-1] += "|" + name
        else:
            rows.append(f"{depth}{'+' if branch == '├' else '-'} {name}")
        prev = key
    rows.append(_TREE_FOOTER)
    compact = "\n".join(rows)
    original = block.rstrip("\n")
    return compact if len(compact) < len(original) else original


def clean_text(text: str, ext: str, cfg: ModeCfg) -> str:
    if not cfg.compact_tree or ext not in _FLATTEN_TEXT_EXTS:
        return _clean_text(text, ext, cfg)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    parts, start = [], 0
    for tree in _TREE_BLOCK_RE.finditer(text):
        parts.append(_clean_text(text[start:tree.start()], ext, cfg))
        parts.append(_compact_tree(tree[0]))
        start = tree.end()
    if not parts:
        return _clean_text(text, ext, cfg)
    parts.append(_clean_text(text[start:], ext, cfg))
    return "\n".join(part for part in parts if part)


def _clean_text(text: str, ext: str, cfg: ModeCfg) -> str:
    text = _normalize(text)
    if ext in MD_EXTS:
        text = text.replace("\\_", "_")
        text = _HRULE_RE.sub("", text)
        if cfg.strip_markup:
            text = strip_markdown_safe(text)
    if cfg.strip_emoji:
        text = EMOJI_RE.sub("", text)

    flatten = cfg.flatten and ext in _FLATTEN_TEXT_EXTS
    lines = []
    for raw in text.split("\n"):
        s = raw.rstrip()
        if s:
            body = s.lstrip(" \t")
            lead = "" if flatten else s[:len(s) - len(body)].replace("\t", "  ")
            s = lead + re.sub(r"[ \t]{2,}", " ", body)
        lines.append(s)
    lines = _squeeze_blank(lines, cfg.blank_text)
    if cfg.collapse_dups:
        lines = _collapse_dups(lines)
    return "\n".join(lines).strip()


def clean_json(text: str) -> Optional[str]:
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        return None


# ───────────────────────────── Очистка: чаты ─────────────────────────────

_REACT = "👁❤👍👎🔥💋💩🦄🍓🍌🌭💯⭐🫡🙏🎉👏"
RE_MSG_HEADER = re.compile(r"^\s*>?\s*\*{0,2}(.*?)\*{0,2}\s+·\s+`?(\d{2}:\d{2})`?")
RE_MSG_HEADER_ML = re.compile(r"(?m)^[ \t]*>?[ \t]*\*{0,2}[^\n]{1,60}?\*{0,2}[ \t]+·[ \t]+`?\d{2}:\d{2}`?")
RE_DATE = re.compile(r"^###\s+(\d+\s+[а-яА-Яa-zA-Z0-9]+)")
RE_DATE_ML = re.compile(r"(?m)^###\s+\d+\s+[а-яА-Яa-zA-Z]+")
RE_REPLY = re.compile(r"^\s*>?\s*\*?↩\s*(.*?):")
# Строка-реакция: только эмодзи/счётчики, либо реакция в разметке (*…*, _…_, > …).
# Обычное сообщение, которое просто начинается с эмодзи, больше не выбрасывается.
RE_REACT_PURE = re.compile(rf"^[\s>*_]*(?:[{_REACT}]\uFE0F?[\s\d×x·,]*)+$")
RE_REACT_MARKED = re.compile(rf"^\s*(?:>\s*)?[*_]+\s*[{_REACT}]")
RE_REACT_QUOTE = re.compile(rf"^\s*>\s*[{_REACT}]")
_MEDIA_MAP = [
    (re.compile(r"\*?\[(\d+)\s+фото\]\*?"), r"$\1P"),
    (re.compile(r"\*?\[(\d+)\s+видео\]\*?"), r"$\1V"),
    (re.compile(r"\*?\[фото\]\*?"), "$P"),
    (re.compile(r"\*?\[видео\]\*?"), "$V"),
    (re.compile(r"\*?\[стикер\]\*?"), "$S"),
    (re.compile(r"\*?\[голосовое сообщение\]\*?"), "$A"),
    (re.compile(r"\*?\[документ\]\*?"), "$D"),
]
CHAT_LEGEND = "[МЕТКИ]: $P=фото $V=видео $S=стикер $A=голосовое $D=документ (число перед буквой — количество)"


def looks_like_chat(text: str) -> bool:
    head = text[:30000]
    hdr = len(RE_MSG_HEADER_ML.findall(head))
    return hdr >= 3 or (hdr >= 1 and len(RE_DATE_ML.findall(head)) >= 2)


def _is_reaction(line: str) -> bool:
    return bool(RE_REACT_PURE.match(line) or RE_REACT_MARKED.match(line) or RE_REACT_QUOTE.match(line))


def clean_chat(text: str, cfg: ModeCfg) -> str:
    text = _normalize(text).replace("\\_", "_")
    lines = text.split("\n")

    authors = Counter()
    for ln in lines:
        m = RE_MSG_HEADER.match(ln)
        if m:
            a = m.group(1).replace("*", "").strip()
            if a:
                authors[a] += 1
    user_to_id = {a: f"U{i}" for i, (a, _) in enumerate(authors.most_common())}
    id_to_user = {v: k for k, v in user_to_id.items()}

    events, cur = [], None
    for ln in lines:
        clean = ln.strip()
        if not clean or clean in ("---", ">", ">>") or _is_reaction(clean):
            continue
        d = RE_DATE.match(clean)
        if d:
            if cur:
                events.append(cur)
                cur = None
            events.append({"type": "date", "val": d.group(1)})
            continue
        h = RE_MSG_HEADER.match(clean)
        if h:
            if cur:
                events.append(cur)
            who = h.group(1).replace("*", "").strip()
            cur = {"type": "msg", "time": h.group(2), "sender": user_to_id.get(who, who),
                   "target": None, "text": []}
            continue
        r = RE_REPLY.match(clean)
        if r and cur:
            who = r.group(1).replace("*", "").strip()
            cur["target"] = user_to_id.get(who, who)
            continue
        for pat, repl in _MEDIA_MAP:
            clean = pat.sub(repl, clean)
        if cur:
            cur["text"].append(clean)
        else:  # текст до первого сообщения не теряем
            events.append({"type": "raw", "val": clean})
    if cur:
        events.append(cur)

    out, group, prev = [], [], None
    for ev in events:
        if ev["type"] == "date":
            if group:
                out.append(" // ".join(group))
                group.clear()
            out.append(f"\n#{ev['val']}")
            prev = None
            continue
        if ev["type"] == "raw":
            if group:
                out.append(" // ".join(group))
                group.clear()
            out.append(ev["val"])
            prev = None
            continue
        txt = " ".join(ev["text"]).strip()
        if not txt:
            continue
        if cfg.strip_markup:
            txt = strip_markdown_safe(txt)
        if cfg.strip_emoji:
            txt = EMOJI_RE.sub("", txt)
        txt = re.sub(r"[ \t]{2,}", " ", txt)
        if prev and prev["sender"] == ev["sender"] and prev["target"] == ev["target"]:
            group.append(txt)
        else:
            if group:
                out.append(" // ".join(group))
            tgt = f">{ev['target']}" if ev["target"] else ""
            stamp = "" if cfg.flatten else f"{ev['time']} "
            group = [f"{stamp}{ev['sender']}{tgt}: {txt}"]
            prev = ev
    if group:
        out.append(" // ".join(group))
    head = ("[УЧАСТНИКИ]: " + " ".join(f"{u}={n}" for u, n in id_to_user.items()) + "\n") if id_to_user else ""
    return head + "\n".join(out)


# ───────────────────────────── Очистка: код ─────────────────────────────

CODE_STYLES: dict = {}


def _reg(style: str, *exts: str) -> None:
    for e in exts:
        CODE_STYLES[e] = style


_reg("py", ".py", ".pyw")
_reg("hash", ".sh", ".bash", ".zsh", ".rb", ".pl", ".yml", ".yaml", ".toml", ".r", ".mk")
_reg("ps", ".ps1", ".psm1", ".psd1")
_reg("bat", ".bat", ".cmd")
_reg("c", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs",
     ".java", ".go", ".rs", ".php", ".kt", ".kts", ".swift", ".dart", ".scala", ".groovy",
     ".gradle", ".scss", ".less")
_reg("css", ".css")
_reg("sql", ".sql")
_reg("html", ".html", ".htm", ".xml", ".xaml", ".csproj")

_CHAR_LIT_EXTS = {".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".java", ".go", ".rs", ".kt", ".kts", ".swift", ".scala"}
_INDENT_SENSITIVE = {"py", "hash"}
_RE_BAT_COMMENT = re.compile(r"(?im)^[ \t]*(?:@?rem(?:[ \t][^\n]*)?|::[^\n]*)$\n?")
_style_cache: dict = {}


def _style_regex(style: str, ext: str):
    """Регулярка вида (строка)|(комментарий): строки идут первыми, поэтому // и # внутри них не трогаются."""
    key = (style, ext in _CHAR_LIT_EXTS, ext == ".cs")
    if key in _style_cache:
        return _style_cache[key]
    dq = r'"(?:\\[\s\S]|[^"\\\n])*"'
    if style == "py":
        s = (r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|' + dq + r"|'(?:\\[\s\S]|[^'\\\n])*'")
        c = r"#[^\n]*"
    elif style == "hash":
        s = dq + r"|'[^'\n]*'"
        c = r"(?<![^\s])#[^\n]*"
    elif style == "ps":
        s = (r'@"[ \t]*\n[\s\S]*?\n"@|@\'[ \t]*\n[\s\S]*?\n\'@|'
             r'"(?:`[\s\S]|""|[^"`\n])*"|\'(?:\'\'|[^\'\n])*\'')
        c = r"<#[\s\S]*?#>|(?<![^\s])#[^\n]*"
    elif style in ("c", "css"):
        if ext in _CHAR_LIT_EXTS:
            sq = (r"'(?:\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|[\s\S])|[^'\\\n])'")
        else:
            sq = r"'(?:\\[\s\S]|[^'\\\n])*'"
        parts = []
        if ext == ".cs":
            parts.append(r'@"(?:[^"]|"")*"')
        parts += [r'"""[\s\S]*?"""', dq, sq, r"`(?:\\[\s\S]|[^`\\])*`"]
        s = "|".join(parts)
        c = r"/\*[\s\S]*?\*/" if style == "css" else r"/\*[\s\S]*?\*/|(?<!:)//[^\n]*"
    elif style == "sql":
        s = r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\""
        c = r"--[^\n]*|/\*[\s\S]*?\*/"
    elif style == "html":
        s = r"(?!)"
        c = r"<!--[\s\S]*?-->"
    else:
        return None
    rx = re.compile(f"({s})|({c})")
    _style_cache[key] = rx
    return rx


def _strip_py_docstrings(code: str) -> str:
    """Убирает docstring'и, но только если после них в блоке остаётся код (иначе будет SyntaxError)."""
    rx = re.compile(r"(?m)^([ \t]*)(?:[rRuUbB]{0,2})(\"\"\"|''')(?:(?!\2)[\s\S])*\2[ \t]*\n"
                    r"(?=(?:[ \t]*\n)*\1[^\s])")

    def repl(m):
        i = m.start() - 1
        while i >= 0 and code[i].isspace():
            i -= 1
        if i < 0 or code[i] == ":":
            return ""
        return m.group(0)

    return rx.sub(repl, code)


def strip_comments(code: str, style: str, ext: str, docstrings: bool) -> str:
    if style == "bat":
        return _RE_BAT_COMMENT.sub("", code)
    rx = _style_regex(style, ext)
    if rx is None:
        return code

    def repl(m):
        if m.group(2) is None:
            return m.group(1)
        return " " if m.group(2).startswith(("/*", "<#", "<!--")) else ""

    code = rx.sub(repl, code)
    if docstrings and style == "py":
        code = _strip_py_docstrings(code)
    return code


def _protected_lines(code: str, style: str, ext: str) -> set:
    """Номера строк внутри многострочных строковых литералов — их содержимое трогать нельзя."""
    rx = _style_regex(style, ext) if style else None
    prot: set = set()
    if rx is None:
        return prot
    line_no, last = 0, 0
    for m in rx.finditer(code):
        s = m.group(1)
        if not s or "\n" not in s:
            continue
        line_no += code.count("\n", last, m.start())
        last = m.start()
        prot.update(range(line_no + 1, line_no + 1 + s.count("\n")))
    return prot


def _indent_unit(lines: list, prot: set, style: str):
    """Шаг отступа файла: число (gcd), 'tab' для табов или 0, если отступов нет."""
    openers = tuple("([{,\\+-*/%&|=") if style == "py" else tuple("([,\\+-*/%&|=")
    g, prev_cont = 0, False
    for i, ln in enumerate(lines):
        if i in prot or not ln.strip():
            continue
        s = ln.rstrip()
        lead = len(s) - len(s.lstrip(" "))
        if s[lead:lead + 1] == "\t":
            return "tab"
        if lead and not prev_cont:
            g = math.gcd(g, lead)
        prev_cont = s[-1] in openers
    return g


def clean_code(code: str, ext: str, cfg: ModeCfg) -> str:
    code = _normalize(code)
    style = CODE_STYLES.get(ext)
    if style and cfg.strip_comments:
        code = strip_comments(code, style, ext, cfg.strip_comments >= 2)

    lines = code.split("\n")
    prot = _protected_lines(code, style, ext) if style else set()
    unit = 0
    if cfg.reindent and style and style != "html":
        unit = _indent_unit(lines, prot, style)
    flatten = cfg.flatten and style and style not in _INDENT_SENSITIVE and style != "bat"

    out, blank = [], 0
    for i, ln in enumerate(lines):
        if i in prot:
            out.append(ln)
            blank = 0
            continue
        s = ln.rstrip()
        if not s.strip():
            blank += 1
            if blank <= cfg.blank_code:
                out.append("")
            continue
        blank = 0
        body = s.lstrip(" \t")
        lead = s[:len(s) - len(body)]
        if flatten:
            s = body
        elif lead and unit:
            if unit == "tab":
                if "  " not in lead and " " not in lead:
                    s = " " * len(lead) + body
            elif "\t" not in lead and unit > 1:
                s = " " * (len(lead) // unit) + body
        out.append(s)
    return "\n".join(out).strip("\n")


# ───────────────────────────── Определение типа ─────────────────────────────

def detect_file_type(content: str, ext: str) -> str:
    ext = ext.lower()
    if ext == ".json":
        return "json"
    if ext in CODE_STYLES:
        return "code"
    if looks_like_chat(content):
        return "chat"
    return "text"


def process_item(item: SourceItem, forced: str, cfg: ModeCfg) -> tuple[str, str]:
    ext = item.ext.lower()
    ctype = forced if forced != "auto" else detect_file_type(item.text, ext)
    if ctype == "chat":
        return clean_chat(item.text, cfg), "chat"
    if ctype == "code":
        return clean_code(item.text, ext, cfg), "code"
    if ctype == "json":
        res = clean_json(item.text)
        return (res if res is not None else clean_text(item.text, ext, cfg)), "json"
    return clean_text(item.text, ext, cfg), "text"


# ───────────────────────────── Словарь повторов ─────────────────────────────
#
# Любой повторяющийся фрагмент (слово, фраза, путь, ссылка, цепочка вызовов) заменяется
# короткой меткой. Фразы ищутся по словам и проверяются на пересечения.

_WORD_RE = re.compile(r"\w+")
_MARKERS = ["§", "¤", "¦", "‡", "¶", "†", "‰", "¬"]
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"
MAX_GAP = 8          # максимум символов-разделителей между словами внутри одного фрагмента
_SEL_TAG_COST = 2.5  # прикидка стоимости метки на этапе отбора


def to_b36(n: int) -> str:
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(_B36[r])
    return "".join(reversed(out))


def tag_tokens(rank: int) -> float:
    return 2.5 if rank < 36 else (3.0 if rank < 1296 else 4.0)


def pick_marker(text: str) -> str:
    for m in _MARKERS:
        if m not in text:
            return m
    for cp in range(0xE000, 0xF8FF):
        if chr(cp) not in text:
            return chr(cp)
    return ""


def expand_dictionary(body: str, entries: list, marker: str) -> str:
    table = {tag: phrase for tag, phrase in entries}
    rx = re.compile(re.escape(marker) + r"([0-9a-z]+)")
    return rx.sub(lambda m: table[m.group(1)], body)


def build_dictionary(text: str, cfg: ModeCfg, progress: ProgressFn = None):
    """-> (новый_текст, [(тег, фраза)], маркер). Если выгодных повторов нет — текст без изменений."""
    def prog(p: float, msg: str) -> None:
        if progress:
            progress(p, msg)

    starts: list = []
    ends: list = []
    for m in _WORD_RE.finditer(text):
        starts.append(m.start())
        ends.append(m.end())
    W = len(starts)
    if W < 12:
        return text, [], ""
    marker = pick_marker(text)
    if not marker:
        return text, [], ""

    # Какие соседние слова можно объединять во фрагмент: короткий разделитель и без перевода строки.
    link = bytearray(W)
    find = text.find
    full_lines: dict = {}
    line_start = 0
    for i in range(W - 1):
        a, b = ends[i], starts[i + 1]
        if b - a <= MAX_GAP and find("\n", a, b) == -1:
            link[i] = 1
        elif cfg.dense_dictionary and find("\n", a, b) != -1:
            if i + 1 - line_start > cfg.max_words:
                phrase = text[starts[line_start]:a]
                full_lines.setdefault(phrase, []).append(line_start)
            line_start = i + 1
    if cfg.dense_dictionary and W - line_start > cfg.max_words:
        phrase = text[starts[line_start]:ends[-1]]
        full_lines.setdefault(phrase, []).append(line_start)
    reach = list(range(W))
    for i in range(W - 2, -1, -1):
        if link[i]:
            reach[i] = reach[i + 1]

    TAG = 2.0 if cfg.dense_dictionary else _SEL_TAG_COST

    def gain(count: int, cost: float, tag: float = TAG) -> float:
        return count * (cost - tag) - (cost + tag + 2)

    def coarse(key: str, count: int):
        cost = (len(_ENC.encode_ordinary(" " + key)) if cfg.dense_dictionary and _ENC
                else phrase_cost(key, cfg.dense_dictionary))
        if cost - TAG < cfg.min_per_use:
            return None
        if gain(count, cost) < cfg.min_gain:
            return None
        return cost

    cand_pos: dict = {}
    cand_cost: dict = {}
    cand_n: dict = {}
    for key, positions in full_lines.items():
        if len(positions) >= cfg.min_count and (cost := coarse(key, len(positions))) is not None:
            cand_pos[key] = positions
            cand_cost[key] = cost
            first = positions[0]
            cand_n[key] = bisect_left(starts, starts[first] + len(key), lo=first) - first
    del full_lines

    # уровень 1 — отдельные слова
    prog(0.05, "Словарь: слова…")
    keys1 = [text[s:e] for s, e in zip(starts, ends)]
    cnt1 = Counter(keys1)
    freq_prev = bytearray(W)
    active: list = []
    ok1: dict = {}
    for k, c in cnt1.items():
        if c >= cfg.min_count:
            cost = coarse(k, c)
            if cost is not None:
                ok1[k] = cost
    for i, k in enumerate(keys1):
        if cnt1[k] >= cfg.min_count:
            freq_prev[i] = 1
            active.append(i)
            if k in ok1:
                cand_pos.setdefault(k, []).append(i)
    for k, cost in ok1.items():
        cand_cost[k] = cost
        cand_n[k] = 1
    del keys1, cnt1

    # уровни 2..max_words — фразы
    for n in range(2, cfg.max_words + 1):
        if not active:
            break
        prog(0.05 + 0.40 * n / cfg.max_words, f"Словарь: фразы из {n} слов…")
        idx: list = []
        keys: list = []
        for i in active:
            j = i + n - 1
            if j < W and reach[i] >= j and freq_prev[i + 1]:
                idx.append(i)
                keys.append(text[starts[i]:ends[j]])
        if not keys:
            break
        cnt = Counter(keys)
        good = {k for k, c in cnt.items() if c >= cfg.min_count}
        if not good:
            break
        ok: dict = {}
        for k in good:
            cost = coarse(k, cnt[k])
            if cost is not None:
                ok[k] = cost
        freq_cur = bytearray(W)
        new_active: list = []
        for i, k in zip(idx, keys):
            if k in good:
                freq_cur[i] = 1
                new_active.append(i)
                if k in ok:
                    cand_pos.setdefault(k, []).append(i)
        for k, cost in ok.items():
            cand_cost[k] = cost
            cand_n[k] = n
        freq_prev, active = freq_cur, new_active
        del idx, keys, cnt, good, ok

    if not cand_pos:
        return text, [], ""

    # жадный отбор по выгоде с учётом пересечений (ленивая куча)
    prog(0.55, f"Словарь: отбор из {len(cand_pos):,} кандидатов…".replace(",", " "))
    heap = [(-gain(len(p), cand_cost[k]), k) for k, p in cand_pos.items()]
    heapq.heapify(heap)
    occupied = bytearray(W)
    chosen: dict = {}
    while heap and len(chosen) < cfg.max_entries:
        _, k = heapq.heappop(heap)
        n, cost = cand_n[k], cand_cost[k]
        free: list = []
        nxt = 0
        for i in cand_pos[k]:
            if i < nxt or occupied.find(1, i, i + n) != -1:
                continue
            free.append(i)
            nxt = i + n
        if len(free) < cfg.min_count:
            continue
        g = gain(len(free), cost)
        if g < cfg.min_gain:
            continue
        if heap and g < -heap[0][0] - 1e-9:
            heapq.heappush(heap, (-g, k))
            continue
        for i in free:
            occupied[i:i + n] = b"\x01" * n
        chosen[k] = (free, n)

    # присваиваем метки: самым частым — самые короткие; убираем то, что не окупилось с реальной ценой метки
    items = sorted(chosen.items(), key=lambda kv: (-len(kv[1][0]), kv[0]))
    def final_tag_cost(rank: int) -> float:
        if cfg.dense_dictionary:
            # Decimal ids up to three digits fit one numeral token in o200k_base.
            return 2.0 if rank < 1000 else 3.0
        return tag_tokens(rank)

    for _ in range(3):
        kept = [(k, v) for r, (k, v) in enumerate(items)
                if gain(len(v[0]), cand_cost[k], final_tag_cost(r)) >= 1.0]
        if len(kept) == len(items):
            break
        items = kept
    if not items:
        return text, [], ""

    prog(0.75, "Словарь: подстановка…")
    entries: list = []
    repl: list = []
    for rank, (k, (pos, n)) in enumerate(items):
        tag = str(rank) if cfg.dense_dictionary else to_b36(rank)
        entries.append((tag, k))
        t = marker + tag
        for i in pos:
            repl.append((starts[i], ends[i + n - 1], t))
    repl.sort()
    out, last = [], 0
    for a, b, t in repl:
        out.append(text[last:a])
        out.append(t)
        last = b
    out.append(text[last:])
    return "".join(out), entries, marker


def apply_dictionary(text: str, cfg: ModeCfg, logger: logging.Logger, progress: ProgressFn = None):
    """Строит словарь и ПРОВЕРЯЕТ обратимость. -> (body, entries, marker, uses, fallback)"""
    body, entries, marker = build_dictionary(text, cfg, progress)
    if not entries:
        return text, [], "", 0, False
    try:
        ok = expand_dictionary(body, entries, marker) == text
    except Exception as e:  # noqa: BLE001
        logger.error(f"[!] Ошибка проверки словаря: {e}")
        ok = False
    if not ok:
        logger.error("[!] Проверка обратимости словаря не прошла — словарь отключён для этого запуска.")
        return text, [], "", 0, True
    uses = sum(1 for _ in re.finditer(re.escape(marker) + r"[0-9a-z]+", body))
    return body, entries, marker, uses, False


# ───────────────────────────── Сборка и запуск ─────────────────────────────

def repeated_block(text: str) -> tuple[str, int]:
    """Match exact adjacent copies of a line-delimited document."""
    size = len(text)
    if size < 4096 or not text.endswith("\n"):
        return text, 1
    divisors = {1}
    for factor in range(2, math.isqrt(size) + 1):
        if size % factor == 0:
            divisors.update((factor, size // factor))
    for width in sorted(divisors):
        if text[width - 1] != "\n" or not text.startswith(text[:min(width, 1024)], width):
            continue
        block = text[:width]
        repeats = size // width
        # Compare large batches without materializing another full copy of the input.
        batch = min(repeats, max(1, 1_048_576 // width))
        chunks, rest = divmod(repeats, batch)
        pattern = block * batch
        if all(text.startswith(pattern, n * len(pattern)) for n in range(chunks)) \
                and text.endswith(block * rest):
            return block, repeats
    return text, 1


def assemble(body: str, entries: list, marker: str, chat_used: bool, hint: bool) -> str:
    parts: list = []
    if chat_used:
        media_tag = re.compile(r"(?<![\w$])\$\d*[PVSAD](?!\w)")
        if media_tag.search(body) or any(media_tag.search(phrase) for _, phrase in entries):
            parts.append(CHAT_LEGEND)
    if entries:
        if hint:
            parts.append(f"Повторяющиеся фрагменты заменены метками вида {marker}{entries[0][0]}. "
                         "Расшифровка — в словаре.")
        parts.append("[СЛОВАРЬ]")
        parts.extend(f"{marker}{tag}={phrase}" for tag, phrase in entries)
        parts.append("[ТЕКСТ]")
    parts.append(body)
    return "\n".join(parts)


def run_job(src: Source, opts: Options, logger: logging.Logger, progress: ProgressFn = None) -> Result:
    t0 = time.perf_counter()
    cfg = MODES[opts.mode]

    def prog(p: float, msg: str) -> None:
        if progress:
            progress(min(max(p, 0.0), 1.0), msg)

    prog(0.02, "Чтение источника…")
    items, base = load_source(src, logger, progress)
    orig_text = "\n".join(it.text for it in items)
    orig_bytes = len(orig_text.encode("utf-8"))
    logger.info(f"Размер оригинала: {orig_bytes / 1024:.1f} КБ, файлов: {len(items)}")

    prog(0.12, "Очистка…")
    parts, types = [], Counter()
    seen_blocks: dict[str, str] = {}
    for n, it in enumerate(items, 1):
        repeats = 1
        if cfg.dense_dictionary:
            block, repeats = repeated_block(it.text)
            if repeats > 1:
                it = SourceItem(it.name, it.ext, block)
        cleaned, ctype = process_item(it, opts.ctype, cfg)
        if cfg.dense_dictionary and len(items) > 1 and cleaned:
            first = seen_blocks.setdefault(cleaned, it.name)
            reference = f"[КОПИЯ БЛОКА ФАЙЛА {first!r} ×{repeats}]"
            if first != it.name and len(reference) < len(cleaned):
                cleaned, repeats = reference, 1
        if repeats > 1:
            cleaned = f"[ПОВТОР БЛОКА ×{repeats}]\n{cleaned}\n[/ПОВТОР БЛОКА]"
            logger.info(f"Повтор блока ×{repeats}: {it.name}")
        types[ctype] += 1
        parts.append(cleaned if len(items) == 1 else f"=== [FILE: {it.name}] ===\n{cleaned}")
        if len(items) > 1 and n % 20 == 0:
            prog(0.12 + 0.10 * n / len(items), f"Очистка: {n}/{len(items)}")
    cleaned_all = "\n".join(parts)
    del parts, seen_blocks
    logger.info("Тип: " + ", ".join(f"{k}×{v}" for k, v in types.items()) + f" | режим: {cfg.label}")

    prog(0.23, "Токены исходника…")
    tok_before, exact_before = count_tokens(orig_text)
    entries, marker, uses, fallback = [], "", 0, False
    body = cleaned_all
    if opts.use_dict:
        prog(0.25, "Поиск повторов…")
        sub = (lambda p, m: prog(0.25 + 0.65 * p, m)) if progress else None
        body, entries, marker, uses, fallback = apply_dictionary(cleaned_all, cfg, logger, sub)
    chat_used = "chat" in types
    final = assemble(body, entries, marker, chat_used, opts.hint)
    prog(0.90, "Подсчёт токенов…")
    tok_after, exact_after = count_tokens(final)
    if cfg.dense_dictionary and entries:
        plain = assemble(cleaned_all, [], "", chat_used, False)
        plain_tokens, exact_plain = count_tokens(plain)
        dict_score, plain_score = tok_after, plain_tokens
        if exact_after != exact_plain:
            dict_score, plain_score = est_tokens(final), est_tokens(plain)
        if dict_score >= plain_score:
            final, tok_after, exact_after = plain, plain_tokens, exact_plain
            entries, uses = [], 0
            logger.info("Словарь опущен: с учётом заголовка он не экономит токены.")
    if entries:
        logger.info(f"[+] Словарь: {len(entries)} записей, {uses} замен")
    elif opts.use_dict and not fallback and body == cleaned_all:
        logger.info("[*] Выгодных повторов для словаря не найдено")
    if exact_before != exact_after:
        tok_before = est_tokens(orig_text) if exact_before else tok_before
        tok_after = est_tokens(final) if exact_after else tok_after

    prog(0.98, "Сохранение…")
    ensure_dirs()
    ext0 = Path(items[0].name).suffix.lower() if len(items) == 1 else ""
    out_ext = ext0 if ext0 in (".txt", ".md", ".markdown") else ".txt"
    if opts.output:
        out_path = normalize_fs_path(opts.output)
        if out_path.is_dir():
            out_path = out_path / f"{base}_compressed-{opts.mode}{out_ext}"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        output_file = str(out_path)
    else:
        output_file = os.path.join(COMPRESSED_DIR, f"{base}_compressed-{opts.mode}{out_ext}")
    if src.path is not None and src.path.resolve() == Path(output_file).resolve():
        raise ValueError("Путь результата совпадает с исходным файлом.")
    with open(output_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(final)

    res = Result(
        output_path=output_file, text=final, orig_bytes=orig_bytes,
        new_bytes=len(final.encode("utf-8")), tok_before=tok_before, tok_after=tok_after,
        exact_tokens=exact_before and exact_after, dict_entries=len(entries), dict_uses=uses, files=len(items),
        types=dict(types), seconds=time.perf_counter() - t0, dict_fallback=fallback,
    )
    logger.info("-" * 40)
    logger.info(f"Сохранено: {output_file}")
    logger.info(f"Размер:  {res.orig_bytes / 1024:.1f} → {res.new_bytes / 1024:.1f} КБ "
                f"({fmt_change(res.saved_pct)})")
    logger.info(f"Токены:  {tok_before:,} → {tok_after:,} ({fmt_change(res.token_saved_pct)}, "
                f"{'o200k_base' if res.exact_tokens else 'оценка'})".replace(",", " "))
    logger.info(f"Время:   {res.seconds:.1f} с")
    logger.info("-" * 40)
    prog(1.0, "Готово")
    return res


# ───────────────────────────── Графический интерфейс ─────────────────────────────

class P:  # Obsidian Graphite
    BG = "#141519"
    SURFACE = "#1b1c22"
    SURFACE2 = "#242630"
    HOVER = "#30323e"
    BORDER = "#333541"
    TEXT = "#e5e7eb"
    MUTED = "#a6aab4"
    DIM = "#777b88"
    ACCENT = "#a9b0e5"
    ACCENT_H = "#c2c5ef"
    ACCENT_D = "#30334b"
    ON_ACCENT = "#141519"
    WARN = "#d1b168"
    ERR = "#df9292"
    PREVIEW = "#111216"


UI_SCALE = 1.0


def px(v: float) -> int:
    return int(round(v * UI_SCALE))


def fmt_size(n: float) -> str:
    if n < 1024:
        return f"{int(n)} Б"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} КБ"
    return f"{n / 1024 ** 2:.2f} МБ"


def fmt_tokens(n: int) -> str:
    if n >= 10_000:
        return f"≈ {n / 1000:.0f} тыс. ток."
    return f"≈ {n:,} ток.".replace(",", " ")


def run_gui(initial: Optional[str] = None) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont

    global UI_SCALE
    if platform.system() == "Windows":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass

    dnd = None
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD  # type: ignore
        root = TkinterDnD.Tk()
        dnd = DND_FILES
    except Exception:  # noqa: BLE001
        root = tk.Tk()

    UI_SCALE = max(1.0, min(2.5, root.winfo_fpixels("1i") / 96.0))
    root.title(APP_NAME)
    root.configure(bg=P.BG)
    root.geometry(f"{px(1120)}x{px(790)}")
    root.minsize(px(980), px(700))

    fams = set(tkfont.families(root))

    def pick(cands, default):
        return next((c for c in cands if c in fams), default)

    UI = pick(["Segoe UI", "SF Pro Text", "Inter", "Helvetica Neue", "Ubuntu", "DejaVu Sans"], "TkDefaultFont")
    MONO = pick(["Cascadia Mono", "Consolas", "JetBrains Mono", "Menlo", "DejaVu Sans Mono"], "TkFixedFont")
    F = lambda size, bold=False: (UI, size, "bold" if bold else "normal")  # noqa: E731

    # ── стили ttk ──
    st = ttk.Style(root)
    st.theme_use("clam")
    st.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
        "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})], "sticky": "ns"})])
    st.configure("Slim.Vertical.TScrollbar", background=P.SURFACE2, troughcolor=P.PREVIEW,
                 bordercolor=P.PREVIEW, lightcolor=P.SURFACE2, darkcolor=P.SURFACE2, width=px(10))
    st.map("Slim.Vertical.TScrollbar", background=[("active", P.HOVER), ("pressed", P.DIM)])
    st.configure("Accent.Horizontal.TProgressbar", troughcolor=P.SURFACE2, background=P.ACCENT,
                 bordercolor=P.SURFACE, lightcolor=P.ACCENT, darkcolor=P.ACCENT, thickness=px(6))

    # ── виджеты ──
    class Card(tk.Frame):
        def __init__(self, parent, title=None):
            super().__init__(parent, bg=P.BORDER, padx=1, pady=1)
            self.body = tk.Frame(self, bg=P.SURFACE)
            self.body.pack(fill="both", expand=True)
            if title:
                tk.Label(self.body, text=title.upper(), font=F(8, True), fg=P.MUTED, bg=P.SURFACE
                         ).pack(anchor="w", padx=px(14), pady=(px(11), px(5)))

    class Btn(tk.Label):
        KINDS = {"primary": (P.ACCENT, P.ACCENT_H, P.ON_ACCENT), "ghost": (P.SURFACE2, P.HOVER, P.TEXT)}

        def __init__(self, parent, text, command, kind="ghost", font=None, pady=7, padx=14):
            self.bg, self.hv, self.fg = self.KINDS[kind]
            super().__init__(parent, text=text, bg=self.bg, fg=self.fg, font=font or F(9),
                             padx=px(padx), pady=px(pady), cursor="hand2")
            self.cmd, self.enabled, self.kind = command, True, kind
            self.bind("<Enter>", lambda e: self.enabled and self.config(bg=self.hv))
            self.bind("<Leave>", lambda e: self.config(bg=self.bg if self.enabled else P.SURFACE2))
            self.bind("<Button-1>", lambda e: self.enabled and self.cmd())

        def set_enabled(self, on: bool, text: Optional[str] = None):
            self.enabled = on
            if text:
                self.config(text=text)
            if on:
                self.config(bg=self.bg, fg=self.fg, cursor="hand2")
            else:
                self.config(bg=P.SURFACE2, fg=P.DIM, cursor="arrow")

    class Segmented(tk.Frame):
        def __init__(self, parent, options, var):
            super().__init__(parent, bg=P.SURFACE2)
            self.var, self.labels = var, {}
            for c, (val, text) in enumerate(options):
                self.columnconfigure(c, weight=1, uniform="seg")
                lb = tk.Label(self, text=text, font=F(9), bg=P.SURFACE2, fg=P.MUTED,
                              padx=px(6), pady=px(6), cursor="hand2")
                lb.grid(row=0, column=c, sticky="nsew", padx=px(2), pady=px(2))
                lb.bind("<Button-1>", lambda e, v=val: var.set(v))
                lb.bind("<Enter>", lambda e, v=val: v != var.get() and self.labels[v].config(bg=P.HOVER))
                lb.bind("<Leave>", lambda e: self.refresh())
                self.labels[val] = lb
            var.trace_add("write", lambda *a: self.refresh())
            self.refresh()

        def refresh(self):
            for v, lb in self.labels.items():
                on = v == self.var.get()
                lb.config(bg=P.ACCENT_D if on else P.SURFACE2, fg=P.ACCENT if on else P.MUTED,
                          font=F(9, on))

    class Switch(tk.Canvas):
        def __init__(self, parent, var):
            w, h = px(38), px(22)
            super().__init__(parent, width=w, height=h, bg=P.SURFACE, highlightthickness=0, cursor="hand2")
            self.var, self.w, self.h = var, w, h
            self.bind("<Button-1>", lambda e: var.set(not var.get()))
            var.trace_add("write", lambda *a: self.draw())
            self.draw()

        def draw(self):
            self.delete("all")
            on = self.var.get()
            col = P.ACCENT if on else P.BORDER
            w, h = self.w - 2, self.h - 2
            self.create_oval(1, 1, 1 + h, 1 + h, fill=col, outline="")
            self.create_oval(w - h + 1, 1, w + 1, 1 + h, fill=col, outline="")
            self.create_rectangle(1 + h / 2, 1, w + 1 - h / 2, 1 + h, fill=col, outline="")
            r = h / 2 - px(3)
            cx = (w + 1 - h / 2) if on else (1 + h / 2)
            cy = 1 + h / 2
            self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=P.ON_ACCENT if on else P.MUTED, outline="")

    def toggle_row(parent, text, sub, var):
        row = tk.Frame(parent, bg=P.SURFACE)
        row.pack(fill="x", padx=px(14), pady=px(4))
        col = tk.Frame(row, bg=P.SURFACE)
        col.pack(side="left", fill="x", expand=True)
        a = tk.Label(col, text=text, font=F(10), fg=P.TEXT, bg=P.SURFACE, anchor="w", cursor="hand2")
        a.pack(anchor="w")
        b = tk.Label(col, text=sub, font=F(8), fg=P.MUTED, bg=P.SURFACE, anchor="w", cursor="hand2")
        b.pack(anchor="w")
        for w in (a, b):
            w.bind("<Button-1>", lambda e: var.set(not var.get()))
        Switch(row, var).pack(side="right")

    class Tile(tk.Frame):
        def __init__(self, parent, caption):
            super().__init__(parent, bg=P.BORDER, padx=1, pady=1)
            inner = tk.Frame(self, bg=P.SURFACE)
            inner.pack(fill="both", expand=True)
            tk.Label(inner, text=caption, font=F(8, True), fg=P.MUTED, bg=P.SURFACE
                     ).pack(anchor="w", padx=px(12), pady=(px(9), 0))
            self.val = tk.Label(inner, text="—", font=F(16, True), fg=P.TEXT, bg=P.SURFACE)
            self.val.pack(anchor="w", padx=px(12))
            self.sub = tk.Label(inner, text=" ", font=F(8), fg=P.MUTED, bg=P.SURFACE)
            self.sub.pack(anchor="w", padx=px(12), pady=(0, px(9)))

        def set(self, val, sub, accent=False):
            self.val.config(text=val, fg=P.ACCENT if accent else P.TEXT)
            self.sub.config(text=sub)

    # ── состояние ──
    q: "queue.Queue" = queue.Queue()
    logger = setup_logging(console=False, cleanup=True, extra=UiLogHandler(q))
    mode_v = tk.StringVar(value=DEFAULT_MODE)
    type_v = tk.StringVar(value="auto")
    dict_v = tk.BooleanVar(value=True)
    hint_v = tk.BooleanVar(value=False)
    clip_v = tk.BooleanVar(value=True)
    path_v = tk.StringVar(value=initial or "")
    state = {"busy": False, "result": None, "inline": None, "view": "result"}

    # ── шапка ──
    top = tk.Frame(root, bg=P.BG)
    top.pack(fill="x", padx=px(18), pady=(px(14), px(8)))
    logo = tk.Canvas(top, width=px(32), height=px(32), bg=P.BG, highlightthickness=0)
    logo.pack(side="left")
    logo.create_polygon(px(4), px(4), px(28), px(4), px(28), px(28), px(4), px(28), smooth=False,
                        fill=P.ACCENT_D, outline=P.ACCENT)
    for i, wd in enumerate((18, 13, 8)):
        y = px(10 + i * 6)
        logo.create_line(px(16 - wd / 2), y, px(16 + wd / 2), y, fill=P.ACCENT, width=px(2))
    tb = tk.Frame(top, bg=P.BG)
    tb.pack(side="left", padx=px(10))
    tk.Label(tb, text=APP_NAME, font=F(14, True), fg=P.TEXT, bg=P.BG).pack(anchor="w")
    tk.Label(tb, text="Сжатие контекста для нейросетей", font=F(9), fg=P.MUTED, bg=P.BG).pack(anchor="w")

    main = tk.Frame(root, bg=P.BG)
    main.pack(fill="both", expand=True, padx=px(18), pady=(0, px(16)))
    main.columnconfigure(0, minsize=px(370))
    main.columnconfigure(1, weight=1)
    main.rowconfigure(0, weight=1)
    left = tk.Frame(main, bg=P.BG)
    left.grid(row=0, column=0, sticky="nsew", padx=(0, px(14)))
    right = tk.Frame(main, bg=P.BG)
    right.grid(row=0, column=1, sticky="nsew")

    # ── источник ──
    src_card = Card(left, "Источник")
    src_card.pack(fill="x")
    zone = tk.Canvas(src_card.body, height=px(76), bg=P.SURFACE, highlightthickness=0, cursor="hand2")
    zone.pack(fill="x", padx=px(14))
    zone_txt = {"t": "Перетащите файл или папку", "s": "или выберите кнопками ниже" if dnd else "выберите файл или папку кнопками ниже",
                "ok": False}

    def draw_zone(_e=None):
        zone.delete("all")
        w, h, r, m = zone.winfo_width(), zone.winfo_height(), px(10), px(2)
        pts = [m + r, m, w - m - r, m, w - m, m, w - m, m + r, w - m, h - m - r, w - m, h - m, w - m - r, h - m,
               m + r, h - m, m, h - m, m, h - m - r, m, m + r, m, m]
        col = P.ACCENT if zone_txt["ok"] else P.DIM
        zone.create_polygon(pts, smooth=True, fill=P.SURFACE2 if zone_txt["ok"] else "", outline=col, dash=(5, 4))
        zone.create_text(w / 2, h / 2 - px(9), text=zone_txt["t"], fill=P.TEXT, font=F(10, True), width=w - px(24))
        zone.create_text(w / 2, h / 2 + px(13), text=zone_txt["s"], fill=P.MUTED, font=F(8), width=w - px(24))

    zone.bind("<Configure>", draw_zone)

    def set_zone(title, sub, ok):
        zone_txt.update(t=title, s=sub, ok=ok)
        draw_zone()

    entry_wrap = tk.Frame(src_card.body, bg=P.BORDER, padx=1, pady=1)
    entry_wrap.pack(fill="x", padx=px(14), pady=(px(10), px(8)))
    entry = tk.Entry(entry_wrap, textvariable=path_v, font=F(9), bg=P.SURFACE2, fg=P.TEXT, relief="flat",
                     insertbackground=P.TEXT, highlightthickness=0, selectbackground=P.ACCENT_D)
    entry.pack(fill="x", ipady=px(6), padx=px(2))
    brow = tk.Frame(src_card.body, bg=P.SURFACE)
    brow.pack(fill="x", padx=px(14), pady=(0, px(14)))

    def update_source_info(*_):
        if state["inline"] is not None:
            set_zone("Текст из буфера обмена", f"{len(state['inline']):,} символов".replace(",", " "), True)
            return
        p = path_v.get().strip()
        if not p:
            set_zone("Перетащите файл или папку", "или выберите кнопками ниже" if dnd else
                     "выберите файл или папку кнопками ниже", False)
            return
        fp = normalize_fs_path(p)
        if fp.is_file():
            set_zone(fp.name, f"Файл · {fmt_size(fp.stat().st_size)}", True)
        elif fp.is_dir():
            set_zone(fp.name or str(fp), "Папка · все текстовые файлы внутри", True)
        else:
            set_zone("Путь не найден", p, False)

    def set_path(p):
        state["inline"] = None
        path_v.set(p)
        update_source_info()

    def pick_file():
        p = filedialog.askopenfilename(title="Выберите файл")
        if p:
            set_path(p)

    def pick_dir():
        p = filedialog.askdirectory(title="Выберите папку")
        if p:
            set_path(p)

    def from_clip():
        try:
            t = root.clipboard_get()
        except tk.TclError:
            messagebox.showinfo(APP_NAME, "В буфере обмена нет текста.")
            return
        state["inline"] = t
        path_v.set("")
        update_source_info()

    path_v.trace_add("write", lambda *a: (state.__setitem__("inline", None) if path_v.get() else None,
                                          update_source_info()))
    for txt, cmd in (("Файл…", pick_file), ("Папка…", pick_dir), ("Из буфера", from_clip)):
        Btn(brow, txt, cmd).pack(side="left", padx=(0, px(6)))
    zone.bind("<Button-1>", lambda e: pick_file())

    # ── настройки ──
    set_card = Card(left, "Сжатие")
    set_card.pack(fill="x", pady=(px(12), 0))
    Segmented(set_card.body, [(k, v.label) for k, v in MODES.items()], mode_v).pack(fill="x", padx=px(14))
    mode_desc = tk.Label(set_card.body, text=MODES[DEFAULT_MODE].desc, font=F(8), fg=P.MUTED, bg=P.SURFACE,
                         justify="left", anchor="w", wraplength=px(310))
    mode_desc.pack(fill="x", padx=px(14), pady=(px(6), px(8)))
    mode_v.trace_add("write", lambda *a: mode_desc.config(text=MODES[mode_v.get()].desc))
    tk.Label(set_card.body, text="ТИП СОДЕРЖИМОГО", font=F(8, True), fg=P.MUTED, bg=P.SURFACE
             ).pack(anchor="w", padx=px(14), pady=(px(2), px(5)))
    Segmented(set_card.body, [("auto", "Авто"), ("chat", "Чат"), ("code", "Код"), ("json", "JSON"),
                              ("text", "Текст")], type_v).pack(fill="x", padx=px(14), pady=(0, px(8)))
    tk.Frame(set_card.body, bg=P.BORDER, height=1).pack(fill="x", padx=px(14), pady=px(4))
    toggle_row(set_card.body, "Словарь повторов", "Короткие метки вместо длинных повторов", dict_v)
    toggle_row(set_card.body, "Пометка про словарь", "Одна нейтральная строка в начале файла", hint_v)
    toggle_row(set_card.body, "Файл в буфер обмена", "Готов к вставке Ctrl+V после сжатия", clip_v)
    tk.Frame(set_card.body, bg=P.SURFACE, height=px(8)).pack()

    # ── запуск ──
    run_box = tk.Frame(left, bg=P.BG)
    run_box.pack(fill="x", pady=(px(12), 0))
    run_btn = Btn(run_box, "Сжать", lambda: start(), kind="primary", font=F(11, True), pady=11)
    run_btn.pack(fill="x")
    pbar = ttk.Progressbar(run_box, style="Accent.Horizontal.TProgressbar", maximum=100)
    pbar.pack(fill="x", pady=(px(10), px(4)))
    status = tk.Label(run_box, text="Готов к работе", font=F(9), fg=P.MUTED, bg=P.BG, anchor="w")
    status.pack(fill="x")

    # ── правая часть: вкладки ──
    tabs = tk.Frame(right, bg=P.BG)
    tabs.pack(fill="x")
    tab_lbl: dict = {}

    def make_tab(key, text):
        box = tk.Frame(tabs, bg=P.BG)
        box.pack(side="left", padx=(0, px(18)))
        lb = tk.Label(box, text=text, font=F(10, True), bg=P.BG, cursor="hand2")
        lb.pack()
        ul = tk.Frame(box, height=px(2), bg=P.BG)
        ul.pack(fill="x", pady=(px(4), 0))
        lb.bind("<Button-1>", lambda e: show_view(key))
        tab_lbl[key] = (lb, ul)

    make_tab("result", "Результат")
    make_tab("log", "Журнал")
    chip = tk.Label(tabs, text="Ожидание", font=F(8, True), fg=P.MUTED, bg=P.SURFACE2, padx=px(10), pady=px(3))
    chip.pack(side="right")

    view_card = Card(right)
    view_card.pack(fill="both", expand=True, pady=(px(6), px(10)))
    view_card.body.configure(bg=P.PREVIEW)

    def make_text(parent):
        fr = tk.Frame(parent, bg=P.PREVIEW)
        sb = ttk.Scrollbar(fr, style="Slim.Vertical.TScrollbar", orient="vertical")
        tx = tk.Text(fr, bg=P.PREVIEW, fg=P.TEXT, insertbackground=P.TEXT, relief="flat", wrap="word",
                     font=(MONO, 9), padx=px(14), pady=px(12), highlightthickness=0, borderwidth=0,
                     selectbackground=P.ACCENT_D, yscrollcommand=sb.set, spacing1=1, spacing3=1)
        sb.config(command=tx.yview)
        sb.pack(side="right", fill="y")
        tx.pack(side="left", fill="both", expand=True)
        return fr, tx

    prev_fr, prev = make_text(view_card.body)
    log_fr, logt = make_text(view_card.body)
    prev.tag_config("tag", foreground=P.ACCENT)
    prev.tag_config("head", foreground=P.MUTED)
    prev.tag_config("note", foreground=P.WARN)
    logt.tag_config("INFO", foreground=P.TEXT)
    logt.tag_config("OK", foreground=P.ACCENT)
    logt.tag_config("WARN", foreground=P.WARN)
    logt.tag_config("ERR", foreground=P.ERR)
    prev.insert("1.0", "Здесь появится результат сжатия.\n\nВыберите файл или папку, режим — и нажмите «Сжать».")
    prev.config(state="disabled")
    logt.config(state="disabled")

    def show_view(key):
        state["view"] = key
        prev_fr.pack_forget()
        log_fr.pack_forget()
        (prev_fr if key == "result" else log_fr).pack(fill="both", expand=True)
        for k, (lb, ul) in tab_lbl.items():
            lb.config(fg=P.ACCENT if k == key else P.MUTED)
            ul.config(bg=P.ACCENT if k == key else P.BG)

    show_view("result")

    # ── статистика ──
    stats = tk.Frame(right, bg=P.BG)
    stats.pack(fill="x")
    tiles = []
    for c, cap in enumerate(("ОРИГИНАЛ", "РЕЗУЛЬТАТ", "ЭКОНОМИЯ", "СЛОВАРЬ")):
        stats.columnconfigure(c, weight=1, uniform="tile")
        t = Tile(stats, cap)
        t.grid(row=0, column=c, sticky="ew", padx=(0 if c == 0 else px(8), 0))
        tiles.append(t)
    bar = tk.Canvas(right, height=px(6), bg=P.BG, highlightthickness=0)
    bar.pack(fill="x", pady=(px(10), px(10)))
    bar_ratio = {"v": None}

    def draw_bar(_e=None):
        bar.delete("all")
        w, h = bar.winfo_width(), bar.winfo_height()
        bar.create_rectangle(0, 0, w, h, fill=P.SURFACE2, outline="")
        if bar_ratio["v"] is not None:
            bar.create_rectangle(0, 0, max(px(3), w * min(1.0, bar_ratio["v"])), h, fill=P.ACCENT, outline="")

    bar.bind("<Configure>", draw_bar)

    # ── действия ──
    acts = tk.Frame(right, bg=P.BG)
    acts.pack(fill="x")

    def copy_text():
        r = state["result"]
        if r:
            root.clipboard_clear()
            root.clipboard_append(r.text)
            set_status("Текст скопирован в буфер обмена", P.ACCENT)

    def copy_file():
        r = state["result"]
        if r:
            ok = copy_file_to_clipboard(r.output_path, logger)
            set_status("Файл скопирован — вставляйте через Ctrl+V" if ok else "Автокопирование файла недоступно",
                       P.ACCENT if ok else P.WARN)

    def open_folder():
        r = state["result"]
        d = os.path.dirname(r.output_path) if r else COMPRESSED_DIR
        ensure_dirs()
        try:
            if platform.system() == "Windows":
                os.startfile(d)  # type: ignore[attr-defined]
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", d])
            else:
                subprocess.Popen(["xdg-open", d])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP_NAME, str(e))

    def save_as():
        r = state["result"]
        if not r:
            return
        p = filedialog.asksaveasfilename(initialfile=os.path.basename(r.output_path), defaultextension=".txt")
        if p:
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(r.text)
            set_status(f"Сохранено: {p}", P.ACCENT)

    action_btns = []
    for txt, cmd in (("Копировать текст", copy_text), ("Файл в буфер", copy_file),
                     ("Открыть папку", open_folder), ("Сохранить как…", save_as)):
        b = Btn(acts, txt, cmd)
        b.pack(side="left", padx=(0, px(6)))
        action_btns.append(b)
    for b in action_btns[:2] + action_btns[3:]:
        b.set_enabled(False)

    # ── логика ──
    def set_status(text, color=P.MUTED):
        status.config(text=text, fg=color)

    def set_chip(text, fg, bg):
        chip.config(text=text, fg=fg, bg=bg)

    def append_log(level, msg):
        tag = "ERR" if level >= logging.ERROR else "WARN" if level >= logging.WARNING else \
            "OK" if msg.startswith("[+]") else "INFO"
        logt.config(state="normal")
        logt.insert("end", msg + "\n", tag)
        logt.see("end")
        logt.config(state="disabled")

    def show_result(r: Result):
        limit = 150_000
        prev.config(state="normal")
        prev.delete("1.0", "end")
        shown = r.text[:limit]
        prev.insert("1.0", shown)
        if len(r.text) > limit:
            prev.insert("end", f"\n\n… показаны первые {limit:,} символов из {len(r.text):,}. "
                               f"Полный текст — в файле.".replace(",", " "), "note")
        if r.dict_entries:
            rx = re.compile(r"[§¤¦‡¶†‰¬]([0-9a-z]+)")
            for ln_no, line in enumerate(shown.split("\n")[:4000], 1):
                for m in rx.finditer(line):
                    prev.tag_add("tag", f"{ln_no}.{m.start()}", f"{ln_no}.{m.end()}")
        prev.config(state="disabled")
        prev.yview_moveto(0)
        tiles[0].set(fmt_size(r.orig_bytes), fmt_tokens(r.tok_before))
        tiles[1].set(fmt_size(r.new_bytes), fmt_tokens(r.tok_after))
        tiles[2].set(fmt_change(r.saved_pct), f"токены {fmt_change(r.token_saved_pct)}", True)
        tiles[3].set(str(r.dict_entries), f"{r.dict_uses:,} замен".replace(",", " "))
        bar_ratio["v"] = r.new_bytes / max(r.orig_bytes, 1)
        draw_bar()
        for b in action_btns:
            b.set_enabled(True)

    def finish_ui():
        state["busy"] = False
        run_btn.set_enabled(True, "Сжать")

    def poll():
        try:
            while True:
                kind, *a = q.get_nowait()
                if kind == "log":
                    append_log(a[0], a[1])
                elif kind == "progress":
                    pbar["value"] = a[0] * 100
                    set_status(a[1])
                elif kind == "done":
                    r = a[0]
                    state["result"] = r
                    show_result(r)
                    show_view("result")
                    finish_ui()
                    note = " · словарь отключён (проверка не прошла)" if r.dict_fallback else ""
                    set_status(f"Готово за {r.seconds:.1f} с · {os.path.basename(r.output_path)}{note}", P.ACCENT)
                    set_chip("Готово", P.ACCENT, P.ACCENT_D)
                    pbar["value"] = 100
                elif kind == "error":
                    finish_ui()
                    set_status("Ошибка: " + a[0], P.ERR)
                    set_chip("Ошибка", P.ERR, P.SURFACE2)
                    append_log(logging.ERROR, a[1])
                    show_view("log")
        except queue.Empty:
            pass
        root.after(60, poll)

    def worker(src, opts, clip):
        try:
            res = run_job(src, opts, logger, lambda p, m: q.put(("progress", p, m)))
            if clip:
                copy_file_to_clipboard(res.output_path, logger)
            q.put(("done", res))
        except Exception as e:  # noqa: BLE001
            logger.error(f"[!] {e}")
            q.put(("error", str(e), traceback.format_exc()))

    def start():
        if state["busy"]:
            return
        if state["inline"] is not None:
            src = Source(text=state["inline"], name="clipboard")
        else:
            p = path_v.get().strip()
            if not p:
                set_status("Сначала выберите файл, папку или вставьте текст", P.WARN)
                return
            fp = normalize_fs_path(p)
            if not fp.exists():
                set_status("Путь не найден", P.ERR)
                return
            src = Source(path=fp)
        opts = Options(mode=mode_v.get(), ctype=type_v.get(), use_dict=dict_v.get(), hint=hint_v.get())
        state["busy"] = True
        run_btn.set_enabled(False, "Сжимаю…")
        set_chip("В работе", P.WARN, P.SURFACE2)
        pbar["value"] = 0
        logger.info("=" * 40)
        logger.info(f">>> Старт: {src.path or 'буфер обмена'}")
        threading.Thread(target=worker, args=(src, opts, clip_v.get()), daemon=True).start()

    if dnd:
        def on_drop(ev):
            items = root.tk.splitlist(ev.data)
            if items:
                set_path(items[0])
        root.drop_target_register(dnd)
        root.dnd_bind("<<Drop>>", on_drop)

    root.bind("<Control-Return>", lambda e: start())
    update_source_info()
    root.after(60, poll)
    root.mainloop()


# ───────────────────────────── Консоль ─────────────────────────────

def _supports_color(stream) -> bool:
    if not stream.isatty() or os.environ.get("TERM") == "dumb":
        return False
    if os.name != "nt":
        return True
    import ctypes
    from ctypes import wintypes
    import msvcrt

    console = ctypes.windll.kernel32
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
    mode = wintypes.DWORD()
    return bool(console.GetConsoleMode(handle, ctypes.byref(mode))
                and console.SetConsoleMode(handle, mode.value | 0x0004))


class CliConsole(logging.Handler):
    def __init__(self, no_color: bool):
        super().__init__(logging.WARNING)
        self.quiet = False
        self.live_width = 0
        self.live = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
        self.color = {
            stream: not no_color and "NO_COLOR" not in os.environ and _supports_color(stream)
            for stream in (sys.stdout, sys.stderr)
        }

    def style(self, text: str, color: str, stream=None, background: str = "") -> str:
        if not self.color.get(sys.stdout if stream is None else stream, False):
            return text
        fg = ";".join(str(int(color[i:i + 2], 16)) for i in (1, 3, 5))
        bg = ""
        if background:
            bg = ";48;2;" + ";".join(str(int(background[i:i + 2], 16)) for i in (1, 3, 5))
        return f"\x1b[38;2;{fg}{bg}m{text}\x1b[0m"

    def clear(self) -> None:
        if self.live_width:
            sys.stdout.write("\r" + " " * self.live_width + "\r")
            sys.stdout.flush()
            self.live_width = 0

    def progress(self, percent: float, stage: str) -> None:
        if self.quiet or not self.live:
            return
        filled = int(percent * 16)
        line = f"  [{'=' * filled}{'.' * (16 - filled)}] {percent:>4.0%}  {stage}"
        line = line[:max(0, shutil.get_terminal_size().columns - 1)]
        sys.stdout.write("\r" + self.style(line, P.ACCENT) + " " * max(0, self.live_width - len(line)))
        sys.stdout.flush()
        self.live_width = len(line)

    def emit(self, record: logging.LogRecord) -> None:
        self.clear()
        stream = sys.stderr if record.levelno >= logging.WARNING else sys.stdout
        colors = {logging.WARNING: P.WARN, logging.ERROR: P.ERR}
        label = self.style(f"[{record.levelname}]", colors.get(record.levelno, P.MUTED), stream)
        print(f"{label} {self.format(record)}", file=stream, flush=True)

    def table(self, title: str, rows) -> None:
        print(self.style(title, P.ACCENT_H, background=P.BG))
        width = max(len(label) for label, _ in rows)
        for label, value in rows:
            print(f"  {self.style(f'{label:<{width}}', P.MUTED)}  {self.style(str(value), P.TEXT)}")
        print(flush=True)


class CliParser(argparse.ArgumentParser):
    def __init__(self, ui: CliConsole, **kwargs):
        self.ui = ui
        super().__init__(**kwargs)

    def print_help(self, file=None) -> None:
        stream = sys.stdout if file is None else file
        help_text = re.sub(r"(?m)^[^\s:][^:\n]*:$",
                           lambda match: self.ui.style(match[0], P.ACCENT_H, stream), self.format_help())
        stream.write(help_text)


def cli_parser(ui: CliConsole) -> CliParser:
    settings = {"color": False} if sys.version_info >= (3, 14) else {}
    ap = CliParser(ui, prog="compress", usage="%(prog)s [файл или папка] [параметры]", add_help=False,
                   description=f"{APP_NAME} · Сжатие текста для нейросетей",
                   formatter_class=argparse.RawDescriptionHelpFormatter,
                   epilog='Примеры\n  .\\compress.cmd "report.txt" --brutal\n'
                          '  .\\compress.cmd "TXT-test-files" -m brutal -o "bundle.txt" --no-clip',
                   **settings)
    inputs = ap.add_argument_group("Источник")
    inputs.add_argument("target", nargs="?", metavar="ПУТЬ", help="Файл или папка для сжатия")
    inputs.add_argument("-t", "--type", choices=["auto", "chat", "code", "json", "text"], default="auto",
                        help="Обработка содержимого (по умолчанию auto)")
    compression = ap.add_argument_group("Сжатие")
    mode = compression.add_mutually_exclusive_group()
    mode.add_argument("-m", "--mode", choices=list(MODES), default=DEFAULT_MODE,
                      help="high — бережно, max — сильно (по умолчанию), brutal — минимум токенов")
    mode.add_argument("--brutal", dest="mode", action="store_const", const="brutal", help="То же, что -m brutal")
    compression.add_argument("--no-dict", action="store_true", help="Отключить словарь повторов")
    compression.add_argument("--hint", action="store_true", help="Добавить пояснение к словарю")
    output = ap.add_argument_group("Результат и журнал")
    output.add_argument("-o", "--output", metavar="ПУТЬ", help="Файл или существующая папка для результата")
    output.add_argument("--no-clip", action="store_true", help="Не копировать файл в буфер обмена")
    output.add_argument("--no-log-cleanup", action="store_true", help="Сохранить старые журналы")
    display = ap.add_argument_group("Интерфейс")
    display.add_argument("-h", "--help", action="help", help="Показать справку")
    display.add_argument("-q", "--quiet", action="store_true", help="Вывести в stdout только путь результата")
    display.add_argument("-v", "--verbose", action="store_true", help="Показать журнал обработки")
    display.add_argument("--no-color", action="store_true", help="Отключить цвета терминала")
    interface = display.add_mutually_exclusive_group()
    interface.add_argument("--gui", action="store_true", help="Открыть графический интерфейс")
    interface.add_argument("--cli", action="store_true", help="Запустить консольный режим без графического окна")
    ap.add_argument("--workers", type=int, help=argparse.SUPPRESS)
    return ap


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ui = CliConsole(no_color="--no-color" in sys.argv[1:])
    ap = cli_parser(ui)
    args = ap.parse_args()

    if args.gui or (not args.target and not args.cli):
        try:
            import tkinter  # noqa: F401
            run_gui(args.target)
            return
        except ImportError:
            print("tkinter недоступен — работаю в консольном режиме.")

    ui.quiet = args.quiet
    if args.verbose and not args.quiet:
        ui.setLevel(logging.INFO)
    logger = setup_logging(console=False, cleanup=not args.no_log_cleanup, extra=ui)
    target = args.target
    if not target:
        for cand in ("input.markdown", "input.md", "input.txt"):
            if os.path.exists(cand):
                target = cand
                break
        else:
            for f in os.listdir("."):
                if f.endswith((".md", ".txt")) and "_compressed" not in f:
                    target = f
                    break
    if not target:
        logger.error("Файл или папка не указаны.")
        if not args.quiet:
            ap.print_help(sys.stderr)
        sys.exit(1)

    try:
        source = normalize_fs_path(target)
        if not args.quiet:
            ui.table(APP_NAME, [("Источник", source), ("Режим", args.mode)])
        res = run_job(Source(path=source), Options(args.mode, args.type, not args.no_dict, args.hint, args.output),
                      logger, ui.progress)
    except KeyboardInterrupt:
        logger.warning("Обработка прервана.")
        sys.exit(130)
    except Exception as e:
        logger.debug("Ошибка обработки", exc_info=True)
        logger.error(str(e))
        sys.exit(1)
    finally:
        ui.clear()
    if args.quiet:
        print(res.output_path)
    else:
        def count(n: int) -> str:
            return f"{n:,}".replace(",", " ")

        token_method = "o200k_base" if res.exact_tokens else "оценка"
        ui.table("Результат", [
            ("Токены", f"{count(res.tok_before)} → {count(res.tok_after)}  "
                       f"({fmt_change(res.token_saved_pct)} · {token_method})"),
            ("Размер", f"{fmt_size(res.orig_bytes)} → {fmt_size(res.new_bytes)}  ({fmt_change(res.saved_pct)})"),
            ("Файлы", f"{res.files}  ·  " + ", ".join(f"{kind} × {n}" for kind, n in res.types.items())),
            ("Словарь", f"{count(res.dict_entries)} записей  ·  {count(res.dict_uses)} замен"),
            ("Время", f"{res.seconds:.2f} с"),
            ("Сохранено", res.output_path),
        ])
    if not args.no_clip:
        if copy_file_to_clipboard(res.output_path, logger) and not (args.quiet or args.verbose):
            print(ui.style("Файл в буфере обмена.", P.MUTED))


if __name__ == "__main__":
    main()
