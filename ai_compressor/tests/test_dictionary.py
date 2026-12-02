import logging
import unittest
from unittest.mock import patch

from ai_compressor.config import MODES, Options, Source
from ai_compressor.dictionary import _MARKERS, build_dictionary, expand_dictionary, pick_marker
from ai_compressor.runner import decompress, run_job


PHRASE = "synchronized inventory repository maintains independently documented accession records"
LOGGER = logging.getLogger(__name__)


class DictionaryTests(unittest.TestCase):
    def test_dictionary_round_trips_with_overlapping_phrases(self):
        original = "\n".join(f"Row {i}: {PHRASE} / inventory repository" for i in range(40))
        for mode, config in MODES.items():
            with self.subTest(mode=mode), patch("ai_compressor.dictionary.get_encoder", return_value=None):
                body, entries, marker = build_dictionary(original, config)
                self.assertTrue(entries)
                self.assertEqual(expand_dictionary(body, entries, marker), original)

    def test_uses_tokenizer_lazily_without_counting_tokens_first(self):
        with patch("ai_compressor.dictionary.get_encoder") as get_encoder:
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
                        patch("ai_compressor.runner.apply_dictionary",
                              return_value=("§0", [("0", "example")], "§", 1, False)), \
                        patch("ai_compressor.runner.count_tokens",
                              side_effect=lambda text: (cost if text.startswith("[DICT]") else 1, True)):
                    result = run_job(Source(text="example"), Options(mode=mode, write=False), LOGGER)
                    self.assertEqual(result.text, "example")
                    self.assertEqual((result.dict_entries, result.dict_uses, result.dict_marker), (0, 0, ""))
