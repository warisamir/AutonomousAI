from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.config import Settings
from repo_agent.llm.anthropic_reasoner import AnthropicReasoner
from repo_agent.llm.budget import BudgetLedger
from repo_agent.llm.cache import ResponseCache, cache_key
from repo_agent.llm.guarded_client import GuardedClaude
from repo_agent.llm.router import ModelRouter, Task

KEY = "sk-" + "ant-" + "api03-" + "Ee5Ff6Gg" * 4
CHEAP, STRONG = "claude-haiku-5-5", "claude-sonnet-5-5"
FINDING = Finding(
    tool="ruff", rule_id="F821", severity="medium", path="a.py", line=2, message="m"
)
GOOD = json.dumps(
    {"cause": "y is undefined", "evidence": [{"path": "a.py", "line": 2}]}
)
NO_EVIDENCE = json.dumps({"cause": "probably something", "evidence": []})
NOTHING = json.dumps({"cause": "", "evidence": []})


def _settings(tmp_path: Path, **extra: Any) -> Settings:
    return Settings(
        _env_file=None,
        anthropic_api_key=KEY,
        llm_ledger_path=tmp_path / "l.db",
        **extra,
    )


class FakeClient:
    def __init__(self, *texts: str) -> None:
        self.calls: list[dict[str, Any]] = []
        self._texts = list(texts)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        text = self._texts.pop(0) if self._texts else NOTHING
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=500, output_tokens=100),
            stop_reason="end_turn",
        )


def _reasoner(
    tmp_path: Path, client: FakeClient, **extra: Any
) -> tuple[AnthropicReasoner, BudgetLedger]:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    (repo / "a.py").write_text("x = 1\ny = z + 1\nw = 3\n")
    settings = _settings(tmp_path, **extra)
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    return AnthropicReasoner(settings, ledger, repo, client=client), ledger


# --- router -------------------------------------------------------------------------


def test_the_table_sends_each_task_to_the_intended_model(tmp_path: Path) -> None:
    router = ModelRouter(_settings(tmp_path, llm_cause_strategy="cheap-first"))

    assert router.route(Task.CAUSE_CHEAP).model == CHEAP
    assert router.route(Task.CAUSE_STRONG).model == STRONG
    assert router.route(Task.EDGE_CASES).model == CHEAP
    assert router.route(Task.REVIEW).model == CHEAP
    assert router.route(Task.FIX).model == STRONG
    assert router.cause_plan == (Task.CAUSE_CHEAP, Task.CAUSE_STRONG)
    assert ModelRouter(
        _settings(tmp_path, llm_cause_strategy="strong-only")
    ).cause_plan == (Task.CAUSE_STRONG,)


def test_output_caps_are_per_task_and_bounded_by_the_global_ceiling(
    tmp_path: Path,
) -> None:
    router = ModelRouter(_settings(tmp_path))
    capped = ModelRouter(_settings(tmp_path, llm_max_output_tokens=256))

    assert router.route(Task.REVIEW).max_tokens < router.route(Task.FIX).max_tokens
    assert all(
        capped.route(t).max_tokens <= 256
        for t in (Task.CAUSE_CHEAP, Task.EDGE_CASES, Task.REVIEW)
    )


# --- cheap-first escalation -----------------------------------------------------------


def test_a_good_cheap_answer_never_pays_for_the_strong_model(tmp_path: Path) -> None:
    client = FakeClient(GOOD)
    reasoner, ledger = _reasoner(tmp_path, client, llm_cause_strategy="cheap-first")

    claim = reasoner.root_cause(FINDING)

    assert claim is not None and claim.evidence
    assert [c["model"] for c in client.calls] == [CHEAP]
    assert set(ledger.spend_by_model()) == {CHEAP}


@pytest.mark.parametrize("weak", [NO_EVIDENCE, NOTHING, "not json at all"])
def test_a_weak_cheap_answer_escalates_once_to_the_strong_model(
    tmp_path: Path, weak: str
) -> None:
    client = FakeClient(weak, GOOD)
    reasoner, ledger = _reasoner(tmp_path, client, llm_cause_strategy="cheap-first")

    claim = reasoner.root_cause(FINDING)

    assert [c["model"] for c in client.calls] == [CHEAP, STRONG]
    assert claim is not None and claim.evidence
    assert set(ledger.spend_by_model()) == {CHEAP, STRONG}


def test_when_both_fail_the_best_effort_claim_is_kept_for_the_report(
    tmp_path: Path,
) -> None:
    client = FakeClient(NO_EVIDENCE, NO_EVIDENCE)
    reasoner, _ = _reasoner(tmp_path, client, llm_cause_strategy="cheap-first")

    claim = reasoner.root_cause(FINDING)

    assert len(client.calls) == 2
    assert claim is not None and claim.evidence == ()  # pipeline marks it INCONCLUSIVE


def test_strong_only_makes_one_strong_call(tmp_path: Path) -> None:
    client = FakeClient(GOOD)
    reasoner, _ = _reasoner(tmp_path, client, llm_cause_strategy="strong-only")

    reasoner.root_cause(FINDING)

    assert [c["model"] for c in client.calls] == [STRONG]


def test_cheap_first_is_about_twenty_times_cheaper_when_it_succeeds(
    tmp_path: Path,
) -> None:
    cheap_client, strong_client = FakeClient(GOOD), FakeClient(GOOD)
    cheap, cheap_ledger = (
        _reasoner(tmp_path / "a", cheap_client, llm_cause_strategy="cheap-first")
        if (tmp_path / "a").mkdir() is None
        else (None, None)
    )
    strong, strong_ledger = (
        _reasoner(tmp_path / "b", strong_client, llm_cause_strategy="strong-only")
        if (tmp_path / "b").mkdir() is None
        else (None, None)
    )
    assert cheap and strong and cheap_ledger and strong_ledger

    cheap.root_cause(FINDING)
    strong.root_cause(FINDING)

    assert strong_ledger.spent_nano() >= 15 * cheap_ledger.spent_nano()


# --- response cache -------------------------------------------------------------------


def test_an_identical_request_is_served_from_the_cache_for_free(tmp_path: Path) -> None:
    client = FakeClient(GOOD)
    settings = _settings(tmp_path)
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    guard = GuardedClaude(
        settings, ledger, client, cache=ResponseCache(tmp_path / "c.db")
    )
    ask = {"system": "s", "user": "u", "model": CHEAP, "max_tokens": 300, "label": "k"}

    first = guard.complete(**ask)
    spent = ledger.spent_nano()
    second = guard.complete(**ask)

    assert first == second == GOOD
    assert len(client.calls) == 1 and ledger.spent_nano() == spent
    assert (guard.paid_calls, guard.cache_hits) == (1, 1)


def test_a_different_model_prompt_or_cap_is_a_different_request(tmp_path: Path) -> None:
    base = cache_key(CHEAP, "s", "u", 300)

    assert (
        len(
            {
                base,
                cache_key(STRONG, "s", "u", 300),
                cache_key(CHEAP, "s", "u2", 300),
                cache_key(CHEAP, "s", "u", 301),
            }
        )
        == 4
    )


def test_failures_and_empty_replies_are_not_cached_and_secrets_are_redacted(
    tmp_path: Path,
) -> None:
    cache = ResponseCache(tmp_path / "c.db")

    cache.put("k1", CHEAP, "   ")
    cache.put("k2", CHEAP, f"found {KEY} in code")

    assert cache.get("k1") is None
    stored = cache.get("k2")
    assert stored is not None and KEY not in stored


def test_the_cache_hit_does_not_use_the_call_cap(tmp_path: Path) -> None:
    client = FakeClient(GOOD)
    settings = _settings(tmp_path, llm_max_calls_per_run=1)
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    guard = GuardedClaude(
        settings, ledger, client, cache=ResponseCache(tmp_path / "c.db")
    )
    ask = {"system": "s", "user": "u", "model": CHEAP, "max_tokens": 300, "label": "k"}

    guard.complete(**ask)  # uses the one allowed paid call
    assert guard.complete(**ask) == GOOD  # still answered
    assert (
        guard.complete(**{**ask, "user": "other"}) is None
    )  # a new request is refused


def test_spend_is_broken_down_by_model(tmp_path: Path) -> None:
    client = FakeClient(NO_EVIDENCE, GOOD)
    reasoner, ledger = _reasoner(tmp_path, client, llm_cause_strategy="cheap-first")

    reasoner.root_cause(FINDING)

    by_model = ledger.spend_by_model()
    assert by_model[CHEAP][0] == 1 and by_model[STRONG][0] == 1
    assert by_model[STRONG][1] > by_model[CHEAP][1]
