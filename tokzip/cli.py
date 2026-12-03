"""Command-line entry point. The GUI is loaded only when requested."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from itertools import cycle, takewhile
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from typing import Optional

from .clipboard import copy_file_to_clipboard, copy_text_to_clipboard
from .config import APP_NAME, DEFAULT_MODE, MODES, SPINNER_DELAY, SPINNER_FRAMES, SPINNER_INTERVAL, Options, Source
from .logging_setup import setup_logging
from .pathguard import decode_bytes, normalize_fs_path
from .runner import run_job
from .streaming import CHUNK_SIZE
from .tokens import TOKENIZERS
from .version import __version__


def _console_color(stream, plain: bool) -> bool:
    if stream is None or plain or "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb" or not stream.isatty():
        return False
    if sys.platform != "win32":
        return True

    import ctypes
    import msvcrt
    from ctypes import wintypes

    try:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
    except (AttributeError, OSError, ValueError):
        return False
    mode = wintypes.DWORD()
    console = ctypes.windll.kernel32
    virtual_terminal = 0x0004
    return bool(console.GetConsoleMode(handle, ctypes.byref(mode)) and
                (mode.value & virtual_terminal or console.SetConsoleMode(handle, mode.value | virtual_terminal)))


def _paint(text: str, color: str, enabled: bool) -> str:
    return f"\x1b[38;2;{color}m{text}\x1b[0m" if enabled else text


_HEADING = "194;197;239"
_ACCENT = "169;176;229"
_TEXT = "229;231;235"
_MUTED = "166;170;180"
_BORDER = "96;99;121"
_WARNING = "209;177;104"
_ERROR = "223;146;146"


class _ConsoleHandler(logging.StreamHandler):
    _spinner_visible = False

    def __init__(self, stream, color, russian):
        super().__init__(stream)
        self.color = color
        self._spinner_text = "  Обработка… " if russian else "  Processing… "

    def format(self, record):
        color = _ERROR if record.levelno >= logging.ERROR else _WARNING if record.levelno >= logging.WARNING else _MUTED
        return _paint(super().format(record), color, self.color)

    def _clear_spinner(self):
        if self._spinner_visible:
            self.stream.write("\r" + " " * (len(self._spinner_text) + 1) + "\r")
            self.flush()
            self._spinner_visible = False

    def emit(self, record):
        self._clear_spinner()
        super().emit(record)

    @contextmanager
    def spinner(self, enabled):
        if not enabled:
            yield
            return

        stop = Event()

        def animate():
            delay = SPINNER_DELAY
            for frame in cycle(SPINNER_FRAMES):
                if stop.wait(delay):
                    break
                self.acquire()
                try:
                    self.stream.write("\r" + _paint(f"{self._spinner_text}{frame}", _ACCENT, self.color))
                    self._spinner_visible = True
                    self.flush()
                finally:
                    self.release()
                delay = SPINNER_INTERVAL

        thread = Thread(target=animate, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
            self._clear_spinner()


class _ArgumentParser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        if file is not None or sys.stderr is not None:
            super()._print_message(message, file)


def _parse_budget(value: str) -> int:
    raw = value.lower()
    digits = raw.removesuffix("k")
    try:
        if not digits.isascii() or not digits.isdecimal() or int(digits) <= 0:
            raise ValueError
        return int(digits) * (1000 if raw.endswith("k") else 1)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a positive token count such as 32k or 128000") from error


def cli_parser(*, color: bool = True) -> argparse.ArgumentParser:
    color_option = {"color": color} if sys.version_info >= (3, 14) else {}
    parser = _ArgumentParser(prog=APP_NAME, description=f"{APP_NAME} · Offline text compression", **color_option)
    parser.add_argument("target", nargs="?", help="Input file, directory, or - for stdin")
    parser.add_argument("--stdin", action="store_true", help="Read piped text from stdin")
    parser.add_argument("-t", "--type", choices=("auto", "chat", "code", "json", "text"), default="auto",
                        help="Content type (default: auto)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-m", "--mode", choices=MODES, default=DEFAULT_MODE,
                      help="Compression mode (default: max)")
    mode.add_argument("--brutal", dest="mode", action="store_const", const="brutal",
                      help="Shortcut for --mode brutal")
    parser.add_argument("--lang", choices=("en", "ru"), help="Language for output tags, summary, and GUI")
    parser.add_argument("--include-secrets", action="store_true", help="Include sensitive paths in directory scans")
    parser.add_argument("--no-dict", action="store_true", help="Disable the repeat dictionary")
    parser.add_argument("--hint", action="store_true", help="Explain dictionary markers in the output")
    parser.add_argument("--tokenizer", choices=TOKENIZERS, default="o200k", help="Tokenizer for counting and compression")
    parser.add_argument("--skeleton", action="store_true", help="Keep Python signatures and replace function bodies with ...")
    parser.add_argument("--fix-typos", action="store_true", help="Repair high-confidence typos in prose and chat")
    parser.add_argument("--prose", action="store_true", help="Shorten verbose prose and recurring story dialogue")
    parser.add_argument("--synonyms", action="store_true", help="Unify selected synonyms in prose and chat")
    parser.add_argument("--ai", action="store_true", help="Send eligible prose to a configured AI endpoint")
    parser.add_argument("--ai-url", metavar="URL", help="AI endpoint or server base URL (enables AI)")
    parser.add_argument("--ai-model", metavar="MODEL", help="AI model name (enables AI)")
    parser.add_argument("--ai-key", metavar="KEY", help="AI bearer key (prefer TOKZIP_AI_KEY in the environment)")
    parser.add_argument("--ai-mode", choices=("telegraphic", "prune"), default="telegraphic",
                        help="AI compression style (default: telegraphic)")
    parser.add_argument("--budget", type=_parse_budget, metavar="TOKENS", help="Try stronger modes to fit a limit such as 32k")
    parser.add_argument("--diff", nargs="?", const="", metavar="REF", help="Compress changed Git files, comparing to HEAD by default")
    parser.add_argument("--expand", "--decompress", action="store_true",
                        help="Expand dictionary, repeat, block, and tree tags")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("-o", "--output", metavar="PATH", help="Output file or existing directory")
    output.add_argument("--stdout", action="store_true", help="Send the result to stdout without saving a file")
    parser.add_argument("--dry-run", action="store_true", help="Report the result without writing or copying it")
    clipboard = parser.add_mutually_exclusive_group()
    clipboard.add_argument("--no-clip", action="store_true", help="Skip clipboard copying")
    clipboard.add_argument("--clip-text", action="store_true", help="Copy the result text to the clipboard")
    parser.add_argument("--no-log-cleanup", action="store_true", help="Keep old logs")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-q", "--quiet", action="store_true", help="Print only the saved path or stdout result")
    verbosity.add_argument("-v", "--verbose", action="store_true", help="Show processing messages")
    parser.add_argument("--no-color", action="store_true", help="Use plain console output")
    interface = parser.add_mutually_exclusive_group()
    interface.add_argument("--gui", action="store_true", help="Open the GUI")
    interface.add_argument("--cli", action="store_true", help="Use the command line without opening the GUI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _read_stdin(stack: ExitStack) -> Source:
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    head = stream.read(CHUNK_SIZE)
    if len(head) < CHUNK_SIZE:
        return Source(text=decode_bytes(head) if isinstance(head, bytes) else head, name="stdin")
    directory = stack.enter_context(TemporaryDirectory())
    path = Path(directory) / "stdin.txt"
    with path.open("wb") as temp:
        part = head
        while part:
            temp.write(part if isinstance(part, bytes) else part.encode("utf-8"))
            part = stream.read(CHUNK_SIZE)
    return Source(path=path)


def _default_input() -> Optional[str]:
    for name in ("input.markdown", "input.md", "input.txt"):
        if Path(name).is_file():
            return name
    return next((str(path) for path in sorted(Path.cwd().iterdir())
                 if path.is_file() and path.suffix.lower() in {".txt", ".md"}
                 and "_compressed" not in path.stem and "_expanded" not in path.stem), None)


def _report(result, args: argparse.Namespace) -> None:
    stream = sys.stderr if args.stdout else sys.stdout
    if stream is None:
        return
    color = _console_color(stream, args.no_color)
    russian = args.lang == "ru"
    if russian:
        mode = "распаковка" if args.expand else {"high": "бережный", "max": "сильный", "brutal": "жёсткий"}[result.mode]
        tokens, size, files, dictionary, time, saved = "Токены", "Байты", "Файлы", "Записи словаря", "Время", "Файл"
        estimate, seconds, dry_run = "оценка", "с", "Пробный запуск · файл не записан"
    else:
        mode = "expansion" if args.expand else result.mode
        tokens, size, files, dictionary, time, saved = "Tokens", "Bytes", "Files", "Dictionary entries", "Time", "Saved"
        estimate, seconds, dry_run = "estimate", "s", "Dry run · no file written"
    tokenizer = "Gemma 3 SentencePiece" if result.tokenizer == "gemini" else "o200k_base"
    method = tokenizer if result.exact_tokens else f"{tokenizer}, {estimate}"
    if result.skeleton and not args.expand:
        mode += " + " + ("каркас Python" if russian else "Python skeleton")

    def paint(value, role):
        return _paint(value, role, color)

    def row(label, value):
        print(f"  {paint(f'{label:<6}', _MUTED)}  {value}", file=stream)

    def change(before, after):
        numbers = f"{before:,}", f"{after:,}"
        if russian:
            numbers = tuple(number.replace(",", " ") for number in numbers)
        start, end = numbers
        return f"{paint(start, _TEXT)} {paint('→', _MUTED)} {paint(end, _ACCENT)}"

    heading = f"{APP_NAME}  ·  {mode}" if color else f"{APP_NAME} {mode}"
    print(paint(heading, _HEADING), file=stream)
    if color:
        print(paint("─" * 36, _BORDER), file=stream)
    row(tokens, f"{change(result.tok_before, result.tok_after)}  {paint(f'({method})', _MUTED)}")
    if result.budget is not None:
        if russian:
            label, outcome = "Лимит", "соблюдён" if result.budget_met else "превышен"
        else:
            label, outcome = "Budget", "met" if result.budget_met else "exceeded"
        row(label, f"{result.tok_after:,} / {result.budget:,} · {outcome}")
    row(size, change(result.orig_bytes, result.new_bytes))
    separator = paint("  ·  " if color else "  |  ", _MUTED)
    row(files, separator.join((paint(str(result.files), _TEXT),
                               f"{paint(dictionary, _MUTED)}  {paint(str(result.dict_entries), _TEXT)}",
                               f"{paint(time, _MUTED)}  {paint(f'{result.seconds:.2f} {seconds}', _TEXT)}")))
    if args.dry_run:
        print("  " + paint(dry_run, _MUTED), file=stream)
    elif not args.stdout:
        row(saved, paint(result.output_path, _ACCENT))


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")
    arguments = sys.argv[1:] if argv is None else argv
    # argparse prints help during parsing, before the parsed flags are available.
    plain = "--no-color" in takewhile(lambda arg: arg != "--", arguments)
    parser = cli_parser(color=not plain)
    args = parser.parse_args(arguments)
    defaults = Options()
    linguistic = {name: getattr(args, name) for name in ("fix_typos", "prose", "synonyms", "ai", "ai_url",
                                                       "ai_model", "ai_key", "ai_mode")
                  if getattr(args, name) != getattr(defaults, name)}
    if args.stdin and args.target not in (None, "-"):
        parser.error("--stdin cannot be used with a file or directory")
    if args.diff is not None and (args.stdin or args.target == "-" or args.expand or args.gui):
        parser.error("--diff requires Git worktree compression in the CLI")
    if args.budget is not None and (args.gui or args.expand):
        parser.error("--budget requires CLI compression")
    if args.gui and (args.stdin or args.target == "-" or args.stdout or args.dry_run or args.expand):
        parser.error("--gui requires a file or directory and runs in interactive mode")
    if (args.stdin or args.target == "-") and sys.stdin is None:
        parser.error("stdin is unavailable")
    if args.stdout and sys.stdout is None:
        parser.error("stdout is unavailable")

    error_color = _console_color(sys.stderr, args.no_color)
    piped_input = sys.stdin is not None and not sys.stdin.isatty()
    stack = ExitStack()
    try:
        implicit_input = None
        if not arguments and piped_input and not getattr(sys, "frozen", False):
            implicit_input = _read_stdin(stack)
        if args.gui or (not arguments and implicit_input is None):
            try:
                from .gui import run_gui
                gui_opts = dict(linguistic)
                if args.tokenizer != "o200k":
                    gui_opts["tokenizer"] = args.tokenizer
                if args.skeleton:
                    gui_opts["skeleton"] = True
                run_gui(args.target, lang=args.lang, **gui_opts)
                return 0
            except (ImportError, RuntimeError) as error:
                if sys.stderr is not None:
                    print(_paint(f"GUI is unavailable: {error}", _ERROR, error_color), file=sys.stderr)
                if args.gui:
                    return 1
        if args.stdin or args.target == "-" or implicit_input is not None:
            source = implicit_input if implicit_input is not None else _read_stdin(stack)
        elif args.target:
            source = Source(path=normalize_fs_path(args.target))
        elif args.diff is not None:
            source = Source(path=Path.cwd())
        else:
            pipe = _read_stdin(stack) if arguments and piped_input else None
            if pipe is not None and (pipe.path or pipe.text or args.stdout or args.dry_run or args.expand):
                source = pipe
            elif args.cli and (default := _default_input()):
                source = Source(path=normalize_fs_path(default))
            else:
                parser.error("provide a file, directory, or stdin (use --gui to open the GUI)")

        handler = None
        if sys.stderr is not None:
            handler = _ConsoleHandler(sys.stderr, error_color, args.lang == "ru")
            handler.setLevel(logging.INFO if args.verbose else logging.ERROR if args.quiet else logging.WARNING)
        logger = setup_logging(cleanup=not args.no_log_cleanup, extra=handler,
                               write=not (args.dry_run or args.stdout))
        options = Options(mode=args.mode, ctype=args.type, use_dict=not args.no_dict, hint=args.hint,
                          output=args.output, lang=args.lang or "en", include_secrets=args.include_secrets,
                          write=not (args.dry_run or args.stdout), tokenizer=args.tokenizer,
                          skeleton=args.skeleton, budget=args.budget, diff=args.diff, **linguistic)
        animate = (handler is not None and not args.quiet and handler.stream.isatty()
                   and not (args.stdout and sys.stdout is not None and sys.stdout.isatty()))
        with handler.spinner(animate) if handler is not None else nullcontext():
            result = run_job(source, options, logger, expand=args.expand,
                             output_stream=sys.stdout if args.stdout else None)
        if args.stdout and sys.stdout is not None:
            sys.stdout.flush()
        if not args.quiet:
            _report(result, args)
        elif sys.stdout is not None and not (args.stdout or args.dry_run):
            print(result.output_path)
        if not args.dry_run and not args.no_clip:
            if args.clip_text:
                if result.streamed and result.new_bytes and not result.text:
                    logger.warning("Result is too large for text clipboard copying.")
                else:
                    copy_text_to_clipboard(result.text, logger)
            elif not args.stdout:
                copy_file_to_clipboard(result.output_path, logger)
        return 0
    except KeyboardInterrupt:
        message = "Прервано." if args.lang == "ru" else "Interrupted."
        if sys.stderr is not None:
            print(_paint(message, _WARNING, error_color), file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        if sys.stderr is not None:
            print(_paint(f"{APP_NAME}: {error}", _ERROR, error_color), file=sys.stderr)
        return 1
    finally:
        stack.close()
