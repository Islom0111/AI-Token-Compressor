from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


APP_NAME = "tokzip"
OUTPUT_DIRECTORY = "compressed_files"
SPINNER_FRAMES = "|/-\\"
SPINNER_DELAY = 0.25
SPINNER_INTERVAL = 0.12

TAGS = {
    "en": dict(dictionary="DICT", text="TEXT", users="USERS", media="MEDIA",
               tree="TREE", repeat="REPEAT", block="BLOCK"),
    "ru": dict(dictionary="СЛОВАРЬ", text="ТЕКСТ", users="УЧАСТНИКИ", media="МЕТКИ",
               tree="ДЕРЕВО", repeat="ПОВТОР", block="БЛОК"),
}


@dataclass(frozen=True)
class ModeCfg:
    label: str
    desc: str
    strip_comments: bool
    strip_markup: bool
    strip_emoji: bool
    blank_text: int
    blank_code: int
    reindent: bool
    flatten: bool
    collapse_dups: bool
    min_count: int
    min_gain: float
    min_per_use: float
    max_words: int
    max_entries: int
    compact_tree: bool = False
    dense_dictionary: bool = False
    strip_headings: bool = False


MODES = {
    "high": ModeCfg(
        "Бережный", "Чистка пробелов и форматирования. Комментарии и разметка остаются. "
                    "Словарь — только для явно выгодных повторов.",
        strip_comments=False, strip_markup=False, strip_emoji=False, blank_text=1, blank_code=1,
        reindent=False, flatten=False, collapse_dups=False,
        min_count=3, min_gain=20.0, min_per_use=2.0, max_words=10, max_entries=500),
    "max": ModeCfg(
        "Сильный", "Удаляет комментарии, строки документации и выделение Markdown. "
                    "Сохраняет заголовки и сворачивает одинаковые строки.",
        strip_comments=True, strip_markup=True, strip_emoji=False, blank_text=1, blank_code=0,
        reindent=True, flatten=False, collapse_dups=True,
        min_count=2, min_gain=9.0, min_per_use=1.0, max_words=12, max_entries=2500),
    "brutal": ModeCfg(
        "Brutal", "Минимум токенов: компактные деревья каталогов, повторяющиеся блоки и короткие метки. "
                  "Убирает маркеры заголовков Markdown, эмодзи, строки документации и время сообщений.",
        strip_comments=True, strip_markup=True, strip_emoji=True, blank_text=0, blank_code=0,
        reindent=True, flatten=True, collapse_dups=True,
        min_count=2, min_gain=2.0, min_per_use=0.5, max_words=20, max_entries=12000,
        compact_tree=True, dense_dictionary=True, strip_headings=True),
}
DEFAULT_MODE = "max"


@dataclass
class Options:
    mode: str = DEFAULT_MODE
    ctype: str = "auto"
    use_dict: bool = True
    hint: bool = False
    output: Optional[str] = None
    lang: str = "en"
    include_secrets: bool = False
    write: bool = True
    tokenizer: str = "o200k"
    skeleton: bool = False
    budget: Optional[int] = None
    diff: Optional[str] = None
    fix_typos: bool = False
    prose: bool = False
    synonyms: bool = False
    ai: bool = False
    ai_url: Optional[str] = None
    ai_model: Optional[str] = None
    ai_key: Optional[str] = field(default=None, repr=False)
    ai_mode: str = "telegraphic"

    @property
    def ai_enabled(self) -> bool:
        return self.ai or self.ai_url is not None or self.ai_model is not None

    @property
    def linguistic(self) -> bool:
        return self.fix_typos or self.prose or self.synonyms or self.ai_enabled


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
    dict_marker: str = ""
    streamed: bool = False
    mode: str = DEFAULT_MODE
    tokenizer: str = "o200k"
    skeleton: bool = False
    budget: Optional[int] = None
    source_paths: tuple[Path, ...] = field(default=(), repr=False)

    @property
    def size_ratio(self) -> float:
        return self.orig_bytes / max(self.new_bytes, 1)

    @property
    def budget_met(self) -> Optional[bool]:
        return None if self.budget is None else self.tok_after <= self.budget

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
