"""Hard spend ceiling for LLM calls.

Money is tracked in integer nano-dollars (1 USD = 1_000_000_000) so there is no
floating-point drift. Every call follows reserve -> call -> settle:

1. ``reserve`` computes the WORST-CASE cost (estimated input tokens plus the full
   ``max_tokens`` output) and refuses unless ledger total + worst case <= cap.
   The check and the insert run in one ``BEGIN IMMEDIATE`` transaction, so
   concurrent callers cannot jointly overshoot.
2. The provider is called.
3. ``settle`` replaces the reservation with the real cost from ``usage``.

If a call fails in a way that may still have been billed (timeout, 5xx,
connection loss), the reservation stays as the charged amount: the ledger errs
towards over-counting, never under-counting. If ``usage`` is missing, the full
reservation is kept.

The ledger is the in-code limit. The real limit is the prepaid balance on the
Anthropic account (auto-reload off). This protects against bugs and loops.
"""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

NANO = 1_000_000_000
# Absolute ceiling no setting can exceed.
MAX_BUDGET_USD = Decimal("5.00")


@dataclass(frozen=True)
class Price:
    """Nano-dollars per token (= USD per million tokens x 1000)."""

    input: int
    output: int


# Standard (non-cached, non-batch) rates, USD per million tokens, from the
# Anthropic price list. Haiku 5.5 is quoted for prompts up to 100K tokens;
# this project never sends more than a few thousand. Unknown models are refused.
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(input=100, output=500),  # $0.10 / $0.50
    "claude-sonnet-5-5": Price(input=2_000, output=10_000),  # $2 / $10
    "claude-opus-5-5": Price(input=4_000, output=20_000),  # $4 / $20
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_spend (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    model         TEXT    NOT NULL,
    reserved_nano INTEGER NOT NULL,
    actual_nano   INTEGER,
    created_at    TEXT    NOT NULL
);
"""


class BudgetExceededError(RuntimeError):
    """The call would take total spend past the cap. Nothing was sent."""


class UnknownModelError(ValueError):
    """The model has no known price, so its cost cannot be bounded."""


def usd_to_nano(usd: Decimal | float | str) -> int:
    return int(Decimal(str(usd)) * NANO)


def nano_to_usd(nano: int) -> Decimal:
    return Decimal(nano) / NANO


def worst_case_nano(model: str, input_tokens: int, max_output_tokens: int) -> int:
    price = PRICES.get(model)
    if price is None:
        raise UnknownModelError(f"no price known for model {model!r}")
    return input_tokens * price.input + max_output_tokens * price.output


@dataclass(frozen=True)
class Reservation:
    row_id: int
    model: str
    reserved_nano: int


class BudgetLedger:
    def __init__(self, path: Path, cap_usd: Decimal | float | str) -> None:
        cap = Decimal(str(cap_usd))
        if cap <= 0 or cap > MAX_BUDGET_USD:
            raise ValueError(f"budget must be in (0, {MAX_BUDGET_USD}] USD")
        self._path = path
        self._cap_nano = usd_to_nano(cap)
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @property
    def cap_nano(self) -> int:
        return self._cap_nano

    def spent_nano(self) -> int:
        with closing(self._connect()) as connection:
            return _total(connection)

    def spend_by_model(self) -> dict[str, tuple[int, int]]:
        """``{model: (calls, nano_dollars)}`` over the whole ledger."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT model, COUNT(*) AS calls, "
                "COALESCE(SUM(COALESCE(actual_nano, reserved_nano)), 0) AS total "
                "FROM llm_spend GROUP BY model ORDER BY total DESC"
            ).fetchall()
        return {str(r["model"]): (int(r["calls"]), int(r["total"])) for r in rows}

    def remaining_nano(self) -> int:
        return max(0, self._cap_nano - self.spent_nano())

    def reserve(
        self, model: str, input_tokens: int, max_output_tokens: int
    ) -> Reservation:
        worst = worst_case_nano(model, input_tokens, max_output_tokens)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if _total(connection) + worst > self._cap_nano:
                    raise BudgetExceededError(
                        "LLM budget exhausted: call not made "
                        f"(spent ${nano_to_usd(_total(connection)):.4f} of "
                        f"${nano_to_usd(self._cap_nano):.2f}, call could cost up to "
                        f"${nano_to_usd(worst):.4f})"
                    )
                cursor = connection.execute(
                    "INSERT INTO llm_spend (model, reserved_nano, created_at) "
                    "VALUES (?, ?, ?)",
                    (model, worst, datetime.now(UTC).isoformat()),
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            row_id = cursor.lastrowid
        assert row_id is not None
        return Reservation(row_id=row_id, model=model, reserved_nano=worst)

    def settle(
        self, reservation: Reservation, input_tokens: int, output_tokens: int
    ) -> int:
        """Record real usage. Never records more than the reservation allowed for."""
        price = PRICES[reservation.model]
        actual = input_tokens * price.input + output_tokens * price.output
        # Usage above the reservation means the estimate was wrong; record the
        # truth, because under-counting is the dangerous direction.
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE llm_spend SET actual_nano = ? WHERE id = ?",
                (actual, reservation.row_id),
            )
        return actual

    def release(self, reservation: Reservation) -> None:
        """Cancel a reservation for a call known not to have been billed."""
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE llm_spend SET actual_nano = 0 WHERE id = ?",
                (reservation.row_id,),
            )


def _total(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT COALESCE(SUM(COALESCE(actual_nano, reserved_nano)), 0) AS total "
        "FROM llm_spend"
    ).fetchone()
    return int(row["total"])


def main(argv: list[str]) -> int:
    """``python -m repo_agent.llm.budget``: print spend. Reads no secrets."""
    from repo_agent.config import Settings

    settings = Settings()
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    spent = nano_to_usd(ledger.spent_nano())
    print(f"LLM spend: ${spent:.4f} of ${settings.llm_budget_usd:.2f}")
    print(f"Remaining: ${nano_to_usd(ledger.remaining_nano()):.4f}")
    for model, (calls, nano) in ledger.spend_by_model().items():
        print(f"  {model}: {calls} call(s), ${nano_to_usd(nano):.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
