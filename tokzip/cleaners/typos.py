"""Conservative word repair from repeated forms in the input."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from functools import lru_cache

from ..deps import get_spelling_provider
from ..tokens import replacement_cost
from .protection import segments, transfer_case


_TOKEN = re.compile(r"\w+")
_RUN = re.compile(r"(.)\1+")
_LETTER_RUN = re.compile(r"(.)\1*")
_HEX = re.compile(r"[0-9a-fA-F]{8,}")
_MAX_WORD = 64
_BUCKET_LIMIT = 8
_EN_ROWS = ("qwertyuiop[]", "asdfghjkl;'", "zxcvbnm,./")
_RU_ROWS = ("йцукенгшщзхъ", "фывапролджэ", "ячсмитьбю.")
_LAYOUT = str.maketrans("".join(_EN_ROWS + _RU_ROWS), "".join(_RU_ROWS + _EN_ROWS))
_RU_CONSONANTS = str.maketrans("бвгджз", "пфктшс")
_EN_CONSONANTS = str.maketrans("bvgdzcq", "pfktskk")
_RU = {**_RU_CONSONANTS, **str.maketrans("оияё", "аеее")}
_EN = {**_EN_CONSONANTS, **str.maketrans("eiouy", "aaaaa")}


def _neighbors(rows):
    keys = {char: (col + shift, row) for row, (keys, shift) in enumerate(zip(rows, (0, .25, .75)))
            for col, char in enumerate(keys) if char.isalpha()}
    return {(left, right) for left, (x, y) in keys.items() for right, (a, b) in keys.items()
            if left != right and abs(x - a) <= (1.5 if y != b else 1) and abs(y - b) <= 1}


_NEIGHBORS = _neighbors(_EN_ROWS) | _neighbors(_RU_ROWS)


def _eligible(word):
    return (5 <= len(word) <= _MAX_WORD and word.isalpha() and not _HEX.fullmatch(word)
            and (word.islower() or word.isupper() or word.istitle()))


def _collapse(word):
    return _RUN.sub(r"\1", word)


def _skeleton(word):
    if re.fullmatch(r"[а-яё]+", word):
        word = re.sub(r"[тд]с", "ц", word.replace("чн", "шн"))
        return word[0].translate(_RU_CONSONANTS) + word[1:-1].translate(_RU) + word[-1].translate(_RU_CONSONANTS)
    if word.isascii():
        word = word.replace("ph", "f").replace("ck", "k")
        return word[0].translate(_EN_CONSONANTS) + word[1:-1].translate(_EN) + word[-1].translate(_EN_CONSONANTS)
    return word


def _keys(word):
    collapsed = _collapse(word)
    yield "repeat", collapsed
    yield "anagram", "".join(sorted(collapsed))
    if word != collapsed:
        # Swapping into or out of a double letter changes the collapsed multiset.
        yield "anagram", "".join(sorted(word))
    yield "sound", _skeleton(collapsed)
    yield "edit", collapsed
    if len(word) >= 6:
        for index in range(len(collapsed)):
            yield "edit", collapsed[:index] + collapsed[index + 1:]


def _extra_cost(word, index):
    char = word[index]
    if index and char == word[index - 1]:
        return .2 if index >= 2 and char == word[index - 2] else .35
    if (index and (char, word[index - 1]) in _NEIGHBORS
            or index + 1 < len(word) and (char, word[index + 1]) in _NEIGHBORS):
        return .55
    return 1.0


def weighted_distance(left: str, right: str) -> float:
    """Weighted Damerau–Levenshtein with adjacent transpositions."""
    older = None
    previous = [0.0]
    insertions = [_extra_cost(right, j) for j in range(len(right))]
    for cost in insertions:
        previous.append(previous[-1] + cost)
    for i, a in enumerate(left):
        deletion = _extra_cost(left, i)
        current = [previous[0] + deletion]
        for j, b in enumerate(right):
            substitution = 0 if a == b else (.55 if (a, b) in _NEIGHBORS else 1)
            cost = min(previous[j + 1] + deletion, current[j] + insertions[j], previous[j] + substitution)
            if i and j and a == right[j - 1] and left[i - 1] == b:
                cost = min(cost, older[j - 1] + 1)
            current.append(cost)
        older, previous = previous, current
    return previous[-1]


def _jaro_winkler(left, right):
    radius = max(0, max(len(left), len(right)) // 2 - 1)
    matches = set()
    ordered = []
    for index, char in enumerate(left):
        for j in range(max(0, index - radius), min(len(right), index + radius + 1)):
            if j not in matches and right[j] == char:
                matches.add(j)
                ordered.append(char)
                break
    size = len(ordered)
    if not size:
        return 0.0
    transposed = sum(a != right[j] for a, j in zip(ordered, sorted(matches))) / 2
    jaro = (size / len(left) + size / len(right) + (size - transposed) / size) / 3
    prefix = next((i for i, (a, b) in enumerate(zip(left[:4], right[:4])) if a != b), min(4, len(left), len(right)))
    return jaro + .1 * prefix * (1 - jaro) if jaro > .7 else jaro


def _typoglycemia(left, right):
    if len(left) != len(right) or len(left) < 6 or left[0] != right[0] or left[-1] != right[-1]:
        return False
    letters, other = Counter(left), Counter(right)
    overlap = sum((letters & other).values()) / sum((letters | other).values())
    pairs = set(zip(left, left[1:]))
    other_pairs = set(zip(right, right[1:]))
    bigrams = len(pairs & other_pairs) / len(pairs | other_pairs)
    # Exact letter counts can support a scramble with few surviving bigrams.
    return (overlap == 1 and bigrams >= .10) or (overlap >= .9 and bigrams >= .4)


def _ending_only(left, right):
    if abs(len(left) - len(right)) > 2:
        return False
    shared = min(len(left), len(right)) - 2
    if left[:shared] != right[:shared]:
        return False
    # An insertion before an intact two-letter ending is an interior edit.
    return len(left) == len(right) or left[-2:] != right[-2:]


def _held_key(left, right):
    if len(left) <= len(right) or _collapse(left) != _collapse(right):
        return False
    lengthened = []
    for a, b in zip(_LETTER_RUN.finditer(left), _LETTER_RUN.finditer(right)):
        if len(a[0]) < len(b[0]):
            return False
        if len(a[0]) > len(b[0]):
            lengthened.append(len(a[0]))
    return len(lengthened) >= 2 or any(length >= 3 for length in lengthened)


def _confidence(typo, canonical):
    held = _held_key(typo, canonical)
    if not held and _ending_only(typo, canonical):
        return 0.0, False
    if held:
        return .99, True
    if typo.translate(_LAYOUT) == canonical:
        return .99, False
    if abs(len(typo) - len(canonical)) > 1:
        return 0.0, False
    distance = weighted_distance(typo, canonical)
    phonetic = _skeleton(_collapse(typo)) == _skeleton(_collapse(canonical))
    same_letters = Counter(typo) == Counter(canonical)
    transposed = same_letters and distance == 1
    plausible = distance <= 1.01 or phonetic and distance <= 2 or same_letters and distance <= 2
    if not plausible and not _typoglycemia(typo, canonical):
        return 0.0, False
    edit_fit = 1 - distance / max(len(typo), len(canonical))
    score = .55 * edit_fit + .45 * _jaro_winkler(typo, canonical)
    score += .035 * phonetic + .04 * (distance <= 1.01)
    if same_letters and (distance <= 2 or _typoglycemia(typo, canonical)):
        score = max(score, .90 if transposed else .88)
    return min(score, 1.0), transposed


def repair_segments(spans, tokenizer="o200k", threshold=.87):
    def mid_sentence(value, start):
        left = value[max(0, start - 64):start].rstrip(" \t")
        return bool(left) and left[-1] not in "\n\r.!?…:—\"«“"

    words, title_counts, mid_sentence_titles = Counter(), Counter(), set()
    for value, protected in spans:
        if protected:
            continue
        for match in _TOKEN.finditer(value):
            original = match[0]
            if not _eligible(original):
                continue
            word = original.lower()
            words[word] += 1
            if original.istitle():
                title_counts[word] += 1
                if mid_sentence(value, match.start()):
                    mid_sentence_titles.add(word)

    def looks_like_name(word):
        return word in mid_sentence_titles or 1 < title_counts[word] and 2 * title_counts[word] > words[word]

    index = defaultdict(list)
    for word, frequency in words.items():
        if frequency >= 3:
            for key in _keys(word):
                bucket = index[key]
                if word not in bucket and (len(bucket) < _BUCKET_LIMIT or frequency > words[bucket[-1]]):
                    bucket.append(word)
                    bucket.sort(key=words.__getitem__, reverse=True)
                    del bucket[_BUCKET_LIMIT:]

    @lru_cache(maxsize=8192)
    def choose(typo, title, mid_title):
        required = max(3, 3 * words[typo])
        candidates = {word for key in _keys(typo) for word in index.get(key, ())}
        candidates.add(typo.translate(_LAYOUT))
        candidates.discard(typo)
        local = {word: words[word] for word in candidates if words[word] >= required}
        spelling = None
        if not local and words[typo] == 1 and not mid_title:
            provider = get_spelling_provider()
            if provider is not None:
                spelling = dict(provider(typo))
                local = {word: frequency for word, frequency in spelling.items()
                         if word != typo and _eligible(word) and frequency >= required}
        ranked = []
        for word, frequency in local.items():
            score, clear = _confidence(typo, word)
            layout_slip = typo.isascii() and not set(typo).intersection("aeiouy") and typo.translate(_LAYOUT) == word
            proper = title and (mid_title or looks_like_name(typo) or looks_like_name(word))
            if score < threshold or proper and not (layout_slip or len(typo) >= 7 and clear and score >= .9):
                continue
            # A single added or omitted double can distinguish real words in either direction.
            if not clear and abs(len(typo) - len(word)) == 1 and _collapse(typo) == _collapse(word):
                if spelling is None:
                    provider = get_spelling_provider()
                    spelling = dict(provider(typo)) if provider is not None else {}
                if typo in spelling or spelling.get(word, 0) < required:
                    continue
            ranked.append((score, frequency, word))
        ranked.sort(reverse=True)
        if ranked and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= .02
                       or ranked[0][1] >= 2 * ranked[1][1]):
            return ranked[0][2]
        return typo

    def repair(value):
        def replace(match):
            original = match[0]
            if not _eligible(original):
                return original
            typo = original.lower()
            title = original.istitle()
            word = transfer_case(original, choose(typo, title, title and mid_sentence(value, match.start())))
            if word != original:
                prefix = value[max(0, match.start() - 1):match.start()]
                suffix = value[match.end():match.end() + 1]
                before, after = replacement_cost(prefix + original + suffix, prefix + word + suffix, tokenizer)
                if after <= before:
                    return word
            return original

        return _TOKEN.sub(replace, value)

    return [(value if protected else repair(value), protected) for value, protected in spans]


def fix_typos(text: str, tokenizer: str = "o200k", *, threshold: float = .87) -> str:
    return "".join(value for value, _ in repair_segments(list(segments(text)), tokenizer, threshold))
