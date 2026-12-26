"""Semantic code search, the code tools, and the bounded tool conversation."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import numpy as np
import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.config import Settings
from repo_agent.llm import code_tools
from repo_agent.llm.anthropic_reasoner import AnthropicReasoner
from repo_agent.llm.budget import BudgetLedger
from repo_agent.llm.cache import ResponseCache
from repo_agent.llm.code_tools import CodeToolbox
from repo_agent.llm.guarded_client import MAX_TOOL_CALLS_PER_ROUND, GuardedClaude
from repo_agent.rca.context import MASKED_LINE, CodeSearch
from repo_agent.retrieval.embedder import (
    MODEL_FILES,
    StaticEmbedder,
    Vectors,
    _model_directory,
)
from repo_agent.retrieval.vector_index import CHUNK_LINES, VectorIndex

KEY = "sk-" + "ant-" + "api03-" + "Tt7Uu8Vv" * 4
CONCEPTS = (
    ("retry", "again", "resend"),
    ("payment", "charge", "invoice"),
    ("login", "password", "session"),
)


class ConceptEmbedder:
    """Deterministic stand-in: one dimension per concept, so synonyms match."""

    def embed(self, texts: Sequence[str]) -> Vectors:
        rows = [
            [sum(text.lower().count(word) for word in words) for words in CONCEPTS]
            for text in texts
        ]
        return np.asarray(rows, dtype=np.float32).reshape(len(texts), len(CONCEPTS))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("x = 1\ny = z + 1\nw = 3\n")
    (root / "billing.py").write_text("def resend():\n    charge()\n    invoice()\n")
    (root / "auth.py").write_text("def login(password):\n    return session()\n")
    (root / ".env").write_text("PASSWORD=payment-login\n")
    return root


def _toolbox(repo: Path) -> CodeToolbox:
    code = CodeSearch(repo)
    return CodeToolbox(code, VectorIndex(code, ConceptEmbedder()))


# --- vector index -----------------------------------------------------------------


def test_search_finds_code_by_meaning_without_a_shared_word(repo: Path) -> None:
    index = VectorIndex(CodeSearch(repo), ConceptEmbedder())

    hits = index.search("retry a payment again", limit=1)

    assert [hit.path for hit in hits] == ["billing.py"]
    assert (hits[0].first, hits[0].last) == (1, 3)
    assert "2:     charge()" in hits[0].text


def test_unrelated_and_empty_queries_return_nothing(repo: Path) -> None:
    index = VectorIndex(CodeSearch(repo), ConceptEmbedder())

    assert index.search("weather forecast", limit=5) == []
    assert index.search("   ", limit=5) == []


def test_an_empty_repository_can_be_searched(tmp_path: Path) -> None:
    index = VectorIndex(CodeSearch(tmp_path), ConceptEmbedder())

    assert index.chunk_count == 0 and index.search("payment", limit=3) == []


@pytest.mark.parametrize("length", [1, 10, 11, 40, 41, 45, 70, 71, 100])
def test_every_line_of_a_file_is_in_some_chunk(tmp_path: Path, length: int) -> None:
    (tmp_path / "f.py").write_text("payment\n" * length)
    index = VectorIndex(CodeSearch(tmp_path), ConceptEmbedder())

    covered = {n for c in index._chunks for n in range(c.first, c.last + 1)}

    assert covered == set(range(1, length + 1))


def test_results_never_overlap(tmp_path: Path) -> None:
    (tmp_path / "f.py").write_text("payment\n" * (CHUNK_LINES * 3))
    hits = VectorIndex(CodeSearch(tmp_path), ConceptEmbedder()).search("charge", 10)

    lines = [n for hit in hits for n in range(hit.first, hit.last + 1)]
    assert len(hits) > 1 and len(lines) == len(set(lines))


# --- tools ------------------------------------------------------------------------


def test_tools_return_numbered_code_and_record_what_was_shown(repo: Path) -> None:
    toolbox = _toolbox(repo)

    found = toolbox.run("search_code", {"query": "charge again"})
    read = toolbox.run(
        "read_code", {"path": "auth.py", "first_line": 2, "last_line": 99}
    )

    assert '<code path="billing.py" lines="1-3">' in found.text
    assert '<code path="auth.py" lines="2-2">' in read.text
    assert [w.path for w in toolbox.shown][-1] == "auth.py"


@pytest.mark.parametrize("path", [".env", "../repo/a.py", "/etc/passwd", "gone.py"])
def test_only_indexed_source_files_can_be_read(repo: Path, path: str) -> None:
    toolbox = _toolbox(repo)

    outcome = toolbox.run("read_code", {"path": path, "first_line": 1, "last_line": 5})

    assert outcome.is_error and toolbox.shown == []
    assert "PASSWORD" not in outcome.text


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search_code", {}),
        ("search_code", {"query": ""}),
        ("search_code", {"query": "x" * 301}),
        ("search_code", {"query": "x", "root": "/"}),
        ("search_code", None),
        ("read_code", {"path": "a.py", "first_line": 0, "last_line": 3}),
        ("read_code", {"path": "a.py", "first_line": "1", "last_line": 3}),
        ("read_code", {"path": "a.py", "first_line": 3, "last_line": 1}),
        ("read_code", {"path": "a.py", "first_line": 50, "last_line": 60}),
        ("run_command", {"command": "whoami"}),
    ],
)
def test_bad_calls_are_errors_not_exceptions(
    repo: Path, name: str, arguments: object
) -> None:
    toolbox = _toolbox(repo)

    assert toolbox.run(name, arguments).is_error
    assert toolbox.shown == []


def test_tool_results_are_redacted(repo: Path) -> None:
    (repo / "conf.py").write_text(f'login = "{KEY}"\n')

    outcome = _toolbox(repo).run("search_code", {"query": "password"})

    assert KEY not in outcome.text and "[REDACTED:anthropic-api-key]" in outcome.text


def test_a_read_that_starts_inside_a_private_key_does_not_show_it(repo: Path) -> None:
    dashes, body = "-" * 5, "QUJD" * 16
    begin = f"{dashes}BEGIN PRIVATE " + f"KEY{dashes}"
    end = f"{dashes}END PRIVATE " + f"KEY{dashes}"
    (repo / "k.py").write_text(f'K = """{begin}\n{body}\n{body}\n{end}"""\nx = 1\n')

    outcome = _toolbox(repo).run(
        "read_code", {"path": "k.py", "first_line": 2, "last_line": 5}
    )

    assert body not in outcome.text
    assert f"2: {MASKED_LINE}" in outcome.text and "5: x = 1" in outcome.text


def test_a_conversation_can_only_be_shown_so_much_code(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_tools, "MAX_RESULT_CHARS_PER_CONVERSATION", 40)
    toolbox = _toolbox(repo)
    read = {"path": "a.py", "first_line": 1, "last_line": 3}

    assert not toolbox.run("read_code", read).is_error
    assert toolbox.run("read_code", read).is_error
    assert len(toolbox.shown) == 1


def test_definitions_are_strict_schemas(repo: Path) -> None:
    for tool in _toolbox(repo).definitions:
        schema = tool["input_schema"]
        assert tool["strict"] is True and schema["additionalProperties"] is False
        assert schema["required"] == list(schema["properties"])


# --- the bounded conversation -------------------------------------------------------


def _answer(path: str = "billing.py", line: int = 2) -> Any:
    text = json.dumps({"cause": "c", "evidence": [{"path": path, "line": line}]})
    return _response([SimpleNamespace(type="text", text=text)], "end_turn")


def _call(*queries: str, stop: str = "tool_use") -> Any:
    blocks = [SimpleNamespace(type="thinking", thinking="", signature="s")]
    blocks += [
        SimpleNamespace(
            type="tool_use", id=f"t{n}", name="search_code", input={"query": query}
        )
        for n, query in enumerate(queries)
    ]
    return _response(blocks, stop)


def _response(content: list[Any], stop: str) -> Any:
    usage = SimpleNamespace(input_tokens=500, output_tokens=100)
    return SimpleNamespace(content=content, usage=usage, stop_reason=stop)


class FakeClient:
    def __init__(self, *replies: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._replies = list(replies)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._replies.pop(0)


def _settings(tmp_path: Path, **extra: Any) -> Settings:
    return Settings(
        _env_file=None,
        anthropic_api_key=KEY,
        llm_ledger_path=tmp_path / "l.db",
        **{"llm_code_search": True, **extra},
    )


def _reasoner(
    tmp_path: Path, repo: Path, client: FakeClient, **extra: Any
) -> tuple[AnthropicReasoner, BudgetLedger]:
    settings = _settings(tmp_path, **extra)
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    reasoner = AnthropicReasoner(
        settings, ledger, repo, client=client, embedder=ConceptEmbedder()
    )
    return reasoner, ledger


def _finding(tool: str = "ruff", message: str = "m") -> Finding:
    return Finding(
        tool=tool, rule_id="F821", severity="medium", path="a.py", line=2,
        message=message,
    )  # fmt: skip


def test_the_model_can_search_then_cite_what_it_found(
    tmp_path: Path, repo: Path
) -> None:
    client = FakeClient(_call("charge again"), _answer())
    reasoner, ledger = _reasoner(tmp_path, repo, client)

    claim = reasoner.root_cause(_finding())

    assert claim is not None and [e.path for e in claim.evidence] == ["billing.py"]
    first, second = client.calls
    assert first["tool_choice"] == {"type": "auto"}
    question, reply, results = second["messages"]
    assert question == first["messages"][0]
    assert reply["content"][0].type == "thinking"  # sent back unchanged
    assert results["content"][0]["tool_use_id"] == "t0"
    assert "billing.py" in results["content"][0]["content"]
    assert ledger.spent_nano() == 2 * (500 * 2_000 + 100 * 10_000)


def test_citing_code_no_tool_showed_is_not_evidence(tmp_path: Path, repo: Path) -> None:
    client = FakeClient(_call("charge again"), _answer("auth.py", 1))
    reasoner, _ = _reasoner(tmp_path, repo, client)

    claim = reasoner.root_cause(_finding())

    assert claim is not None and claim.evidence == ()


def test_after_the_last_round_tools_are_off_and_the_model_must_answer(
    tmp_path: Path, repo: Path
) -> None:
    client = FakeClient(_call("charge"), _call("login"), _answer())
    reasoner, _ = _reasoner(tmp_path, repo, client, llm_max_tool_rounds=2)

    assert reasoner.root_cause(_finding()) is not None
    assert [c["tool_choice"]["type"] for c in client.calls] == ["auto", "auto", "none"]


def test_the_last_call_under_the_run_cap_must_answer(
    tmp_path: Path, repo: Path
) -> None:
    client = FakeClient(_call("charge"), _answer())
    reasoner, _ = _reasoner(tmp_path, repo, client, llm_max_calls_per_run=2)

    assert reasoner.root_cause(_finding()) is not None
    assert [c["tool_choice"]["type"] for c in client.calls] == ["auto", "none"]


def test_the_budget_stops_a_conversation_part_way(tmp_path: Path, repo: Path) -> None:
    client = FakeClient(*[_call("charge") for _ in range(8)])
    reasoner, ledger = _reasoner(
        tmp_path, repo, client, llm_max_tool_rounds=8, llm_budget_usd="0.02"
    )

    assert reasoner.root_cause(_finding()) is None
    assert 0 < len(client.calls) < 8
    assert ledger.spent_nano() <= ledger.cap_nano


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "schema_enforcement_failed"])
def test_calls_in_an_unfinished_reply_never_run(
    tmp_path: Path, repo: Path, stop: str
) -> None:
    client = FakeClient(_call("charge", stop=stop))
    reasoner, _ = _reasoner(tmp_path, repo, client)

    assert reasoner.root_cause(_finding()) is None
    assert len(client.calls) == 1


def test_every_call_gets_a_result_but_only_a_few_run(
    tmp_path: Path, repo: Path
) -> None:
    count = MAX_TOOL_CALLS_PER_ROUND + 2
    client = FakeClient(_call(*["charge"] * count), _answer())
    reasoner, _ = _reasoner(tmp_path, repo, client)

    reasoner.root_cause(_finding())

    results = client.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == [f"t{n}" for n in range(count)]
    assert [r["is_error"] for r in results].count(True) == 2


def test_tool_conversations_are_not_cached(tmp_path: Path, repo: Path) -> None:
    client = FakeClient(_answer(), _answer())
    settings = _settings(tmp_path)
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    cache = ResponseCache(tmp_path / "c.db")
    guard = GuardedClaude(settings, ledger, client, cache=cache)
    ask: dict[str, Any] = {
        "system": "s", "user": "u", "model": settings.anthropic_model,
        "max_tokens": 300, "label": "k", "max_tool_rounds": 1,
    }  # fmt: skip

    guard.converse(**ask, toolbox=_toolbox(repo))
    guard.converse(**ask, toolbox=_toolbox(repo))

    assert len(client.calls) == 2 and guard.cache_hits == 0


def test_the_real_sdk_sends_the_conversation_in_the_documented_shape(
    tmp_path: Path, repo: Path
) -> None:
    thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
    call = {
        "type": "tool_use", "id": "t0", "name": "search_code",
        "input": {"query": "charge again"},
    }  # fmt: skip
    text = {"type": "text", "text": _answer().content[0].text}
    replies = [([thinking, call], "tool_use"), ([text], "end_turn")]
    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        content, stop = replies[len(sent) - 1]
        return httpx.Response(
            200,
            json={
                "id": "m", "type": "message", "role": "assistant", "model": "x",
                "content": content, "stop_reason": stop, "stop_sequence": None,
                "usage": {"input_tokens": 500, "output_tokens": 100},
            },
        )  # fmt: skip

    client = anthropic.Anthropic(
        api_key=KEY,
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    settings = _settings(tmp_path)
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    reasoner = AnthropicReasoner(
        settings, ledger, repo, client=client, embedder=ConceptEmbedder()
    )

    claim = reasoner.root_cause(_finding())

    assert claim is not None and claim.evidence
    _, reply, results = sent[1]["messages"]
    assert reply == {"role": "assistant", "content": [thinking, call]}
    assert results["content"][0]["type"] == "tool_result"
    assert sent[1]["tools"] == sent[0]["tools"]


# --- wiring -----------------------------------------------------------------------


def test_a_reported_problem_brings_in_code_with_the_same_meaning(
    tmp_path: Path, repo: Path
) -> None:
    client = FakeClient(_answer())
    reasoner, _ = _reasoner(tmp_path, repo, client)

    claim = reasoner.root_cause(_finding("symptom", "customers must retry a payment"))

    assert '<code path="billing.py"' in client.calls[0]["messages"][0]["content"]
    assert claim is not None and claim.evidence


def test_code_search_is_off_by_default(tmp_path: Path, repo: Path) -> None:
    client = FakeClient(_answer("a.py", 2))
    reasoner, _ = _reasoner(tmp_path, repo, client, llm_code_search=False)

    reasoner.root_cause(_finding("symptom", "customers must retry a payment"))

    assert Settings(_env_file=None).llm_code_search is False
    assert "tools" not in client.calls[0]
    assert "billing.py" not in client.calls[0]["messages"][0]["content"]


def test_the_agent_runs_without_the_optional_packages() -> None:
    script = (
        f"import sys\nsys.path[:] = {['src', *sys.path]!r}\n"
        "sys.modules['numpy'] = sys.modules['model2vec'] = None\n"
        "import repo_agent.llm.anthropic_reasoner as r\n"
        "try:\n    r._load_embedder()\n"
        "except RuntimeError as e:\n    print(e)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
check=True,
    )  # fmt: skip

    assert "pip install" in done.stdout


@pytest.mark.parametrize("present", [0, 1, len(MODEL_FILES)])
def test_the_network_is_used_only_when_the_model_is_not_on_disk(
    tmp_path: Path, present: int
) -> None:
    downloads: list[bool] = []

    def snapshot_download(local_files_only: bool = False, **_: Any) -> str:
        if local_files_only and not present:
            raise FileNotFoundError
        if not local_files_only:
            downloads.append(True)
        return str(tmp_path)

    for name in MODEL_FILES[:present]:
        (tmp_path / name).write_text("")

    _model_directory(SimpleNamespace(snapshot_download=snapshot_download))

    assert bool(downloads) is (present < len(MODEL_FILES))


def test_the_real_model_ranks_code_by_meaning(tmp_path: Path) -> None:
    pytest.importorskip("model2vec")
    (tmp_path / "a.py").write_text(
        "def verify_signature(body, header, secret):\n"
        "    digest = hmac.new(secret, body, sha256).hexdigest()\n"
        "    return hmac.compare_digest(digest, header)\n"
    )
    (tmp_path / "b.py").write_text(
        "def walk(root):\n    for entry in os.scandir(root):\n        yield entry\n"
    )
    index = VectorIndex(CodeSearch(tmp_path), StaticEmbedder.load())

    assert index.search("check a webhook is authentic", 1)[0].path == "a.py"
    assert index.search("list files in a directory", 1)[0].path == "b.py"
