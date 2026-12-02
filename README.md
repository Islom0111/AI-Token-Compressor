# tokzip

<p align="center"><img src="https://raw.githubusercontent.com/Islom0111/AI-Token-Compressor/main/docs/logo.png" alt="tokzip logo" width="120"></p>

![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB)
![MIT License](https://img.shields.io/badge/License-MIT-64748B)
![Zero required dependencies](https://img.shields.io/badge/Required%20dependencies-0-16836E)
![v2.0.1](https://img.shields.io/badge/Version-v2.0.1-5965B4)

tokzip trims chats, source code, JSON, logs, and entire folders for AI prompts. It runs offline with Python 3.9 or later.

This personal project is shared as-is and may receive occasional updates.

[Русская версия](https://github.com/Islom0111/AI-Token-Compressor/blob/main/README.ru.md)

## Quick start

Install from PyPI.

```sh
pip install tokzip
```

On macOS and Linux, use `pipx install tokzip` or `pipx install "tokzip[full]"` to avoid PEP 668 restrictions (`externally-managed-environment`) on global `pip` installs.

Choose `tokens` for cached o200k counts, `gemini` for cached SentencePiece counts, `dnd` for GUI drag-and-drop, or `full` for all three.

```sh
pip install "tokzip[tokens]"
pip install "tokzip[gemini]"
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
| `## Inventory` | `## Inventory` |
| `**Ready**    to process.` | `Ready to process.` |

| Mode | What it changes |
| --- | --- |
| `high` | Tidies whitespace, keeps comments and formatting, and looks for clear dictionary savings. |
| `max` | Default. Keeps Markdown headings and removes emphasis, comments in recognized code, and Python docstrings. Packs repeated lines and finds more dictionary candidates. |
| `brutal` | Also removes heading markers in Markdown files, emoji from prose, and chat timestamps. Packs directory trees and repeated document blocks. |

Markdown files keep YAML frontmatter delimiters and content. Hash-prefixed lines in `.txt` and extensionless files are kept in every mode. Telegram copy-paste message headers with `DD.MM.YYYY HH:MM` or `DD.MM.YYYY HH:MM:SS` are recognized automatically. Chat code fences keep their line breaks and indentation. JSON compaction keeps string contents and number spellings. Code cleanup outside Python uses language-specific patterns and preserves recognized multiline literals.

## CLI and local expansion

```sh
tokzip --stdin --stdout < input.txt
tokzip - --stdout --lang ru < input.txt
tokzip notes.md --dry-run
tokzip --expand bundle.txt --stdout
```

In PowerShell, use `Get-Content -Raw input.txt | tokzip --stdin --stdout` to pipe a file.

`--stdout` sends just the result to stdout and reports statistics on stderr. `--dry-run` reports statistics without writing files or using the clipboard. File output copies the file to the clipboard when the OS supports it. Use `--no-clip` to skip copying or `--clip-text` to copy the text. Run `tokzip --help` for all flags.

```sh
tokzip project/ --skeleton --no-clip
tokzip project/ --budget 32k --skeleton --tokenizer gemini --no-clip
tokzip --diff --stdout
tokzip src/ --diff HEAD~1 --stdout
```

- `--skeleton` uses Python's AST to retain imports, classes, decorators, signatures, and annotations while replacing function and method bodies with `...`. The outline is reformatted as Python source. Files in other languages and Python files with invalid syntax use the regular cleaner. The GUI also has a Python skeleton toggle.
- `--budget` tries `high`, `max`, and `brutal` in order, followed by `brutal` with Python skeletons when `--skeleton` is enabled. `32k` means 32,000 tokens. If no result fits, tokzip outputs the smallest candidate and reports that the budget was exceeded. The report identifies estimated counts.
- `--diff [REF]` uses Git on `PATH` and compares the current working tree to `HEAD` or the given ref. It bundles the current contents of staged, unstaged, and untracked changed files within the selected path, or within the current directory when no path is given. Git-ignored untracked files, deleted files, binary files, and paths filtered by the repository root's `.compressignore` or the sensitive-name rules are skipped.

`--expand` (also `--decompress`) expands v1.0 output into the cleaned text. It restores dictionary phrases, line and block repeats, shared blocks, and compact trees. Cleanup itself can discard comments, formatting, chat timestamps, and other content. Use the original files when you need their exact contents.

Directory scans skip sensitive names such as `.env`, private keys, and credential JSON files. They also skip symbolic links and known binary files. To add project-specific filters, put a UTF-8 `.compressignore` in the scanned directory. Use one case-sensitive glob per line, such as `*.log`, `drafts/**/private-*.md`, or `generated/` for directories. Blank lines and lines beginning with `#` are ignored. `--include-secrets` overrides the built-in sensitive-name filter. Explicitly selected files are read directly. Review a bundle before sharing it.

Saved results go to `./compressed_files/` in your working directory unless you pass `-o`. The OS determines the user log directory.

| OS | Log folder |
| --- | --- |
| Windows | `%LOCALAPPDATA%\tokzip\logs` |
| macOS | `~/Library/Logs/tokzip/` |
| Linux | `~/.local/state/tokzip/logs/` or `$XDG_STATE_HOME/tokzip/logs/` |

## Offline token counts

The CLI and GUI offer `o200k` (default) and `gemini`. Select Gemini for prompts intended for Google AI Studio. Both profiles estimate counts without optional dependencies or an API key.

### o200k

After installing the `tokens` or `full` extra, run this command once while online to cache the `o200k_base` vocabulary.

```sh
python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
```

tokzip reads the vocabulary from the local cache and estimates counts if the tokenizer or cached vocabulary is unavailable.

### Gemini

Install `tokzip[gemini]` or `tokzip[full]`. Download Google's Gemma 3 `tokenizer_gemma3.model` once and move it to the offline machine if needed. Google documents that Gemma 3 uses the Gemini 2.0 text tokenizer. [Gemma 3 tokenizer](https://storage.googleapis.com/gemma-data/tokenizers/tokenizer_gemma3.model) · [Gemma 3 technical report](https://storage.googleapis.com/deepmind-media/gemma/Gemma3Report.pdf)

Set `TOKZIP_GEMINI_MODEL` to the local file path, or save the file as `tokenizer.model` in `%LOCALAPPDATA%\tokzip` on Windows or `$XDG_CACHE_HOME/tokzip` (default `~/.cache/tokzip`) on macOS and Linux. The supported file has SHA-256 `1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c`. tokzip verifies the hash and loads the model locally. It falls back to the Gemini estimate whenever the model or package is unavailable. Counts cover the input text and output bundle. AI Studio can also count model-specific prompt formatting or non-text content.

### Large files

At 16 MiB of input, including the combined size of a directory, tokzip switches to bounded reads and sampled token estimates. With `--budget`, it estimates the entire output. It preserves Markdown fences, packs consecutive repeated lines and bounded groups of tree rows, and uses local dictionaries for repeated lines and shared line prefixes throughout the file. Whole-document repeat matching is skipped. Code, JSON, and chat files up to 2 MiB still use their dedicated cleaners. Individual files of those types above 2 MiB pass through with normalized line endings when streaming is active.

Use `--expand` with a version that supports local stream dictionaries to expand new large-file output. This version also expands older files. Use `-o`, the default output file, or `--stdout` for large results. Compression uses a temporary file for the cleaned body, and `--clip-text` only copies results that fit in the small in-memory preview.

## Measured examples

Historical measurements from v1.2.4 on Python 3.14.3. The synthetic UTF-8 samples were a 40-line maintenance log, 28 Python functions with comments and docstrings, and four copies of the same Unicode directory tree. Byte counts below are from the exact-token runs.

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

## Author & Attribution

`tokzip` was created by Islom0111. The [MIT License](https://github.com/Islom0111/AI-Token-Compressor/blob/main/LICENSE) requires preserving the copyright and permission notices in all copies, including forks, and in substantial portions of the software.

Optional attribution you can copy into a README.

```markdown
[tokzip](https://github.com/Islom0111/AI-Token-Compressor) was created by [Islom0111](https://github.com/Islom0111).
```
