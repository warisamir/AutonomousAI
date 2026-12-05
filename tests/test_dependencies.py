from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.indexing.dependencies import build_dependency_graph, module_name_for
from repo_agent.indexing.indexer import index_repository
from repo_agent.indexing.models import DependencyGraph, FileIndex, Import, RepoIndex


def _file(path: str, *imports: Import) -> FileIndex:
    return FileIndex(path=path, size_bytes=1, imports=tuple(imports))


def _index(*files: FileIndex) -> RepoIndex:
    return RepoIndex(root_name="repo", files=tuple(files))


def _imp(module: str, line: int = 1, names: tuple[str, ...] = ()) -> Import:
    return Import(module=module, line=line, names=names)


def _edges(graph: DependencyGraph) -> list[tuple[str, str, str]]:
    return [(e.source, e.target, e.module) for e in graph.edges]


# ----- module naming -------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("pkg/mod.py", ("pkg.mod", False)),
        ("pkg/__init__.py", ("pkg", True)),
        ("__init__.py", ("", True)),
        ("src/repo_agent/x.py", ("repo_agent.x", False)),
        ("tools-x/a.py", None),
        ("notes.txt", None),
    ],
)
def test_module_name_for_path(path: str, expected: tuple[str, bool] | None) -> None:
    assert module_name_for(path) == expected


# ----- resolution ----------------------------------------------------------


def test_absolute_import_resolves_to_repository_file() -> None:
    index = _index(
        _file("app.py", _imp("pkg.util", line=3)),
        _file("pkg/util.py"),
    )
    graph = build_dependency_graph(index)
    assert _edges(graph) == [("app.py", "pkg/util.py", "pkg.util")]
    assert graph.edges[0].line == 3


def test_longest_known_prefix_is_used_for_dotted_names() -> None:
    # pkg.sub is a module; "func" is an attribute, not a file.
    index = _index(_file("a.py", _imp("pkg.sub.func")), _file("pkg/sub.py"))
    assert _edges(build_dependency_graph(index)) == [
        ("a.py", "pkg/sub.py", "pkg.sub.func")
    ]


def test_package_import_resolves_to_init_file() -> None:
    index = _index(_file("a.py", _imp("pkg")), _file("pkg/__init__.py"))
    assert _edges(build_dependency_graph(index)) == [("a.py", "pkg/__init__.py", "pkg")]


def test_package_wins_over_module_with_same_name() -> None:
    index = _index(
        _file("a.py", _imp("pkg")),
        _file("pkg.py"),
        _file("pkg/__init__.py"),
    )
    assert _edges(build_dependency_graph(index)) == [("a.py", "pkg/__init__.py", "pkg")]


def test_relative_import_same_package() -> None:
    index = _index(_file("pkg/mod.py", _imp(".sibling")), _file("pkg/sibling.py"))
    assert _edges(build_dependency_graph(index)) == [
        ("pkg/mod.py", "pkg/sibling.py", ".sibling")
    ]


def test_relative_import_two_levels_up() -> None:
    index = _index(_file("pkg/sub/mod.py", _imp("..util")), _file("pkg/util.py"))
    assert _edges(build_dependency_graph(index)) == [
        ("pkg/sub/mod.py", "pkg/util.py", "..util")
    ]


def test_relative_import_from_package_init_is_relative_to_that_package() -> None:
    index = _index(_file("pkg/__init__.py", _imp(".core")), _file("pkg/core.py"))
    assert _edges(build_dependency_graph(index)) == [
        ("pkg/__init__.py", "pkg/core.py", ".core")
    ]


def test_relative_import_climbing_above_root_is_ignored() -> None:
    index = _index(_file("mod.py", _imp("..nothing")))
    graph = build_dependency_graph(index)
    assert graph.edges == ()
    assert graph.external_modules == ()


def test_from_package_import_submodule_adds_edge_for_the_submodule() -> None:
    index = _index(
        _file("a.py", _imp("pkg", names=("helper",))),
        _file("pkg/__init__.py"),
        _file("pkg/helper.py"),
    )
    assert _edges(build_dependency_graph(index)) == [
        ("a.py", "pkg/__init__.py", "pkg"),
        ("a.py", "pkg/helper.py", "pkg.helper"),
    ]


def test_from_import_of_non_module_name_adds_no_submodule_edge() -> None:
    index = _index(
        _file("a.py", _imp("pkg", names=("CONSTANT",))),
        _file("pkg/__init__.py"),
    )
    assert _edges(build_dependency_graph(index)) == [("a.py", "pkg/__init__.py", "pkg")]


def test_src_layout_resolves_as_import_root() -> None:
    index = _index(
        _file("tests/test_x.py", _imp("repo_agent.x")),
        _file("src/repo_agent/x.py"),
    )
    assert _edges(build_dependency_graph(index)) == [
        ("tests/test_x.py", "src/repo_agent/x.py", "repo_agent.x")
    ]


def test_self_import_is_not_an_edge() -> None:
    index = _index(_file("pkg/mod.py", _imp("pkg.mod")))
    assert build_dependency_graph(index).edges == ()


# ----- externals -----------------------------------------------------------


def test_unresolved_absolute_imports_are_reported_as_external_top_level() -> None:
    index = _index(
        _file("a.py", _imp("os.path"), _imp("requests.adapters"), _imp("json")),
    )
    graph = build_dependency_graph(index)
    assert graph.edges == ()
    assert graph.external_modules == ("json", "os", "requests")


def test_unresolved_relative_imports_are_not_external() -> None:
    index = _index(_file("pkg/mod.py", _imp(".missing")))
    graph = build_dependency_graph(index)
    assert graph.edges == ()
    assert graph.external_modules == ()


# ----- determinism and integration -----------------------------------------


def test_edges_are_sorted_by_source_then_line() -> None:
    index = _index(
        _file("b.py", _imp("c", line=5)),
        _file("a.py", _imp("c", line=9), _imp("b", line=2)),
        _file("b2.py"),
        _file("c.py"),
    )
    graph = build_dependency_graph(index)
    assert [(e.source, e.line) for e in graph.edges] == [
        ("a.py", 2),
        ("a.py", 9),
        ("b.py", 5),
    ]


def test_graph_from_real_indexer_output(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "util.py").write_text(
        "def f():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "pkg" / "service.py").write_text(
        "from . import util\nfrom .util import f\nimport os\n", encoding="utf-8"
    )

    index = index_repository(tmp_path, workers=1)
    graph = build_dependency_graph(index)

    assert _edges(graph) == [
        ("pkg/service.py", "pkg/__init__.py", "."),
        ("pkg/service.py", "pkg/util.py", ".util"),
        ("pkg/service.py", "pkg/util.py", ".util"),
    ]
    assert graph.external_modules == ("os",)
