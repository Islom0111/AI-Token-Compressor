# Changelog

## 3.0.1

- Preserved distinct words with doubled letters and protected names at sentence starts. Clear key repeats and keyboard-layout slips still qualify for repair.
- Kept dotted abbreviations in prose and AI rewrites. Expanded English and Russian dialogue attribution and everyday prose shortening.
- Rechecked dictionary savings after switching to fixed-width tags and after assigning global tags across windows. Used three-digit numeric tags first and corrected dictionary highlighting in the GUI. [Release notes](docs/releases/v3.0.1.md)

## 3.0.0

- Replaced the 100,000-word dictionary cutoff with bounded packing. In-memory and streaming dictionaries can share prefixes across inflections using fixed-width tags. Expansion still reads v1 and v2 formats.
- Added opt-in typo repair, prose shortening, story dialogue labels, and directed synonym unification to the CLI and GUI. The optional `semantic` extra adds SymSpell and pymorphy3.
- Added explicitly enabled AI compression for native Ollama and OpenAI-compatible endpoints. Protected spans stay local. Budgets reuse AI responses across compression attempts.
- Kept Python 3.9+ support and zero required dependencies. The base install works offline. [Release notes](docs/releases/v3.0.0.md)

## 2.0.1

- Restored colored CLI help on supported terminals with Python 3.14 and later. Use `--no-color` for plain help.
- Added author attribution to both READMEs.

## 2.0.0

- Added `--skeleton` for Python signatures, `--budget` for progressive compression, and `--diff [REF]` for changed Git files.
- Added offline Gemini token estimates and optional SHA-256-verified Gemma 3 SentencePiece counts. Recalibrated the default o200k estimates and made dictionary selection account for actual tag costs when an encoder is available.
- Preserved Markdown headings in `max`, preserved YAML frontmatter, and kept hash-prefixed lines in plain text. `brutal` removes Markdown heading markers.
- Fixed JS and TypeScript regex handling, limited triple-quoted strings to supporting languages, and applied full cleaners to small code, JSON, and chat files in streamed bundles.
- Recognized Telegram copy-paste timestamps with optional seconds. Added tokenizer and Python skeleton controls to the GUI.

## 1.2.4

- Fixed image and repository links in both READMEs for GitHub and PyPI.
- Added `pipx` installation guidance for macOS and Linux and standardized examples on the installed `tokzip` command.
- Added Python 3.14 and 3.15 PyPI classifiers. [Release notes](docs/releases/v1.2.4.md)

## 1.2.3

- Added a branded window icon and packaged it with the Python distribution.
- Added automated Windows executable builds with release version metadata. [Release notes](docs/releases/v1.2.3.md)

## 1.2.2

- Improved large-file compression with bounded dictionaries that capture repeated lines and shared line prefixes throughout the input.
- On a 4.12 GB Markdown benchmark, byte savings improved from 1.81% to 15.74%, and estimated token savings reached 9.30%. [Release notes](docs/releases/v1.2.2.md)

## 1.2.1

- Styled the interactive CLI with the GUI's Obsidian Graphite palette.
- Added English and Russian interface previews and made the GUI language selectable with `--lang`. [Release notes](docs/releases/v1.2.1.md)

## 1.2.0

- Added a rotating activity indicator for longer CLI and GUI jobs. [Release notes](docs/releases/v1.2.0.md)

## 1.1.0

- Renamed the project, Python package, and command to `tokzip`.
- Updated both quick starts to use the PyPI package.
- Streamed input files and directory bundles of 16 MiB or more, with bounded dictionary mining, tree packing, and sampled token estimates.
- Added streamed expansion, atomic file output, and stdout support for large results. Legacy compressed output still expands.
- Verified SHA-256 round-trips on 50 and 100 MiB Markdown dumps, with compression using under 28 MiB of peak RSS on Windows.

## 1.0.0

- Packaged the utility with Python 3.9+ support, an installed CLI, and optional tokenizer and drag-and-drop extras.
- Added stdin, stdout, dry runs, clipboard text, English and Russian tags, and local expansion of dictionaries, repeat markers, shared blocks, and compact trees.
- Preserved code fences and multiline chat messages. Used Python tokenization and AST checks for comment and docstring cleanup.
- Filtered sensitive paths during directory scans, added `.compressignore`, and guarded output from overwriting input files. Moved logging to the user's state directory.
- Checked the complete dictionary output for token savings in every mode. Added local tests and bilingual documentation.

## v0.4.0 · 2026-11-06

- Released the Tk interface, Windows launcher, three compression modes, and optional `o200k_base` token counts.

## v0.3.0 · 2026-11-04

- Added path aliases, directory bundles, and n-gram dictionary compression.

## v0.2.0-experimental · 2026-11-03

- Experimented with finding repeated phrases in parallel.

## v0.1.0 · 2026-11-03

- Saved the first script for chat, code, JSON, and plain-text cleanup.

See [Early releases](docs/pre-git-history.md) for the archived scripts and their original dates.
