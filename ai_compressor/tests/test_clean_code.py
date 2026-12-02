import ast
import unittest

from ai_compressor.cleaners.code import clean_code
from ai_compressor.config import MODES


class CleanCodeTests(unittest.TestCase):
    def test_python_tokenize_preserves_values_and_removes_docs(self):
        raw = (
            '#!/usr/bin/env python3\n'
            '"""module docs"""; from __future__ import annotations\n'
            'def café(x):\n'
            '    ("function "  # inside the docstring expression\n'
            '     "docs")\n'
            '    value = r"hello # still text"  # erase me\n'
            '    return f"{x}: {value}"\n'
            'def only_docs(): "empty suite"\n'
            'text = """line with # and trailing space   \n\n    indented 🧑‍💻\n"""\n'
        )
        for mode in ("max", "brutal"):
            with self.subTest(mode=mode):
                result = clean_code(raw, ".pyw", MODES[mode])
                ast.parse(result)
                namespace = {}
                exec(result, namespace)
                self.assertIsNone(namespace["café"].__doc__)
                self.assertEqual(namespace["café"](4), "4: hello # still text")
                self.assertIsNone(namespace["only_docs"]())
                self.assertEqual(namespace["text"], "line with # and trailing space   \n\n    indented 🧑‍💻\n")
                self.assertIn("#!/usr/bin/env python3", result)
                self.assertNotIn("module docs", result)
                self.assertNotIn("erase me", result)
                self.assertNotIn("inside the docstring expression", result)

    def test_invalid_python_is_returned_verbatim(self):
        for raw in ("def x(\r\n    # comment\r\n", 'x = """unterminated\n', "return 1\n"):
            with self.subTest(raw=raw):
                self.assertEqual(clean_code(raw, ".py", MODES["max"]), raw)

    def test_high_preserves_python_comments(self):
        raw = '"""docs"""\nvalue = "# literal"  # actual comment'
        self.assertEqual(clean_code(raw, ".py", MODES["high"]), raw)

    def test_regex_styles_preserve_multiline_strings(self):
        js_literal = chr(96) + "https://example.test\n    // inside a template   \n\n  tail" + chr(96)
        samples = (
            (".js", f"const s = {js_literal};\n// remove\n", js_literal),
            (".cpp", 'auto s = R"tag(line\n    // inside\n  )tag";\n// remove', 'R"tag(line\n    // inside\n  )tag"'),
            (".sql", "select $body$x\n    -- inside\n$body$;\n-- remove", "$body$x\n    -- inside\n$body$"),
            (".ps1", '$x = @"\n  # inside\n"@\n# remove', '@"\n  # inside\n"@'),
        )
        for ext, raw, literal in samples:
            with self.subTest(ext=ext):
                result = clean_code(raw, ext, MODES["brutal"])
                self.assertNotIn("remove", result)
                self.assertIn(literal, result)

    def test_preserves_shell_heredoc_and_yaml_scalar_data(self):
        for ext, raw in ((".sh", "cat <<'EOF'\n # shell data\n\nEOF\n"),
                         (".yaml", "key: |\n  # yaml data\n\n  more\n")):
            with self.subTest(ext=ext):
                self.assertEqual(clean_code(raw, ext, MODES["brutal"]), raw)
