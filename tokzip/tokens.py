from __future__ import annotations

import math
import re
from collections import Counter
from functools import lru_cache

from .deps import get_encoder


_PIECE_RE = re.compile(r"[A-Za-z]+|[0-9]+|[А-Яа-яЁё]+|[^\W\d_]+|\S")
EXACT_LIMIT = 4_000_000
_LONG_RUN = re.compile(r"\s{4097}|\S{4097}")


@lru_cache(maxsize=16_384)
def _piece_cost(p: str, dense: bool = False) -> float:
    n = len(p)
    c = p[0]
    if c.isdigit():
        return float(math.ceil(n / 3))
    if p.isascii() and c.isalpha():
        return 1.0 if n <= 7 else float(math.ceil(n / 4))
    if "\u0400" <= c <= "\u04ff":
        if dense:
            return max(1.0, n / 4.5)
        return 1.0 if n <= 2 else float(math.ceil(n / 2.8))
    if c.isalpha():
        if "\u3040" <= c <= "\u9fff" or "\uac00" <= c <= "\ud7af":
            return float(n)
        return max(1.0, float(math.ceil(n / 2.5)))
    return 1.0


def phrase_cost(s: str, dense: bool = False) -> float:
    return sum(_piece_cost(p, dense) for p in _PIECE_RE.findall(s))


def est_tokens(text: str) -> int:
    if len(text) >= EXACT_LIMIT:
        return sum(est_tokens(text[start:start + 65536]) for start in range(0, len(text), 65536))
    cnt = Counter(_PIECE_RE.findall(text))
    return int(sum(_piece_cost(p) * n for p, n in cnt.items()) + text.count("\n"))


def count_tokens(text: str) -> tuple[int, bool]:
    """Return the count and whether it came from the optional tokenizer."""
    encoder = get_encoder() if len(text) < EXACT_LIMIT else None
    if encoder is not None and not _LONG_RUN.search(text):
        try:
            return len(encoder.encode_ordinary(text)), True
        except (ValueError, UnicodeError, MemoryError):
            pass
    return est_tokens(text), False
