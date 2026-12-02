import unittest

from ai_compressor.cleaners.json_fmt import clean_json
from ai_compressor.cleaners.text import clean_text, compact_trees
from ai_compressor.config import MODES


class CleanTextTests(unittest.TestCase):
    def test_formatting_keeps_markdown_identifiers_and_fences(self):
        raw = "# Header\n\n**bold**  snake_case and __init__\n\n~~~python\n    # code  \n\n~~~"
        result = clean_text(raw, ".md", MODES["brutal"])
        self.assertEqual(result, "Header\nbold snake_case and __init__\n~~~python\n    # code  \n\n~~~")

    def test_tree_in_a_fence_is_literal(self):
        raw = "~~~\n├── parent\n│   ├── child\n│   └── other\n└── sibling\n~~~"
        self.assertEqual(compact_trees(raw, "en"), raw)

    def test_json_preserves_duplicate_keys_and_string_contents(self):
        raw = r'{ "key" : "a  b  \"", "key": -0, "numbers": [1e+3, 12.000] }'
        self.assertEqual(clean_json(raw), r'{"key":"a  b  \"","key":-0,"numbers":[1e+3,12.000]}')
        self.assertIsNone(clean_json('{"broken":'))
