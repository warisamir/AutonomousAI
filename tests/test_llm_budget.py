from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pydantic
import pytest

from repo_agent.config import Settings
from repo_agent.llm.budget import (
    MAX_BUDGET_USD,
    NANO,
    BudgetExceededError,
    BudgetLedger,
    UnknownModelError,
    nano_to_usd,
    worst_case_nano,
)

SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"


def _ledger(tmp_path: Path, cap: str = "1.00") -> BudgetLedger:
    return BudgetLedger(tmp_path / "ledger.db", cap)


def test_worst_case_uses_published_prices() -> None:
    # 1M input tokens at $2 plus 1M output at $10 on Sonnet 5.5.
    assert worst_case_nano(SONNET, 1_000_000, 1_000_000) == 12 * NANO
    assert worst_case_nano(HAIKU, 1_000_000, 1_000_000) == 600_000_000  # $0.60


def test_unknown_model_is_refused() -> None:
    with pytest.raises(UnknownModelError):
        worst_case_nano("claude-mystery", 1, 1)


def test_cap_above_five_dollars_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        BudgetLedger(tmp_path / "l.db", MAX_BUDGET_USD + Decimal("0.01"))
    with pytest.raises(ValueError):
        BudgetLedger(tmp_path / "l.db", 0)


def test_settings_cannot_exceed_five_dollars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPO_AGENT_LLM_BUDGET_USD", "50")

    with pytest.raises(pydantic.ValidationError):
        Settings()


def test_settings_default_leaves_headroom_and_known_model() -> None:
    settings = Settings()

    assert settings.llm_budget_usd == Decimal("4.00")
    assert settings.anthropic_model == SONNET
    with pytest.raises(pydantic.ValidationError):
        Settings(anthropic_model="gpt-4")


def test_reserve_blocks_a_call_that_could_pass_the_cap(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, "0.05")

    # Worst case 1000 in + 3000 out on Sonnet = $0.032: fits once, not twice.
    ledger.reserve(SONNET, 1000, 3000)
    with pytest.raises(BudgetExceededError):
        ledger.reserve(SONNET, 1000, 3000)


def test_settle_replaces_reservation_with_actual_cost(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve(SONNET, 1000, 3000)

    ledger.settle(reservation, input_tokens=500, output_tokens=100)

    assert ledger.spent_nano() == 500 * 2_000 + 100 * 10_000  # $0.002


def test_settle_records_overrun_rather_than_hiding_it(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve(SONNET, 100, 100)

    ledger.settle(reservation, input_tokens=10_000, output_tokens=100)

    assert ledger.spent_nano() == 10_000 * 2_000 + 100 * 10_000


def test_release_frees_the_reservation(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve(SONNET, 1000, 3000)

    ledger.release(reservation)

    assert ledger.spent_nano() == 0


def test_unsettled_reservation_stays_charged(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve(SONNET, 1000, 3000)

    assert ledger.spent_nano() == reservation.reserved_nano


def test_spend_survives_restart(tmp_path: Path) -> None:
    first = _ledger(tmp_path, "0.05")
    first.reserve(SONNET, 1000, 3000)

    second = _ledger(tmp_path, "0.05")  # new process, same file

    assert second.spent_nano() > 0
    with pytest.raises(BudgetExceededError):
        second.reserve(SONNET, 1000, 3000)


def test_concurrent_reservations_cannot_jointly_exceed_the_cap(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, "0.10")
    worst = worst_case_nano(SONNET, 1000, 3000)  # $0.032 -> at most 3 fit in $0.10

    def attempt(_: int) -> bool:
        try:
            ledger.reserve(SONNET, 1000, 3000)
        except BudgetExceededError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=16) as pool:
        granted = sum(pool.map(attempt, range(40)))

    assert granted == 3
    assert ledger.spent_nano() == granted * worst
    assert nano_to_usd(ledger.spent_nano()) <= Decimal("0.10")
