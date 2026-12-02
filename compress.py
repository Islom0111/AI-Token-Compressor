"""Compatibility entry point for older invocations."""

from ai_compressor.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
