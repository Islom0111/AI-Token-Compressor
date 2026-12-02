"""Write the Windows version resource consumed by PyInstaller."""

import os
import sys
from pathlib import Path
from runpy import run_path

from packaging.version import InvalidVersion, Version
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable,
    VarFileInfo, VarStruct, VSVersionInfo,
)


def windows_version(value):
    try:
        version = Version(value)
    except InvalidVersion:
        return None
    release = version.release
    if not version.epoch and len(release) <= 3 and max(release) <= 65535:
        return release + (0,) * (4 - len(release))
    return None


def main():
    version = windows_version(os.environ.get("RELEASE_TAG", ""))
    if version is None:
        source = Path(__file__).resolve().parents[2] / "tokzip" / "version.py"
        version = windows_version(run_path(str(source))["__version__"])
    if version is None:
        raise SystemExit("Package version cannot be represented in Windows file metadata")

    dotted = ".".join(map(str, version))
    strings = {
        "CompanyName": "Islom0111",
        "FileDescription": "tokzip — Offline AI Prompt & Token Compressor",
        "FileVersion": dotted,
        "InternalName": "tokzip",
        "LegalCopyright": "Copyright (c) 2026 Islom0111. MIT License.",
        "OriginalFilename": "tokzip.exe",
        "ProductName": "tokzip",
        "ProductVersion": dotted,
    }
    info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=version, prodvers=version),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct(key, value) for key, value in strings.items()
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )
    Path(sys.argv[1]).write_text(str(info), encoding="utf-8")


if __name__ == "__main__":
    main()
