"""Split prose from literal Markdown, paths, and structural metadata."""

from __future__ import annotations

import re
from itertools import groupby

from .chat import RE_DATE, RE_MSG_HEADER, RE_REPLY, RE_TELEGRAM
from .common import Fence
from .text import is_tree_row


_BACKTICKS = re.compile(r"`+")
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n|$)")
_METADATA = re.compile(
    r"^\s*\\*(?:=+[ \t]*)?\[(?:FILE:|TREE:|ДЕРЕВО:|/?(?:DICT|СЛОВАРЬ|TEXT(?: STREAM)?|"
    r"ТЕКСТ|LITERAL|USERS|УЧАСТНИКИ|MEDIA|МЕТКИ|TREE|ДЕРЕВО|REPEAT|ПОВТОР|BLOCK|БЛОК)(?=[\s\]]))"
    r"|^\s*(?:\d+[+-] |#\d|(?:>\s*)?\*?↩)"
)
_CHAT_ALIAS = re.compile(r"^\s*(?:(?:\d{2}:){1,2}\d{2} +)?U\d+(?:>U\d+)?:[ \t]*")
_INLINE = re.compile(
    r"\[FILE:[^\]\r\n]*\]|\[(?:\d\d\.\d\d\.\d{4} )?\d\d:\d\d(?::\d\d)?\]"
    r"|(?<!\w)(?:\$\d*[PVSDA](?!\w)|U\d+\b|\d\d:\d\d(?::\d\d)?\b)"
    r"|(?<![\w+.-])(?i:[a-z][a-z\d+.-]*://|www\.|mailto:)[^\s<>`]+"
    r"|(?<!\w)[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}\b"
    r"|(?P<quote>['\"])(?=(?:(?:[a-zA-Z]:)?[\\/]|\.{1,2}[\\/]|[\w.-]+[\\/]))"
    r"[^\r\n]+?(?P=quote)"
    r"|(?<![\w/\\])(?:[a-zA-Z]:[\\/]|\\\\)[\w .@%()+,~\\/\-]+?\.[a-zA-Z][a-zA-Z\d]{0,15}(?![\w./\\])"
    r"|(?<![\w/\\])(?:(?:(?:[a-zA-Z]:)?[\\/]|~[\\/]|\.{1,2}[\\/])[^\s<>`|\"']+"
    r"|[\w.@~+-]+[\\/](?=[\w./\\-])[^\s<>`|\"']+)"
    r"|(?P<filename>(?<!\w)[\w-]+(?:\.[\w-]+)*\.[a-zA-Z][a-zA-Z\d]{0,15}\b)"
)
_DOTTED_ABBREVIATION = re.compile(r"(?:[a-z]\.)+[a-z]", re.IGNORECASE | re.ASCII)
_SHORT_CODE_EXTENSIONS = frozenset({"c", "h", "r"})


def frontmatter_end(text: str) -> int:
    if not re.match(r"\A\ufeff?---[ \t]*(?:\r\n|\r|\n|$)", text):
        return 0
    for index, match in enumerate(_LINE.finditer(text)):
        if index and match[0].rstrip() in {"---", "..."}:
            return match.end()
    return len(text)


def is_chat_header(row: str) -> bool:
    return ("·" in row and RE_MSG_HEADER.match(row) is not None
            or row.startswith("###") and RE_DATE.match(row) is not None
            or "↩" in row and RE_REPLY.match(row) is not None)


class Protection:
    def __init__(self, *, frontmatter: bool = True):
        self.fence = Fence()
        self.frontmatter = False
        self.first = frontmatter
        self.inline = 0

    def observe_backticks(self, value: str) -> None:
        for match in _BACKTICKS.finditer(value):
            self.observe_run(len(match[0]))

    def observe_run(self, width: int) -> None:
        if not self.inline:
            self.inline = width
        elif self.inline == width:
            self.inline = 0

    def line(self, line: str):
        first, self.first = self.first, False
        if self.frontmatter:
            self.frontmatter = line.rstrip() not in {"---", "..."}
            yield line, True
            return
        if first and line.lstrip("\ufeff").rstrip() == "---":
            self.frontmatter = True
            yield line, True
            return
        row = line.rstrip("\r\n")
        if (self.fence.protects(row) or _METADATA.match(row) or is_tree_row(row)
                or row.startswith(("    ", "\t")) or is_chat_header(row)):
            yield line, True
            return
        start = 0
        if match := RE_TELEGRAM.match(row):
            start = match.start(3)
        elif match := _CHAT_ALIAS.match(row):
            start = match.end()
        if start:
            yield line[:start], True

        # Backtick runs can span lines. Keep unmatched openings conservative.
        for match in _BACKTICKS.finditer(line, start):
            width = len(match[0])
            if self.inline:
                if width == self.inline:
                    yield line[start:match.end()], True
                    start, self.inline = match.end(), 0
            else:
                yield from self._plain(line[start:match.start()])
                start, self.inline = match.start(), width
        yield from ([(line[start:], True)] if self.inline else self._plain(line[start:]))

    @staticmethod
    def _plain(value: str):
        start = 0
        for match in _INLINE.finditer(value):
            if (match["filename"] and _DOTTED_ABBREVIATION.fullmatch(match[0])
                    and not (len(match[0]) == 3 and match[0][-1].lower() in _SHORT_CODE_EXTENSIONS)):
                continue
            if start < match.start():
                yield value[start:match.start()], False
            yield match[0], True
            start = match.end()
        if start < len(value):
            yield value[start:], False


def segments(text: str, *, frontmatter: bool = True):
    protection = Protection(frontmatter=frontmatter)
    spans = (span for line in _LINE.finditer(text) if line[0] for span in protection.line(line[0]))
    for protected, group in groupby(spans, key=lambda span: span[1]):
        yield "".join(value for value, _ in group), protected


def transfer_case(source: str, replacement: str) -> str:
    if source.isupper():
        return replacement.upper()
    if source[:1].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement
