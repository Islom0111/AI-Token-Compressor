"""Compression, reversible output formatting, and result writing."""

from __future__ import annotations

import io
import logging
import math
import re
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
from itertools import chain, groupby
from pathlib import Path
from tempfile import TemporaryFile
from typing import Optional

from .cleaners.chat import clean_chat, looks_like_chat
from .cleaners.code import CODE_STYLES, clean_code, skeleton_code
from .cleaners.common import fenced_lines
from .cleaners.json_fmt import clean_json
from .cleaners.text import clean_text, compact_trees, expand_tree, iter_expand_tree
from .config import MODES, OUTPUT_DIRECTORY, TAGS, Options, ProgressFn, Result, Source, SourceItem
from .dictionary import FIXED_WIDTH, apply_dictionary, dictionary_width, expand_dictionary, tag_pattern
from .git_changes import changed_files
from .pathguard import (normalize_fs_path, open_text_stream, output_writer, read_text_file,
                        scan_files, validate_output, write_output)
from .streaming import (CHUNK_SIZE, LITERAL, MAX_LINE, SAMPLE_SIZE, STREAM_TEXT, STREAM_V3,
                        StreamDictionaryStats, StreamStats, chunks, clean_stream, stream_dictionary)
from .tokens import count_tokens, est_tokens


def _tag_alternatives(key: str) -> str:
    return "|".join(tags[key] for tags in TAGS.values())


_DICT = re.compile(rf"\[(?:{_tag_alternatives('dictionary')})\] (\S)(?: ({FIXED_WIDTH}))?")
_TEXT = {f"[{tags['text']}]" for tags in TAGS.values()}
_TEXT_V3 = {f"[{tags['text']} 3]" for tags in TAGS.values()}
_REPEAT = re.compile(rf"\[({_tag_alternatives('repeat')}) ×([1-9][0-9]*)\]")
_REPEATED_LINE = re.compile(rf"(.+) \[({_tag_alternatives('repeat')}) ×([1-9][0-9]*)\]")
_REPEAT_TAIL = re.compile(rf" \[(?:{_tag_alternatives('repeat')}) ×([1-9][0-9]*)\]$")
_BLOCK = re.compile(rf"\[({_tag_alternatives('block')}) #([1-9][0-9]*)\]")
_TREE = re.compile(rf"\[({_tag_alternatives('tree')}): [^\n]+\]")
_END_TAGS = {f"[/{tags[key]}]" for key in ("repeat", "block", "tree") for tags in TAGS.values()}


def _is_control(line: str, *, v3: bool = True) -> bool:
    if not line.endswith("]") and not line.startswith("["):
        return False
    dictionary = _DICT.fullmatch(line)
    return (line == STREAM_TEXT or line in _TEXT or line in _END_TAGS
            or v3 and (line == STREAM_V3 or line in _TEXT_V3)
            or dictionary is not None and (v3 or not dictionary[2])
            or any(pattern.fullmatch(line) for pattern in (_REPEAT, _REPEATED_LINE, _BLOCK, _TREE)))


def _escape(text: str) -> tuple[str, bool, bool]:
    lines = text.split("\n")
    changed = fixed_escapes = False
    for index, line in enumerate(lines):
        if _is_control(line.lstrip("\\")):
            lines[index] = "\\" + line
            changed = True
            fixed_escapes |= not _is_control(line.lstrip("\\"), v3=False)
    return ("\n".join(lines) if changed else text), changed, fixed_escapes


def _pack_lines(text: str, lang: str) -> str:
    out = []
    label = TAGS[lang]["repeat"]
    for (line, protected), group in groupby(fenced_lines(text)):
        count = sum(1 for _ in group)
        marker = f"{line} [{label} ×{count}]"
        if (count >= 3 and not protected and not line.startswith("\\")
                and "├── " not in line and "└── " not in line
                and len(line.strip()) >= 6 and len(marker) < (len(line) + 1) * count - 1):
            out.append(marker)
        else:
            out.extend([line] * count)
    return "\n".join(out)


def repeated_block(text: str) -> tuple[str, int]:
    """Find exact, adjacent copies of a complete line-delimited document."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    size = len(normalized)
    if size < 32:
        return text, 1
    widths = {1}
    for factor in range(2, math.isqrt(size) + 1):
        if size % factor == 0:
            widths.update((factor, size // factor))
    for width in sorted(widths):
        if normalized[width - 1] != "\n" or not normalized.startswith(normalized[:min(width, 1024)], width):
            continue
        block = normalized[:width]
        repeats = size // width
        batch = min(repeats, max(1, 1_048_576 // width))
        full, rest = divmod(repeats, batch)
        pattern = block * batch
        if (all(normalized.startswith(pattern, n * len(pattern)) for n in range(full))
                and normalized.endswith(block * rest)):
            return block[:-1], repeats
    return text, 1


def _load_source(target: Path, paths: tuple[Path, ...], logger: logging.Logger,
                 *, include_empty: bool = False) -> list[SourceItem]:
    if target.is_file():
        return [SourceItem(target.name, target.suffix, read_text_file(target))] if paths else []
    items = []
    for path in paths:
        try:
            text = read_text_file(path)
        except OSError as error:
            logger.warning("Could not read %s: %s", path, error)
            continue
        if include_empty or text.strip():
            items.append(SourceItem(path.relative_to(target).as_posix(), path.suffix, text))
    return items


def _kind(item: SourceItem, forced: str) -> str:
    if forced != "auto":
        return forced
    if item.ext.lower() == ".json":
        return "json"
    if item.ext.lower() in CODE_STYLES:
        return "code"
    return "chat" if looks_like_chat(item.text) else "text"


def _clean_document(text: str, ext: str, kind: str, opts: Options, ai=None) -> str:
    cfg = MODES[opts.mode]
    if kind == "code":
        if opts.skeleton:
            text = skeleton_code(text, ext)
        return clean_code(text, ext, cfg)
    if kind == "json":
        parsed = clean_json(text)
        return text if parsed is None else parsed
    if not opts.linguistic:
        return clean_chat(text, cfg, opts.lang) if kind == "chat" else clean_text(text, ext.lower(), cfg)

    from .cleaners.protection import frontmatter_end
    from .cleaners.semantic import clean_document, format_document, rewrite_document

    if ai is not None:
        text = rewrite_document(text, ai)
    end = frontmatter_end(text)
    frontmatter, prose = text[:end], text[end:]
    def clean(value):
        return clean_chat(value, cfg, opts.lang) if kind == "chat" else clean_text(value, ext.lower(), cfg)

    cleaned = format_document(prose, clean)
    return frontmatter.replace("\r\n", "\n").replace("\r", "\n") + clean_document(
        cleaned, opts, dialogue=kind == "text", frontmatter=False)


def _clean_items(items: list[SourceItem], opts: Options, progress: ProgressFn, ai=None) -> tuple[str, Counter, bool, bool]:
    cfg = MODES[opts.mode]
    tags = TAGS[opts.lang]
    types = Counter()
    documents = []
    structured = fixed_escapes = False
    for index, item in enumerate(items, 1):
        kind = _kind(item, opts.ctype)
        text, count = item.text, 1
        if cfg.compact_tree and not (opts.linguistic and kind in {"text", "chat"}):
            text, count = repeated_block(text)
        cleaned = _clean_document(text, item.ext, kind, opts, ai)
        item.text = ""
        packed, escaped, v3 = _escape(cleaned)
        structured |= escaped
        fixed_escapes |= v3
        if kind == "text":
            if cfg.collapse_dups:
                packed = _pack_lines(packed, opts.lang)
            if cfg.compact_tree:
                packed = compact_trees(packed, opts.lang)
            structured |= packed != cleaned
        types[kind] += 1
        documents.append((item.name, packed, count))
        if progress and len(items) > 1 and index % 20 == 0:
            progress(0.12 + 0.10 * index / len(items), f"Cleaning files {index}/{len(items)}")

    occurrences = Counter(body for _, body, _ in documents) if cfg.compact_tree else Counter()
    references = {}
    parts = []
    for name, body, count in documents:
        if occurrences[body] > 1:
            number = references.get(body, len(references) + 1)
            header = f"[{tags['block']} #{number}]"
            footer = f"[/{tags['block']}]"
            repeats = occurrences[body] - 1
            # A shared definition and all of its uses must save space together.
            if body and repeats * (len(body) - len(header)) > len(header) + len(footer) + 2:
                if body in references:
                    body = header
                else:
                    references[body] = number
                    body = f"{header}\n{body}\n{footer}"
                structured = True
        if count > 1 and body:
            repeat = tags["repeat"]
            body = f"[{repeat} ×{count}]\n{body}\n[/{repeat}]"
            structured = True
        if len(items) > 1 or opts.diff is not None:
            display_name = name.replace("\n", "\\n").replace("\r", "\\r")
            body = f"=== [FILE: {display_name}] ===\n{body}"
        parts.append(body)
    return "\n".join(parts), types, structured, fixed_escapes


def _assemble(body: str, entries: list, marker: str, lang: str, hint: bool, structured: bool, fixed_escapes=False) -> str:
    tags = TAGS[lang]
    text_tag = f"[{tags['text']}{' 3' if fixed_escapes else ''}]"
    if entries:
        width = dictionary_width(entries)
        header = [f"[{tags['dictionary']}] {marker}" + (f" {width}" if width else "")]
        header.extend(f"{marker}{tag}={phrase}" for tag, phrase in entries)
        if hint:
            if width:
                message = (f"Replace each marker and its next {width} characters, leaving suffixes in place."
                           if lang == "en" else f"Замените метку и следующие {width} знака, оставив окончания на месте.")
            else:
                message = ("Replace each marker in the text with its dictionary entry." if lang == "en"
                           else "Замените каждую метку в тексте её значением из словаря.")
            header.append(f"# {message}")
        header.extend((text_tag, body))
        return "\n".join(header)
    return f"{text_tag}\n{body}" if structured else body


def _expand_structure(body: str, *, v3: bool = False) -> str:
    rows = iter(body.split("\n"))
    definitions = {}

    def read(end: Optional[str] = None) -> list[str]:
        out = []
        for line in rows:
            if line == end:
                return out
            if line.startswith("\\") and _is_control(line.lstrip("\\"), v3=v3):
                out.append(line[1:])
            elif match := _TREE.fullmatch(line):
                footer = f"[/{match[1]}]"
                tree_rows = []
                for row in rows:
                    if row == footer:
                        break
                    tree_rows.append(row)
                else:
                    raise ValueError(f"Missing {footer}")
                out.extend(expand_tree(tree_rows))
            elif match := _REPEAT.fullmatch(line):
                out.extend(read(f"[/{match[1]}]") * int(match[2]))
            elif match := _REPEATED_LINE.fullmatch(line):
                out.extend([match[1]] * int(match[3]))
            elif match := _BLOCK.fullmatch(line):
                key = (match[1], match[2])
                if key not in definitions:
                    definitions[key] = read(f"[/{match[1]}]")
                out.extend(definitions[key])
            elif line in _END_TAGS:
                raise ValueError(f"Unexpected closing tag: {line}")
            else:
                out.append(line)
        if end is not None:
            raise ValueError(f"Missing {end}")
        return out

    return "\n".join(read())


def decompress(text: str) -> str:
    """Expand dictionary, block and tree tags into the cleaned text."""
    head, separator, body = text.partition("\n")
    if _has_stream_header(head.rstrip("\r"), body[:SAMPLE_SIZE]):
        return "".join(_expand_stream(io.StringIO(text), StreamStats()))
    if head.endswith("\r"):
        head = head[:-1]
        body = body.replace("\r\n", "\n")
    dictionary = _DICT.fullmatch(head)
    v3 = head in _TEXT_V3
    if dictionary is None and head not in _TEXT and not v3:
        return text
    if not separator:
        raise ValueError("Missing compressed text body")
    if dictionary:
        marker = dictionary[1]
        width = int(dictionary[2] or 0)
        lines = body.split("\n")
        entries = {}
        for index, line in enumerate(lines):
            if line in _TEXT or line in _TEXT_V3:
                v3 = bool(width) or line in _TEXT_V3
                body = "\n".join(lines[index + 1:])
                break
            if line.startswith("# "):
                continue
            tag, equals, phrase = line.partition("=")
            if (not equals or not tag.startswith(marker) or not re.fullmatch(tag_pattern(width), tag[1:])
                    or tag[1:] in entries or not phrase):
                raise ValueError("Invalid dictionary entry")
            entries[tag[1:]] = phrase
        else:
            raise ValueError("Missing dictionary text tag")
        if not entries:
            raise ValueError("Missing dictionary entries")
        try:
            body = expand_dictionary(body, entries.items(), marker, width=width)
        except KeyError as error:
            raise ValueError(f"Unknown dictionary entry: {marker}{error.args[0]}") from error
    return _expand_structure(body, v3=v3)


def _output_path(output: Optional[str], filename: str) -> Path:
    if output is None:
        return Path.cwd() / OUTPUT_DIRECTORY / filename
    path = normalize_fs_path(output)
    return path / filename if path.is_dir() else path


STREAM_THRESHOLD = 16 * 1024 * 1024
STREAM_FILE_LIMIT = 2 * 1024 * 1024


def _has_stream_header(head: str, prefix: str) -> bool:
    if head in {STREAM_TEXT, STREAM_V3}:
        return True
    if _DICT.fullmatch(head):
        for line in prefix.splitlines():
            if line in _TEXT or line in _TEXT_V3 or line in {STREAM_TEXT, STREAM_V3}:
                return line in {STREAM_TEXT, STREAM_V3}
    return False


def _expand_stream(source, stats):
    """Expand bounded line records and copy literal lines in chunks."""
    read = source.readline
    head = stats.add(read(MAX_LINE + 128))
    first = head.rstrip("\r\n")
    dictionary = _DICT.fullmatch(first)
    v3 = first == STREAM_V3 or first in _TEXT_V3
    if first != STREAM_TEXT and first not in _TEXT and not v3 and not dictionary:
        yield head
        for part in chunks(source):
            yield stats.add(part)
        return
    if not head.endswith("\n"):
        raise ValueError("Missing compressed text body")
    streamed = first in {STREAM_TEXT, STREAM_V3}
    entries = {}
    lookup = None

    def read_dictionary(dictionary, scoped=False):
        entries = {}
        marker, width = dictionary.groups()
        pattern = tag_pattern(int(width)) if width else (r"[0-9]{2}" if scoped else tag_pattern(0))
        while raw := stats.add(read(CHUNK_SIZE)):
            line = raw.rstrip("\r\n")
            if line in {STREAM_TEXT, STREAM_V3} or not scoped and (line in _TEXT or line in _TEXT_V3):
                break
            if line.startswith("# "):
                continue
            tag, equals, phrase = line.partition("=")
            if (not equals or not tag.startswith(marker) or not re.fullmatch(pattern, tag[1:])
                    or tag[1:] in entries or not phrase):
                raise ValueError("Invalid dictionary entry")
            entries[tag[1:]] = phrase
        else:
            raise ValueError("Missing dictionary text tag")
        if not entries:
            raise ValueError("Missing dictionary entries")
        return entries, re.compile(re.escape(marker) + f"({pattern})"), line

    if dictionary:
        marker = dictionary[1]
        entries, lookup, label = read_dictionary(dictionary)
        streamed = label in {STREAM_TEXT, STREAM_V3}
        v3 = bool(dictionary[2]) or label == STREAM_V3 or label in _TEXT_V3

    def substitute(line):
        if lookup is None:
            return line
        try:
            return lookup.sub(lambda match: entries[match[1]], line)
        except KeyError as error:
            raise ValueError(f"Unknown dictionary entry: {marker}{error.args[0]}") from error

    def long_record(raw):
        """Spool an unscoped row whose tag or repeat suffix can straddle reads."""
        escaped = raw.startswith("\\")
        carry = tail = ""
        newline = False
        max_tag = max(map(len, entries), default=0)
        with TemporaryFile(mode="w+t", encoding="utf-8", newline="\n") as row:
            while raw:
                newline = raw.endswith("\n")
                value = carry + raw.removesuffix("\n")
                start = max(0, len(value) - max_tag - 1)
                last = value.rfind(marker, start) if lookup is not None and not newline else -1
                stop = last if last != -1 else len(value)
                decoded = tail + substitute(value[:stop])
                row.write(decoded[:-MAX_LINE])
                tail, carry = decoded[-MAX_LINE:], value[stop:]
                if newline:
                    break
                raw = stats.add(read(CHUNK_SIZE))
            tail += substitute(carry)
            if newline and head.endswith("\r\n"):
                tail = tail.removesuffix("\r")
            repeat = _REPEAT_TAIL.search(tail)
            count = int(repeat[1]) if repeat and not escaped else 1
            row.write(tail[:repeat.start()] if repeat and not escaped else tail)
            for index in range(count):
                row.seek(0)
                if repeat and escaped:
                    row.read(1)
                for part in chunks(row):
                    yield part, True
                if newline or index + 1 < count:
                    yield "\n", True

    def rows():
        nonlocal entries, lookup, marker
        while raw := stats.add(read(CHUNK_SIZE)):
            if not streamed and v3 and len(raw) == CHUNK_SIZE and not raw.endswith("\n"):
                yield from long_record(raw)
                continue
            line = raw.removesuffix("\n")
            if head.endswith("\r\n") and raw.endswith("\r\n"):
                line = line[:-1]
            if streamed and line == LITERAL:
                raw = stats.add(read(CHUNK_SIZE))
                while raw:
                    yield raw.replace("\r\n", "\n") if head.endswith("\r\n") else raw, True
                    if raw.endswith("\n"):
                        break
                    raw = stats.add(read(CHUNK_SIZE))
                continue
            if streamed and line.startswith("["):
                if (inline := _DICT.fullmatch(line)) and (v3 or not inline[2]):
                    marker = inline[1]
                    entries, lookup, _ = read_dictionary(inline, scoped=True)
                    continue
                if line == STREAM_TEXT:
                    lookup = None
                    continue
            line = substitute(line)
            yield line + ("\n" if raw.endswith("\n") else ""), False

    yield from _expand_rows(rows(), streamed, v3=v3)


def _repeat_chunks(line, count, newline):
    row = line + "\n"
    batch = max(1, CHUNK_SIZE // len(row))
    remaining = count if newline else count - 1
    while remaining:
        size = min(batch, remaining)
        yield row * size
        remaining -= size
    if not newline:
        yield line


def _expand_rows(rows, streamed, *, v3=False):
    """Replay blocks from disk. Keep separators in the expanded row stream."""
    with TemporaryFile(mode="w+t", encoding="utf-8", newline="\n") as blocks:
        definitions = {}

        def replay(start, size):
            blocks.seek(start)
            while size:
                part = blocks.read(min(size, CHUNK_SIZE))
                size -= len(part)
                yield part

        def read(end=None):
            for raw, literal in rows:
                if literal:
                    yield raw
                    continue
                line = raw.removesuffix("\n")
                newline = raw.endswith("\n")
                if line == end:
                    return newline
                if line.startswith("\\") and (_is_control(line.lstrip("\\"), v3=v3) or
                                                streamed and line.lstrip("\\") == LITERAL):
                    yield raw[1:]
                elif match := _REPEATED_LINE.fullmatch(line):
                    yield from _repeat_chunks(match[1], int(match[3]), newline)
                elif match := _TREE.fullmatch(line):
                    footer = f"[/{match[1]}]"
                    def tree_rows():
                        nonlocal newline
                        for part, _ in rows:
                            row = part.removesuffix("\n")
                            if row == footer:
                                newline = part.endswith("\n")
                                return
                            yield row
                        raise ValueError(f"Missing {footer}")

                    first = True
                    for tree_line in iter_expand_tree(tree_rows()):
                        yield ("" if first else "\n") + tree_line
                        first = False
                    if newline and not first:
                        yield "\n"
                elif (match := _REPEAT.fullmatch(line)) or (match := _BLOCK.fullmatch(line)):
                    key = match.groups()
                    is_repeat = _REPEAT.fullmatch(line) is not None
                    if is_repeat or key not in definitions:
                        with TemporaryFile(mode="w+t", encoding="utf-8", newline="\n") as body:
                            contents = read(f"[/{match[1]}]")
                            length = 0
                            while True:
                                try:
                                    part = next(contents)
                                except StopIteration as stop:
                                    newline = stop.value
                                    break
                                body.write(part)
                                length += len(part)
                            blocks.seek(0, 2)
                            start = blocks.tell()
                            body.seek(0)
                            for part in chunks(body):
                                blocks.write(part)
                        if not is_repeat:
                            definitions[key] = (start, length)
                    else:
                        start, length = definitions[key]
                    if length:
                        repetitions = int(match[2]) if is_repeat else 1
                        for index in range(repetitions):
                            last = index + 1 == repetitions and not newline
                            yield from replay(start, length - int(last))
                elif line in _END_TAGS:
                    raise ValueError(f"Unexpected closing tag: {line}")
                else:
                    yield raw
            if end is not None:
                raise ValueError(f"Missing {end}")

        yield from read()


def _stream_rows(cleaned):
    rows = cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for index, row in enumerate(rows):
        if index:
            yield "\n"
        if len(row) > MAX_LINE:
            yield LITERAL + "\n"
        elif _is_control(row.lstrip("\\")) or row.lstrip("\\") == LITERAL:
            yield "\\"
        yield row


def _run_stream(target, paths, base, opts, logger, progress, start, expand, output_stream, ai):
    before = StreamStats(opts.tokenizer, complete=opts.budget is not None)
    after = StreamStats(opts.tokenizer, complete=opts.budget is not None)
    types = Counter()
    dictionary_stats = StreamDictionaryStats()
    files = 0
    ext = target.suffix.lower() if target.is_file() else ""
    suffix = "_expanded" if expand else f"_compressed-{opts.mode}"
    if progress:
        progress(0.12, "Streaming content…")
    with ExitStack() as stack:
        if expand:
            source = stack.enter_context(open_text_stream(target))
            parts = _expand_stream(source, before)
            files = 1
            types["expanded"] = 1
        else:
            body = stack.enter_context(TemporaryFile(mode="w+t", encoding="utf-8", newline="\n"))
            bundled = len(paths) > 1 or opts.diff is not None
            for path in paths:
                with open_text_stream(path, newline="") as source:
                    head = source.read(30000)
                    if target.is_dir() and opts.diff is None and not head.strip():
                        has_content = bool(head) and any(part.strip() for part in chunks(source))
                        if not has_content:
                            continue
                    source.seek(0)
                    kind = _kind(SourceItem(path.name, path.suffix, head), opts.ctype)
                    if files:
                        body.write("\n")
                        before.add("\n")
                    if bundled:
                        name = path.relative_to(target).as_posix() if target.is_dir() else path.name
                        name = name.replace("\n", "\\n").replace("\r", "\\r")
                        body.write(f"=== [FILE: {name}] ===\n")
                    parts = None
                    if (kind != "text" or opts.linguistic) and path.stat().st_size <= STREAM_FILE_LIMIT:
                        original = source.read(STREAM_FILE_LIMIT + 1)
                        if len(original) <= STREAM_FILE_LIMIT:
                            before.add(original)
                            cleaned = _clean_document(original, path.suffix, kind, opts, ai)
                            parts = _stream_rows(cleaned)
                        else:
                            source.seek(0)
                    if parts is None:
                        parts = clean_stream(source, before, path.suffix.lower(), kind, opts, _is_control, ai=ai)
                    body.writelines(parts)
                    files += 1
                    types[kind] += 1
                    ext = path.suffix.lower() if files == 1 else ""
            if not files:
                raise ValueError(f"No readable, non-empty text files in {target}")
            body.seek(0)
            packed = (stream_dictionary(body, MODES[opts.mode], TAGS[opts.lang], opts.hint,
                                        opts.lang, dictionary_stats, opts.tokenizer) if opts.use_dict else chunks(body))
            parts = chain((STREAM_V3 + "\n",), packed)

        ext = ext if ext in {".md", ".markdown", ".txt"} else ".txt"
        path = _output_path(opts.output, f"{base}{suffix}{ext}")
        if opts.write or opts.output:
            validate_output(path, paths)
        def emit(destination):
            for part in parts:
                after.add(part)
                if destination is not None:
                    destination.write(part)

        if opts.write:
            with output_writer(path, paths) as destination:
                emit(destination)
            logger.info("Saved %s", path)
        else:
            emit(output_stream)
        text = ""
        if after.bytes <= SAMPLE_SIZE:
            text = after.sample.getvalue()
    if progress:
        progress(1.0, "Done")
    return Result(output_path=str(path), text=text, orig_bytes=before.bytes, new_bytes=after.bytes,
                  tok_before=before.tokens(), tok_after=after.tokens(), files=files, types=dict(types),
                  seconds=time.perf_counter() - start, dict_entries=dictionary_stats.entries,
                  dict_uses=dictionary_stats.uses, dict_marker=dictionary_stats.marker,
                  source_paths=paths, streamed=True, mode=opts.mode, tokenizer=opts.tokenizer,
                  skeleton=opts.skeleton, budget=opts.budget)


def run_job(src: Source, opts: Options, logger: logging.Logger, progress: ProgressFn = None,
            *, expand: bool = False, output_stream=None) -> Result:
    if opts.diff is not None and (expand or src.path is None):
        raise ValueError("--diff requires a Git worktree path and compression mode.")
    compressor = cache = None

    def rewrite(value):
        nonlocal compressor
        if not value.strip():
            return value
        if compressor is None:
            from .ai import AICompressor

            compressor = AICompressor(opts, cache=cache)
        return compressor.rewrite(value)

    ai = rewrite if opts.ai_enabled and not expand else None
    if opts.budget is None:
        return _run_job(src, opts, logger, progress, expand=expand, output_stream=output_stream, ai=ai)
    if expand or opts.budget <= 0:
        raise ValueError("A token budget must be positive and requires compression mode.")

    start = time.perf_counter()
    stages = [(mode, False) for mode in ("high", "max", "brutal")]
    if opts.skeleton:
        stages.append(("brutal", True))
    with ExitStack() as stack:
        if ai is not None:
            cache = stack.enter_context(TemporaryFile(mode="w+b"))
        best_output, trial_output = (stack.enter_context(TemporaryFile(mode="w+t", encoding="utf-8", newline="\n"))
                                     for _ in range(2))
        best = None
        for index, (mode, skeleton) in enumerate(stages):
            trial_output.seek(0)
            trial_output.truncate()

            def report(value, message):
                if progress:
                    progress((index + value) / len(stages), f"{mode}: {message}")

            result = _run_job(src, replace(opts, mode=mode, skeleton=skeleton, write=False),
                              logger, report, expand=False, output_stream=trial_output, ai=ai)
            if result.budget_met or best is None or result.tok_after < best.tok_after:
                best, best_output, trial_output = result, trial_output, best_output
            if result.budget_met:
                break

        best_output.seek(0)
        if opts.write:
            with output_writer(Path(best.output_path), best.source_paths) as destination:
                destination.writelines(chunks(best_output))
            logger.info("Saved %s", best.output_path)
        elif output_stream is not None:
            for part in chunks(best_output):
                output_stream.write(part)
        best.seconds = time.perf_counter() - start
        if progress:
            progress(1.0, "Done")
        return best


def _run_job(src, opts, logger, progress, *, expand, output_stream, ai):
    start = time.perf_counter()
    if expand and src.path is not None and src.path.is_dir():
        raise ValueError("Expansion accepts a single file or stdin.")
    if progress:
        progress(0.02, "Reading input…")
    if src.path is None:
        items, base, paths = [SourceItem(src.name, Path(src.name).suffix or ".txt", src.text or "")], src.name, ()
    else:
        target = src.path.resolve(strict=True)
        if opts.diff is not None:
            root, candidates = changed_files(target, opts.diff)
            base = f"{target.stem or 'directory'}_diff"
            paths = tuple(scan_files(root, opts.include_secrets, logger, candidates=candidates))
        elif target.is_file():
            base, paths = target.stem, (target,)
        elif target.is_dir():
            base, paths = f"{target.name or 'directory'}_bundle", tuple(scan_files(target, opts.include_secrets, logger))
        else:
            raise ValueError(f"Expected a file or directory: {target}")
        size = 0
        for path in paths:
            try:
                size += path.stat().st_size
            except OSError:
                if target.is_file():
                    raise
        streaming = size >= STREAM_THRESHOLD
        if expand and not streaming:
            with open_text_stream(target) as stream:
                first = stream.readline(MAX_LINE).rstrip("\r\n")
                streaming = _has_stream_header(first, stream.read(SAMPLE_SIZE) if _DICT.fullmatch(first) else "")
        if streaming:
            return _run_stream(target, paths, base, opts, logger, progress, start, expand, output_stream, ai)
        items = _load_source(target, paths, logger, include_empty=opts.diff is not None)
        if not items and opts.diff is None:
            raise ValueError(f"No readable, non-empty text files in {target}")
    original = "\n".join(item.text for item in items)
    orig_bytes = len(original.encode("utf-8"))
    before, exact_before = count_tokens(original, opts.tokenizer)
    ext = items[0].ext.lower() if len(items) == 1 else ""
    if ext not in {".md", ".markdown", ".txt"}:
        ext = ".txt"
    suffix = "_expanded" if expand else f"_compressed-{opts.mode}"
    path = _output_path(opts.output, f"{base}{suffix}{ext}")
    if opts.write or opts.output:
        validate_output(path, paths)

    entries, marker, uses, fallback = [], "", 0, False
    if expand:
        final = decompress(original)
        types = Counter({"expanded": 1})
    else:
        # Keep the source only when an exact count might need an estimated counterpart.
        if not exact_before:
            del original
        if progress:
            progress(0.12, "Cleaning content…")
        cleaned, types, structured, fixed_escapes = _clean_items(items, opts, progress, ai)
        final = _assemble(cleaned, [], "", opts.lang, False, structured, fixed_escapes)
        if opts.use_dict:
            def dictionary_progress(value: float, message: str) -> None:
                if progress:
                    progress(0.25 + 0.65 * value, message)

            body, entries, marker, uses, fallback = apply_dictionary(
                cleaned, MODES[opts.mode], logger, dictionary_progress, tokenizer=opts.tokenizer)
            if entries:
                candidate = _assemble(body, entries, marker, opts.lang, opts.hint, structured, fixed_escapes)
                dict_score, dict_exact = count_tokens(candidate, opts.tokenizer)
                plain_score, plain_exact = count_tokens(final, opts.tokenizer)
                if dict_exact != plain_exact:
                    dict_score, plain_score = est_tokens(candidate, opts.tokenizer), est_tokens(final, opts.tokenizer)
                if dict_score >= plain_score:
                    logger.info("Dictionary skipped because its header uses up the token savings.")
                    entries, marker, uses = [], "", 0
                else:
                    final = candidate

    if progress:
        progress(0.94, "Counting tokens…")
    after, exact_after = count_tokens(final, opts.tokenizer)
    if exact_before != exact_after:
        if exact_before:
            before = est_tokens(original, opts.tokenizer)
        else:
            after = est_tokens(final, opts.tokenizer)
    if opts.write:
        write_output(path, final, paths)
        logger.info("Saved %s", path)
    elif output_stream is not None:
        output_stream.write(final)
    result = Result(
        output_path=str(path), text=final, orig_bytes=orig_bytes,
        new_bytes=len(final.encode("utf-8")), tok_before=before, tok_after=after,
        exact_tokens=exact_before and exact_after, dict_entries=len(entries), dict_uses=uses,
        files=len(items), types=dict(types), seconds=time.perf_counter() - start,
        dict_fallback=fallback, dict_marker=marker, source_paths=paths,
        mode=opts.mode, tokenizer=opts.tokenizer, skeleton=opts.skeleton, budget=opts.budget,
    )
    if progress:
        progress(1.0, "Done")
    return result
