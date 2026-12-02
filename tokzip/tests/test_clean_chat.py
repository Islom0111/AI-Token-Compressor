import unittest

from tokzip.cleaners.chat import clean_chat, looks_like_chat
from tokzip.config import MODES


class CleanChatTests(unittest.TestCase):
    def test_telegram_inline_headers_with_optional_seconds(self):
        raw = ("[01.04.2026 10:20] Ava: **Hello**\r\n"
               "second line\r\n[01.04.2026 10:21:35] Ben: Hello: Ava\r\n"
               "[02.04.2026 11:22] Ava: Back")
        self.assertTrue(looks_like_chat(raw))
        self.assertFalse(looks_like_chat("~~~\n" + raw + "\n~~~"))
        self.assertEqual(clean_chat(raw, MODES["max"]),
                         "[USERS] U0=Ava U1=Ben\n#01.04.2026\n10:20 U0:\nHello\nsecond line\n"
                         "10:21:35 U1: Hello: Ava\n#02.04.2026\n11:22 U0: Back")
        self.assertNotIn("10:21", clean_chat(raw, MODES["brutal"]))

    def test_fences_protect_code_from_chat_and_markdown_rules(self):
        backticks = chr(96) * 3
        snippet = f"{backticks}python\ndef greet():\n    print('🔥  **hello**')  \n\n### 12 April\n{backticks}"
        raw = f"### 1 April\n**Ava** · 10:20\nTry this:\n{snippet}\n**Ben** · 10:21\n[фото]"
        cleaned = clean_chat(raw, MODES["brutal"])
        self.assertIn(snippet, cleaned)
        self.assertIn("[MEDIA]", cleaned)
        self.assertIn("[USERS] U0=Ava U1=Ben\n#1 April", cleaned)
        self.assertIn("U1: $P", cleaned)
        self.assertNotIn("\n\n#1 April", cleaned)

    def test_multiline_and_indented_messages_keep_their_boundaries(self):
        raw = "**Ava** · 10:20\nOne\n\nTwo\n    if ready:\n        run()\n**Ava** · 10:21\nNext"
        self.assertEqual(
            clean_chat(raw, MODES["max"], "ru"),
            "[УЧАСТНИКИ] U0=Ava\n10:20 U0:\nOne\n\nTwo\n    if ready:\n        run()\n10:21 U0: Next",
        )

    def test_fenced_examples_do_not_trigger_chat_detection(self):
        lines = "A · 10:00\nB · 10:01\nC · 10:02"
        self.assertTrue(looks_like_chat(lines))
        self.assertFalse(looks_like_chat(f"~~~text\n{lines}\n~~~"))
