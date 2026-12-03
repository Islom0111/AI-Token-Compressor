"""Load optional dependencies only when a feature needs them."""

import base64
import hashlib
import os
import tempfile
from functools import lru_cache
from pathlib import Path


# Adapted from tiktoken. See LICENSE for attribution.
_O200K_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
_O200K_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
_GEMINI_SHA256 = "1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c"
_O200K_PATTERN = "|".join((
    r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?",
    r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?",
    r"\p{N}{1,3}", r" ?[^\s\p{L}\p{N}]+[\r\n/]*", r"\s*[\r\n]+", r"\s+(?!\S)", r"\s+",
))


@lru_cache(maxsize=1)
def get_encoder():
    """Use the local tiktoken cache without triggering its network fallback."""
    cache = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR"))
    if cache == "":
        return None
    cache_dir = Path(cache) if cache is not None else Path(tempfile.gettempdir()) / "data-gym-cache"
    cache_key = hashlib.sha1(_O200K_URL.encode()).hexdigest()
    try:
        from tiktoken import Encoding

        data = (cache_dir / cache_key).read_bytes()
        if hashlib.sha256(data).hexdigest() != _O200K_SHA256:
            return None
        ranks = {}
        for line in data.splitlines():
            if line:
                token, rank = line.split()
                ranks[base64.b64decode(token)] = int(rank)
        return Encoding(name="o200k_base", pat_str=_O200K_PATTERN, mergeable_ranks=ranks,
                        special_tokens={"<|endoftext|>": 199999, "<|endofprompt|>": 200018})
    except Exception:
        return None


@lru_cache(maxsize=1)
def get_gemini_encoder():
    """Load Google's Gemma 3 tokenizer from a verified, local copy."""
    configured = os.environ.get("TOKZIP_GEMINI_MODEL")
    if configured == "":
        return None
    cache = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
                 or Path.home() / ".cache") / "tokzip"
    path = Path(configured).expanduser() if configured else cache / "tokenizer.model"
    try:
        from sentencepiece import SentencePieceProcessor

        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() == _GEMINI_SHA256:
            return SentencePieceProcessor(model_proto=data)
    except Exception:
        pass
    return None


@lru_cache(maxsize=1)
def get_dnd():
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
    except Exception:
        return None
    return TkinterDnD, DND_FILES


@lru_cache(maxsize=1)
def get_spelling_provider():
    """Return an offline lookup over the optional packaged frequency lexicon."""
    from importlib.resources import files

    try:
        from symspellpy import SymSpell, Verbosity

        spell = SymSpell(max_dictionary_edit_distance=1)
        dictionary = files("symspellpy").joinpath("frequency_dictionary_en_82_765.txt")
        with dictionary.open(encoding="utf-8") as source:
            if not spell.load_dictionary(source, term_index=0, count_index=1):
                return None
    except (ImportError, OSError, RuntimeError, ValueError):
        return None

    def lookup(word):
        if not word.isascii():
            return ()
        return tuple((item.term, item.count) for item in spell.lookup(word, Verbosity.CLOSEST))

    return lookup


@lru_cache(maxsize=1)
def get_morphology():
    """Use installed Russian morphology data, without fetching dictionaries."""
    try:
        from pymorphy3 import MorphAnalyzer

        return MorphAnalyzer(lang="ru")
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
