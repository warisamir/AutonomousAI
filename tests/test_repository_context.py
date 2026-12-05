from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.indexing import build_repository_context
from repo_agent.indexing.inventory import language_for
from repo_agent.indexing.walk import walk_repository


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    _write(root, "README.md", "# proj\n")
    _write(root, "pyproject.toml", "[project]\n")
    _write(root, "src/app/__init__.py", "")
    _write(
        root,
        "src/app/core.py",
        "def run():\n    return 1\n\nclass Engine:\n    def start(self):\n        pass\n",
    )
    _write(root, "src/app/util.py", "def run():\n    return 2\n")
    _write(root, "tests/test_core.py", "from app.core import run\n")
    _write(root, "assets/logo.bin", "xxxx")
    _write(root, ".venv/lib/site.py", "def hidden():\n    pass\n")
    _write(root, "node_modules/pkg/index.js", "module.exports = 1;\n")
    return root


def test_language_is_inferred_from_suffix_only() -> None:
    assert language_for("a/b.py") == "python"
    assert language_for("a/B.PY") == "python"
    assert language_for("docs/x.md") == "markdown"
    assert language_for("Makefile") is None
    assert language_for("logo.bin") is None


def test_inventory_lists_every_non_excluded_file_with_size(repo: Path) -> None:
    context = build_repository_context(repo, workers=1)
    paths = [entry.path for entry in context.inventory.entries]

    assert paths == sorted(paths)
    assert "README.md" in paths
    assert "assets/logo.bin" in paths
    assert "src/app/core.py" in paths
    assert not any(path.startswith((".venv/", "node_modules/")) for path in paths)

    by_path = {entry.path: entry for entry in context.inventory.entries}
    assert by_path["assets/logo.bin"].size_bytes == 4
    assert by_path["assets/logo.bin"].language is None
    assert by_path["src/app/core.py"].language == "python"


def test_inventory_counts_by_language(repo: Path) -> None:
    counts = build_repository_context(repo, workers=1).inventory.count_by_language()

    assert counts["python"] == 4  # __init__, core, util, test_core; .venv excluded
    assert counts["markdown"] == 1
    assert counts["toml"] == 1
    assert counts["unknown"] == 1


def test_index_covers_only_python_files(repo: Path) -> None:
    context = build_repository_context(repo, workers=1)
    indexed = sorted(file.path for file in context.index.files)

    assert indexed == [
        "src/app/__init__.py",
        "src/app/core.py",
        "src/app/util.py",
        "tests/test_core.py",
    ]


def test_find_symbol_returns_every_exact_definition_in_order(repo: Path) -> None:
    matches = build_repository_context(repo, workers=1).find_symbol("run")

    assert [(match.path, match.symbol.start_line) for match in matches] == [
        ("src/app/core.py", 1),
        ("src/app/util.py", 1),
    ]


def test_find_symbol_is_exact_and_case_sensitive(repo: Path) -> None:
    context = build_repository_context(repo, workers=1)

    assert context.find_symbol("Engine")[0].symbol.kind == "class"
    assert context.find_symbol("engine") == ()
    assert context.find_symbol("Eng") == ()
    assert context.find_symbol("start")[0].symbol.parent == "Engine"


def test_find_symbol_does_not_see_excluded_directories(repo: Path) -> None:
    assert build_repository_context(repo, workers=1).find_symbol("hidden") == ()


def test_graph_in_context_matches_the_index(repo: Path) -> None:
    context = build_repository_context(repo, workers=1)
    targets = {(edge.source, edge.target) for edge in context.graph.edges}

    assert ("tests/test_core.py", "src/app/core.py") in targets


def test_walk_is_sorted_and_relative_posix(repo: Path) -> None:
    rel_paths = [walked.rel_path for walked in walk_repository(repo)]

    assert rel_paths == sorted(rel_paths)
    assert all("\\" not in path for path in rel_paths)


def test_symlinked_directories_are_not_followed(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write(outside, "secret.py", "def leaked():\n    pass\n")
    link = repo / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this system")

    context = build_repository_context(repo, workers=1)

    assert not any(
        entry.path.startswith("linked/") for entry in context.inventory.entries
    )
    assert context.find_symbol("leaked") == ()


def test_missing_root_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        build_repository_context(tmp_path / "missing")
