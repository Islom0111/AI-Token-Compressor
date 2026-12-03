"""Bounded processing for oversized inputs."""

import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from io import StringIO
from os.path import commonprefix

from .cleaners.common import Fence, MARKDOWN_EXTS
from .cleaners.text import clean_text_line, compact_trees, is_tree_row
from .config import MODES, TAGS
from .dictionary import _MARKERS, build_dictionary, dictionary_width, expand_dictionary, tag_pattern
from .tokens import count_tokens, est_tokens

CHUNK_SIZE = 256 * 1024
MAX_LINE = 8192
SAMPLE_SIZE = 64 * 1024
TOKEN_SAMPLE = 4096
TREE_WINDOW = 24 * 1024
DICT_WINDOW = 2 * CHUNK_SIZE
DICT_ENTRIES = 64
DICT_SAMPLE_LINES = 1024
MAX_PHRASE = 256
STREAM_TEXT = "[TEXT STREAM]"
STREAM_V3 = "[TEXT STREAM 3]"
LITERAL = "[LITERAL]"


@dataclass
class StreamDictionaryStats:
    marker: str = ""
    entries: int = 0
    uses: int = 0


def chunks(stream):
    return iter(lambda: stream.read(CHUNK_SIZE), "")


class StreamStats:
    def __init__(self, tokenizer="o200k", complete=False):
        self.bytes = self.characters = 0
        self.sample = StringIO()
        self._window_sample = StringIO()
        self._window_size = 0
        self._estimated = 0.0
        self.tokenizer = tokenizer
        self._sample_size = CHUNK_SIZE if complete else TOKEN_SAMPLE

    def add(self, text):
        self.bytes += len(text) if text.isascii() else len(text.encode("utf-8"))
        if self.characters < SAMPLE_SIZE:
            self.sample.write(text[:SAMPLE_SIZE - self.characters])
        self.characters += len(text)
        offset = 0
        while offset < len(text):
            size = min(len(text) - offset, CHUNK_SIZE - self._window_size)
            if self._window_size < self._sample_size:
                self._window_sample.write(text[offset:offset + min(size, self._sample_size - self._window_size)])
            offset += size
            self._window_size += size
            if self._window_size == CHUNK_SIZE:
                self._estimated += self._estimate_window()
                self._window_sample = StringIO()
                self._window_size = 0
        return text

    def _estimate_window(self):
        return est_tokens(self._window_sample.getvalue(), self.tokenizer) * self._window_size / max(1, self._window_sample.tell())

    def tokens(self):
        if self.characters <= SAMPLE_SIZE:
            return est_tokens(self.sample.getvalue(), self.tokenizer)
        return round(self._estimated + self._estimate_window())


def _repeat_line(line, count, label):
    if count < 3:
        return "\n".join([line] * count)
    marker = f"{line} [{label} ×{count}]"
    if len(marker) < (len(line) + 1) * count - 1:
        return marker
    return "\n".join([line] * count)


def clean_stream(source, stats, ext, kind, opts, is_control, *, ai=None):
    """Yield cleaned content, preserving fence state and runs across reads."""
    cfg = MODES[opts.mode]
    fence = Fence()
    label = TAGS[opts.lang]["repeat"]
    previous = ""
    count = blanks = 0
    emitted = False
    raw = ""
    tree_rows = []
    tree_size = 0
    frontmatter_lines = 0
    frontmatter = False
    semantic = opts.linguistic and kind in {"text", "chat"}
    if kind == "text" and ext in MARKDOWN_EXTS and not semantic:
        head = source.read(SAMPLE_SIZE).splitlines()
        source.seek(0)
        if head and head[0] == "---":
            frontmatter_lines = next((i + 1 for i, line in enumerate(head[1:], 1)
                                      if line.rstrip() in {"---", "..."}), 0)

    @lru_cache(maxsize=128)
    def clean_short_line(line):
        return clean_text_line(line, ext, cfg)

    rows = map(stats.add, iter(lambda: source.readline(MAX_LINE + 2), ""))
    semantic_guard = None
    if semantic:
        from .cleaners.protection import Protection
        from .cleaners.semantic import semantic_rows

        semantic_guard = Protection()
        rows = semantic_rows(rows, MAX_LINE, CHUNK_SIZE, ext, kind, opts, ai)

    for index, raw in enumerate(rows):
        line = raw.removesuffix("\n").removesuffix("\r")
        long_line = len(line) > MAX_LINE
        literal = False
        if semantic_guard is not None:
            for _, flag in semantic_guard.line(raw):
                literal |= flag
        if semantic and index == 0 and line.lstrip("\ufeff").rstrip() == "---":
            frontmatter = protected = True
        elif frontmatter:
            protected = True
            frontmatter = line.rstrip() not in {"---", "..."}
        elif frontmatter_lines:
            protected = True
            frontmatter_lines -= 1
        else:
            protected = fence.protects(line, not long_line or raw.endswith(("\r", "\n"))) if kind == "text" else True
        tree = not long_line and not protected and cfg.compact_tree and is_tree_row(line)
        if tree_rows and (not tree or tree_size + len(line) > TREE_WINDOW or len(tree_rows) == 128):
            yield ("\n" if emitted else "") + compact_trees("\n".join(tree_rows), opts.lang)
            emitted = True
            tree_rows.clear()
            tree_size = 0
        if long_line or kind != "text":
            if count:
                yield ("\n" if emitted else "") + _repeat_line(previous, count, label)
                emitted, count = True, 0
            if emitted:
                yield "\n" * (blanks + 1)
            blanks = 0
            if long_line:
                yield LITERAL + "\n"
            elif is_control(line.lstrip("\\")) or line.lstrip("\\") == LITERAL:
                yield "\\"
            yield line
            while not raw.endswith(("\r", "\n")) and long_line:
                raw = next(rows, "")
                if not raw:
                    break
                yield raw.removesuffix("\n").removesuffix("\r")
            emitted = True
            if kind != "text" and raw.endswith(("\r", "\n")):
                # Non-text formats are passed through with normalized line endings.
                yield "\n"
                emitted = False
            continue

        if not protected and not tree:
            if not semantic:
                line = clean_short_line(line) if len(line) <= 256 else clean_text_line(line, ext, cfg)
            if not line and not literal:
                if count:
                    yield ("\n" if emitted else "") + _repeat_line(previous, count, label)
                    emitted, count = True, 0
                if emitted:
                    blanks = min(cfg.blank_text, blanks + 1)
                continue
        if is_control(line.lstrip("\\")) or line.lstrip("\\") == LITERAL:
            line = "\\" + line
        packable = (cfg.collapse_dups and not protected and not tree and not literal and not line.startswith("\\")
                    and "├── " not in line and "└── " not in line and len(line.strip()) >= 6)
        if count and (not packable or previous != line):
            yield ("\n" if emitted else "") + _repeat_line(previous, count, label)
            emitted, count = True, 0
        if blanks:
            yield "\n" * blanks
            blanks = 0
        if tree:
            tree_rows.append(line)
            tree_size += len(line)
        elif packable:
            previous, count = line, count + 1
        else:
            yield ("\n" if emitted else "") + line
            emitted = True
    if tree_rows:
        yield ("\n" if emitted else "") + compact_trees("\n".join(tree_rows), opts.lang)
    if count:
        yield ("\n" if emitted else "") + _repeat_line(previous, count, label)
    if fence.run and raw.endswith(("\r", "\n")):
        yield "\n"


@lru_cache(maxsize=8192)
def _phrase_size(phrase, tokenizer):
    return est_tokens(phrase, tokenizer), len(phrase.encode("utf-8"))


def _pack_line_prefixes(rows, cfg, tags, hint, lang, tokenizer):
    text = "".join(rows)
    marker = next((marker for marker in _MARKERS if marker not in text), "")
    if not marker:
        return text, "", 0, 0

    lines = [row.removesuffix("\n") for row in rows]
    stride = max(1, (len(lines) + DICT_SAMPLE_LINES - 1) // DICT_SAMPLE_LINES)
    # Sorted neighbors expose shared prefixes without comparing every pair.
    phrases = sorted({line[:MAX_PHRASE] for line in lines[::stride] if len(line) >= 16})
    prefixes = Counter()
    for left, right in zip(phrases, phrases[1:]):
        prefix = commonprefix((left, right))
        if len(prefix) >= 16:
            prefixes[prefix] += 1
    full_lines = Counter(line for line in lines if 16 <= len(line) <= MAX_PHRASE)

    def select(counts, scale):
        for phrase, count in counts.items():
            if count < cfg.min_count:
                continue
            tokens, size = _phrase_size(phrase, tokenizer)
            tag_cost = 3 if tokenizer == "gemini" else 2
            gain = count * scale * (tokens - tag_cost) - (tokens + tag_cost + 2)
            if tokens - tag_cost >= cfg.min_per_use and size > 4 and gain >= cfg.min_gain:
                yield gain, phrase

    best_lines = sorted(select(full_lines, 1), reverse=True)[:DICT_ENTRIES]
    best_prefixes = sorted(select(prefixes, stride), reverse=True)[:DICT_ENTRIES]
    ranked = sorted(set(best_lines + best_prefixes), reverse=True)
    table = {}
    for _, phrase in ranked:
        if phrase not in table:
            table[phrase] = f"{len(table):02d}"
            if len(table) == DICT_ENTRIES:
                break
    if not table:
        return text, "", 0, 0

    prefix_keys = sorted((phrase for _, phrase in best_prefixes if phrase in table), key=len, reverse=True)
    match_prefix = re.compile("|".join(map(re.escape, prefix_keys))).match if prefix_keys else None
    substitutions = []
    uses = Counter()
    for row, line in zip(rows, lines):
        if line in table:
            phrase = line
        elif match_prefix and (match := match_prefix(line)):
            phrase = match[0]
        else:
            substitutions.append((row, ""))
            continue
        uses[phrase] += 1
        substitutions.append((row, phrase))

    @lru_cache(maxsize=4096)
    def cost(value):
        return count_tokens(value, tokenizer)[0]

    uses = {phrase: count for phrase, count in uses.items()
            if count * (cost(phrase) - cost(marker + table[phrase]))
            > cost(f"{marker}{table[phrase]}={phrase}\n")}
    if not uses:
        return text, "", 0, 0
    replaced = [marker + table[phrase] + row[len(phrase):] if phrase in uses else row
                for row, phrase in substitutions]

    header = [f"[{tags['dictionary']}] {marker}\n"]
    header.extend(f"{marker}{table[phrase]}={phrase}\n" for phrase in uses)
    if hint:
        message = ("Use this dictionary for the following text until the dictionary changes or resets."
                   if lang == "en" else "Используйте этот словарь до его замены или сброса.")
        header.append(f"# {message}\n")
    header.append(STREAM_TEXT + "\n")
    # Reserve the cost of a reset before a later plain window as well.
    overhead = "".join(header) + STREAM_TEXT + "\n"
    packed = "".join(replaced)
    if (cost(overhead + packed) >= cost(text)
            or len((overhead + packed).encode("utf-8")) >= len(text.encode("utf-8"))):
        return text, "", 0, 0
    return "".join(header) + packed, marker, len(uses), sum(uses.values())


def _pack_window(rows, cfg, tags, hint, lang, tokenizer):
    line_pack = _pack_line_prefixes(rows, cfg, tags, hint, lang, tokenizer)
    original = "".join(rows)
    # The existing line pack is particularly cheap for repetitive logs and trees.
    if (line_pack[1] and len(line_pack[0]) * 4 < len(original)
            or any(row.startswith(("[TREE:", "[ДЕРЕВО:")) for row in rows)):
        return line_pack
    body, entries, marker = build_dictionary(original, cfg, tokenizer=tokenizer, fixed=True)
    if not entries:
        return line_pack
    width = dictionary_width(entries)
    label = re.escape(marker) + tag_pattern(width)
    if line_pack[1] and not re.search(label + r"[^\W\d_]", body):
        return line_pack
    if expand_dictionary(body, entries, marker, width=width) != original:
        return line_pack
    header = [f"[{tags['dictionary']}] {marker} {width}\n"]
    header.extend(f"{marker}{tag}={phrase}\n" for tag, phrase in entries)
    if hint:
        message = (f"Use the {width} characters after each marker until this dictionary changes or resets."
                   if lang == "en" else f"До смены словаря используйте {width} знака после каждой метки.")
        header.append(f"# {message}\n")
    packed = "".join(header) + STREAM_TEXT + "\n" + body
    candidate = packed + (STREAM_TEXT + "\n" if not line_pack[1] else "")
    other = line_pack[0]
    score, exact = count_tokens(candidate, tokenizer)
    previous, previous_exact = count_tokens(other, tokenizer)
    if exact != previous_exact:
        score, previous = est_tokens(candidate, tokenizer), est_tokens(other, tokenizer)
    if score >= previous or len(candidate.encode("utf-8")) >= len(other.encode("utf-8")):
        return line_pack
    return packed, marker, len(entries), len(re.findall(label, body))


def _dictionary_windows(body):
    rows = []
    size = 0
    while raw := body.readline(MAX_LINE + 1):
        if raw == LITERAL + "\n" or (len(raw) > MAX_LINE and not raw.endswith("\n")):
            if rows:
                yield rows, ""
                rows, size = [], 0
            yield [], raw
            while part := body.readline(MAX_LINE + 1):
                yield [], part
                if part.endswith("\n"):
                    break
            continue
        rows.append(raw)
        size += len(raw)
        if size >= DICT_WINDOW:
            yield rows, ""
            rows, size = [], 0
    if rows:
        yield rows, ""


def stream_dictionary(body, cfg, tags, hint, lang, stats, tokenizer):
    """Encode successive bounded windows with independent dictionaries."""
    active = False
    for rows, literal in _dictionary_windows(body):
        packed, marker, entries, uses = _pack_window(rows, cfg, tags, hint, lang, tokenizer) if rows else (literal, "", 0, 0)
        if marker:
            stats.marker = stats.marker or marker
            stats.entries += entries
            stats.uses += uses
        elif active:
            yield STREAM_TEXT + "\n"
        active = bool(marker)
        yield packed
