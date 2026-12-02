"""Load optional dependencies only when a feature needs them."""

import base64
import hashlib
import os
import tempfile
from functools import lru_cache
from pathlib import Path


# o200k_base tokenizer definition from tiktoken (MIT, see LICENSE).
_O200K_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
_O200K_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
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
        # Missing cache, unavailable extension, or an incompatible optional package.
        return None


@lru_cache(maxsize=1)
def get_dnd():
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
    except Exception:
        return None
    return TkinterDnD, DND_FILES
