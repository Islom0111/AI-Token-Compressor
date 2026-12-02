import re
from typing import Iterator

_ZW_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")
MD_EXTS = {"", ".md", ".markdown", ".txt"}
_FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)*(" + chr(96) + r"{3,}|~{3,})(.*)$")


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


def fenced_lines(text: str) -> Iterator[tuple[str, bool]]:
    """Yield lines with the opening and closing fences marked as protected."""
    fence = ""
    for line in text.split("\n"):
        match = _FENCE.match(line)
        if fence:
            yield line, True
            if match:
                run, tail = match.groups()
                if run.startswith(fence) and not tail.strip():
                    fence = ""
        elif match:
            fence = match[1]
            yield line, True
        else:
            yield line, False
