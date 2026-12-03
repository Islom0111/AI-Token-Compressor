from __future__ import annotations

import math
import re
from functools import lru_cache

from .deps import get_encoder, get_gemini_encoder


TOKENIZERS = ("o200k", "gemini")
_PIECE_RE = re.compile(r"[A-Za-z]+|\d+|[^\W\d_]+|[ \t]+|[\r\n]+|[^\w\s_]+|_+|\s")
_ENGLISH_PARTS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]")
_INDENT = re.compile(r" +|\t+")
_RARE_WORD = re.compile(r"[bcdfghjklmnpqrstvwxyz]{5}|[jqxz]{2}", re.IGNORECASE)
_CYRILLIC_CLUSTER = re.compile(r"[бвгджзйклмнпрстфхцчшщ]{4}", re.IGNORECASE)
_MULTI_PUNCT = re.compile(r'''->|=>|!=|<=|>=|::|\(\),?|\]\),?|[\])}][,:;.]|[\[({]["']|["'][\])},:;{(]|'''
                          r"[!?]{1,2}|\.{2,3}|[='\"`-]{1,3}|[/+&|<>\\]{1,2}|[^\w\s]")
EXACT_LIMIT = 4_000_000
_LONG_RUN = re.compile(r"\s{4097}|\S{4097}")


@lru_cache(maxsize=16_384)
def _piece_cost(p: str, tokenizer: str = "o200k") -> float:
    n = len(p)
    c = p[0]
    if c.isdigit():
        return n if tokenizer == "gemini" else math.ceil(n / 3)
    if p.isascii() and c.isalpha():
        return sum(1 + max(0, len(part) - 11) / 5 + bool(_RARE_WORD.search(part)) * (len(part) / 6)
                   for part in _ENGLISH_PARTS.findall(p))
    if "\u0400" <= c <= "\u04ff":
        fragments = 0.5 if _CYRILLIC_CLUSTER.search(p) else 0.0
        return 1 + fragments + (max(0, n - 5) * 0.25 if tokenizer == "gemini" else max(0, n - 4) * 0.40)
    if c.isalpha():
        if "\u3040" <= c <= "\u9fff" or "\uac00" <= c <= "\ud7af":
            return float(n)
        return max(1.0, float(math.ceil(n / 2.5)))
    if c in "\r\n":
        return math.ceil(n / 8)
    if c in " \t":
        return sum(math.ceil(len(run) / (8 if run[0] == "\t" else 64)) for run in _INDENT.findall(p))
    return len(_MULTI_PUNCT.findall(p)) or 1


def phrase_cost(s: str, tokenizer: str = "o200k") -> float:
    cost, previous = 0.0, ""
    for match in _PIECE_RE.finditer(s):
        piece = match[0]
        following = s[match.end():match.end() + 1]
        if piece == " " and following and not (following.isspace() or following.isdecimal()):
            continue
        if tokenizer == "o200k":
            # o200k often merges a prefix into a word and a line break into punctuation.
            if piece in {"_", ".", "(", "-"} and following.isalpha():
                cost += 0.35
                continue
            if (piece.startswith(("\n", "\r")) and previous
                    and not (previous[-1].isalnum() or previous[-1].isspace() or previous[-1] == "_")):
                cost -= 0.8
        cost += _piece_cost(piece, tokenizer) if len(piece) <= 256 else _piece_cost.__wrapped__(piece, tokenizer)
        previous = piece
    return cost


def est_tokens(text: str, tokenizer: str = "o200k") -> int:
    return max(1, round(phrase_cost(text, tokenizer=tokenizer))) if text else 0


@lru_cache(maxsize=8192)
def replacement_cost(before: str, after: str, tokenizer: str = "o200k") -> tuple[float, float]:
    """Compare small edits with the same tokenizer or the same estimator."""
    encoder = get_gemini_encoder() if tokenizer == "gemini" else get_encoder()
    if encoder is not None:
        try:
            encode = encoder.encode_as_ids if tokenizer == "gemini" else encoder.encode_ordinary
            return len(encode(before)), len(encode(after))
        except (ValueError, RuntimeError, UnicodeError, MemoryError):
            pass
    return phrase_cost(before, tokenizer), phrase_cost(after, tokenizer)


def count_tokens(text: str, tokenizer: str = "o200k") -> tuple[int, bool]:
    """Return the count and whether it came from the optional tokenizer."""
    encoder = (get_gemini_encoder() if tokenizer == "gemini" else get_encoder()) if len(text) < EXACT_LIMIT else None
    if encoder is not None and not _LONG_RUN.search(text):
        try:
            encode = encoder.encode_as_ids if tokenizer == "gemini" else encoder.encode_ordinary
            return len(encode(text)), True
        except (ValueError, RuntimeError, UnicodeError, MemoryError):
            pass
    return est_tokens(text, tokenizer), False
