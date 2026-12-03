import logging
import unittest
from unittest.mock import patch

from tokzip.cleaners.typos import fix_typos, weighted_distance
from tokzip.config import Options, Source
from tokzip.runner import run_job
from tokzip.tokens import phrase_cost


class TypoTests(unittest.TestCase):
    def setUp(self):
        for target in ("tokzip.tokens.get_encoder", "tokzip.tokens.get_gemini_encoder",
                       "tokzip.cleaners.typos.get_spelling_provider"):
            self.enter_patch(target)

    def enter_patch(self, target):
        override = patch(target, return_value=None)
        override.start()
        self.addCleanup(override.stop)

    def test_mixed_local_repairs(self):
        families = {
            "привет": ("прррииивет", "приовет", "проивет", "прпивет", "привкет", "приветтт", "приветттт", "Ghbdtn"),
            "конфигурация": ("кнофигруация", "кригафуноция", "кооонфигурация", "окнфигурация"),
            "программа": ("прогрррамммма",),
            "синхронизация": ("синхрнизация",),
            "hello": ("helloooo", "hewllo", "hlelo", "руддщ", "HELLOOOO"),
            "programming": ("progrrramming",),
            "configuration": ("ocnfiguration", "cofniguration"),
            "comunicación": ("comunnnicación",),
        }
        for canonical, typos in families.items():
            for typo in typos:
                with self.subTest(typo=typo):
                    prefix = (canonical + " ") * 4
                    result = fix_typos(prefix + typo)
                    replacement = canonical.upper() if typo.isupper() else canonical.capitalize() if typo.istitle() else canonical
                    self.assertEqual(result, prefix + replacement)
                    self.assertLessEqual(phrase_cost(result), phrase_cost(prefix + typo))
        source = "hello hello hello hewllo. привет привет привет прррииивет."
        self.assertEqual(fix_typos(source), "hello hello hello hello. привет привет привет привет.")

    def test_keyboard_weights(self):
        self.assertAlmostEqual(weighted_distance("hello", "hewllo"), .55)
        self.assertAlmostEqual(weighted_distance("привет", "приовет"), .55)
        self.assertAlmostEqual(weighted_distance("hello", "hlelo"), 1)
        self.assertLess(weighted_distance("hello", "helloooo"), 1)

    def test_doubled_letters_preserve_distinct_words(self):
        pairs = (("desert", "dessert"), ("diner", "dinner"), ("later", "latter"),
                 ("подержать", "поддержать"), ("поделка", "подделка"), ("водить", "вводить"))
        for pair in pairs:
            for leader, other in (pair, pair[::-1]):
                with self.subTest(leader=leader, other=other):
                    text = (leader + " ") * 4 + other
                    self.assertEqual(fix_typos(text), text)

    def test_sentence_start_names_and_clear_repairs(self):
        text = "Марина пошла домой. Марина устала. Марина спит. Карина пришла."
        self.assertEqual(fix_typos(text), text)
        text = "Я вижу Марину и Марина ждёт. Марина спит. Марина устала. Карина пришла."
        self.assertEqual(fix_typos(text), text)
        self.assertEqual(fix_typos("Приветтт. Ghbdtn. Привет. Привет. Привет. Пррриввет."),
                         "Привет. Привет. Привет. Привет. Привет. Привет.")
        self.assertEqual(fix_typos("Helloooo. Hello. Hello. Hello. Helol."),
                         "Hello. Hello. Hello. Hello. Helol.")
        self.assertEqual(fix_typos("Hewllo. hello hello hello."), "Hello. hello hello hello.")

    def test_single_double_requires_spelling_evidence(self):
        text = "hello hello hello hello hhello"
        self.assertEqual(fix_typos(text), text)
        with patch("tokzip.cleaners.typos.get_spelling_provider", return_value=lambda word: [("hello", 20)]):
            self.assertEqual(fix_typos(text), "hello hello hello hello hello")

    def test_short_words_inflection_proper_names_and_frequencies(self):
        pairs = (("from", "form"), ("кот", "ток"), ("красивая", "красивый"), ("говорит", "говорил"),
                 ("страна", "страны"), ("tested", "tester"), ("Ирина", "Арина"), ("configuration", "configurations"))
        for leader, other in pairs:
            with self.subTest(other=other):
                text = (leader + " ") * 5 + "say " + other
                self.assertEqual(fix_typos(text), text)
        for text in ("hello hello hewllo", "hello hello hello hewllo hewllo"):
            self.assertEqual(fix_typos(text), text)

    def test_protected_regions_and_identifiers(self):
        text = ("---\ntitle: helloooo\n---\nhello hello hello hello hello hello helloooo\n"
                "````md\n```\nhelloooo\n````\n"
                "`helloooo` ``left ` helloooo right`` `across\nhelloooo`\n"
                "https://example.com/helloooo www.helloooo.com helloooo@example.net src/helloooo.txt\n"
                r'"C:\My Files\helloooo" helloooo7 helloooo_value hellooooWorld deadbeef' "\n"
                "=== [FILE: helloooo] ===\n[USERS] U0=helloooo\nU0: $P 12:00 helloooo")
        expected = text.replace("hello hello hello helloooo", "hello hello hello hello").removesuffix("helloooo") + "hello"
        self.assertEqual(fix_typos(text), expected)
        for kind, sample in (("code", 'x = "hello hello hello helloooo"'),
                             ("json", '{"x":"hello hello hello helloooo"}')):
            with self.subTest(kind=kind):
                result = run_job(Source(text=sample), Options(ctype=kind, use_dict=False, write=False,
                                 fix_typos=True, prose=True, synonyms=True, ai=True), logging.getLogger(__name__))
                self.assertEqual(result.text, sample)

    def test_cost_guard_and_external_dictionary(self):
        with patch("tokzip.cleaners.typos.replacement_cost", return_value=(1, 2)):
            self.assertEqual(fix_typos("hello hello hello hewllo"), "hello hello hello hewllo")
        with patch("tokzip.cleaners.typos.get_spelling_provider", return_value=lambda word: [("configuration", 20)]):
            self.assertEqual(fix_typos("cofniguration"), "configuration")
            self.assertEqual(fix_typos("cofniguration cofniguration"), "cofniguration cofniguration")
