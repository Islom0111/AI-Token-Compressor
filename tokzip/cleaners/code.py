from __future__ import annotations

import ast
import io
import math
import re
import tokenize
import warnings
from functools import lru_cache

from ..config import ModeCfg


CODE_STYLES = {}


def _register(style: str, *extensions: str) -> None:
    CODE_STYLES.update(dict.fromkeys(extensions, style))


_register("py", ".py", ".pyw")
_register("hash", ".sh", ".bash", ".zsh", ".rb", ".pl", ".yml", ".yaml", ".toml", ".r", ".mk")
_register("ps", ".ps1", ".psm1", ".psd1")
_register("bat", ".bat", ".cmd")
_register("c", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs",
          ".java", ".go", ".rs", ".php", ".kt", ".kts", ".swift", ".dart", ".scala", ".groovy",
          ".gradle", ".scss", ".less")
_register("css", ".css")
_register("sql", ".sql")
_register("html", ".html", ".htm", ".xml", ".xaml", ".csproj")

_CHAR_LIT_EXTS = {".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".java", ".go", ".rs", ".kt", ".kts", ".swift", ".scala"}
_RE_BAT_COMMENT = re.compile(r"(?im)^[ \t]*(?:@?rem(?:[ \t][^\n]*)?|::[^\n]*)$\n?")
_HEREDOC = re.compile(r"<<[-~]?[ \t]*[\\'\"]?\w")
_YAML_SCALAR = re.compile(r"(?m)(?:^|:[ \t]+|-[ \t]+)[ \t]*[|>][-+1-9]{0,2}[ \t]*(?:#.*)?$")


def _tokens(code: str) -> list[tokenize.TokenInfo]:
    return list(tokenize.generate_tokens(io.StringIO(code).readline))


def _python_string_lines(tokens: list[tokenize.TokenInfo]) -> set[int]:
    protected = set()
    interpolated = []
    for token in tokens:
        kind = tokenize.tok_name[token.type]
        if kind in ("FSTRING_START", "TSTRING_START"):
            interpolated.append(token.start[0])
        elif kind in ("FSTRING_END", "TSTRING_END"):
            start = interpolated.pop()
            if start < token.end[0]:
                protected.update(range(start, token.end[0] + 1))
        elif token.type == tokenize.STRING and token.start[0] < token.end[0]:
            protected.update(range(token.start[0], token.end[0] + 1))
    return protected


def _python_edits(code: str, tree: ast.AST, tokens: list[tokenize.TokenInfo]) -> str:
    lines = code.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    edits = []

    def character_offset(line: int, byte_column: int) -> int:
        prefix = lines[line - 1].encode("utf-8")[:byte_column]
        return starts[line - 1] + len(prefix.decode("utf-8"))

    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if ast.get_docstring(node, clean=False) is None:
            continue
        doc, *rest = node.body
        start = character_offset(doc.lineno, doc.col_offset)
        end = character_offset(doc.end_lineno, doc.end_col_offset)
        tail = lines[doc.end_lineno - 1][end - starts[doc.end_lineno - 1]:]
        next_is_string = (rest and isinstance(rest[0], ast.Expr)
                          and isinstance(rest[0].value, ast.Constant)
                          and isinstance(rest[0].value.value, str))
        needs_pass = (not rest and not isinstance(node, ast.Module)) or next_is_string
        if not needs_pass and tail.lstrip().startswith(";"):
            after_semicolon = tail.split(";", 1)[1]
            end += len(tail) - len(after_semicolon.lstrip(" \t"))
        edits.append((start, end, "pass" if needs_pass else ""))

    for token in tokens:
        if token.type == tokenize.COMMENT:
            line, column = token.start
            if line == 1 and column == 0 and token.string.startswith("#!"):
                continue
            edits.append((starts[line - 1] + column, starts[line - 1] + token.end[1], ""))

    parts, cursor = [], 0
    for start, end, replacement in sorted(edits):
        if start >= cursor:
            parts.extend((code[cursor:start], replacement))
            cursor = end
    parts.append(code[cursor:])
    return "".join(parts)


def _clean_python(original: str, cfg: ModeCfg) -> str:
    code = original.replace("\r\n", "\n").replace("\r", "\n")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(code)
            if cfg.strip_comments:
                compile(tree, "<input>", "exec", dont_inherit=True)
                code = _python_edits(code, tree, _tokens(code))
                tree = ast.parse(code)
                compile(tree, "<input>", "exec", dont_inherit=True)
            protected = _python_string_lines(_tokens(code))
            # Explicit continuation backslashes need their following physical lines.
            lines = code.split("\n")
            if any(line.endswith("\\") and i not in protected for i, line in enumerate(lines, 1)):
                return code
            formatted = _format_lines(code, protected, cfg.blank_code)
            if ast.dump(ast.parse(formatted)) == ast.dump(tree):
                return formatted
            return code
    except (SyntaxError, ValueError, UnicodeError, RecursionError, tokenize.TokenError):
        return original


@lru_cache(maxsize=None)
def _style_regex(style: str, ext: str) -> re.Pattern:
    dq = r'"(?:\\[\s\S]|[^"\\\n])*"'
    sq = r"'(?:\\[\s\S]|[^'\\\n])*'"
    if style == "hash":
        strings = r"""\"{3}[\s\S]*?\"{3}|'{3}[\s\S]*?'{3}|"(?:\\[\s\S]|[^"\\])*"|'[^']*'"""
        comments = r"(?<![^\s])#[^\n]*"
    elif style == "ps":
        strings = (r'@"[ \t]*\n[\s\S]*?^[ \t]*"@|@\x27[ \t]*\n[\s\S]*?^[ \t]*\x27@|'
                   r'"(?:\x60[\s\S]|""|[^"\x60])*"|\x27(?:\x27\x27|[^\x27])*\x27')
        comments = r"<#[\s\S]*?#>|(?<![^\s])#[^\n]*"
    elif style in ("c", "css"):
        if ext in _CHAR_LIT_EXTS:
            sq = r"'(?:\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|[\s\S])|[^'\\\n])'"
        parts = [r'(?P<raw_quotes>"{3,})[\s\S]*?(?P=raw_quotes)', dq, sq,
                 r"\x60(?:\\[\s\S]|[^\x60\\])*\x60"]
        if ext == ".cs":
            parts.insert(0, r'@"(?:[^"]|"")*"')
        elif ext in {".c", ".h", ".cc", ".cpp", ".hpp"}:
            parts.insert(0, r'R"(?P<cpp_delimiter>[^()\s\\]{0,16})\([\s\S]*?\)(?P=cpp_delimiter)"')
        elif ext == ".rs":
            parts.insert(0, r'(?<!\w)[bc]?r(?P<rust_hashes>#*)"[\s\S]*?"(?P=rust_hashes)')
        strings = "|".join(parts)
        comments = r"/\*[\s\S]*?\*/" if style == "css" else r"/\*[\s\S]*?\*/|(?<!:)//[^\n]*"
    elif style == "sql":
        strings = r"(?P<dollar>\$(?:[A-Za-z_]\w*)?\$)[\s\S]*?(?P=dollar)|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\""
        comments = r"--[^\n]*|/\*[\s\S]*?\*/"
    else:  # HTML and XML
        strings = r"<!\[CDATA\[[\s\S]*?\]\]>|" + dq + "|" + sq
        comments = r"<!--[\s\S]*?-->"
    return re.compile(f"(?P<literal>{strings})|(?P<comment>{comments})", re.MULTILINE)


def _protected_lines(code: str, regex: re.Pattern) -> set[int]:
    protected = set()
    line, previous = 1, 0
    for match in regex.finditer(code):
        if match["literal"] is None:
            continue
        span = match[0].count("\n")
        if span:
            line += code.count("\n", previous, match.start())
            previous = match.start()
            protected.update(range(line, line + span + 1))
    return protected


def _indent_unit(code: str, protected: set[int]) -> int:
    unit = 0
    for i, line in enumerate(code.split("\n"), 1):
        if i not in protected and line.strip():
            lead = line[:len(line) - len(line.lstrip(" \t"))]
            if "\t" in lead:
                return 0
            unit = math.gcd(unit, len(lead))
    return unit


def _format_lines(code: str, protected: set[int], max_blank: int, unit: int = 0,
                  flatten: bool = False) -> str:
    out, blank = [], 0
    for i, line in enumerate(code.split("\n"), 1):
        if i in protected:
            out.append(line)
            blank = 0
            continue
        line = line.rstrip()
        if not line:
            blank += 1
            if blank <= max_blank:
                out.append("")
            continue
        blank = 0
        if flatten:
            line = line.lstrip(" \t")
        elif unit > 1:
            body = line.lstrip(" ")
            line = " " * ((len(line) - len(body)) // unit) + body
        out.append(line)
    return "\n".join(out).strip("\n")


def clean_code(code: str, ext: str, cfg: ModeCfg) -> str:
    ext = ext.lower()
    style = CODE_STYLES.get(ext)
    if style == "py":
        return _clean_python(code, cfg)
    if not style:
        return code
    # Whitespace in these constructs can be data or shell syntax.
    if (ext in {".sh", ".bash", ".zsh", ".rb", ".pl", ".php"} and _HEREDOC.search(code)
            or ext in {".yaml", ".yml"} and _YAML_SCALAR.search(code)):
        return code
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    if style == "bat":
        return _format_lines(_RE_BAT_COMMENT.sub("", code) if cfg.strip_comments else code,
                             set(), cfg.blank_code)
    regex = _style_regex(style, ext)
    if cfg.strip_comments:
        def replace(match: re.Match) -> str:
            literal = match["literal"]
            if literal is not None:
                return literal
            comment = match["comment"]
            if match.start() == 0 and comment.startswith("#!"):
                return comment
            if comment.startswith(("/*", "<#", "<!--")):
                return "\n" * comment.count("\n") or " "
            return ""

        code = regex.sub(replace, code)
    protected = _protected_lines(code, regex)
    reindent = cfg.reindent and style not in {"hash", "html"}
    return _format_lines(code, protected, cfg.blank_code,
                         _indent_unit(code, protected) if reindent else 0,
                         cfg.flatten and reindent and ext != ".scala")
