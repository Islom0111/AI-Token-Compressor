"""Copy result text or a file using the platform's clipboard tools."""

import logging
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Optional


def _run_clipboard(commands: list[tuple[list[str], Optional[bytes]]], logger: logging.Logger) -> bool:
    for args, data in commands:
        executable = shutil.which(args[0])
        if not executable:
            continue
        try:
            subprocess.run([executable, *args[1:]], input=data, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        except (OSError, subprocess.SubprocessError) as error:
            logger.debug("Clipboard command %s failed: %s", args[0], error)
    logger.warning("Clipboard is unavailable.")
    return False


def copy_file_to_clipboard(file_path: str, logger: logging.Logger) -> bool:
    path = Path(file_path).resolve()
    system = platform.system()
    if system == "Windows":
        literal = str(path).replace("'", "''")
        commands = [(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                      f"Set-Clipboard -LiteralPath '{literal}'"], None)]
    elif system == "Darwin":
        literal = str(path).replace("\\", "\\\\").replace('"', '\\"')
        commands = [(["osascript", "-e", f'set the clipboard to POSIX file "{literal}"'], None)]
    else:
        uri = (path.as_uri() + "\r\n").encode("utf-8")
        commands = [(["wl-copy", "--type", "text/uri-list"], uri),
                    (["xclip", "-selection", "clipboard", "-t", "text/uri-list"], uri)]
    return _run_clipboard(commands, logger)


def copy_text_to_clipboard(text: str, logger: logging.Logger) -> bool:
    data = text.encode("utf-8")
    system = platform.system()
    if system == "Windows":
        script = ("$utf8 = [System.Text.UTF8Encoding]::new($false); "
                  "$reader = [System.IO.StreamReader]::new([Console]::OpenStandardInput(), $utf8); "
                  "Set-Clipboard -Value ($reader.ReadToEnd()) -ErrorAction Stop")
        commands = [(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], data)]
    elif system == "Darwin":
        commands = [(["pbcopy"], data)]
    else:
        commands = [(["wl-copy", "--type", "text/plain;charset=utf-8"], data),
                    (["xclip", "-selection", "clipboard"], data),
                    (["xsel", "--clipboard", "--input"], data)]
    return _run_clipboard(commands, logger)
