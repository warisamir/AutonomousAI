"""Fail if files contain credentials or a real .env file is about to be committed.

Usage:
  python scripts/check_secrets.py --staged   # what a commit would include (hook)
  python scripts/check_secrets.py --all      # every tracked or untracked-unignored file

Reports file:line and the secret kind only. The value is never printed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from repo_agent.security.secrets import find_secrets

MAX_BYTES = 2 * 1024 * 1024
FORBIDDEN_NAMES = {".env"}
FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _git(*args: str) -> list[str]:
    out = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.split("\0") if line]


def candidate_files(staged: bool) -> list[str]:
    if staged:
        return _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
    return _git("ls-files", "-co", "--exclude-standard", "-z")


def forbidden_name(path: str) -> bool:
    name = PurePosixPath(path).name
    if name == ".env.example":
        return False
    return (
        name in FORBIDDEN_NAMES
        or name.startswith(".env.")
        or name.endswith(FORBIDDEN_SUFFIXES)
    )


def scan(paths: list[str], staged: bool) -> list[str]:
    problems: list[str] = []
    for path in paths:
        if forbidden_name(path):
            problems.append(f"{path}: file type must never be committed")
            continue
        if staged:
            blob = subprocess.run(
                ["git", "show", f":{path}"],
                cwd=ROOT,
                capture_output=True,
                check=False,
            ).stdout
        else:
            file = ROOT / path
            if not file.is_file() or file.stat().st_size > MAX_BYTES:
                continue
            blob = file.read_bytes()
        if b"\0" in blob[:4096]:
            continue
        text = blob.decode("utf-8", errors="replace")
        for hit in find_secrets(text):
            line = text.count("\n", 0, hit.start) + 1
            problems.append(f"{path}:{line}: possible {hit.kind}")
    return problems


def main(argv: list[str]) -> int:
    staged = "--staged" in argv
    if not staged and "--all" not in argv:
        print(__doc__)
        return 2
    problems = scan(candidate_files(staged), staged)
    if problems:
        print("Secret check FAILED (values are not shown):")
        for problem in problems:
            print(f"  {problem}")
        return 1
    print("Secret check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
