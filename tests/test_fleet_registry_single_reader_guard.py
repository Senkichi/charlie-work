"""Single-reader guard for the fleet registry (issue #3481).

Only the registry modules may read ``fleet.json``. Every other reader site
must be allowlisted as permanent or unconverted, and every construction of
``OrchestratorApp`` must be one of the exact scopes listed here.

Scanned set: every ``.py`` under ``src/charlie_work/``. ``source_files``
enumerates the tree and ``parsed`` parses candidates through
``tests/_src_ast.py``. The byte prefilter reads each file but skips decoding
and parsing it unless the file contains one of the lexical scan cues: a
reader name, a quoted ``fleet.json`` literal, or a possible
``OrchestratorApp`` construction (the name followed by ``(``, with
whitespace and comments tolerated).

A reader site is an ``ast.Name`` id or ``ast.Attribute`` attr equal to
``_load_registry``, ``fleet_registry_path`` or ``FLEET_REGISTRY_FILENAME``;
an ``ImportFrom`` alias that binds one of those names under an ``as`` name
(a plain import without ``as`` is not a site); or a string constant equal to
``"fleet.json"`` that is not a docstring. A site's scope is ``<path relative
to the repository root>::<qualname>``, where qualname is the enclosing class
and def names joined by ``.``, or ``<module>``.

Sites in these registry modules are allowed:

* ``src/charlie_work/registered_repos.py``
* ``src/charlie_work/fleet_registry.py``
* ``src/charlie_work/fleet_registry_touch.py``
* ``src/charlie_work/layout.py``

Permanent sites, left alone on purpose:

* ``src/charlie_work/ci_fleet_env_strip.py::_registered_repos`` -- the path labels an error; no content read remains.
* ``src/charlie_work/merge_preflight_hook.py::_load_fleet_roots`` -- the hook must not import the hub's loader.
* ``src/charlie_work/dashboard/sources.py::fleet_sources`` and ``src/charlie_work/dashboard/sources.py::load_repos`` -- the dashboard is read-only (ADR-0008).
* ``src/charlie_work/doctor.py::_check_fleet_dir_virtualization`` -- compares a file name, reads nothing.
* ``src/charlie_work/fleet_dispatch.py::fleet_loop`` -- hands fleet.json's path to the stale-entry prune and the last_seen writer; reads through the typed registry.

Unconverted sites, with the conversion that removes each:

* ``src/charlie_work/fleet_dispatch.py::_typed_registry`` -- transitional until its patching tests are converted outside this series.

The exact ``OrchestratorApp`` builders:

* ``src/charlie_work/cli.py::build_app`` -- one repo from the working tree, not the registry.
* ``src/charlie_work/cli.py::run_fleet_review_queue``, ``src/charlie_work/cli.py::run_fleet_operator_queue`` and ``src/charlie_work/fleet_status.py::_fleet_status_repo`` -- the three read-only commands.
* ``src/charlie_work/fleet_lanes.py::_run_fleet_reap_sweep`` -- keeps its own construction by decision.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from _src_ast import parsed, parsed_source, source_files

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO_ROOT / "src" / "charlie_work"
REGISTRY_MODULES = frozenset(
    {
        "src/charlie_work/registered_repos.py",
        "src/charlie_work/fleet_registry.py",
        "src/charlie_work/fleet_registry_touch.py",
        "src/charlie_work/layout.py",
    }
)
READER_NAMES = frozenset({"_load_registry", "fleet_registry_path", "FLEET_REGISTRY_FILENAME"})
READER_NAME_BYTES = tuple(name.encode("ascii") for name in READER_NAMES)
FLEET_JSON_LITERAL_BYTES = (b'"fleet.json"', b"'fleet.json'")

# Python permits whitespace between a callable and its opening parenthesis;
# inside brackets, newlines and comments may separate them too.
APP_CONSTRUCTION_PREFILTER = re.compile(rb"\bOrchestratorApp\b(?:\s|#[^\n]*(?:\n|$))*\(")

PERMANENT_SITES: dict[str, str] = {
    "src/charlie_work/ci_fleet_env_strip.py::_registered_repos": (
        "uses the path only to label an error after the typed read; no content read remains"
    ),
    "src/charlie_work/merge_preflight_hook.py::_load_fleet_roots": (
        "the hook must not import the hub's loader"
    ),
    "src/charlie_work/dashboard/sources.py::fleet_sources": (
        "the dashboard is read-only (ADR-0008)"
    ),
    "src/charlie_work/dashboard/sources.py::load_repos": ("the dashboard is read-only (ADR-0008)"),
    "src/charlie_work/doctor.py::_check_fleet_dir_virtualization": (
        "compares a file name, reads nothing"
    ),
    "src/charlie_work/fleet_dispatch.py::fleet_loop": (
        "hands fleet.json's path to the stale-entry prune and the last_seen writer; "
        "reads through the typed registry"
    ),
}

UNCONVERTED_SITES: dict[str, str] = {
    "src/charlie_work/fleet_dispatch.py::_typed_registry": (
        "transitional late-bound read for the config-only walkers, kept so tests that "
        "patch charlie_work.fleet_dispatch._load_registry keep intercepting; it stays "
        "until those tests are converted, which no issue of this series does"
    ),
}

APP_BUILDERS: dict[str, str] = {
    "src/charlie_work/cli.py::build_app": "one repo from the working tree, not the registry",
    "src/charlie_work/cli.py::run_fleet_review_queue": "one of the three read-only commands",
    "src/charlie_work/cli.py::run_fleet_operator_queue": "one of the three read-only commands",
    "src/charlie_work/fleet_status.py::_fleet_status_repo": (
        "one of the three read-only commands"
    ),
    "src/charlie_work/fleet_lanes.py::_run_fleet_reap_sweep": (
        "keeps its own construction by decision"
    ),
    "src/charlie_work/fleet_lanes.py::open_lane": "the Lane opener",
}


@dataclass(frozen=True)
class ReaderSite:
    """One raw-registry reader site, with the scope key the allowlists use."""

    path: str
    line: int
    scope: str
    name: str
    kind: str

    @property
    def scope_key(self) -> str:
        return f"{self.path}::{self.scope}"


def _is_docstring_statement(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _body_without_docstring(
    node: ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> Iterator[ast.stmt]:
    body = iter(node.body)
    first = next(body, None)
    if first is not None and not _is_docstring_statement(first):
        yield first
    yield from body


def _scan_tree(tree: ast.Module, rel_path: str) -> tuple[tuple[ReaderSite, ...], frozenset[str]]:
    """Find reader sites and ``OrchestratorApp`` construction scopes in one tree."""
    sites: list[ReaderSite] = []
    app_builders: set[str] = set()

    def record_site(node: ast.AST, scope: str, name: str, kind: str) -> None:
        sites.append(ReaderSite(rel_path, node.lineno, scope, name, kind))

    def visit(node: ast.AST, scopes: tuple[str, ...]) -> None:
        scope = ".".join(scopes) if scopes else "<module>"
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in READER_NAMES and alias.asname is not None:
                    record_site(node, scope, alias.name, "import-as")
        if isinstance(node, ast.Name) and node.id in READER_NAMES:
            record_site(node, scope, node.id, "name")
        if isinstance(node, ast.Attribute) and node.attr in READER_NAMES:
            record_site(node, scope, node.attr, "attribute")
        if isinstance(node, ast.Constant) and node.value == "fleet.json":
            record_site(node, scope, "fleet.json", "string")
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "OrchestratorApp") or (
                isinstance(func, ast.Attribute) and func.attr == "OrchestratorApp"
            ):
                app_builders.add(f"{rel_path}::{scope}")

        if isinstance(node, ast.Module):
            for statement in _body_without_docstring(node):
                visit(statement, scopes)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in (*node.decorator_list, node.args, node.returns):
                if child is not None:
                    visit(child, scopes)
            for statement in _body_without_docstring(node):
                visit(statement, (*scopes, node.name))
            return
        if isinstance(node, ast.ClassDef):
            for child in (*node.decorator_list, *node.bases, *node.keywords):
                visit(child, scopes)
            for statement in _body_without_docstring(node):
                visit(statement, (*scopes, node.name))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scopes)

    visit(tree, ())
    return tuple(sites), frozenset(app_builders)


def _find_reader_sites(tree: ast.Module, rel_path: str) -> tuple[ReaderSite, ...]:
    """The reader-site half of ``_scan_tree``; shared by the package scan and self-test."""
    return _scan_tree(tree, rel_path)[0]


def _may_contain_scan_subject(data: bytes) -> bool:
    """Whether raw source bytes can contain a scan subject."""
    if any(token in data for token in READER_NAME_BYTES):
        return True
    if any(token in data for token in FLEET_JSON_LITERAL_BYTES):
        return True
    return b"OrchestratorApp" in data and APP_CONSTRUCTION_PREFILTER.search(data) is not None


def _scan_paths(
    paths: Iterable[tuple[Path, str]],
) -> tuple[tuple[ReaderSite, ...], frozenset[str]]:
    sites: list[ReaderSite] = []
    app_builders: set[str] = set()
    for path, rel_path in paths:
        if not _may_contain_scan_subject(path.read_bytes()):
            continue
        file_sites, file_app_builders = _scan_tree(parsed(path), rel_path)
        sites.extend(file_sites)
        app_builders.update(file_app_builders)
    return tuple(sites), frozenset(app_builders)


def _scan_package() -> tuple[tuple[ReaderSite, ...], frozenset[str]]:
    return _scan_paths(
        (path, path.relative_to(REPO_ROOT).as_posix()) for path in source_files(PACKAGE_ROOT)
    )


@pytest.fixture(scope="module")
def package_scan() -> tuple[tuple[ReaderSite, ...], frozenset[str]]:
    """The one package scan, charged to setup rather than the ledger-timed call phase."""
    return _scan_package()


def test_only_registry_modules_read_fleet_json(
    package_scan: tuple[tuple[ReaderSite, ...], frozenset[str]],
) -> None:
    sites, _app_builders = package_scan
    offenders = []
    for site in sites:
        if site.path in REGISTRY_MODULES:
            continue
        if site.scope_key in PERMANENT_SITES or site.scope_key in UNCONVERTED_SITES:
            continue
        offenders.append(f"{site.path}:{site.line} {site.scope} {site.name}")
    assert not offenders, (
        "raw fleet.json reader site(s) outside the registry modules are not allowlisted:\n  "
        + "\n  ".join(offenders)
    )


def test_allowlisted_reader_scopes_still_read_fleet_json(
    package_scan: tuple[tuple[ReaderSite, ...], frozenset[str]],
) -> None:
    sites, _app_builders = package_scan
    present = {site.scope_key for site in sites}
    missing = [scope for scope in (*PERMANENT_SITES, *UNCONVERTED_SITES) if scope not in present]
    assert not missing, (
        "allowlisted reader scope(s) no longer read fleet.json; remove the stale entry:\n  "
        + "\n  ".join(missing)
    )


def test_allowlists_do_not_overlap() -> None:
    overlap = sorted(set(PERMANENT_SITES) & set(UNCONVERTED_SITES))
    assert not overlap, "reader scope(s) are both permanent and unconverted: " + ", ".join(overlap)


def test_app_builders_are_exactly_the_listed_scopes(
    package_scan: tuple[tuple[ReaderSite, ...], frozenset[str]],
) -> None:
    _sites, found = package_scan
    expected = set(APP_BUILDERS)
    missing = sorted(expected - found)
    unexpected = sorted(found - expected)
    assert found == expected, (
        "OrchestratorApp construction scopes drifted; "
        f"missing from the tree: {missing or 'none'}; "
        f"found but not listed: {unexpected or 'none'}"
    )


def test_scan_flags_a_planted_reader() -> None:
    tree = parsed_source(
        '''"""fleet.json"""

from charlie_work.fleet_registry import _load_registry as lr

REGISTRY_NAME = "fleet.json"


def plant():
    return layout.fleet_registry_path()
'''
    )

    sites = _find_reader_sites(tree, "src/charlie_work/planted.py")

    assert (len(sites), {site.kind for site in sites}, {site.name for site in sites}) == (
        3,
        {"import-as", "string", "attribute"},
        {"_load_registry", "fleet.json", "fleet_registry_path"},
    )


@pytest.mark.parametrize(
    "source",
    [
        "OrchestratorApp()\n",
        "OrchestratorApp   ()\n",
        "registry.OrchestratorApp()\n",
        "value = (\n    OrchestratorApp\n    # construct\n    ()\n)\n",
    ],
)
def test_app_construction_prefilter_accepts_call_spellings(source: str) -> None:
    _sites, builders = _scan_tree(parsed_source(source), "planted.py")

    assert builders == frozenset({"planted.py::<module>"})
    assert _may_contain_scan_subject(source.encode("utf-8"))


@pytest.mark.parametrize(
    "source",
    [
        "_load_registry\n",
        "layout.fleet_registry_path()\n",
        "FLEET_REGISTRY_FILENAME\n",
        '"fleet.json"\n',
        "'fleet.json'\n",
    ],
)
def test_scan_prefilter_accepts_reader_and_literal_spellings(source: str) -> None:
    assert _may_contain_scan_subject(source.encode("utf-8"))


def test_scan_prefilter_skips_type_references_and_prose() -> None:
    source = '''"""A type-only consumer.

fleet.json appears in prose, but no registry literal does.
"""

from .workflow import OrchestratorApp


def close(app: OrchestratorApp) -> OrchestratorApp | None:
    return app
'''
    data = source.encode("utf-8")

    assert b"fleet.json" in data
    assert b"OrchestratorApp" in data
    assert not _may_contain_scan_subject(data)


def test_scan_does_not_parse_files_without_a_scan_cue(tmp_path: Path) -> None:
    without_cue = tmp_path / "without_cue.py"
    without_cue.write_bytes(b"def (:\n")
    with_cue = tmp_path / "with_cue.py"
    with_cue.write_text("OrchestratorApp()\n", encoding="utf-8")

    sites, builders = _scan_paths(((without_cue, "without_cue.py"), (with_cue, "with_cue.py")))

    assert sites == ()
    assert builders == frozenset({"with_cue.py::<module>"})
