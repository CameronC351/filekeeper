"""Publish a new version in one step:   python packaging/release.py 1.4.1

It checks everything is committed and the tests pass, sets the version, tags it and pushes. GitHub then builds
the installers and publishes them as a Release, and every copy of FileKeeper offers it to its user.
Beta versions: python packaging/release.py 1.5.0-beta1  (only people who chose "Also try beta versions" see it).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from filekeeper.updater import is_newer, parse_version  # noqa: E402


def git(*args: str, check: bool = True) -> str:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    if check and out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed:\n{out.stderr.strip() or out.stdout.strip()}")
    return out.stdout.strip()


def current_version() -> str:
    return re.search(r'__version__ = "(.*)"', (ROOT / "src/filekeeper/__init__.py").read_text()).group(1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", help="for example 1.4.1 or 1.5.0-beta1")
    ap.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    ap.add_argument("--skip-tests", action="store_true")
    args = ap.parse_args()
    version = args.version.lstrip("v")
    try:
        parse_version(version)
    except ValueError:
        raise SystemExit("The version must look like 1.4.1 (or 1.5.0-beta1).") from None
    now = current_version()
    if not is_newer(version, now):
        raise SystemExit(f"{version} isn't newer than the current version, {now}.")
    if git("rev-parse", "--abbrev-ref", "HEAD") != "main":
        raise SystemExit("Switch to the main branch first.")
    if git("status", "--porcelain"):
        raise SystemExit("There are unsaved changes. Commit them first (or ask Claude to).")
    if git("tag", "-l", f"v{version}"):
        raise SystemExit(f"v{version} already exists.")
    if not args.skip_tests:
        print("Running the tests…")
        if subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT).returncode != 0:
            raise SystemExit("The tests failed, so nothing was released.")
    if not args.yes and input(f"Release {now} → {version}? This publishes it to everyone. [y/N] ").lower() != "y":
        raise SystemExit("Cancelled.")
    for rel, pattern in (("src/filekeeper/__init__.py", r'__version__ = ".*"'), ("pyproject.toml", r'(?m)^version = ".*"')):
        path = ROOT / rel
        replacement = f'__version__ = "{version}"' if rel.endswith("__init__.py") else f'version = "{version}"'
        path.write_text(re.sub(pattern, replacement, path.read_text(), count=1))
    git("add", "-A")
    git("commit", "-m", f"Release {version}")
    git("tag", f"v{version}")
    git("push", "origin", "main", f"v{version}")
    print(f"\nPublished v{version}. GitHub is building the installers (about 15 minutes):")
    print("  https://github.com/" + re.search(r"github\.com[:/](.+?)(?:\.git)?$", git("remote", "get-url", "origin")).group(1) + "/actions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
