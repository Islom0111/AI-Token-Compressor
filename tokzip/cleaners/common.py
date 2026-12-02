import re
from typing import Iterator

_ZW_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")
MARKDOWN_EXTS = {".md", ".markdown"}
MD_EXTS = MARKDOWN_EXTS | {"", ".txt"}
_HEADING = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]+|$)")
_FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)*(" + chr(96) + r"{3,}|~{3,})(.*)$")
_BOLD_OPEN = re.compile(r"(?<![\w*])\*\*(?=\S)")
_BOLD_CLOSE = re.compile(r"(?<=\S)\*\*(?![\w*])|\n")


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _ZW_RE.sub("", text)


def strip_markdown_safe(s: str) -> str:
    """Remove emphasis without touching headings, identifiers or glob patterns."""
    parts = []
    last = cursor = 0
    while opening := _BOLD_OPEN.search(s, cursor):
        closing = _BOLD_CLOSE.search(s, opening.end() + 1)
        if closing is None:
            break
        cursor = closing.end()
        if closing[0] != "\n":
            parts.extend((s[last:opening.start()], s[opening.end():closing.start()]))
            last = cursor
    if parts:
        parts.append(s[last:])
        s = "".join(parts)
    s = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])", r"\1", s)
    s = re.sub(r"(?<![\w_])_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?![\w_])", r"\1", s)
    return s


def strip_heading(line: str) -> str:
    if match := _HEADING.match(line):
        title = line[match.end():]
        return re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", title)
    return line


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


def fenced_lines(text: str) -> Iterator[tuple[str, bool]]:
    """Yield lines with the opening and closing fences marked as protected."""
    fence = Fence()
    for line in text.split("\n"):
        yield line, fence.protects(line)


class Fence:
    def __init__(self):
        self.run = ""

    def protects(self, line: str, complete: bool = True) -> bool:
        match = _FENCE.match(line)
        if self.run:
            if match:
                run, tail = match.groups()
                if complete and run.startswith(self.run) and not tail.strip():
                    self.run = ""
            return True
        elif match:
            self.run = match[1]
            return True
        return False
