import logging
import re
import unittest
from dataclasses import replace
from unittest.mock import patch

from tokzip.config import MODES, Options, Source
from tokzip.dictionary import _MARKERS, build_dictionary, expand_dictionary, pick_marker
from tokzip.runner import decompress, run_job


PHRASE = "synchronized inventory repository maintains independently documented accession records"
LOGGER = logging.getLogger(__name__)


class DictionaryTests(unittest.TestCase):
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
