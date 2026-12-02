from __future__ import annotations

import heapq
import logging
import re
from bisect import bisect_left
from collections import Counter
from functools import lru_cache

from .config import ModeCfg, ProgressFn
from .deps import get_encoder, get_gemini_encoder
from .tokens import phrase_cost

_WORD_RE = re.compile(r"\w+")
_MARKERS = ["§", "¤", "¦", "‡", "¶", "†", "‰", "¬"]
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"
MAX_GAP = 8
_SEL_TAG_COST = 2.5
_MAX_WORD_POSITIONS = 100_000
_MAX_CANDIDATE_POSITIONS = 300_000
_MAX_PHRASE_CHARS = 1024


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


def expand_dictionary(body: str, entries: list, marker: str) -> str:
    table = {tag: phrase for tag, phrase in entries}
    rx = re.compile(re.escape(marker) + r"([0-9a-z]+)")
    return rx.sub(lambda m: table[m.group(1)], body)


def build_dictionary(text: str, cfg: ModeCfg, progress: ProgressFn = None, *, tokenizer: str = "o200k"):
    """-> (новый_текст, [(тег, фраза)], маркер). Если выгодных повторов нет — текст без изменений."""
    def prog(p: float, msg: str) -> None:
        if progress:
            progress(p, msg)

    starts: list = []
    ends: list = []
    for m in _WORD_RE.finditer(text):
        if len(starts) == _MAX_WORD_POSITIONS:
            return text, [], ""
        starts.append(m.start())
        ends.append(m.end())
    W = len(starts)
    if W < 12:
        return text, [], ""
    marker = pick_marker(text)
    if not marker:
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

    TAG = cost_of(" " + marker + "0") if encode or tokenizer == "gemini" else (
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
    del keys1, cnt1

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

    if not cand_pos:
        return text, [], ""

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
        return str(rank) if cfg.dense_dictionary else to_b36(rank)

    def final_tag_cost(rank: int) -> float:
        if encode or tokenizer == "gemini":
            return cost_of(" " + marker + tag_for(rank))
        if cfg.dense_dictionary:
            # o200k_base encodes up to three digits as one token.
            return 2.0 if rank < 1000 else 3.0
        return tag_tokens(rank)

    kept = []
    for phrase, (positions, words) in items:
        rank = len(kept)
        token_gain = gain(len(positions), cand_cost[phrase], final_tag_cost(rank))
        if encode is not None:
            label = marker + tag_for(rank)
            # Space, line start and punctuation can tokenize the same label differently.
            # Measure the local text on each side of the substitution and the entry row.
            header_cost = cost_of(f"\n{label}={phrase}\n") - cost_of("\n")
            token_gain = -header_cost
            for i in positions:
                left = text[max(0, starts[i] - 1):starts[i]]
                end = ends[i + words - 1]
                right = text[end:end + 1]
                token_gain += cost_of(left + phrase + right) - cost_of(left + label + right)
        if token_gain > 0:
            kept.append((phrase, (positions, words)))
    items = kept
    if not items:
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
    uses = sum(1 for _ in re.finditer(re.escape(marker) + r"[0-9a-z]+", body))
    return body, entries, marker, uses, False
