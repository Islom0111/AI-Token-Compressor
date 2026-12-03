from __future__ import annotations

import heapq
import logging
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from functools import lru_cache
from os.path import commonprefix

from .config import ModeCfg, ProgressFn
from .deps import get_encoder, get_gemini_encoder
from .tokens import phrase_cost, replacement_cost

_WORD_RE = re.compile(r"\w+")
_MARKERS = ["§", "¤", "¦", "‡", "¶", "†", "‰", "¬"]
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"
MAX_GAP = 8
_SEL_TAG_COST = 2.5
_MAX_WORD_POSITIONS = 100_000
_MAX_CANDIDATE_POSITIONS = 300_000
_MAX_PHRASE_CHARS = 1024
FIXED_WIDTH = 3
_MAX_PREFIX = 48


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
    used = set(text)
    for cp in range(0xE000, 0xF900):
        if chr(cp) not in used:
            return chr(cp)
    return ""


def fixed_tag(rank: int) -> str:
    if rank < 1000:
        return f"{rank:03d}"
    rank -= 1000
    # Group remaining tags by the position of their first letter.
    for digits in range(FIXED_WIDTH - 1, -1, -1):
        tail = FIXED_WIDTH - digits - 1
        block = 36 ** tail
        group = 10 ** digits * 26 * block
        if rank < group:
            prefix, rest = divmod(rank, 26 * block)
            letter, suffix = divmod(rest, block)
            return ((f"{prefix:0{digits}d}" if digits else "") + _B36[10 + letter]
                    + (to_b36(suffix).rjust(tail, "0") if tail else ""))
        rank -= group
    raise ValueError("Fixed-width dictionary rank exceeds capacity")


def dictionary_width(entries) -> int:
    # The initial rank has leading zeros only for internally built fixed tags.
    return FIXED_WIDTH if entries and entries[0][0] == fixed_tag(0) else 0


def tag_pattern(width: int) -> str:
    return rf"[0-9a-z]{{{width}}}" if width else r"[0-9a-z]+"


def expand_dictionary(body: str, entries: list, marker: str, *, width: int | None = None) -> str:
    table = {tag: phrase for tag, phrase in entries}
    if not marker:
        return body
    if width is None:
        width = dictionary_width(list(table.items()))
    rx = re.compile(re.escape(marker) + f"({tag_pattern(width)})")
    return rx.sub(lambda m: table[m.group(1)], body)


def build_dictionary(text: str, cfg: ModeCfg, progress: ProgressFn = None, *, tokenizer: str = "o200k",
                     fixed: bool = False):
    """Pack bounded word windows into one dictionary, keeping the tuple API."""
    marker = pick_marker(text)
    if not marker:
        return text, [], ""
    starts, ends = [], []
    parts, table = [], {}
    offset = 0
    entry_limit = min(cfg.max_entries, 36 ** FIXED_WIDTH)
    pattern = re.compile(re.escape(marker) + f"({tag_pattern(FIXED_WIDTH)})")

    def pack_window(end):
        window = text[offset:end]
        body, entries, _ = _build_window(window, cfg, None, tokenizer, marker, starts, ends, fixed=True)
        if not entries:
            parts.append(window)
            return
        occurrences = defaultdict(list)
        for match in pattern.finditer(body):
            occurrences[match[1]].append(match.span())
        phrases, replacements = dict(entries), {}
        for tag, phrase in entries:
            new_entry = phrase not in table
            if new_entry and len(table) >= entry_limit:
                continue
            assigned = fixed_tag(len(table)) if new_entry else table[phrase]
            label = marker + assigned
            gain = 0.0
            if new_entry:
                before, after = replacement_cost("\n", f"\n{label}={phrase}\n", tokenizer)
                gain = before - after
            profitable = []
            for start, end in occurrences[tag]:
                left = body[max(0, start - 1):start]
                right = body[end:end + 1]
                before, after = replacement_cost(left + phrase + right, left + label + right, tokenizer)
                if before > after:
                    gain += before - after
                    profitable.append(start)
            if gain > 0 and gain >= cfg.min_gain:
                table[phrase] = assigned
                replacements.update((start, label) for start in profitable)
        parts.append(pattern.sub(lambda match: replacements.get(match.start(), phrases[match[1]]), body))

    for match in _WORD_RE.finditer(text):
        if len(starts) == _MAX_WORD_POSITIONS:
            if progress:
                progress(match.start() / len(text), "Packing dictionary windows…")
            pack_window(match.start())
            offset = match.start()
            starts, ends = [], []
        starts.append(match.start() - offset)
        ends.append(match.end() - offset)
    if not offset:
        return _build_window(text, cfg, progress, tokenizer, marker, starts, ends, fixed)
    pack_window(len(text))
    return ("".join(parts), [(tag, phrase) for phrase, tag in table.items()], marker) if table else (text, [], "")


def _prefix_candidates(keys, occupied, cfg, cost, marker):
    positions = {}
    for index, word in enumerate(keys):
        if not occupied[index] and 9 <= len(word) <= 128 and word.isalpha():
            positions.setdefault(word, []).append(index)
    words = sorted(positions)
    prefixes = set()
    for left, right in zip(words, words[1:]):
        # Keep at least one suffix character in both forms.
        prefix = commonprefix((left, right))[:min(len(left) - 1, len(right) - 1, _MAX_PREFIX)]
        if len(prefix) >= 8:
            prefixes.add(prefix)
    candidates = {}
    for word in words:
        for length in range(8, min(len(word) - 1, _MAX_PREFIX) + 1):
            prefix = word[:length]
            if prefix in prefixes:
                candidates.setdefault(prefix, []).append(word)

    label = marker + fixed_tag(0)
    ranked = []
    for prefix, variants in candidates.items():
        if len(variants) < 2:
            continue
        savings = [(word, cost(" " + word) - cost(" " + label + word[len(prefix):])) for word in variants]
        savings = [(word, saved) for word, saved in savings if saved >= cfg.min_per_use]
        header = cost(f"\n{label}={prefix}\n")
        gain = sum(len(positions[word]) * saved for word, saved in savings) - header
        if len(savings) >= 2 and gain >= cfg.min_gain:
            ranked.append((gain, prefix, savings, header))
    for _, prefix, savings, header in sorted(ranked, reverse=True):
        free = [(word, saved, [i for i in positions[word] if not occupied[i]]) for word, saved in savings]
        free = [(saved, indexes) for _, saved, indexes in free if indexes]
        if (len(free) < 2 or sum(len(indexes) for _, indexes in free) < cfg.min_count
                or sum(saved * len(indexes) for saved, indexes in free) - header < cfg.min_gain):
            continue
        indexes = [i for _, indices in free for i in indices]
        for index in indexes:
            occupied[index] = 1
        yield prefix, indexes


def _build_window(text, cfg, progress, tokenizer, marker, starts, ends, fixed=False):
    def prog(p: float, msg: str) -> None:
        if progress:
            progress(p, msg)

    W = len(starts)
    if W < 12:
        return text, [], ""

    link = bytearray(W)
    find = text.find
    full_lines: dict = {}
    line_start = 0
    for i in range(W - 1):
        a, b = ends[i], starts[i + 1]
        if b - a <= MAX_GAP and find("\n", a, b) == -1:
            link[i] = 1
        elif cfg.dense_dictionary and find("\n", a, b) != -1:
            if i + 1 - line_start > cfg.max_words and a - starts[line_start] <= _MAX_PHRASE_CHARS:
                phrase = text[starts[line_start]:a]
                full_lines.setdefault(phrase, []).append(line_start)
            line_start = i + 1
    if (cfg.dense_dictionary and W - line_start > cfg.max_words
            and ends[-1] - starts[line_start] <= _MAX_PHRASE_CHARS):
        phrase = text[starts[line_start]:ends[-1]]
        full_lines.setdefault(phrase, []).append(line_start)
    reach = list(range(W))
    for i in range(W - 2, -1, -1):
        if link[i]:
            reach[i] = reach[i + 1]

    encoder = get_gemini_encoder() if tokenizer == "gemini" else get_encoder()
    encode = None if encoder is None else (encoder.encode_as_ids if tokenizer == "gemini" else encoder.encode_ordinary)

    @lru_cache(maxsize=16_384)
    def cost_of(value: str) -> float:
        if encode is not None:
            try:
                return len(encode(value))
            except (ValueError, RuntimeError, UnicodeError, MemoryError):
                pass
        return phrase_cost(value, tokenizer=tokenizer)

    TAG = cost_of(" " + marker + (fixed_tag(0) if fixed else "0")) if fixed or encode or tokenizer == "gemini" else (
        2.0 if cfg.dense_dictionary else _SEL_TAG_COST)

    def gain(count: int, cost: float, tag: float = TAG) -> float:
        return count * (cost - tag) - (cost + tag + 2)

    @lru_cache(maxsize=16_384)
    def candidate_cost(key: str) -> float:
        return cost_of(" " + key)

    def coarse(key: str, count: int):
        cost = candidate_cost(key)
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

    prog(0.05, "Словарь: слова…")
    keys1 = [text[s:e] if e - s <= _MAX_PHRASE_CHARS else "" for s, e in zip(starts, ends)]
    cnt1 = Counter(keys1)
    freq_prev = bytearray(W)
    active: list = []
    ok1: dict = {}
    for k, c in cnt1.items():
        if k and c >= cfg.min_count:
            cost = coarse(k, c)
            if cost is not None:
                ok1[k] = cost
    for i, k in enumerate(keys1):
        if k and cnt1[k] >= cfg.min_count:
            freq_prev[i] = 1
            active.append(i)
            if k in ok1:
                cand_pos.setdefault(k, []).append(i)
    for k, cost in ok1.items():
        cand_cost[k] = cost
        cand_n[k] = 1
    del cnt1

    candidate_positions = sum(map(len, cand_pos.values()))
    # A repeated phrase must have a repeated prefix and suffix of length n - 1.
    for n in range(2, cfg.max_words + 1):
        if not active or candidate_positions + len(active) > _MAX_CANDIDATE_POSITIONS:
            break
        prog(0.05 + 0.40 * n / cfg.max_words, f"Словарь: фразы из {n} слов…")
        idx: list = []
        keys: list = []
        for i in active:
            j = i + n - 1
            if j < W and reach[i] >= j and freq_prev[i + 1] and ends[j] - starts[i] <= _MAX_PHRASE_CHARS:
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
                    candidate_positions += 1
        for k, cost in ok.items():
            cand_cost[k] = cost
            cand_n[k] = n
        freq_prev, active = freq_cur, new_active
        del idx, keys, cnt, good, ok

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
        # Overlaps can lower the gain enough for another candidate to rank higher.
        if heap and g < -heap[0][0] - 1e-9:
            cand_pos[k] = free
            heapq.heappush(heap, (-g, k))
            continue
        for i in free:
            occupied[i:i + n] = b"\x01" * n
        chosen[k] = (free, n)

    items = sorted(chosen.items(), key=lambda kv: (-len(kv[1][0]), kv[0]))

    def tag_for(rank: int) -> str:
        if fixed:
            return fixed_tag(rank)
        return str(rank) if cfg.dense_dictionary else to_b36(rank)

    def final_tag_cost(rank: int) -> float:
        if fixed or encode or tokenizer == "gemini":
            return cost_of(" " + marker + tag_for(rank))
        if cfg.dense_dictionary:
            # o200k_base encodes up to three digits as one token.
            return 2.0 if rank < 1000 else 3.0
        return tag_tokens(rank)

    def profitable_items(candidates):
        kept = []
        for phrase, (positions, words) in candidates:
            rank = len(kept)
            token_gain = gain(len(positions), cand_cost[phrase], final_tag_cost(rank))
            if encode is not None:
                label = marker + tag_for(rank)
                # Space, line start and punctuation can tokenize the same label differently.
                token_gain = cost_of("\n") - cost_of(f"\n{label}={phrase}\n")
                for i in positions:
                    left = text[max(0, starts[i] - 1):starts[i]]
                    end = ends[i + words - 1]
                    right = text[end:end + 1]
                    token_gain += cost_of(left + phrase + right) - cost_of(left + label + right)
            if token_gain > 0:
                kept.append((phrase, (positions, words)))
        return kept

    items = profitable_items(items)
    occupied = bytearray(W)
    for _, (positions, words) in items:
        for i in positions:
            occupied[i:i + words] = b"\x01" * words
    prefixes = []
    if len(items) < cfg.max_entries:
        for prefix, positions in _prefix_candidates(keys1, occupied, cfg, cost_of, marker):
            prefixes.append((prefix, positions))
            if len(items) + len(prefixes) == cfg.max_entries:
                break
    if prefixes and not fixed:
        fixed = True
        items = profitable_items(items)
    if not items and not prefixes:
        return text, [], ""

    prog(0.75, "Словарь: подстановка…")
    entries: list = []
    repl: list = []
    for rank, (k, (pos, n)) in enumerate(items):
        tag = tag_for(rank)
        entries.append((tag, k))
        t = marker + tag
        for i in pos:
            repl.append((starts[i], ends[i + n - 1], t))
    for prefix, positions in prefixes:
        tag = fixed_tag(len(entries))
        entries.append((tag, prefix))
        for i in positions:
            repl.append((starts[i], starts[i] + len(prefix), marker + tag))
    repl.sort()
    out, last = [], 0
    for a, b, t in repl:
        out.append(text[last:a])
        out.append(t)
        last = b
    out.append(text[last:])
    return "".join(out), entries, marker


def apply_dictionary(text: str, cfg: ModeCfg, logger: logging.Logger, progress: ProgressFn = None,
                     *, tokenizer: str = "o200k"):
    """Строит словарь и ПРОВЕРЯЕТ обратимость. -> (body, entries, marker, uses, fallback)"""
    body, entries, marker = build_dictionary(text, cfg, progress, tokenizer=tokenizer)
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
    uses = sum(1 for _ in re.finditer(re.escape(marker) + tag_pattern(dictionary_width(entries)), body))
    return body, entries, marker, uses, False
