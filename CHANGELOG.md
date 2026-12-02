# Changelog

## Unreleased

- Renamed the project, Python package, and command to `tokzip`.
- Updated both quick starts to use the PyPI package.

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
