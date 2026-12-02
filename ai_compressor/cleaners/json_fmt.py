"""Remove JSON whitespace while preserving string and number spellings."""

import json
import re
from typing import Optional


_WHITESPACE_OR_STRING = re.compile(r'"(?:\\[\s\S]|[^"\\])*"|[ \t\r\n]+')


def clean_json(text: str) -> Optional[str]:
    try:
        # Hooks avoid converting large integers or reformatting numeric lexemes.
        json.loads(text, parse_int=str, parse_float=str)
    except (ValueError, RecursionError):
        return None
    return _WHITESPACE_OR_STRING.sub(lambda match: match[0] if match[0].startswith('"') else "", text)
