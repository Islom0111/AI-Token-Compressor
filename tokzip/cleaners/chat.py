import re
from collections import Counter

from ..config import TAGS, ModeCfg
from .common import EMOJI_RE, _normalize, fenced_lines, strip_markdown_safe

_REACT = "👁❤👍👎🔥💋💩🦄🍓🍌🌭💯⭐🫡🙏🎉👏"
RE_MSG_HEADER = re.compile(r"^\s*>?\s*\*{0,2}(.*?)\*{0,2}\s+·\s+`?(\d{2}:\d{2})`?")
RE_MSG_HEADER_ML = re.compile(r"(?m)^[ \t]*>?[ \t]*\*{0,2}[^\n]{1,60}?\*{0,2}[ \t]+·[ \t]+`?\d{2}:\d{2}`?")
RE_TELEGRAM = re.compile(r"(?m)^\[(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}(?::\d{2})?)\][ \t]+([^:\n]+):[ \t]*(.*)$")
RE_DATE = re.compile(r"^###\s+(\d+\s+[а-яА-Яa-zA-Z0-9]+)")
RE_DATE_ML = re.compile(r"(?m)^###\s+\d+\s+[а-яА-Яa-zA-Z]+")
RE_REPLY = re.compile(r"^\s*>?\s*\*?↩\s*(.*?):")
# Reaction rows contain only emoji, optional counts, and surrounding markup.
RE_REACT_PURE = re.compile(rf"^[\s>*_]*(?:[{_REACT}]\uFE0F?[\s\d×x·,]*)+[*_]*$")
_INDENTED = re.compile(r"^(?:[ \t]*>[ \t]?)*(?: {2}|\t)")
_MEDIA_MAP = [
    (re.compile(r"\*?\[(\d+)\s+фото\]\*?"), r"$\1P"),
    (re.compile(r"\*?\[(\d+)\s+видео\]\*?"), r"$\1V"),
    (re.compile(r"\*?\[фото\]\*?"), "$P"),
    (re.compile(r"\*?\[видео\]\*?"), "$V"),
    (re.compile(r"\*?\[стикер\]\*?"), "$S"),
    (re.compile(r"\*?\[голосовое сообщение\]\*?"), "$A"),
    (re.compile(r"\*?\[документ\]\*?"), "$D"),
]
_MEDIA_LEGEND = {
    "en": "$P photo, $V video, $S sticker, $A voice, $D document",
    "ru": "$P фото, $V видео, $S стикер, $A голосовое, $D документ",
}


def looks_like_chat(text: str) -> bool:
    # Message-looking lines inside sample code do not indicate a chat export.
    head = "\n".join(line for line, protected in fenced_lines(text[:30000]) if not protected)
    hdr = len(RE_MSG_HEADER_ML.findall(head))
    return bool(RE_TELEGRAM.search(head)) or hdr >= 3 or (hdr >= 1 and len(RE_DATE_ML.findall(head)) >= 2)


def _is_reaction(line: str) -> bool:
    return bool(RE_REACT_PURE.fullmatch(line))


def clean_chat(text: str, cfg: ModeCfg, lang: str = "en") -> str:
    lines = list(fenced_lines(text.replace("\r\n", "\n").replace("\r", "\n")))
    authors = Counter()
    for line, protected in lines:
        if not protected and not _INDENTED.match(line):
            if match := RE_TELEGRAM.match(line.strip()):
                authors[match[2].strip()] += 1
            elif match := RE_MSG_HEADER.match(line):
                authors[match[1].replace("*", "").strip()] += 1
    users = {name: f"U{i}" for i, (name, _) in enumerate(authors.most_common()) if name}
    out = []
    message = []
    sender = stamp = reply = ""
    media_used = False
    previous = None
    telegram_date = ""

    def flush() -> None:
        nonlocal previous
        while message and message[-1] == ("", False):
            message.pop()
        start = next((i for i, line in enumerate(message) if line != ("", False)), len(message))
        if start < len(message):
            content = "\n".join(line for line, _ in message[start:])
            multiline = len(message) - start > 1 or message[start][1]
            key = (sender, reply, stamp)
            if not sender:
                out.append(content)
                previous = None
            elif not multiline and key == previous:
                out[-1] += " // " + content
            else:
                header = (f"{stamp} " if stamp else "") + sender + (f">{reply}" if reply else "")
                out.append(header + (":\n" if multiline else ": ") + content)
                previous = None if multiline else key
        message.clear()

    for raw, fenced in lines:
        if fenced or _INDENTED.match(raw):
            message.append((raw, True))
            continue
        line = _normalize(raw).strip().replace("\\_", "_")
        date = RE_DATE.match(line)
        header = RE_MSG_HEADER.match(line)
        if telegram := RE_TELEGRAM.match(line):
            flush()
            day, stamp = telegram[1].split(" ")
            if day != telegram_date:
                out.append(f"#{day}")
                telegram_date, previous = day, None
            name = telegram[2].strip()
            sender, reply = users.get(name, name), ""
            if cfg.flatten:
                stamp = ""
            line = telegram[3]
        elif date:
            flush()
            out.append(f"#{date[1]}")
            sender = stamp = reply = ""
            previous = None
            continue
        elif header:
            flush()
            name = header[1].replace("*", "").strip()
            sender = users.get(name, name)
            stamp = "" if cfg.flatten else header[2]
            reply = ""
            continue
        elif sender and (target := RE_REPLY.match(line)):
            name = target[1].replace("*", "").strip()
            reply = users.get(name, name)
            continue
        if line not in ("---", ">", ">>") and not _is_reaction(line):
            for pattern, substitute in _MEDIA_MAP:
                line, changed = pattern.subn(substitute, line)
                media_used |= bool(changed)
            if cfg.strip_markup:
                line = strip_markdown_safe(line)
            if cfg.strip_emoji:
                line = EMOJI_RE.sub("", line)
            message.append((re.sub(r"[ \t]{2,}", " ", line), False))
    flush()

    tags = TAGS[lang]
    headers = []
    if media_used:
        headers.append(f"[{tags['media']}] {_MEDIA_LEGEND[lang]}")
    if users:
        listing = " ".join(f"{alias}={name}" for name, alias in users.items())
        headers.append(f"[{tags['users']}] {listing}")
    return "\n".join(headers + out)
