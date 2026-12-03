"""Run the optional language passes while keeping protected spans opaque."""

from __future__ import annotations

import re
from io import StringIO
from itertools import groupby

from ..config import MODES
from ..dictionary import pick_marker
from .chat import RE_TELEGRAM
from .protection import Protection, is_chat_header, segments
from .text import clean_text_line


def rewrite(spans, ai):
    return [(value if protected else ai(value), protected) for value, protected in spans] if ai else spans


def clean_spans(spans, opts, *, dialogue=False):
    if opts.fix_typos:
        from .typos import repair_segments

        spans = repair_segments(spans, opts.tokenizer)
    if opts.prose or opts.synonyms:
        from .prose import compress_segments

        spans = compress_segments(spans, opts.tokenizer, prose=opts.prose, synonyms=opts.synonyms,
                                  dialogue=opts.prose and dialogue, lang=opts.lang)
    return spans


def rewrite_document(text, ai):
    return "".join(value for value, _ in rewrite(list(segments(text)), ai))


def clean_document(text, opts, *, dialogue=False, frontmatter=True):
    spans = clean_spans(list(segments(text, frontmatter=frontmatter)), opts, dialogue=dialogue)
    return "".join(value for value, _ in spans)


def format_document(text, clean):
    """Shield inline literals from the underlying whitespace/markup cleaners."""
    marker = pick_marker(text)
    if not marker:
        return clean(text)
    protection = Protection(frontmatter=False)
    literals = []
    output = []
    for raw in StringIO(text, newline=""):
        in_inline = bool(protection.inline)
        in_fence = bool(protection.fence.run)
        parts = list(protection.line(raw))
        if in_fence or protection.fence.run or is_chat_header(raw):
            output.append(raw)
            continue
        for index, (value, protected) in enumerate(parts):
            # Existing chat formatting consumes sender prefixes before message text.
            if protected and index == 0 and not in_inline and RE_TELEGRAM.match(raw.rstrip("\r\n")):
                protected = False
            literal = value.rstrip("\r\n")
            if protected and literal:
                indent = literal[:len(literal) - len(literal.lstrip(" \t"))] if index == 0 else ""
                literals.append(literal[len(indent):])
                value = f"{indent}{marker}{len(literals) - 1}{marker}" + value[len(literal):]
            output.append(value)
    formatted = clean("".join(output))
    if not literals:
        return formatted
    pattern = re.escape(marker) + r"([0-9]+)" + re.escape(marker)
    return re.sub(pattern, lambda match: literals[int(match[1])], formatted)


def semantic_rows(rows, max_line, window, ext, kind, opts, ai):
    """Keep block state across bounded windows, with original line boundaries."""
    protection = Protection()
    cfg = MODES[opts.mode]
    spans, size = [], 0

    def process():
        grouped = [("".join(value for value, _ in group), protected)
                   for protected, group in groupby(spans, key=lambda span: span[1])]
        prepared = rewrite(grouped, ai)
        if kind == "text":
            # Text formatting precedes offline edits. Mixed literal/prose lines
            # retain their boundaries for the streaming cleaner to finish.
            formatted = []
            for index, (value, protected) in enumerate(prepared):
                if not protected:
                    lines = list(StringIO(value, newline=""))
                    for i, raw in enumerate(lines):
                        if ((i or not index or prepared[index - 1][0].endswith(("\n", "\r")))
                                and (i + 1 < len(lines) or raw.endswith(("\n", "\r")) or index + 1 == len(prepared))):
                            line = raw.rstrip("\r\n")
                            lines[i] = clean_text_line(line, ext, cfg) + raw[len(line):]
                    value = "".join(lines)
                formatted.append((value, protected))
            prepared = formatted
        final = clean_spans(prepared, opts)
        yield from StringIO("".join(value for value, _ in final), newline="")

    for raw in rows:
        line = raw.rstrip("\r\n")
        if len(line) > max_line:
            if spans:
                yield from process()
                spans, size = [], 0
            if protection.first and line.lstrip("\ufeff").rstrip() == "---":
                protection.frontmatter = True
            protection.first = False
            fenced = protection.fence.protects(line, complete=raw.endswith(("\n", "\r")))
            watch_ticks = not fenced and not protection.frontmatter
            pending = 0
            # Oversized logical lines are literal, including their continuations.
            while raw:
                if watch_ticks:
                    lead = len(raw) - len(raw.lstrip("`"))
                    pending += lead
                    if lead < len(raw):
                        if pending:
                            protection.observe_run(pending)
                        end = len(raw.rstrip("`"))
                        protection.observe_backticks(raw[lead:end])
                        pending = len(raw) - end
                yield raw
                if raw.endswith(("\n", "\r")):
                    break
                raw = next(rows, "")
            continue
        spans.extend(protection.line(raw))
        size += len(raw)
        if size >= window:
            yield from process()
            spans, size = [], 0
    if spans:
        yield from process()
