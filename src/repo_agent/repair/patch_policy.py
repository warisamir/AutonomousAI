"""Decide whether a model-proposed unified diff may be applied. Pure, no I/O.

A diff from a model is untrusted input. It is assessed before anything touches
a working tree:

- REJECTED: never applied. Unsafe or unreviewable content (path escapes,
  ``.git``, CI and hook files, credentials files, binary data, symlinks, mode
  changes, renames, an added secret, or a diff larger than the limits).
- NEEDS_APPROVAL: allowed only with a recorded human approval. Matches the
  security model's sensitive areas: schema migrations, authentication and
  security code, dependency and container definitions, file deletions.
- ACCEPTED: everything else.
"""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict

from repo_agent.security.secrets import find_secrets

MAX_PATCH_BYTES = 40_000
MAX_FILES = 5
MAX_CHANGED_LINES = 400

_PROTECTED_PREFIXES = (".git/", ".github/", "scripts/hooks/")
_PROTECTED_NAMES = frozenset({".env", ".gitattributes", ".gitmodules"})
_PROTECTED_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_APPROVAL_PREFIXES = ("migrations/", "alembic/")
_APPROVAL_NAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "poetry.lock",
        "pipfile",
        "pipfile.lock",
    }
)
_APPROVAL_WORDS = (
    "auth",
    "security",
    "secret",
    "permission",
    "password",
    "token",
    "crypto",
)
_DIFF_HEADER = re.compile(r"^diff --git a/(.+) b/(.+)$")
_UNSAFE_LINE_PREFIXES = (
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "similarity index ",
    "old mode ",
    "new mode ",
    "GIT binary patch",
    "Binary files ",
)


class PatchVerdict(StrEnum):
    ACCEPTED = "ACCEPTED"
    NEEDS_APPROVAL = "NEEDS_APPROVAL"
    REJECTED = "REJECTED"


class PatchAssessment(BaseModel):
    model_config = ConfigDict(frozen=True)

    verdict: PatchVerdict
    files: tuple[str, ...] = ()
    changed_lines: int = 0
    # Reasons are conditions only; they never quote patch content.
    reasons: tuple[str, ...] = ()

    @property
    def applicable(self) -> bool:
        return self.verdict is not PatchVerdict.REJECTED


def assess_patch(diff: str) -> PatchAssessment:
    rejected: list[str] = []
    approval: list[str] = []

    if not diff.strip():
        return PatchAssessment(verdict=PatchVerdict.REJECTED, reasons=("empty patch",))
    if len(diff.encode("utf-8", errors="replace")) > MAX_PATCH_BYTES:
        return PatchAssessment(
            verdict=PatchVerdict.REJECTED, reasons=("patch exceeds the size limit",)
        )
    if "\0" in diff:
        return PatchAssessment(
            verdict=PatchVerdict.REJECTED, reasons=("patch contains a NUL byte",)
        )
    if find_secrets(diff):
        rejected.append("patch contains a credential-shaped string")

    files: list[str] = []
    changed = 0
    in_hunk = False
    for line in diff.splitlines():
        header = _DIFF_HEADER.match(line)
        if header:
            in_hunk = False
            old, new = header.group(1), header.group(2)
            if old != new:
                rejected.append("patch renames or moves a file")
            reason = _unsafe_path_reason(new)
            if reason:
                rejected.append(reason)
            else:
                files.append(new)
                approval.extend(_approval_reasons(new))
            continue
        if line.startswith(_UNSAFE_LINE_PREFIXES):
            rejected.append("patch contains a binary, mode or rename change")
        elif line.startswith(("new file mode 120000", "deleted file mode 120000")):
            rejected.append("patch creates or removes a symlink")
        elif line.startswith("deleted file mode"):
            approval.append("patch deletes a file")
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-") and not line.startswith(("+++", "---")):
            changed += 1

    if not files and not rejected:
        rejected.append("no file changes found in the patch")
    if len(files) > MAX_FILES:
        rejected.append("patch touches too many files")
    if changed > MAX_CHANGED_LINES:
        rejected.append("patch changes too many lines")

    if rejected:
        verdict = PatchVerdict.REJECTED
        reasons = rejected
    elif approval:
        verdict = PatchVerdict.NEEDS_APPROVAL
        reasons = approval
    else:
        verdict, reasons = PatchVerdict.ACCEPTED, ["within automated limits"]
    return PatchAssessment(
        verdict=verdict,
        files=tuple(dict.fromkeys(files)),
        changed_lines=changed,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def _unsafe_path_reason(path: str) -> str | None:
    if not path or "\\" in path or ":" in path or "\0" in path:
        return "patch path is not a plain relative POSIX path"
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        return "patch path escapes the repository"
    lowered = path.lower()
    name = pure.name.lower()
    if (
        lowered.startswith(_PROTECTED_PREFIXES)
        or name in _PROTECTED_NAMES
        or name.startswith(".env")
        or name.endswith(_PROTECTED_SUFFIXES)
    ):
        return "patch touches a protected file"
    return None


def _approval_reasons(path: str) -> list[str]:
    lowered = path.lower()
    name = PurePosixPath(lowered).name
    reasons: list[str] = []
    if lowered.startswith(_APPROVAL_PREFIXES):
        reasons.append("patch changes a schema migration")
    if (
        name in _APPROVAL_NAMES
        or name.startswith(("requirements", "dockerfile", "docker-compose"))
        or name.endswith(".lock")
    ):
        reasons.append("patch changes dependencies or container definitions")
    if any(
        word in segment
        for segment in PurePosixPath(lowered).parts
        for word in _APPROVAL_WORDS
    ):
        reasons.append("patch changes authentication or security code")
    return reasons
