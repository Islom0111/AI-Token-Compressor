import logging
import re
import unittest
from dataclasses import replace
from unittest.mock import patch

from tokzip.config import MODES, Options, Source
from tokzip.dictionary import _MARKERS, build_dictionary, expand_dictionary, fixed_tag, pick_marker
from tokzip.runner import decompress, run_job


PHRASE = "synchronized inventory repository maintains independently documented accession records"
LOGGER = logging.getLogger(__name__)


class DictionaryTests(unittest.TestCase):
    def test_fixed_width_transition_prunes_marginal_phrase(self):
        marginal = "marginal phrase"
        stem = "antidisestablishmentarianistic"
        suffixes = "ing ed er ers al als ally ful less s es ize".split()
        plain = "\n".join([marginal] * 5)
        original = plain + "\n" + "\n".join(stem + suffix for suffix in suffixes)
        cfg = replace(MODES["max"], min_gain=1, max_words=2)

        def encode(text):
            parts = re.findall(r"§[0-9]{1,3}|marginal phrase|\w+|[^\w\s]", text)
            return range(sum(2 if p == "§0" else 4 if p.startswith("§") or p == marginal
                             else 10 if p.startswith(stem) else 1 for p in parts))

        with patch("tokzip.dictionary.get_encoder") as loader:
            loader.return_value.encode_ordinary.side_effect = encode
            self.assertEqual(build_dictionary(plain + "\nordinary words", cfg)[1], [("0", marginal)])
            body, entries, marker = build_dictionary(original, cfg)
        self.assertEqual(entries, [("000", stem)])
        self.assertTrue(body.startswith(plain))
        self.assertIn(marker + "000ing", body)
        self.assertEqual(expand_dictionary(body, entries, marker), original)
        header = f"[DICT] {marker} 3\n{marker}000={stem}\n[TEXT]\n"
        self.assertLess(len(encode(header + body)), len(encode(original)))

    def test_fixed_tags_use_decimal_first_without_collisions(self):
        tags = [fixed_tag(rank) for rank in range(36 ** 3)]
        self.assertEqual(tags[:1000], [f"{rank:03d}" for rank in range(1000)])
        self.assertEqual(len(tags), len(set(tags)))
        self.assertTrue(all(re.fullmatch("[0-9a-z]{3}", tag) for tag in tags))
        self.assertEqual(expand_dictionary("§00aing", [("00a", "build")], "§", width=3), "building")

    def test_window_merge_checks_the_assigned_tag_in_context(self):
        cfg = replace(MODES["max"], min_gain=2)
        words = [f"longword{i}" for i in range(1000)]
        tail = ["например", "Ответить", "slim", "profitable"] * 4
        original = " ".join(words + tail)

        def pack(window, cfg, progress, tokenizer, marker, starts, ends, fixed):
            entries = list(dict.fromkeys(window.split()))
            tags = {word: f"{rank:03d}" for rank, word in enumerate(entries)}
            body = re.sub(r"\w+", lambda match: marker + tags[match[0]], window)
            return body, [(tag, word) for word, tag in tags.items()], marker

        def cost(before, after, tokenizer):
            if "=" in after:
                return 0, 3
            after_cost = 3 if "§00a" in after else 2
            before_cost = next((cost for word, cost in (("например", 2.6), ("Ответить", 2.6), ("slim", 4))
                                if word in before), 10)
            return before_cost, after_cost

        with patch("tokzip.dictionary._MAX_WORD_POSITIONS", 1000), \
                patch("tokzip.dictionary._build_window", side_effect=pack), \
                patch("tokzip.dictionary.replacement_cost", side_effect=cost):
            body, entries, marker = build_dictionary(original, cfg)
        self.assertEqual(entries[:1000], list(zip((f"{rank:03d}" for rank in range(1000)), words)))
        self.assertEqual(entries[1000:], [("00a", "profitable")])
        self.assertTrue(body.endswith(("например Ответить slim §00a " * 4).rstrip()))
        self.assertEqual(expand_dictionary(body, entries, marker), original)
    def test_prefixes_share_a_fixed_tag_with_retained_suffixes(self):
        words = {"antidisestablishmentarianistic": "ing ed er ers al als ally ful less s es ize ized izing ify ified ism isms ist ists",
                 "синхронизаци": "я и ю ей ями ях ям е ею ама ју ми ии юю яя иа иаю й ейю ем"}
        with patch("tokzip.dictionary.get_encoder", return_value=None):
            for stem, variants in words.items():
                with self.subTest(stem=stem):
                    original = "\n".join(f"{i} {stem}{ending}" for i, ending in enumerate(variants.split()))
                    body, entries, marker = build_dictionary(original, MODES["max"])
                    self.assertEqual(entries, [("000", stem)])
                    self.assertIn(marker + "000" + variants.split()[0], body)
                    self.assertEqual(expand_dictionary(body, entries, marker), original)

    def test_exact_tag_cost_prunes_a_marginal_entry_individually(self):
        good, marginal = "documentation", "configuration"
        source = "\n".join([good] * 14 + [marginal] * 6)
        cfg = replace(MODES["brutal"], max_words=1)

        def encode(text):
            if "§1" in text:
                return range(25)
            return range(sum(10 if part in {good, marginal} else 1
                             for part in re.findall(r"\w+|[^\w ]", text)))

        with patch("tokzip.dictionary.get_encoder") as loader:
            loader.return_value.encode_ordinary.side_effect = encode
            body, entries, marker = build_dictionary(source, cfg)
            loader.return_value.encode_ordinary.assert_any_call(" §1")
        self.assertEqual(entries, [("0", good)])
        self.assertIn(marginal, body)
        self.assertEqual(expand_dictionary(body, entries, marker), source)

    def test_dictionary_round_trips_with_overlapping_phrases(self):
        original = "\n".join(f"Row {i}: {PHRASE} / inventory repository" for i in range(40))
        for mode, config in MODES.items():
            with self.subTest(mode=mode), patch("tokzip.dictionary.get_encoder", return_value=None):
                body, entries, marker = build_dictionary(original, config)
                self.assertTrue(entries)
                self.assertEqual(expand_dictionary(body, entries, marker), original)

    def test_uses_tokenizer_lazily_without_counting_tokens_first(self):
        with patch("tokzip.dictionary.get_encoder") as get_encoder:
            get_encoder.return_value.encode_ordinary.side_effect = lambda text: list(text)
            result = build_dictionary((PHRASE + "\n") * 10, MODES["high"])
            self.assertTrue(result[1])
            get_encoder.return_value.encode_ordinary.assert_called()

    def test_fallback_marker_is_in_result_and_reversible(self):
        original = " ".join(_MARKERS) + "\n" + "\n".join(f"{i}: {PHRASE}" for i in range(40))
        result = run_job(Source(text=original), Options(mode="high", write=False), LOGGER)
        self.assertEqual(result.dict_marker, "\uE000")
        self.assertEqual(decompress(result.text), original)
        self.assertEqual(pick_marker("".join(_MARKERS) + "".join(
            chr(code) for code in range(0xE000, 0xF8FF))), "\uF8FF")

    def test_all_modes_reject_dictionary_on_equal_or_higher_final_cost(self):
        for mode in MODES:
            for cost in (1, 2):
                with self.subTest(mode=mode, cost=cost), \
                        patch("tokzip.runner.apply_dictionary",
                              return_value=("§0", [("0", "example")], "§", 1, False)), \
                        patch("tokzip.runner.count_tokens",
                              side_effect=lambda text, tokenizer: (cost if text.startswith("[DICT]") else 1, True)):
                    result = run_job(Source(text="example"), Options(mode=mode, write=False), LOGGER)
                    self.assertEqual(result.text, "example")
                    self.assertEqual((result.dict_entries, result.dict_uses, result.dict_marker), (0, 0, ""))
