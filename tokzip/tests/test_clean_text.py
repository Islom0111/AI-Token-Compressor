import unittest

from tokzip.cleaners.json_fmt import clean_json
from tokzip.cleaners.text import clean_text, compact_trees
from tokzip.config import MODES


class CleanTextTests(unittest.TestCase):
    def test_headings_emphasis_and_horizontal_rules_by_mode(self):
        raw = "# **Title**\n## *Subtitle* ##\n###### _Deep_\n\n---\n\n    # Indented code"
        self.assertEqual(clean_text(raw, ".md", MODES["high"]), raw)
        self.assertEqual(clean_text(raw, ".md", MODES["max"]),
                         "# Title\n## Subtitle ##\n###### Deep\n\n    # Indented code")
        self.assertEqual(clean_text(raw, ".markdown", MODES["brutal"]),
                         "Title\nSubtitle\nDeep\n    # Indented code")

    def test_plain_text_hashes_are_literal(self):
        raw = "#123\n#include <stdio.h>\n#define SIZE 12\n# shell comment\n#1 April\n# Title"
        for ext in ("", ".txt"):
            self.assertEqual(clean_text(raw, ext, MODES["brutal"]), raw)

    def test_frontmatter_preserves_yaml_and_delimiters(self):
        frontmatter = '---\ntitle: "**A**   B"\nitems:\n  - a\n# YAML comment\n---\n'
        raw = frontmatter + "# Title\n---\nDone"
        self.assertEqual(clean_text(raw, ".md", MODES["brutal"]), frontmatter + "Title\nDone")
        self.assertEqual(clean_text("a  \nb", ".md", MODES["high"]), "a  \nb")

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
