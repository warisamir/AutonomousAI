"""The one place a Claude request is made: budget-reserved, capped, and bounded.

Every LLM adapter (root cause, fix proposal, review) goes through ``complete``,
one question and one answer, or ``converse``, where the model may call read-only
tools before it answers. Both send every request through the same four steps:

1. refuse once the per-run call cap is spent;
2. reserve the worst-case cost in the ledger (refuse if it would pass the cap);
3. send one request: no retries (a retry is a second charge), no streaming,
   effort ``low``;
4. settle the ledger to the real token usage.

``converse`` is bounded as well: a fixed number of tool rounds, a fixed number of
calls per round, and then a last request in which tools are switched off so the
model has to answer. Its replies are not cached, because they depend on tool
results that are not part of the question.

Failure handling is deliberately conservative: a request the API rejected with a
4xx is released (nothing was billed); a timeout, connection loss or 5xx stays
charged because it may have been billed. A refusal or an empty reply returns
``None``. This client never raises into the workflow and never logs prompts or
replies, only the model, token counts and a caller-supplied label.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

import anthropic

from repo_agent.config import Settings
from repo_agent.llm.budget import BudgetExceededError, BudgetLedger
from repo_agent.llm.cache import ResponseCache, cache_key
from repo_agent.llm.code_tools import Toolbox

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 90.0
MAX_TOOL_CALLS_PER_ROUND = 4


def estimate_tokens(text: str) -> int:
    # Deliberately pessimistic (code averages 3-4 characters per token).
    return math.ceil(len(text) / 2) + 64


def _reply_text(response: Any) -> str | None:
    if getattr(response, "stop_reason", None) == "refusal":
        return None
    text = "".join(
        block.text
        for block in getattr(response, "content", [])
        if getattr(block, "type", None) == "text"
    )
    return text or None


def _tool_results(response: Any, toolbox: Toolbox) -> list[dict[str, Any]]:
    """Run the calls in ``response``. Every call gets a result, as the API requires."""
    calls = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
    results: list[dict[str, Any]] = []
    for number, call in enumerate(calls):
        if number < MAX_TOOL_CALLS_PER_ROUND:
            outcome = toolbox.run(call.name, call.input)
            text, is_error = outcome.text, outcome.is_error
        else:
            text, is_error = "Too many calls at once; this one was not run.", True
        results.append(
            {
                "type": "tool_result",
                "tool_use_id": call.id,
                "content": text,
                "is_error": is_error,
            }
        )
    return results


class GuardedClaude:
    def __init__(
        self,
        settings: Settings,
        ledger: BudgetLedger,
        client: Any | None = None,
        cache: ResponseCache | None = None,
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
        if cache is None and settings.llm_cache_enabled:
            cache = ResponseCache(settings.llm_cache_path)
        self._cache = cache
        self.cache_hits = 0
        self.paid_calls = 0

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
        key = cache_key(model, system, user, max_tokens)
        if self._cache is not None:
            cached = self._cache.get(key)
            if cached is not None:
                self.cache_hits += 1
                logger.info("llm cache hit: model=%s label=%s", model, label)
                return cached
        response = self._send(
            model=model,
            max_tokens=max_tokens,
            input_tokens=estimate_tokens(system + user),
            label=label,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        text = _reply_text(response)
        if text and self._cache is not None:
            self._cache.put(key, model, text)
        return text

    def converse(
        self,
        *,
        system: str,
        user: str,
        model: str,
        max_tokens: int,
        label: str,
        toolbox: Toolbox,
        max_tool_rounds: int,
    ) -> str | None:
        """Let the model call tools for up to ``max_tool_rounds``, then answer."""
        tools = toolbox.definitions
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        # Each request resends the conversation, so the estimate only ever grows.
        input_tokens = estimate_tokens(system + user + json.dumps(tools))
        for round_number in range(max_tool_rounds + 1):
            # The last affordable request must produce the answer.
            must_answer = round_number == max_tool_rounds or self._calls_left == 1
            response = self._send(
                model=model,
                max_tokens=max_tokens,
                input_tokens=input_tokens,
                label=label,
                system=system,
                messages=messages,
                tools=tools,
                tool_choice={"type": "none" if must_answer else "auto"},
            )
            if response is None:
                return None
            # Any other stop can leave a half-written call, which must not run.
            if must_answer or getattr(response, "stop_reason", None) != "tool_use":
                return _reply_text(response)
            results = _tool_results(response, toolbox)
            logger.info("llm tool round: calls=%s label=%s", len(results), label)
            # The reply goes back unchanged: the API checks its thinking blocks.
            messages = [
                *messages,
                {"role": "assistant", "content": response.content},
                {"role": "user", "content": results},
            ]
            input_tokens += max_tokens + estimate_tokens(json.dumps(results))
        return None

    def _send(
        self,
        *,
        model: str,
        max_tokens: int,
        input_tokens: int,
        label: str,
        **request: Any,
    ) -> Any | None:
        """One budgeted request. ``None`` if it was refused here or it failed."""
        if self._calls_left <= 0:
            logger.warning("llm call cap reached for this run (%s)", label)
            return None
        try:
            reservation = self._ledger.reserve(model, input_tokens, max_tokens)
        except BudgetExceededError as error:
            logger.warning("%s (%s)", error, label)
            return None

        self._calls_left -= 1
        self.paid_calls += 1
        try:
            response = self._client.messages.create(
                model=model,
                max_tokens=max_tokens,
                output_config={"effort": "low"},
                **request,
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
        return response
