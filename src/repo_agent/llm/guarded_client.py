"""The one place a Claude request is made: budget-reserved, capped, and bounded.

Every LLM adapter (root cause, fix proposal, review) goes through ``complete``:

1. refuse once the per-run call cap is spent;
2. reserve the worst-case cost in the ledger (refuse if it would pass the cap);
3. send one request: no tools, no retries (a retry is a second charge), no
   streaming, effort ``low``;
4. settle the ledger to the real token usage.

Failure handling is deliberately conservative: a request the API rejected with a
4xx is released (nothing was billed); a timeout, connection loss or 5xx stays
charged because it may have been billed. A refusal or an empty reply returns
``None``. This client never raises into the workflow and never logs prompts or
replies, only the model, token counts and a caller-supplied label.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import anthropic

from repo_agent.config import Settings
from repo_agent.llm.budget import BudgetExceededError, BudgetLedger

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 90.0


def estimate_tokens(text: str) -> int:
    # Deliberately pessimistic (code averages 3-4 characters per token).
    return math.ceil(len(text) / 2) + 64


class GuardedClaude:
    def __init__(
        self, settings: Settings, ledger: BudgetLedger, client: Any | None = None
    ) -> None:
        if client is None:
            key = settings.anthropic_api_key
            if key is None:
                raise ValueError("anthropic_api_key is not configured")
            client = anthropic.Anthropic(
                api_key=key.get_secret_value(),
                max_retries=0,
                timeout=TIMEOUT_SECONDS,
            )
        self._client = client
        self._ledger = ledger
        self._calls_left = settings.llm_max_calls_per_run

    @property
    def calls_left(self) -> int:
        return self._calls_left

    def complete(
        self,
        *,
        system: str,
        user: str,
        model: str,
        max_tokens: int,
        label: str,
    ) -> str | None:
        if self._calls_left <= 0:
            logger.warning("llm call cap reached for this run (%s)", label)
            return None
        try:
            reservation = self._ledger.reserve(
                model, estimate_tokens(system + user), max_tokens
            )
        except BudgetExceededError as error:
            logger.warning("%s (%s)", error, label)
            return None

        self._calls_left -= 1
        try:
            response = self._client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": "low"},
            )
        except anthropic.APIStatusError as error:
            if error.status_code < 500 and error.status_code != 408:
                self._ledger.release(reservation)  # rejected before any work
            logger.warning("llm call failed: status %s (%s)", error.status_code, label)
            return None
        except anthropic.APIConnectionError as error:  # incl. timeouts: may be billed
            logger.warning("llm call failed: %s (%s)", type(error).__name__, label)
            return None

        usage = getattr(response, "usage", None)
        if usage is not None:
            self._ledger.settle(
                reservation,
                int(getattr(usage, "input_tokens", 0))
                + int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
                + int(getattr(usage, "cache_read_input_tokens", 0) or 0),
                int(getattr(usage, "output_tokens", 0)),
            )
            logger.info(
                "llm call: model=%s in=%s out=%s label=%s",
                model,
                getattr(usage, "input_tokens", "?"),
                getattr(usage, "output_tokens", "?"),
                label,
            )
        # No usage: the full reservation stays charged (fail safe).

        if getattr(response, "stop_reason", None) == "refusal":
            return None
        text = "".join(
            block.text
            for block in getattr(response, "content", [])
            if getattr(block, "type", None) == "text"
        )
        return text or None
