import io
import json
import logging
import os
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from tokzip.ai import AICompressor
from tokzip.cleaners.prose import compress_prose, compress_segments
from tokzip.cleaners.protection import segments
from tokzip.config import Options, Source
from tokzip.runner import decompress, run_job
from tokzip.tokens import count_tokens, phrase_cost


LOGGER = logging.getLogger(__name__)


class ProseTests(unittest.TestCase):
    def test_short_dot_abbreviations_are_prose(self):
        prose = "Use spices, e.g. pepper, at 9 a.m., i.e. before lunch, and at 4 p.m."
        self.assertEqual(list(segments(prose)), [(prose, False)])
        for path in ("app.py", "main.c", "index.js", "archive.tar.gz", "example.com",
                     "example.org", "./e.g", r"src\a.m", "x.h"):
            with self.subTest(path=path):
                self.assertEqual(list(segments(path)), [(path, True)])

    def test_expanded_dialogue_verbs(self):
        examples = (
            ("en", ('"Come here", replied Alexandra.', '“Are you ready”, asked Alexandra.',
                    '"Keep walking", answered Alexandra.', '"Hurry", whispered Alexandra.',
                    '"Wait", added Alexandra.')),
            ("ru", ("— Идём дальше, — ответила Александра.", "— Куда, — спросила Александра.",
                    "— Иди сюда, — прошептала Александра.", "— Скорее, — крикнула Александра.",
                    "— Подожди, — добавила Александра.", "— Ещё немного, — произнесла Александра.")),
            ("ru", ("— Идём дальше, — произнёс Алексей.", "— Куда, — произнес Алексей.",
                    "— Иди сюда, — ответил Алексей.")),
        )
        for lang, lines in examples:
            with self.subTest(lang=lang, example=lines[0]):
                result = compress_prose("\n".join(lines), lang=lang, dialogue=True)
                self.assertEqual(result.count("U0:"), len(lines))
                self.assertNotIn("U0:", compress_prose("\n".join(lines[:2]), lang=lang, dialogue=True))

    def test_bilingual_cliches_preserve_case_and_punctuation(self):
        text = ("В связи с тем, что темно, в настоящее время ждём. Для того чтобы продолжить — ждём.\n"
                "Due to the fact that we waited, in order to help, a large number of people came at this point in time!")
        result = compress_prose(text)
        self.assertIn("Так как темно, сейчас ждём. Чтобы продолжить", result)
        self.assertIn("Because we waited, to help, many people came now!", result)

    def test_everyday_connectors_preserve_context_and_check_token_cost(self):
        en = ("As a matter of fact, she visits from time to time. On the other hand, they rarely come. "
              "They arrived at the same time, then left. There is a hole in the end of the pipe. "
              "The road is open for the most part of the year.")
        ru = ("Время от времени мы встречаемся. Тем не менее, иногда мы спорим. "
              "Он подошёл с другой стороны, чтобы её увидеть.")
        with patch("tokzip.cleaners.prose.replacement_cost", return_value=(3, 2)):
            self.assertEqual(compress_prose(en),
                             "In fact, she visits occasionally. However, they rarely come. "
                             "They arrived at the same time, then left. There is a hole in the end of the pipe. "
                             "The road is open for the most part of the year.")
            self.assertEqual(compress_prose(ru),
                             "Иногда мы встречаемся. Всё же, иногда мы спорим. "
                             "Он подошёл с другой стороны, чтобы её увидеть.")
        with patch("tokzip.cleaners.prose.replacement_cost", return_value=(2, 3)):
            self.assertEqual(compress_prose(en), en)
            self.assertEqual(compress_prose(ru), ru)

    def test_typography_checks_each_active_tokenizer(self):
        text = "«Слово» — мяг\xadкий\xa0текст…"
        for profile in ("o200k", "gemini"):
            with self.subTest(profile=profile):
                result = compress_prose(text, profile)
                self.assertLessEqual(phrase_cost(result, profile), phrase_cost(text, profile))
                self.assertNotIn("\xad", result)
        with patch("tokzip.cleaners.prose.replacement_cost", return_value=(1, 2)) as cost:
            self.assertEqual(compress_prose(text, "gemini"), text)
            self.assertTrue(all(call.args[-1] == "gemini" for call in cost.call_args_list))

    def test_recurring_dialogue_and_protection(self):
        examples = {"en": ('"Come here", said Alice.', "[USERS] U0=Alice", "U0: Come here"),
                    "ru": ("— Идём дальше, — сказал Алексей.", "[УЧАСТНИКИ] U0=Алексей", "U0: Идём дальше")}
        for lang, (line, legend, speech) in examples.items():
            with self.subTest(lang=lang):
                text = (line + "\n") * 8 + "```\n" + line + "\n```\n├── " + line
                result = compress_prose(text, lang=lang, dialogue=True)
                self.assertTrue(result.startswith(legend))
                self.assertEqual(result.count(speech), 8)
                self.assertTrue(result.endswith("```\n" + line + "\n```\n├── " + line))

    def test_synonyms_are_directed_and_can_feed_dictionary(self):
        prose = ("We commenced the expedition, and we are commencing another. "
                 "Approximately equal numbers. Он осуществлял контроль и осуществлял проверку. "
                 "Играли на скрипке. Колоссальная буря стихла.")
        with patch("tokzip.cleaners.prose.replacement_cost", return_value=(3, 2)):
            out = compress_prose(prose, synonyms=True)
        for text in ("started the expedition", "starting another", "Approximately equal", "осуществлял контроль",
                     "проводил проверку", "Играли на скрипке", "Огромная буря"):
            self.assertIn(text, out)
        equal = "We used tools, used supplies, and used lanterns. We utilized rope."
        with patch("tokzip.cleaners.prose.replacement_cost", return_value=(1, 1)):
            self.assertIn("We used rope", compress_prose(equal, synonyms=True))
        rows = "\n".join(f"{n}: They {verb} the long winter expedition through the mountain pass."
                         for n in range(40) for verb in ("commenced", "started"))
        with patch("tokzip.cleaners.prose.replacement_cost", return_value=(1, 1)):
            packed = run_job(Source(text=rows), Options(mode="brutal", synonyms=True, write=False), LOGGER)
        self.assertGreater(packed.dict_entries, 0)
        self.assertNotIn("commenced", decompress(packed.text))

    def test_synonym_provider_respects_protected_spans(self):
        class Provider:
            def alternatives(self, word, following):
                return ("short",) if word == "extraordinarily" and following == "long" else ()

        source = [("extraordinarily long", False), ("`extraordinarily long`", True)]
        self.assertEqual(compress_segments(source, prose=False, synonyms=True, provider=Provider()),
                         [("short long", False), source[1]])


class AITests(unittest.TestCase):
    def response(self, obj):
        return io.BytesIO(json.dumps(obj).encode())

    def test_ai_accepts_rewrites_with_prose_abbreviations(self):
        original = "For the morning meal at 9 a.m., pack some fresh fruit, e.g. apples and pears."
        candidate = "At 9 a.m., pack fruit, e.g. apples."
        response = {"choices": [{"message": {"content": candidate}}]}
        with patch("tokzip.ai._open", return_value=self.response(response)) as fetch:
            options = Options(ai_url="http://localhost:11434/v1", ai_model="mock", write=False, use_dict=False)
            result = run_job(Source(text=original), options, LOGGER)
        fetch.assert_called_once()
        self.assertEqual(json.loads(fetch.call_args.args[0].data)["messages"][1]["content"], original)
        self.assertEqual(result.text, candidate)

    def test_openai_payload_protection_and_original_statistics(self):
        phrase = "At this point in time, Alice carries precisely 42 stones through the valley."
        original = ("---\ntitle: KEEP_YAML\n---\n" + phrase + "\n`KEEP_INLINE`\n"
                    "```\nKEEP_FENCE\n```\n=== [FILE: KEEP_FILE] ===\n"
                    "https://example.com/KEEP_URL src/KEEP_PATH.py $P 12:00")
        payloads = []

        def transport(request, timeout):
            payloads.append(json.loads(request.data))
            self.assertEqual(request.full_url, "https://example.com/v1/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
            self.assertGreater(timeout, 0)
            return self.response({"choices": [{"message": {"content": "Alice carries 42 stones."}}]})

        with patch("tokzip.ai._open", side_effect=transport):
            opts = Options(ai_url="https://example.com/v1", ai_model="mock", ai_key="test-secret",
                           prose=True, write=False, use_dict=False, budget=1)
            packed = run_job(Source(text=original, name="story.md"), opts, LOGGER)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["messages"][1]["content"], phrase)
        self.assertEqual(packed.tok_before, count_tokens(original)[0])
        self.assertEqual(packed.orig_bytes, len(original.encode()))
        self.assertFalse(packed.budget_met)
        self.assertEqual(packed.text, original.replace(phrase, "Alice carries 42 stones."))

    def test_ollama_chunks_and_rejects_missing_facts(self):
        phrase = "Alice should carry exactly 42 stones along the north path."
        compressor = AICompressor(Options(ai_model="local", ai_url="http://localhost:11434/api/generate", ai_mode="prune"))
        requests = []

        def transport(request, timeout):
            requests.append(json.loads(request.data))
            self.assertFalse(requests[-1]["stream"])
            self.assertEqual(requests[-1]["model"], "local")
            return self.response({"response": "Walk north with 41 stones.", "done": True})

        original = (phrase + "\n") * 160
        with patch("tokzip.ai._open", side_effect=transport):
            self.assertEqual(compressor.rewrite(original), original)
        self.assertGreater(len(requests), 1)
        self.assertTrue(all(len(request["prompt"]) <= 4000 for request in requests))

    def test_network_errors_and_no_calls_without_explicit_activation(self):
        phrase = "This is more than five words in a short source."
        for error, diagnostic in ((TimeoutError(), "timed out"), (URLError("offline"), "unreachable"),
                                  (HTTPError("https://example.com", 403, "denied", {}, None), "HTTP 403")):
            with self.subTest(error=error), patch("tokzip.ai._open", side_effect=error):
                with self.assertRaisesRegex(RuntimeError, diagnostic):
                    AICompressor(Options(ai_model="mock")).rewrite(phrase)
        with patch("tokzip.ai._open", return_value=io.BytesIO(b"bad JSON")):
            with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
                AICompressor(Options(ai_model="mock")).rewrite(phrase)
        with patch.dict(os.environ, {"TOKZIP_AI_URL": "https://example.com", "TOKZIP_AI_MODEL": "mock",
                                     "OPENAI_API_KEY": "ambient"}), patch("tokzip.ai._open") as fetch:
            result = run_job(Source(text=phrase), Options(ai_key="unused", write=False), LOGGER)
            self.assertEqual(result.text, phrase)
            fetch.assert_not_called()
