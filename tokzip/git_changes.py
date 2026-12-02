"""Select changed working-tree text files with Git's NUL-delimited output."""

import os
import subprocess
from pathlib import Path


def changed_files(target: Path, ref: str) -> tuple[Path, set[Path]]:
    def git(directory, *args, check=True):
        try:
            result = subprocess.run(["git", "-C", str(directory), *args], capture_output=True)
        except FileNotFoundError as error:
            raise ValueError("--diff requires Git on PATH.") from error
        if check and result.returncode:
            detail = result.stderr.decode("utf-8", "replace").strip()
            raise ValueError(f"Git could not select changed files: {detail}")
        return result.stdout if check else result

    directory = target if target.is_dir() else target.parent
    root = Path(os.fsdecode(git(directory, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()
    revision = git(root, "rev-parse", "--verify", "--end-of-options", (ref or "HEAD") + "^{tree}", check=False)
    if revision.returncode == 0:
        tree = revision.stdout.strip().decode("ascii")
        records = git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--numstat", "-z",
                      "--diff-filter=ACMRT", tree, "--")
        tracked = set()
        for record in records.split(b"\0"):
            if record:
                added, removed, name = record.split(b"\t", 2)
                if added != b"-" and removed != b"-":
                    tracked.add(name)
    elif not ref and git(root, "symbolic-ref", "-q", "HEAD", check=False).returncode == 0:
        tracked = set(git(root, "ls-files", "--cached", "-z").split(b"\0"))
    else:
        raise ValueError(f"Git reference could not be resolved: {ref or 'HEAD'}")

    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
    paths = {root / os.fsdecode(name) for name in tracked.union(untracked) if name}
    return root, {path for path in paths if path == target or path.is_relative_to(target)}
