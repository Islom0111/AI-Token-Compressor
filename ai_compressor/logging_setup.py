"""User-local logs with best-effort retention."""

import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional


class UiLogHandler(logging.Handler):
    def __init__(self, queue):
        super().__init__(logging.INFO)
        self.queue = queue

    def emit(self, record: logging.LogRecord) -> None:
        self.queue.put(("log", record.levelno, self.format(record)))


def log_directory() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return base / "AI-Token-Compressor" / "logs"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "AI-Token-Compressor"
    state = os.environ.get("XDG_STATE_HOME")
    base = Path(state) if state and Path(state).is_absolute() else Path.home() / ".local" / "state"
    return base / "ai-token-compressor" / "logs"


def setup_logging(cleanup: bool = True, extra: Optional[logging.Handler] = None,
                  write: bool = True) -> logging.Logger:
    logger = logging.getLogger("ai_compressor")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(extra if extra is not None else logging.NullHandler())
    if not write:
        return logger

    try:
        directory = log_directory()
        directory.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(directory / f"compress_{datetime.now():%Y-%m-%d}.log",
                                      encoding="utf-8")
    except OSError as error:
        logger.warning("File logging is unavailable: %s", error)
        return logger
    handler.setFormatter(logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    if cleanup:
        cutoff = time.time() - 90 * 86400
        for path in directory.glob("compress_????-??-??.log"):
            try:
                if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError as error:
                logger.debug("Could not remove old log %s: %s", path, error)
    return logger
