"""Which model does which job, and how many tokens it may write.

Price per million tokens (input / output): Haiku $0.10 / $0.50, Sonnet $2 / $10,
about 20x apart. The cheap model does the high-volume reading work; the strong
model is paid for only where a weak answer costs more than the price gap:

====================  ========  ===========================================
task                  model     why
====================  ========  ===========================================
CAUSE_CHEAP           cheap     first attempt at every root cause
CAUSE_STRONG          strong    only when the cheap attempt cited no verified
                                evidence (escalation), or ``strong-only``
EDGE_CASES            cheap     brainstorming that gets verified afterwards
FIX                   strong    writing a correct patch is the hard part
REVIEW                cheap     a different model from the author, by design
====================  ========  ===========================================

Output caps are per task, so a verbose reply cannot cost more than the job
needs. The global ``llm_max_output_tokens`` still applies as an upper bound.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from repo_agent.config import Settings


class Task(StrEnum):
    CAUSE_CHEAP = "cause-cheap"
    CAUSE_STRONG = "cause-strong"
    EDGE_CASES = "edge-cases"
    FIX = "fix"
    REVIEW = "review"


@dataclass(frozen=True)
class Route:
    model: str
    max_tokens: int


# Output caps in tokens. Replies are small JSON objects, except a diff.
_CAUSE_TOKENS = 700
_EDGE_TOKENS = 600
_REVIEW_TOKENS = 500
_FIX_TOKENS = 3000


class ModelRouter:
    def __init__(self, settings: Settings) -> None:
        cheap, strong = settings.anthropic_review_model, settings.anthropic_model
        ceiling = settings.llm_max_output_tokens
        self._routes = {
            Task.CAUSE_CHEAP: Route(cheap, min(_CAUSE_TOKENS, ceiling)),
            Task.CAUSE_STRONG: Route(strong, min(_CAUSE_TOKENS, ceiling)),
            Task.EDGE_CASES: Route(cheap, min(_EDGE_TOKENS, ceiling)),
            Task.FIX: Route(strong, max(_FIX_TOKENS, min(ceiling, 4000))),
            Task.REVIEW: Route(cheap, min(_REVIEW_TOKENS, ceiling)),
        }
        self._cause_plan = (
            (Task.CAUSE_CHEAP, Task.CAUSE_STRONG)
            if settings.llm_cause_strategy == "cheap-first"
            else (Task.CAUSE_STRONG,)
        )

    def route(self, task: Task) -> Route:
        return self._routes[task]

    @property
    def cause_plan(self) -> tuple[Task, ...]:
        """Tasks to try in order for a root cause; stops at the first good one."""
        return self._cause_plan
