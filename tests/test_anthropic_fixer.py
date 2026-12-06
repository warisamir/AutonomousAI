from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from repo_agent.analysis.findings import Finding
from repo_agent.config import Settings
from repo_agent.llm.anthropic_fixer import (
    AnthropicFixProposer,
    AnthropicPatchReviewer,
    extract_diff,
    parse_review,
)
from repo_agent.llm.budget import BudgetLedger
from repo_agent.llm.guarded_client import GuardedClaude
from repo_agent.repair.ports import FixRequest

KEY = "sk-" + "ant-" + "api03-" + "Zz9Yy8Xx" * 4
DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
FINDING = Finding(
    tool="ruff", rule_id="F401", severity="low", path="a.py", line=1, message="m"
)


class FakeClient:
    def __init__(self, text: str) -> None:
        self.calls: list[dict[str, Any]] = []
        self.messages = self
        self._text = text

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self._text)],
            usage=SimpleNamespace(input_tokens=500, output_tokens=200),
            stop_reason="end_turn",
        )


def _setup(
    tmp_path: Path, text: str
) -> tuple[Settings, GuardedClaude, FakeClient, BudgetLedger]:
    (tmp_path / "a.py").write_text("x = 1\n")
    settings = Settings(
        _env_file=None, anthropic_api_key=KEY, llm_ledger_path=tmp_path / "l.db"
    )
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    client = FakeClient(text)
    return settings, GuardedClaude(settings, ledger, client), client, ledger


def test_extract_diff_handles_fences_prose_and_nonsense() -> None:
    assert extract_diff(f"Here:\n```diff\n{DIFF}```\nDone") == DIFF
    assert extract_diff(f"intro\n{DIFF}") == DIFF
    assert extract_diff("I cannot do that") is None


def test_parse_review_fails_closed() -> None:
    assert parse_review('{"approve": true, "concerns": []}').approved
    for bad in (
        None,
        "",
        "yes",
        '{"approve": "true"}',
        "{not json}",
        '{"concerns": []}',
    ):
        assert not parse_review(bad).approved


def test_review_concerns_are_bounded_and_redacted() -> None:
    reply = json.dumps({"approve": False, "concerns": [KEY] + ["x" * 900] * 9})

    verdict = parse_review(reply)

    assert len(verdict.concerns) == 5 and KEY not in " ".join(verdict.concerns)
    assert all(len(c) <= 300 for c in verdict.concerns)


def test_proposer_returns_the_diff_and_uses_the_strong_model(tmp_path: Path) -> None:
    settings, guard, client, ledger = _setup(tmp_path, f"```diff\n{DIFF}```")

    diff = AnthropicFixProposer(settings, guard, tmp_path).propose(
        FixRequest(finding=FINDING, cause="c", feedback="try again")
    )

    assert diff == DIFF
    call = client.calls[0]
    assert call["model"] == "claude-sonnet-5-5" and "tools" not in call
    assert "<feedback>try again</feedback>" in call["messages"][0]["content"]
    assert ledger.spent_nano() > 0


def test_reviewer_uses_a_different_cheaper_model(tmp_path: Path) -> None:
    settings, guard, client, _ = _setup(tmp_path, '{"approve": true, "concerns": []}')

    verdict = AnthropicPatchReviewer(settings, guard).review(
        FixRequest(finding=FINDING, cause="c"), DIFF, "1 passed"
    )

    assert verdict.approved and client.calls[0]["model"] == "claude-haiku-5-5"
    assert client.calls[0]["model"] != settings.anthropic_model


def test_secrets_in_the_source_never_reach_the_model(tmp_path: Path) -> None:
    settings, guard, client, _ = _setup(tmp_path, DIFF)
    (tmp_path / "a.py").write_text(f'TOKEN = "{KEY}"\n')

    AnthropicFixProposer(settings, guard, tmp_path).propose(
        FixRequest(finding=FINDING, cause="c")
    )

    assert KEY not in json.dumps(client.calls)


def test_missing_source_makes_no_call(tmp_path: Path) -> None:
    settings, guard, client, _ = _setup(tmp_path, DIFF)
    missing = FINDING.model_copy(update={"path": "gone.py"})

    assert (
        AnthropicFixProposer(settings, guard, tmp_path).propose(
            FixRequest(finding=missing, cause="c")
        )
        is None
    )
    assert client.calls == []
