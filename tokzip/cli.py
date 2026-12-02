"""Command-line entry point. The GUI is loaded only when requested."""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import ExitStack, contextmanager
from itertools import cycle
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
from .version import __version__


class _ConsoleHandler(logging.StreamHandler):
    _spinner_text = "  Processing... "
    _spinner_visible = False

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
                    self.stream.write(f"\r{self._spinner_text}{frame}")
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


def cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=APP_NAME, description=f"{APP_NAME} · Offline text compression")
    parser.add_argument("target", nargs="?", help="Input file, directory, or - for stdin")
    parser.add_argument("--stdin", action="store_true", help="Read piped text from stdin")
    parser.add_argument("-t", "--type", choices=("auto", "chat", "code", "json", "text"), default="auto",
                        help="Content type (default: auto)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-m", "--mode", choices=MODES, default=DEFAULT_MODE,
                      help="Compression mode (default: max)")
    mode.add_argument("--brutal", dest="mode", action="store_const", const="brutal",
                      help="Shortcut for --mode brutal")
    parser.add_argument("--lang", choices=("en", "ru"), default="en", help="Output tag language")
    parser.add_argument("--include-secrets", action="store_true", help="Include sensitive paths in directory scans")
    parser.add_argument("--no-dict", action="store_true", help="Disable the repeat dictionary")
    parser.add_argument("--hint", action="store_true", help="Explain dictionary markers in the output")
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
    method = "o200k_base" if result.exact_tokens else "estimate"
    print(f"{APP_NAME} {'expansion' if args.expand else args.mode}", file=stream)
    print(f"  Tokens  {result.tok_before:,} → {result.tok_after:,}  ({method})", file=stream)
    print(f"  Bytes   {result.orig_bytes:,} → {result.new_bytes:,}", file=stream)
    print(f"  Files   {result.files}  |  Dictionary entries  {result.dict_entries}  |  "
          f"Time  {result.seconds:.2f} s", file=stream)
    if args.dry_run:
        print("  Dry run · no file written", file=stream)
    elif not args.stdout:
        print(f"  Saved   {result.output_path}", file=stream)


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")
    arguments = sys.argv[1:] if argv is None else argv
    parser = cli_parser()
    args = parser.parse_args(arguments)
    if args.stdin and args.target not in (None, "-"):
        parser.error("--stdin cannot be used with a file or directory")
    if args.gui and (args.stdin or args.target == "-" or args.stdout or args.dry_run or args.expand):
        parser.error("--gui requires a file or directory and runs in interactive mode")

    stack = ExitStack()
    try:
        implicit_input = None
        if not arguments and not sys.stdin.isatty():
            implicit_input = _read_stdin(stack)
        if args.gui or (not arguments and implicit_input is None):
            try:
                from .gui import run_gui
                run_gui(args.target)
                return 0
            except (ImportError, RuntimeError) as error:
                print(f"GUI is unavailable: {error}", file=sys.stderr)
                if args.gui:
                    return 1
        if args.stdin or args.target == "-" or implicit_input is not None:
            source = implicit_input if implicit_input is not None else _read_stdin(stack)
        elif args.target:
            source = Source(path=normalize_fs_path(args.target))
        else:
            pipe = _read_stdin(stack) if arguments and not sys.stdin.isatty() else None
            if pipe is not None and (pipe.path or pipe.text or args.stdout or args.dry_run or args.expand):
                source = pipe
            elif args.cli and (default := _default_input()):
                source = Source(path=normalize_fs_path(default))
            else:
                parser.error("provide a file, directory, or stdin (use --gui to open the GUI)")

        handler = _ConsoleHandler(sys.stderr)
        handler.setLevel(logging.INFO if args.verbose else logging.ERROR if args.quiet else logging.WARNING)
        logger = setup_logging(cleanup=not args.no_log_cleanup, extra=handler,
                               write=not (args.dry_run or args.stdout))
        options = Options(mode=args.mode, ctype=args.type, use_dict=not args.no_dict, hint=args.hint,
                          output=args.output, lang=args.lang, include_secrets=args.include_secrets,
                          write=not (args.dry_run or args.stdout))
        animate = not args.quiet and sys.stderr.isatty() and not (args.stdout and sys.stdout.isatty())
        with handler.spinner(animate):
            result = run_job(source, options, logger, expand=args.expand,
                             output_stream=sys.stdout if args.stdout else None)
        if args.stdout:
            sys.stdout.flush()
        if not args.quiet:
            _report(result, args)
        elif not (args.stdout or args.dry_run):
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
        print("Interrupted.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        print(f"{APP_NAME}: {error}", file=sys.stderr)
        return 1
    finally:
        stack.close()
