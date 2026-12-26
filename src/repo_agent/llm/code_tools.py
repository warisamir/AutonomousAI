"""The two read-only tools a model may call while it looks for a root cause.

``search_code`` finds code by meaning, ``read_code`` shows lines of a known file.

Neither touches the disk. Both answer from the in-memory index built before the
first request, which holds the repository's source files and nothing else: a path
that is not in the index (``../secrets``, ``.env``, ``/etc/passwd``) is simply an
unknown file. There is no tool that writes, runs a command or uses the network.

Arguments come from a model that has read untrusted text, so they are validated
here whatever the API promised about the schema. Results are redacted, and their
total size per conversation is capped. Every window handed out is recorded in
``shown``, because evidence is accepted only for lines the model has seen.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from repo_agent.rca.context import MAX_WINDOW_CHARS, CodeSearch, CodeWindow
from repo_agent.security.secrets import redact

if TYPE_CHECKING:  # needs numpy, which only the "search" extra installs
    from repo_agent.retrieval.vector_index import VectorIndex

SEARCH_RESULTS = 4
MAX_READ_LINES = 120
MAX_QUERY_CHARS = 300
MAX_RESULT_CHARS_PER_CONVERSATION = 24_000


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    is_error: bool = False


class Toolbox(Protocol):
    @property
    def definitions(self) -> list[dict[str, Any]]:
        """Tool definitions in the Messages API format."""
        ...

    def run(self, name: str, arguments: object) -> ToolOutcome:
        """Run one call. Bad input is an error outcome, never an exception."""
        ...


class _SearchArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)


class _ReadArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=300)
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)


def _definition(
    name: str, description: str, properties: dict[str, Any]
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


_DEFINITIONS = [
    _definition(
        "search_code",
        "Search the repository by meaning and get the closest pieces of source "
        "code with line numbers. Use it when the cause may be in code you have "
        "not been shown and you do not know the file.",
        {
            "query": {
                "type": "string",
                "description": "What the code does, in plain words, for example "
                "'where failed payments are retried'.",
            }
        },
    ),
    _definition(
        "read_code",
        f"Read up to {MAX_READ_LINES} lines of one source file whose path you "
        "have already seen.",
        {
            "path": {"type": "string", "description": "Path exactly as shown."},
            "first_line": {"type": "integer", "description": "First line, from 1."},
            "last_line": {"type": "integer", "description": "Last line, inclusive."},
        },
    ),
]


def render_windows(windows: Sequence[CodeWindow]) -> str:
    return "\n".join(
        f'<code path="{w.path}" lines="{w.first}-{w.last}">\n{w.text}\n</code>'
        for w in windows
    )


class CodeToolbox:
    """The tools for one conversation. Not reusable: it tracks what was shown."""

    def __init__(self, code: CodeSearch, index: VectorIndex) -> None:
        self._code = code
        self._index = index
        self._chars_left = MAX_RESULT_CHARS_PER_CONVERSATION
        self.shown: list[CodeWindow] = []

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return _DEFINITIONS

    def run(self, name: str, arguments: object) -> ToolOutcome:
        try:
            if name == "search_code":
                query = _SearchArguments.model_validate(arguments).query
                return self._hand_out(self._index.search(query, SEARCH_RESULTS))
            if name == "read_code":
                return self._read(_ReadArguments.model_validate(arguments))
        except ValidationError as error:
            fields = {str(part) for item in error.errors() for part in item["loc"]}
            return ToolOutcome(
                f"Invalid arguments: {', '.join(sorted(fields))}", is_error=True
            )
        return ToolOutcome("Unknown tool.", is_error=True)

    def _read(self, wanted: _ReadArguments) -> ToolOutcome:
        if not self._code.has_file(wanted.path):
            return ToolOutcome("No such source file in the index.", is_error=True)
        last = min(wanted.last_line, wanted.first_line + MAX_READ_LINES - 1)
        window = self._code.span(
            wanted.path, wanted.first_line, last, 2 * MAX_WINDOW_CHARS
        )
        if window is None:
            return ToolOutcome("The file has no such lines.", is_error=True)
        return self._hand_out([window])

    def _hand_out(self, windows: list[CodeWindow]) -> ToolOutcome:
        if not windows:
            return ToolOutcome("Nothing found.")
        affordable: list[CodeWindow] = []
        for window in windows:
            if len(window.text) > self._chars_left:
                break
            self._chars_left -= len(window.text)
            affordable.append(window)
        if not affordable:
            return ToolOutcome(
                "No more code can be shown. Answer with what you have.", is_error=True
            )
        self.shown.extend(affordable)
        return ToolOutcome(redact(render_windows(affordable)))
