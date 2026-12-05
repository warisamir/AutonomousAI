from __future__ import annotations

import os
from pathlib import Path

import pytest

from repo_agent.indexing import analyze_source, index_repository


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample"
    _write(
        repo,
        "pkg/service.py",
        "import os.path\n"
        "from .models import User as U\n"
        "\n"
        "class Service:\n"
        "    def run(self):\n"
        "        def helper():\n"
        "            return 1\n"
        "        return helper()\n"
        "\n"
        "async def fetch():\n"
        "    return None\n",
    )
    _write(repo, "pkg/__init__.py", "")
    _write(repo, "broken.py", "def oops(:\n    pass\n")
    _write(repo, "venv/lib/ignored.py", "def should_not_appear():\n    pass\n")
    _write(repo, "node_modules/x/ignored.py", "x = 1\n")
    _write(repo, "README.md", "# not python\n")
    return repo


def test_symbols_and_imports_are_extracted_with_scope(sample_repo: Path) -> None:
    index = index_repository(sample_repo, workers=1)
    service = next(
        file_index for file_index in index.files if file_index.path == "pkg/service.py"
    )

    symbols = {(symbol.kind, symbol.name, symbol.parent) for symbol in service.symbols}
    assert ("class", "Service", None) in symbols
    assert ("function", "run", "Service") in symbols
    assert ("function", "helper", "run") in symbols
    assert ("async_function", "fetch", None) in symbols

    modules = [imported.module for imported in service.imports]
    assert modules == ["os.path", ".models"]


def test_line_numbers_match_source(sample_repo: Path) -> None:
    index = index_repository(sample_repo, workers=1)
    service = next(
        file_index for file_index in index.files if file_index.path == "pkg/service.py"
    )
    run = next(symbol for symbol in service.symbols if symbol.name == "run")

    assert run.start_line == 5
    assert run.end_line == 8


def test_syntax_error_is_reported_not_dropped(sample_repo: Path) -> None:
    index = index_repository(sample_repo, workers=1)
    broken = next(
        file_index for file_index in index.files if file_index.path == "broken.py"
    )

    assert broken.has_syntax_errors is True
    assert broken.symbols == ()


def test_excluded_directories_are_never_visited(sample_repo: Path) -> None:
    index = index_repository(sample_repo, workers=1)
    paths = {file_index.path for file_index in index.files}

    assert not any(path.startswith(("venv/", "node_modules/")) for path in paths)
    assert "README.md" not in paths  # only .py files are indexed


def test_oversized_file_is_skipped_with_reason(sample_repo: Path) -> None:
    _write(sample_repo, "big.py", "x = 1\n" * 1000)
    index = index_repository(sample_repo, workers=1, max_file_bytes=100)

    skipped_reasons = {
        skipped_file.path: skipped_file.reason for skipped_file in index.skipped
    }
    assert "big.py" in skipped_reasons
    assert "larger than 100 bytes" in skipped_reasons["big.py"]


def test_paths_are_relative_and_root_is_only_a_name(sample_repo: Path) -> None:
    index = index_repository(sample_repo, workers=1)

    assert index.root_name == "sample"
    for file in index.files:
        assert not Path(file.path).is_absolute()
        assert "\\" not in file.path


def test_parallel_and_sequential_results_are_identical(tmp_path: Path) -> None:
    repo = tmp_path / "many"
    for module_number in range(30):
        _write(
            repo,
            f"m{module_number:02d}.py",
            f"def f{module_number}():\n    return {module_number}\n",
        )

    sequential = index_repository(repo, workers=1)
    parallel = index_repository(repo, workers=2, parallel_threshold=1)

    assert sequential == parallel
    assert sequential.file_count == 30
    assert sequential.symbol_count == 30


def test_symlinks_are_not_followed(tmp_path: Path) -> None:
    repo = tmp_path / "linked"
    outside = tmp_path / "outside"
    _write(outside, "secret.py", "def leaked():\n    pass\n")
    _write(repo, "real.py", "x = 1\n")
    try:
        os.symlink(outside, repo / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this system")

    index = index_repository(repo, workers=1)
    assert [file_index.path for file_index in index.files] == ["real.py"]


def test_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        index_repository(tmp_path / "does-not-exist")


def test_analyze_source_accepts_bytes_with_encoding_declaration() -> None:
    source = "# -*- coding: latin-1 -*-\ndef café():\n    pass\n".encode("latin-1")
    has_errors, symbols, _ = analyze_source(source)

    assert has_errors is False
    assert [symbol.name for symbol in symbols] == ["café"]
