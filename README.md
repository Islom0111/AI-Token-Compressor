# tokzip

<p align="center"><img src="https://raw.githubusercontent.com/Islom0111/AI-Token-Compressor/main/docs/logo.png" alt="tokzip logo" width="120"></p>

![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB)
![MIT License](https://img.shields.io/badge/License-MIT-64748B)
![Zero required dependencies](https://img.shields.io/badge/Required%20dependencies-0-16836E)
![v1.2.4](https://img.shields.io/badge/Version-v1.2.4-5965B4)

tokzip trims chats, source code, JSON, logs, and entire folders for AI prompts. It runs offline with Python 3.9 or later.

This personal project is shared as-is and may receive occasional updates.

[Русская версия](https://github.com/Islom0111/AI-Token-Compressor/blob/main/README.ru.md)

## Quick start

Install from PyPI.

```sh
pip install tokzip
```

On macOS and Linux, use `pipx install tokzip` or `pipx install "tokzip[full]"` to avoid PEP 668 restrictions (`externally-managed-environment`) on global `pip` installs.

Choose `tokens` for exact token counts, `dnd` for drag-and-drop in the GUI, or `full` for both.

```sh
pip install "tokzip[tokens]"
pip install "tokzip[dnd]"
pip install "tokzip[full]"
```

Compress a file or folder, or open the GUI.

```sh
tokzip notes.md --no-clip
tokzip ./project --brutal -o bundle.txt --no-clip
tokzip --gui
```

Run `tokzip` without arguments from a terminal to open the GUI. The GUI requires Tk.

For jobs that take about a quarter second or longer, the CLI shows a rotating activity indicator on interactive stderr and the GUI shows it next to the progress bar. The CLI hides it in quiet mode and when `--stdout` sends the result directly to the terminal.

### From source

In a clone or unpacked copy of the repository, run `python -m pip install .` to install the `tokzip` command. To run directly from that folder, replace `tokzip` in the examples with `python -m tokzip` or `python compress.py`. On Windows, `tokzip.cmd` accepts the same arguments.

## Before → after

| Input | Output in `max` |
| --- | --- |
| `## Inventory` | `Inventory` |
| `**Ready**    to process.` | `Ready to process.` |

| Mode | What it changes |
| --- | --- |
| `high` | Tidies whitespace, keeps comments and formatting, and looks for clear dictionary savings. |
| `max` | Default. Removes Markdown emphasis, comments in recognized code, and Python docstrings. Packs repeated lines and finds more dictionary candidates. |
| `brutal` | Also removes emoji from prose and chat timestamps. Packs directory trees and repeated document blocks. |

Chat code fences keep their line breaks and indentation. JSON compaction keeps string contents and number spellings. Code cleanup outside Python uses language-specific patterns and preserves recognized multiline literals.

## CLI and local expansion

```sh
tokzip --stdin --stdout < input.txt
tokzip - --stdout --lang ru < input.txt
tokzip notes.md --dry-run
tokzip --expand bundle.txt --stdout
```

In PowerShell, use `Get-Content -Raw input.txt | tokzip --stdin --stdout` to pipe a file.

`--stdout` sends just the result to stdout and reports statistics on stderr. `--dry-run` reports statistics without writing files or using the clipboard. File output copies the file to the clipboard when the OS supports it. Use `--no-clip` to skip copying or `--clip-text` to copy the text. Run `tokzip --help` for all flags.

`--expand` (also `--decompress`) expands v1.0 output into the cleaned text. It restores dictionary phrases, line and block repeats, shared blocks, and compact trees. Cleanup itself can discard comments, formatting, chat timestamps, and other content. Use the original files when you need their exact contents.

Directory scans skip sensitive names such as `.env`, private keys, and credential JSON files. They also skip symbolic links and known binary files. To add project-specific filters, put a UTF-8 `.compressignore` in the scanned directory. Use one case-sensitive glob per line, such as `*.log`, `drafts/**/private-*.md`, or `generated/` for directories. Blank lines and lines beginning with `#` are ignored. `--include-secrets` overrides the built-in sensitive-name filter. Explicitly selected files are read directly. Review a bundle before sharing it.

Saved results go to `./compressed_files/` in your working directory unless you pass `-o`. The OS determines the user log directory.

| OS | Log folder |
| --- | --- |
| Windows | `%LOCALAPPDATA%\tokzip\logs` |
| macOS | `~/Library/Logs/tokzip/` |
| Linux | `~/.local/state/tokzip/logs/` or `$XDG_STATE_HOME/tokzip/logs/` |

## Exact token counts

After installing the `tokens` or `full` extra, run this command once while online to cache the `o200k_base` vocabulary.

```sh
python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
```

tokzip reads the vocabulary from the local cache and estimates counts if the tokenizer or cached vocabulary is unavailable.

### Large files

At 16 MiB of input, including the combined size of a directory, tokzip switches to bounded reads and sampled token estimates. It preserves Markdown fences, packs consecutive repeated lines and bounded groups of tree rows, and uses local dictionaries for repeated lines and shared line prefixes throughout the file. Whole-document repeat matching is skipped. Code, JSON, and chat text expand with normalized line endings.

Use `--expand` with a version that supports local stream dictionaries to expand new large-file output. This version also expands older files. Use `-o`, the default output file, or `--stdout` for large results. Compression uses a temporary file for the cleaned body, and `--clip-text` only copies results that fit in the small in-memory preview.

## Measured examples

Measured on Python 3.14.3 by running the CLI on synthetic UTF-8 files. The samples were a 40-line maintenance log, 28 Python functions with comments and docstrings, and four copies of the same Unicode directory tree. Byte counts below are from the exact-token runs.

| Sample | Mode | UTF-8 bytes | `o200k_base` tokens | Stdlib estimate |
| --- | --- | ---: | ---: | ---: |
| Repeated log | `high` | 4,079 → 945 | 599 → 301 | 999 → 273 |
| Commented Python | `max` | 4,720 → 1,017 | 896 → 297 | 1,538 → 468 |
| Repeated directory tree | `brutal` | 5,367 → 814 | 1,903 → 342 | 1,931 → 385 |

## Previews

Open the GUI in English with `tokzip --gui --lang en`. Use `--no-color` or set `NO_COLOR` for plain terminal output.

![GUI showing a compressed maintenance log](https://raw.githubusercontent.com/Islom0111/AI-Token-Compressor/main/docs/gui_preview.png)

![CLI dry run on the same sample](https://raw.githubusercontent.com/Islom0111/AI-Token-Compressor/main/docs/cli_preview.png)

Run the local test suite with `python -m unittest discover`.

[Release notes for v1.2.4](https://github.com/Islom0111/AI-Token-Compressor/blob/main/docs/releases/v1.2.4.md) · [Changelog](https://github.com/Islom0111/AI-Token-Compressor/blob/main/CHANGELOG.md) · [Early releases](https://github.com/Islom0111/AI-Token-Compressor/blob/main/docs/pre-git-history.md) · [MIT license](https://github.com/Islom0111/AI-Token-Compressor/blob/main/LICENSE)
