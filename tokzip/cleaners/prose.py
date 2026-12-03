"""Opt-in, tokenizer-aware rules for concise Russian and English prose."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

from ..config import TAGS
from ..deps import get_morphology
from ..tokens import replacement_cost
from .protection import frontmatter_end, segments, transfer_case


_PHRASES = {
    "в связи с тем, что": "так как", "в связи с тем что": "так как",
    "по причине того, что": "так как", "по причине того что": "так как",
    "для того, чтобы": "чтобы", "для того чтобы": "чтобы",
    "несмотря на то, что": "хотя", "несмотря на то что": "хотя",
    "в настоящее время": "сейчас", "на сегодняшний день": "сейчас",
    "принимать участие": "участвовать", "принять участие": "поучаствовать",
    "в случае если": "если", "в том случае, если": "если",
    "до тех пор, пока": "пока", "в течение длительного времени": "долго",
    "из-за того, что": "потому что", "из-за того что": "потому что",
    "дело в том, что": "суть в том, что", "в конце концов": "в итоге",
    "в общем-то": "в целом", "на самом деле": "в действительности",
    "по крайней мере": "как минимум", "время от времени": "иногда",
    "с другой стороны,": "однако,", "таким образом,": "итак,",
    "тем не менее": "всё же", "кроме того": "вдобавок",
    "in order to": "to", "due to the fact that": "because", "owing to the fact that": "because",
    "at this point in time": "now", "at the present time": "now", "a large number of": "many",
    "in the event that": "if", "with the exception of": "except", "on a daily basis": "daily",
    "for the purpose of": "for", "in spite of the fact that": "although",
    "in close proximity to": "near", "a sufficient number of": "enough",
    "as a matter of fact,": "in fact,", "in the end,": "ultimately,",
    "on the other hand,": "however,", "at the same time,": "meanwhile,",
    "from time to time": "occasionally", "as a result,": "consequently,",
    "for the most part": "mostly",
}
_SENTENCE_CONNECTORS = frozenset({
    "с другой стороны,", "таким образом,", "as a matter of fact,", "in the end,",
    "on the other hand,", "at the same time,", "as a result,",
})
_SPACE = re.compile(r"[ \t\xa0]+")
_PHRASE = re.compile(r"(?<!\w)(?:" + "|".join(
    re.escape(phrase).replace(r"\ ", r"[ \t\xa0]+") for phrase in sorted(_PHRASES, key=len, reverse=True)
) + r")(?!\w)", re.IGNORECASE)
_TYPOGRAPHY = {"\xa0": " ", "\xad": "", "—": "-", "–": "-", "«": '"', "»": '"',
               "“": '"', "”": '"', "‘": "'", "’": "'", "…": "..."}
_TYPOGRAPHIC = re.compile("[" + re.escape("".join(_TYPOGRAPHY)) + "]")
_WORD = re.compile(r"\w+")
_NEXT_WORD = re.compile(r"[ \t]+([^\W\d_]+)")

# Only complete, single-line attributions with an unambiguous speech verb.
_NAME = r"[^\W\d_]+(?:[- ][^\W\d_]+){0,2}"
_EN_SPEECH = r"(?:said|replied|asked|answered|whispered|added)"
_RU_SPEECH = r"(?:(?:сказал|ответил|спросил|прошептал|крикнул|добавил)[аио]?|произн[её]с|произнесл[аио])"
_DIALOGUE = re.compile(
    rf'(?m)^(?:(?:"|(?P<curly>“))(?P<en>[^\r\n"“”]+)(?(curly)”|"),?[ \t]+{_EN_SPEECH}[ \t]+(?P<speaker_en>{_NAME})'
    rf'|(?P<dash>[—–-])[ \t]+(?P<ru>[^\r\n]+?),[ \t]+(?P=dash)[ \t]+{_RU_SPEECH}[ \t]+(?P<speaker_ru>{_NAME}))\.(?=\r?$)'
)


class SynonymProvider(Protocol):
    def alternatives(self, word: str, following: str) -> tuple[str, ...]:
        """Return directed, inflected candidates for this context."""


@dataclass(frozen=True)
class Rule:
    source: str
    target: str
    endings: tuple[tuple[str, str], ...] = (("", ""),)
    blocked_next: frozenset[str] = frozenset()
    allowed_next: frozenset[str] = frozenset()


_RU_ADJ = tuple((ending, ending) for ending in (
    "ый", "ая", "ое", "ые", "ого", "ой", "ому", "ую", "ым", "ом", "ых", "ыми", "о",
))
_RULES = (
    Rule("utiliz", "us", tuple((ending, ending) for ending in ("e", "es", "ed", "ing"))),
    Rule("commenc", "start", (("e", ""), ("es", "s"), ("ed", "ed"), ("ing", "ing"))),
    Rule("endeavor", "try", (("", ""), ("s", "s"), ("ed", "ed"), ("ing", "ing")),
         allowed_next=frozenset({"to"})),
    Rule("approximately", "about", blocked_next=frozenset({"equal", "equals", "equivalent"})),
    Rule("subsequently", "later"),
    Rule("frequently", "often", blocked_next=frozenset({"asked"})),
    Rule("колоссальн", "огромн", _RU_ADJ),
    Rule("громадн", "огромн", _RU_ADJ),
    Rule("незамедлительно", "сразу"),
    Rule("ежедневно", "каждый день"),
    Rule("функционирова", "работа", tuple((ending, ending) for ending in ("ть", "л", "ла", "ло", "ли"))),
    Rule("осуществля", "проводи", (("ть", "ть"), ("л", "л"), ("ла", "ла"), ("ли", "ли")),
         allowed_next=frozenset({"проверку", "проверки", "исследование", "исследования"})),
)
_FORMS = {rule.source + src: (rule, rule.target + dst) for rule in _RULES for src, dst in rule.endings}
_MORPH_LEMMAS = {"функционировать": "работать"}
_GRAMMEMES = frozenset("sing plur masc femn neut 1per 2per 3per pres past futr indc impr".split())


class BuiltinSynonyms:
    def alternatives(self, word, following):
        if word in _FORMS:
            rule, candidate = _FORMS[word]
            if following not in rule.blocked_next and (not rule.allowed_next or following in rule.allowed_next):
                # English try changes spelling before the inflection.
                return ({"trys": "tries", "tryed": "tried"}.get(candidate, candidate),)
        if word.startswith("функционир"):
            return self._inflect(word)
        return ()

    @staticmethod
    @lru_cache(maxsize=1024)
    def _inflect(word):
        analyzer = get_morphology()
        if analyzer is None:
            return ()
        analyses = analyzer.parse(word)
        if not analyses or analyses[0].score < .8:
            return ()
        original = analyses[0]
        lemma = _MORPH_LEMMAS.get(original.normal_form)
        if not lemma or original.tag.POS not in {"INFN", "VERB"}:
            return ()
        for candidate in analyzer.parse(lemma):
            if candidate.tag.POS != "INFN" or candidate.tag.aspect != original.tag.aspect:
                continue
            if original.tag.POS == "INFN":
                return (candidate.word,)
            form = candidate.inflect(original.tag.grammemes & _GRAMMEMES)
            if form is not None and form.tag.POS == original.tag.POS:
                return (form.word,)
        return ()


def _replace_if_smaller(match, replacement, tokenizer, *, allow_equal=True):
    original = match[0]
    left = match.string[max(0, match.start() - 12):match.start()]
    right = match.string[match.end():match.end() + 12]
    before, after = replacement_cost(left + original + right, left + replacement + right, tokenizer)
    return replacement if after < before or allow_equal and after == before else original


def _cliches(value, tokenizer):
    def replace(match):
        phrase = _SPACE.sub(" ", match[0]).lower()
        if phrase in _SENTENCE_CONNECTORS:
            start = max(0, match.start() - 64)
            left = value[start:match.start()].rstrip(" \t\xa0")
            if (left and left[-1] not in "\r\n.!?…") or (not left and start):
                return match[0]
        if phrase == "for the most part":
            following = _NEXT_WORD.match(value, match.end())
            if following and following[1].lower() == "of":
                return match[0]
        shorter = _PHRASES[phrase]
        return _replace_if_smaller(match, transfer_case(match[0], shorter), tokenizer)

    value = _PHRASE.sub(replace, value)
    return _TYPOGRAPHIC.sub(lambda match: _replace_if_smaller(match, _TYPOGRAPHY[match[0]], tokenizer), value)


def unify_synonyms(spans, tokenizer, provider):
    counts = Counter(match[0].lower() for value, protected in spans if not protected for match in _WORD.finditer(value))

    def replace(match):
        original = match[0]
        if not original.isalpha() or not (original.islower() or original.istitle() or original.isupper()):
            return original
        following = _NEXT_WORD.match(match.string, match.end())
        word = original.lower()
        candidates = provider.alternatives(word, following[1].lower() if following else "")
        ranked = []
        for candidate in candidates:
            replacement = transfer_case(original, candidate)
            before, after = replacement_cost(original, replacement, tokenizer)
            frequent = counts[candidate] >= max(3, counts[word])
            if after < before or after == before and frequent:
                ranked.append((frequent, counts[candidate], before - after, replacement))
        return max(ranked)[-1] if ranked else original

    return [(value if protected else _WORD.sub(replace, value), protected) for value, protected in spans]


def compact_dialogue(spans, tokenizer, lang):
    if any(value.lstrip().startswith(("[USERS]", "[УЧАСТНИКИ]")) for value, protected in spans if protected):
        return spans
    used = {match[0] for value, _ in spans for match in re.finditer(r"\bU[0-9]+\b", value)}
    speeches = defaultdict(list)
    for index, (value, protected) in enumerate(spans):
        if protected:
            continue
        for match in _DIALOGUE.finditer(value):
            if (match.start() == 0 and index and not spans[index - 1][0].endswith(("\r", "\n"))
                    or match.end() == len(value) and index + 1 < len(spans)
                    and not spans[index + 1][0].startswith(("\r", "\n"))):
                continue
            name = match["speaker_en"] or match["speaker_ru"]
            if all(part.istitle() for part in re.split(r"[- ]", name)):
                speeches[name].append((index, match))

    aliases, edits, number = [], defaultdict(list), 0
    tag = f"[{TAGS[lang]['users']}]"
    header_cost = replacement_cost("", tag + "\n", tokenizer)[1]
    for name, records in speeches.items():
        if len(records) < 3:
            continue
        while f"U{number}" in used:
            number += 1
        alias = f"U{number}"
        pairs = [(index, match, alias + ": " + (match["en"] or match["ru"])) for index, match in records]
        savings = sum(before - after for before, after in (replacement_cost(match[0], short, tokenizer)
                                                           for _, match, short in pairs))
        mapping = f"{alias}={name}"
        if savings <= header_cost + replacement_cost("", " " + mapping, tokenizer)[1]:
            continue
        aliases.append(mapping)
        for index, match, short in pairs:
            edits[index].append((match.start(), match.end(), short))
        header_cost = 0
        number += 1
    if not aliases:
        return spans
    result = [(f"{tag} {' '.join(aliases)}\n", True)]
    for index, (value, protected) in enumerate(spans):
        cursor, parts = 0, []
        for start, end, short in sorted(edits.get(index, ())):
            parts.extend((value[cursor:start], short))
            cursor = end
        parts.append(value[cursor:])
        result.append(("".join(parts), protected))
    return result


def compress_segments(spans, tokenizer="o200k", *, prose=True, synonyms=False, dialogue=False,
                      lang="en", provider: SynonymProvider | None = None):
    if dialogue:
        spans = compact_dialogue(spans, tokenizer, lang)
    if prose:
        spans = [(value if protected else _cliches(value, tokenizer), protected) for value, protected in spans]
    if synonyms:
        spans = unify_synonyms(spans, tokenizer, provider or BuiltinSynonyms())
    return spans


def compress_prose(text: str, tokenizer: str = "o200k", *, synonyms=False, dialogue=False, lang="en") -> str:
    end = frontmatter_end(text)
    spans = compress_segments(list(segments(text[end:], frontmatter=False)), tokenizer, synonyms=synonyms,
                              dialogue=dialogue, lang=lang)
    return text[:end] + "".join(value for value, _ in spans)
