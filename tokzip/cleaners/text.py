"""Plain-text cleanup and Unicode directory trees."""

import re
from typing import Iterable, Iterator

from ..config import TAGS, ModeCfg
from .common import EMOJI_RE, MARKDOWN_EXTS, MD_EXTS, _normalize, fenced_lines, strip_heading, strip_markdown_safe


_FLATTEN_EXTS = MD_EXTS | {".log"}
_HRULE = re.compile(r"[-=_*~]{3,}")
_TREE_ROW = re.compile(r"((?: {4}|│ {3})*)([├└])── (.+)")
_TREE_BLOCK = re.compile(r"(?m)(?:^(?: {4}|│ {3})*[├└]── .+(?:\n|$))+")
_TREE_HINT = {"en": "depth +/- names", "ru": "глубина +/- имена"}
_PACKED_ROW = re.compile(r"([0-9]+)([+-]) (.+)")


def clean_text(text: str, ext: str, cfg: ModeCfg) -> str:
    lines = []
    blank = 0
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if ext in MARKDOWN_EXTS and text.startswith("---\n"):
        closing = re.search(r"(?m)^(?:---|\.\.\.)[ \t]*$", text[4:])
        if closing:
            end = 4 + closing.end()
            lines.extend((line, True) for line in text[:end].split("\n"))
            text = text[end:].removeprefix("\n")
    for raw, fenced in fenced_lines(text):
        if fenced or cfg.compact_tree and _TREE_ROW.fullmatch(raw):
            lines.append((raw, True))
            blank = 0
            continue
        body = clean_text_line(raw, ext, cfg)
        if body:
            lines.append((body, False))
            blank = 0
        else:
            blank += 1
            if blank <= cfg.blank_text:
                lines.append(("", False))
    start, end = 0, len(lines)
    while start < end and lines[start] == ("", False):
        start += 1
    while end > start and lines[end - 1] == ("", False):
        end -= 1
    return "\n".join(line for line, _ in lines[start:end])


def clean_text_line(raw: str, ext: str, cfg: ModeCfg) -> str:
    if ext in MARKDOWN_EXTS and raw.startswith(("    ", "\t")) and raw.strip():
        return raw
    line = _normalize(raw).rstrip()
    hard_break = ext in MARKDOWN_EXTS and not cfg.strip_markup and raw.endswith("  ")
    if ext in MD_EXTS:
        if cfg.strip_markup:
            line = line.replace("\\_", "_")
            if _HRULE.fullmatch(line.strip()):
                return ""
            line = strip_markdown_safe(line)
        if cfg.strip_headings and ext in MARKDOWN_EXTS:
            line = strip_heading(line)
    if cfg.strip_emoji:
        line = EMOJI_RE.sub("", line)
    body = line.lstrip(" \t")
    if not body:
        return ""
    lead = "" if cfg.flatten and ext in _FLATTEN_EXTS else line[:len(line) - len(body)]
    return lead.replace("\t", "  ") + re.sub(r"[ \t]{2,}", " ", body) + ("  " if hard_break else "")


def is_tree_row(line: str) -> bool:
    return _TREE_ROW.fullmatch(line) is not None


def compact_trees(text: str, lang: str) -> str:
    def replace(match: re.Match) -> str:
        block = match[0]
        tag = TAGS[lang]["tree"]
        rows = [f"[{tag}: {_TREE_HINT[lang]}]"]
        guides = [""]
        previous = None
        for line in block.rstrip("\n").split("\n"):
            indent, branch, name = _TREE_ROW.fullmatch(line).groups()
            depth = len(indent) // 4
            if depth >= len(guides) or guides[depth] != indent or "|" in name:
                return block
            guides[depth + 1:] = [indent + ("│   " if branch == "├" else "    ")]
            key = (depth, branch)
            if key == previous:
                rows[-1].append(name)
            else:
                rows.append([f"{depth}{'+' if branch == '├' else '-'} {name}"])
            previous = key
        rows.append(f"[/{tag}]")
        compact = "\n".join(row if isinstance(row, str) else "|".join(row) for row in rows)
        if block.endswith("\n"):
            compact += "\n"
        return compact if len(compact.encode("utf-8")) < len(block.encode("utf-8")) else block

    # Stop tree detection at fences without dropping any separator lines.
    parts, prose = [], []
    for line, protected in fenced_lines(text):
        if protected:
            if prose:
                parts.append(_TREE_BLOCK.sub(replace, "\n".join(prose)))
                prose.clear()
            parts.append(line)
        else:
            prose.append(line)
    if prose:
        parts.append(_TREE_BLOCK.sub(replace, "\n".join(prose)))
    return "\n".join(parts)


def iter_expand_tree(rows: Iterable[str]) -> Iterator[str]:
    guides = [""]
    for row in rows:
        match = _PACKED_ROW.fullmatch(row)
        if match is None:
            raise ValueError(f"Invalid compact tree row: {row}")
        depth = int(match[1])
        if depth >= len(guides):
            raise ValueError(f"Invalid compact tree depth: {depth}")
        indent = guides[depth]
        branch = "├" if match[2] == "+" else "└"
        names = match[3].split("|")
        if not all(names):
            raise ValueError("Missing name in compact tree")
        for name in names:
            yield f"{indent}{branch}── {name}"
        guides[depth + 1:] = [indent + ("│   " if branch == "├" else "    ")]


def expand_tree(rows: list[str]) -> list[str]:
    return list(iter_expand_tree(rows))
