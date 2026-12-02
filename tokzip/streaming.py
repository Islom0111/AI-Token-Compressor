"""Bounded processing for oversized inputs."""

from collections import Counter
from functools import lru_cache
from io import StringIO

from .cleaners.common import Fence
from .cleaners.text import clean_text_line, compact_trees, is_tree_row
from .config import MODES, TAGS
from .dictionary import _MARKERS, to_b36
from .tokens import est_tokens

CHUNK_SIZE = 256 * 1024
MAX_LINE = 8192
SAMPLE_SIZE = 64 * 1024
TOKEN_SAMPLE = 4096
TREE_WINDOW = 24 * 1024
STREAM_TEXT = "[TEXT STREAM]"
LITERAL = "[LITERAL]"


def chunks(stream):
    return iter(lambda: stream.read(CHUNK_SIZE), "")


class StreamStats:
    def __init__(self):
        self.bytes = self.characters = 0
        self.sample = StringIO()
        self._window_sample = StringIO()
        self._window_size = 0
        self._estimated = 0.0

    def add(self, text):
        self.bytes += len(text) if text.isascii() else len(text.encode("utf-8"))
        if self.characters < SAMPLE_SIZE:
            self.sample.write(text[:SAMPLE_SIZE - self.characters])
        self.characters += len(text)
        offset = 0
        while offset < len(text):
            size = min(len(text) - offset, CHUNK_SIZE - self._window_size)
            if self._window_size < TOKEN_SAMPLE:
                self._window_sample.write(text[offset:offset + min(size, TOKEN_SAMPLE - self._window_size)])
            offset += size
            self._window_size += size
            if self._window_size == CHUNK_SIZE:
                self._estimated += self._estimate_window()
                self._window_sample = StringIO()
                self._window_size = 0
        return text

    def _estimate_window(self):
        return est_tokens(self._window_sample.getvalue()) * self._window_size / max(1, self._window_sample.tell())

    def tokens(self):
        if self.characters <= SAMPLE_SIZE:
            return est_tokens(self.sample.getvalue())
        return round(self._estimated + self._estimate_window())


def _repeat_line(line, count, label):
    if count < 3:
        return "\n".join([line] * count)
    marker = f"{line} [{label} ×{count}]"
    if len(marker) < (len(line) + 1) * count - 1:
        return marker
    return "\n".join([line] * count)


def clean_stream(source, stats, ext, kind, opts, is_control):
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

    @lru_cache(maxsize=128)
    def clean_short_line(line):
        return clean_text_line(line, ext, cfg)

    for raw in iter(lambda: source.readline(MAX_LINE + 2), ""):
        stats.add(raw)
        line = raw.removesuffix("\n").removesuffix("\r")
        long_line = len(line) > MAX_LINE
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
                raw = source.readline(MAX_LINE + 2)
                if not raw:
                    break
                stats.add(raw)
                yield raw.removesuffix("\n").removesuffix("\r")
            emitted = True
            if kind != "text" and raw.endswith(("\r", "\n")):
                # Non-text formats are passed through with normalized line endings.
                yield "\n"
                emitted = False
            continue

        if not protected and not tree:
            line = clean_short_line(line) if len(line) <= 256 else clean_text_line(line, ext, cfg)
            if not line:
                if count:
                    yield ("\n" if emitted else "") + _repeat_line(previous, count, label)
                    emitted, count = True, 0
                if emitted:
                    blanks = min(cfg.blank_text, blanks + 1)
                continue
        if is_control(line.lstrip("\\")) or line.lstrip("\\") == LITERAL:
            line = "\\" + line
        packable = (cfg.collapse_dups and not protected and not tree and not line.startswith("\\")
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


def stream_dictionary(body, cfg, tags, hint, lang):
    """Mine complete repeated lines from a fixed prefix and replay the body."""
    sample = body.read(SAMPLE_SIZE)
    # Do not count a partial last row, literal controls, or RLE tags as phrases.
    lines = sample.rsplit("\n", 1)[0].split("\n") if "\n" in sample else []
    counts = Counter(line for line in lines if 16 <= len(line) <= 256 and "[" not in line)
    candidates = [(line, n) for line, n in counts.most_common(128)
                  if n >= cfg.min_count and (n - 1) * (est_tokens(line) - 3) > cfg.min_gain + 8]
    body.seek(0)
    if not candidates:
        return [], "", iter(()), [0]
    available = list(_MARKERS)
    for part in chunks(body):
        available = [marker for marker in available if marker not in part]
        if not available:
            break
    body.seek(0)
    if not available:
        return [], "", iter(()), [0]
    marker = available[0]
    table = {text: to_b36(index) for index, (text, _) in enumerate(candidates)}
    header = [f"[{tags['dictionary']}] {marker}\n"]
    header.extend(f"{marker}{tag}={line}\n" for line, tag in table.items())
    if hint:
        message = ("Replace each marker in the text with its dictionary entry." if lang == "en"
                   else "Замените каждую метку в тексте её значением из словаря.")
        header.append(f"# {message}\n")
    uses = [0]

    def replace():
        literal = False
        continued = False
        for raw in iter(lambda: body.readline(MAX_LINE + 1), ""):
            line = raw.removesuffix("\n")
            if not literal and not continued and (tag := table.get(line)) is not None:
                uses[0] += 1
                yield marker + tag + ("\n" if raw.endswith("\n") else "")
            else:
                yield raw
            if raw.endswith("\n"):
                if literal:
                    literal = False
                elif not continued and line == LITERAL:
                    literal = True
                continued = False
            else:
                continued = True

    return header, marker, replace(), uses
