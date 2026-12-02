#!/usr/bin/env python3
"""
Bump the project version in every place that declares it.

    uv run python scripts/bump_version.py 2.0.19

Edits pyproject.toml, app/version.py and CITATION.cff (version and
date-released), adds a dated stub to CHANGELOG.md, runs `uv lock`, restores the
lockfile's `revision` line if uv changed it, then runs check_versions.py
against the new version. It does not commit, push or tag.
"""
import datetime
import re
import subprocess  # nosec B404 - runs fixed git/uv commands only
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(*cmd, capture=False):
    return subprocess.run(cmd, cwd=ROOT, check=True, text=True, capture_output=capture)  # nosec B603


def sub_once(text, pattern, new, label):
    out, n = re.subn(pattern, lambda m: m.group(1) + new + m.group(2), text, flags=re.M)
    if n != 1:
        sys.exit(f"Expected exactly one match for {label}, found {n}. Nothing was changed.")
    return out


def main():
    arg = sys.argv[1].removeprefix("v") if len(sys.argv) == 2 else ""
    if not re.fullmatch(r"\d+\.\d+\.\d+", arg):
        sys.exit("Usage: bump_version.py X.Y.Z")
    new = arg

    if run("git", "status", "--porcelain", capture=True).stdout.strip():
        sys.exit("Working tree is not clean. Commit or stash first, on a release branch.")

    current = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    if new == current:
        sys.exit(f"Already at {current}.")
    today = datetime.date.today().isoformat()

    # Compute every edit first, so a failed match changes nothing.
    edits = {}
    edits["pyproject.toml"] = sub_once(
        (ROOT / "pyproject.toml").read_text(), r'(^version = ")[^"]+(")', new, "pyproject.toml version")
    edits["app/version.py"] = sub_once(
        (ROOT / "app/version.py").read_text(), r'(^_DEFAULT_APP_VERSION = ")[^"]+(")', new, "app/version.py")
    cff = (ROOT / "CITATION.cff").read_text()
    cff = sub_once(cff, r'(^version: ")[^"]+(")', new, "CITATION.cff version")
    cff = sub_once(cff, r'(^date-released: ")[^"]+(")', today, "CITATION.cff date-released")
    edits["CITATION.cff"] = cff

    log = (ROOT / "CHANGELOG.md").read_text()
    m = re.search(r"^## \[v", log, re.M)
    if not m:
        sys.exit("No '## [v' entry found in CHANGELOG.md. Nothing was changed.")
    stub = f"## [v{new}] - {today}\n\n### Changed\n- TODO: describe the changes in this release.\n\n"
    edits["CHANGELOG.md"] = log[:m.start()] + stub + log[m.start():]

    for name, text in edits.items():
        (ROOT / name).write_text(text)

    run("uv", "lock")

    # uv sometimes rewrites the lockfile's format revision. Keep the committed one.
    committed = re.search(r"^revision = \d+$", run("git", "show", "HEAD:uv.lock", capture=True).stdout, re.M)
    lock = (ROOT / "uv.lock").read_text()
    if committed:
        fixed = re.sub(r"^revision = \d+$", committed.group(0), lock, count=1, flags=re.M)
        if fixed != lock:
            (ROOT / "uv.lock").write_text(fixed)
            print(f"Restored uv.lock '{committed.group(0)}'.")

    run(sys.executable, "scripts/check_versions.py", new)
    print(f"\nBumped {current} -> {new}.")
    print("Next: replace the TODO in CHANGELOG.md, review `git diff`, then commit and open the PR.")


if __name__ == "__main__":
    main()
