from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from repo_agent.analysis.findings import Finding
from repo_agent.config import Settings
from repo_agent.llm.anthropic_reasoner import AnthropicReasoner
from repo_agent.llm.budget import BudgetLedger
from repo_agent.rca.context import (
    MAX_TOTAL_CHARS,
    CodeSearch,
    fit_budget,
    identifiers_in,
)
from repo_agent.rca.evidence import Evidence

KEY = "sk-" + "ant-" + "api03-" + "Bb2Cc3Dd" * 4


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path) -> None:
    _write(
        root,
        "engine/Engine.java",
        "class Engine {\n  void run() {\n    publisher.publishAlertEvent(result);\n  }\n}\n",
    )
    _write(
        root,
        "alerting/Publisher.java",
        "class Publisher {\n  void publishAlertEvent(Result r) {\n    // enqueue\n  }\n}\n",
    )
    _write(
        root,
        "alerting/Listener.java",
        "class Listener {\n  void onAlert() { sendNotification(); }\n}\n",
    )
    for n in range(12):  # unrelated noise that shares only common words
        _write(
            root,
            f"misc/Noise{n}.java",
            f"class Noise{n} {{\n  void run() {{ int value = {n}; }}\n}}\n",
        )


def test_related_files_share_rare_identifiers_and_definitions_rank_first(
    tmp_path: Path,
) -> None:
    _project(tmp_path)
    search = CodeSearch(tmp_path)
    primary = search.window("engine/Engine.java", 3, 5, 3000)
    assert primary is not None

    related = search.related("engine/Engine.java", identifiers_in(primary.text))

    assert related[0].path == "alerting/Publisher.java"
    assert all(not w.path.startswith("misc/") for w in related)
    assert "engine/Engine.java" not in {w.path for w in related}


def test_common_identifiers_do_not_pull_in_unrelated_files(tmp_path: Path) -> None:
    _project(tmp_path)
    search = CodeSearch(tmp_path)

    assert search.related("engine/Engine.java", ["value", "class", "void"]) == []


def test_windows_know_which_lines_they_show(tmp_path: Path) -> None:
    _project(tmp_path)
    window = CodeSearch(tmp_path).window("alerting/Publisher.java", 2, 1, 3000)

    assert window is not None
    assert window.shows(Evidence(path="alerting/Publisher.java", line=2))
    assert not window.shows(Evidence(path="alerting/Publisher.java", line=5))
    assert not window.shows(Evidence(path="engine/Engine.java", line=2))


def test_index_skips_non_source_excluded_oversized_and_unknown_files(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "a.py", "x = 1\n")
    _write(tmp_path, "notes.md", "alertToken everywhere\n")
    _write(tmp_path, "node_modules/lib.js", "alertToken\n")
    _write(tmp_path, "big.java", "alertToken\n" + "x\n" * 400_000)

    search = CodeSearch(tmp_path)

    assert search.has_file("a.py")
    assert not any(
        search.has_file(p) for p in ("notes.md", "node_modules/lib.js", "big.java")
    )
    assert search.window("missing.py", 1, 3, 100) is None


def test_total_context_is_bounded(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "\n".join(f"v{n} = {n}" for n in range(3000)))
    search = CodeSearch(tmp_path)
    windows = [
        w for w in (search.window("a.py", 1500, 700, 10**7) for _ in range(4)) if w
    ]

    kept = fit_budget(windows)

    assert sum(len(w.text) for w in kept) <= MAX_TOTAL_CHARS


# --- through the reasoner -------------------------------------------------------------


class FakeClient:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.calls: list[dict[str, Any]] = []
        self.messages = self
        self._reply = reply

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(self._reply))],
            usage=SimpleNamespace(input_tokens=900, output_tokens=120),
            stop_reason="end_turn",
        )


def _reasoner(
    tmp_path: Path, repo: Path, reply: dict[str, Any]
) -> tuple[AnthropicReasoner, FakeClient]:
    settings = Settings(
        _env_file=None, anthropic_api_key=KEY, llm_ledger_path=tmp_path / "l.db"
    )
    client = FakeClient(reply)
    return AnthropicReasoner(
        settings,
        BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd),
        repo,
        client=client,
    ), client


FINDING = Finding(
    tool="symptom", rule_id="reported-problem", severity="high",
    path="engine/Engine.java", line=3, message="alerts never reach the listener",
)  # fmt: skip


def test_the_model_sees_the_connected_files_and_may_cite_them(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _project(repo)
    reply = {
        "cause": "Publisher.publishAlertEvent never forwards to the Listener.",
        "evidence": [
            {"path": "alerting/Publisher.java", "line": 3},
            {"path": "engine/Engine.java", "line": 3},
        ],
    }
    reasoner, client = _reasoner(tmp_path, repo, reply)

    claim = reasoner.root_cause(FINDING)

    prompt = client.calls[0]["messages"][0]["content"]
    assert '<code path="engine/Engine.java"' in prompt
    assert '<code path="alerting/Publisher.java"' in prompt
    assert claim is not None
    assert {(e.path, e.line) for e in claim.evidence} == {
        ("alerting/Publisher.java", 3),
        ("engine/Engine.java", 3),
    }


def test_citing_lines_the_model_was_not_shown_is_dropped(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _project(repo)
    reply = {
        "cause": "Something in the listener.",
        "evidence": [
            {"path": "misc/Noise3.java", "line": 2},  # exists, but was never shown
            {"path": "alerting/Publisher.java", "line": 400},  # outside the window
            {"path": "invented/Nope.java", "line": 1},
        ],
    }
    reasoner, _ = _reasoner(tmp_path, repo, reply)

    claim = reasoner.root_cause(FINDING)

    assert (
        claim is not None and claim.evidence == ()
    )  # so the pipeline marks it INCONCLUSIVE


def test_secrets_in_related_files_never_reach_the_model(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _project(repo)
    _write(
        repo,
        "alerting/Publisher.java",
        f'class Publisher {{ String k = "{KEY}"; void publishAlertEvent() {{}} }}\n',
    )
    reasoner, client = _reasoner(tmp_path, repo, {"cause": "", "evidence": []})

    reasoner.root_cause(FINDING)

    assert KEY not in json.dumps(client.calls)


# --- impact outside Python ------------------------------------------------------------


def test_reference_impact_lists_files_that_mention_the_type(tmp_path: Path) -> None:
    from repo_agent.rca.impact import impact_by_reference

    _write(tmp_path, "a/Engine.java", "class Engine {}\n")
    _write(tmp_path, "b/Runner.java", "class Runner { Engine e; }\n")
    _write(tmp_path, "c/Other.java", "class Other {}\n")

    report = impact_by_reference(CodeSearch(tmp_path), "a/Engine.java")

    assert report.supported and report.method == "reference-scan"
    assert report.direct == ("b/Runner.java",) and report.transitive_total == 1


def test_reference_impact_stays_unknown_for_short_or_ubiquitous_names(
    tmp_path: Path,
) -> None:
    from repo_agent.rca.impact import impact_by_reference

    _write(tmp_path, "a/Id.java", "class Id {}\n")
    for n in range(30):
        _write(tmp_path, f"f/Util{n}.java", "class Util { Utils helper; }\n")
    _write(tmp_path, "a/Utils.java", "class Utils {}\n")
    search = CodeSearch(tmp_path)

    assert not impact_by_reference(search, "a/Id.java").supported  # too short
    assert not impact_by_reference(
        search, "a/Utils.java"
    ).supported  # in nearly every file


def test_the_rca_pipeline_uses_reference_impact_for_java(tmp_path: Path) -> None:
    from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
    from repo_agent.indexing.models import DependencyGraph
    from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
    from repo_agent.rca.pipeline import run_rca
    from repo_agent.rca.reasoning import NullReasoner

    repo = tmp_path / "repo"
    _write(repo, "a/Engine.java", "class Engine {}\n")
    _write(repo, "b/Runner.java", "class Runner { Engine e; }\n")
    store = SQLiteCheckpointStore(tmp_path / "c.db")
    for stage in (
        WorkflowStage.START, WorkflowStage.REPOSITORY_CONNECT, WorkflowStage.REPOSITORY_CLONE,
        WorkflowStage.REPOSITORY_UNDERSTANDING, WorkflowStage.INDEX_CODEBASE,
        WorkflowStage.SCAN_REPOSITORY,
    ):  # fmt: skip
        store.append("t1", stage, ExecutionStatus.COMPLETED)
    finding = Finding(
        tool="symptom",
        rule_id="reported-problem",
        severity="high",
        path="a/Engine.java",
        line=1,
        message="m",
    )

    run_rca(
        store,
        "t1",
        repo,
        [finding],
        DependencyGraph(edges=(), external_modules=()),
        NullReasoner(),
    )

    stages = {
        c.stage: c for c in store.history("t1") if c.status is ExecutionStatus.COMPLETED
    }
    impact = next(iter(stages[WorkflowStage.IMPACT_ANALYSIS].payload.values()))
    assert impact["method"] == "reference-scan" and impact["direct"] == [
        "b/Runner.java"
    ]
