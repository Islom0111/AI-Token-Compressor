"""Compatibility entry point for older invocations."""

from tokzip.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
