"""Plain, reviewable pull-request text. Pure: no I/O, no model call.

The text states facts the checkpoints already hold (cause, cited evidence,
tests, reviewer concerns) and says plainly that a person must review it. It is
redacted and length-capped. It carries no author trailers or tool banners.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from repo_agent.repair.records import FixRecord
from repo_agent.security.secrets import redact

MAX_TITLE_CHARS = 100
MAX_BODY_CHARS = 8000
MAX_EVIDENCE_LINES = 10
MAX_CAUSE_CHARS = 1500  # a long cause must not push the evidence out of the body
_FOOTER = (
    "Opened as a **draft** by an automated agent. It was produced and checked by "
    "models, so a person must review the change and its test before merging."
)


class PullRequestDraft(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    body: str


def render_pull_request(record: FixRecord) -> PullRequestDraft:
    if not record.ready or record.branch is None or record.commit is None:
        raise ValueError("only a validated fix can have a pull request")
    parts = record.finding.split(":", 3)
    rule = parts[1] if len(parts) > 1 else "finding"
    location = parts[2] + ":" + parts[3] if len(parts) > 3 else record.finding
    title = redact(f"Fix {rule} at {location}")[:MAX_TITLE_CHARS]

    lines = [
        "## Summary",
        f"Automated fix for `{record.finding}`.",
        "",
        "## Root cause",
        record.cause[:MAX_CAUSE_CHARS] or "_not recorded_",
        "",
        "## Evidence",
    ]
    lines += [
        f"- `{item.path}:{item.line}`" for item in record.evidence[:MAX_EVIDENCE_LINES]
    ]
    if not record.evidence:
        lines.append("- _none recorded_")
    lines += ["", "## Changed files"]
    lines += [f"- `{path}`" for path in record.files] or ["- _not recorded_"]
    lines += ["", "## Verification", record.tests_summary or "_not recorded_"]
    lines += ["", "## Reviewer concerns"]
    lines += [f"- {concern}" for concern in record.review_concerns] or ["- none raised"]
    lines += [
        "",
        "---",
        _FOOTER,
    ]
    body = redact("\n".join(lines))[:MAX_BODY_CHARS]
    return PullRequestDraft(title=title, body=body)
