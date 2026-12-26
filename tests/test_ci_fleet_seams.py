from __future__ import annotations

import ast
import sqlite3
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest
from _src_ast import parsed, source_files, source_text


def test_github_error_is_one_class_not_two() -> None:
    import charlie_work.github

    import ci_fleet.github

    assert charlie_work.github.GitHubError is ci_fleet.github.GitHubError


def test_identity_check_would_fail_on_a_redefined_class() -> None:
    class A(RuntimeError):
        pass

    class B(RuntimeError):
        pass

    assert A is not B
    with pytest.raises(B):
        try:
            raise B("boom")
        except A:  # pragma: no cover - the point is that this does not fire
            pytest.fail("a structurally identical class caught a foreign one")


def test_subclasses_still_descend_from_the_moved_base() -> None:
    from charlie_work.github import GitHubNotFoundError, GraphQLBudgetError

    import ci_fleet.github

    assert issubclass(GitHubNotFoundError, ci_fleet.github.GitHubError)
    assert issubclass(GraphQLBudgetError, ci_fleet.github.GitHubError)


def test_a_ci_fleet_raise_is_caught_by_a_charlie_work_except() -> None:
    from charlie_work.github import GitHubError as WorkError

    from ci_fleet.github import GitHubError as FleetError

    caught = False
    try:
        raise FleetError("raised by the fleet")
    except WorkError:
        caught = True

    assert caught


@pytest.mark.parametrize("name", ["RunnerAllocationConfig", "RunnerScalingConfig"])
def test_config_dataclasses_are_one_class_not_two(name: str) -> None:
    import charlie_work.config

    import ci_fleet.config

    assert getattr(charlie_work.config, name) is getattr(ci_fleet.config, name)


def test_config_instances_compare_equal_across_the_seam() -> None:
    from charlie_work.config import RunnerAllocationConfig as WorkCfg

    from ci_fleet.config import RunnerAllocationConfig as FleetCfg

    assert FleetCfg(enabled=True) == WorkCfg(enabled=True)


def test_importing_charlie_work_installs_the_env_strip_source() -> None:
    import charlie_work.instrumentation  # noqa: F401
    from charlie_work.ci_fleet_env_strip import fleet_provider_key_names

    pytest.importorskip("ci_fleet", minversion="0.8.3")
    from ci_fleet.env_strip import get_env_strip_source

    assert get_env_strip_source() is fleet_provider_key_names


def test_an_older_ci_fleet_warns_instead_of_killing_the_import() -> None:
    probe = (
        "import sys, ci_fleet.runners; sys.modules['ci_fleet.env_strip'] = None; "
        "import charlie_work.cli"
    )

    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=120
    )

    assert result.returncode == 0, result.stderr
    assert "no env_strip module" in result.stderr


def test_importing_charlie_work_installs_the_event_sink() -> None:
    import charlie_work.instrumentation

    from ci_fleet.observability import get_event_sink

    assert get_event_sink() is charlie_work.instrumentation.log_event


def test_an_event_logged_through_ci_fleet_lands_in_the_database(tmp_path: Path) -> None:
    import charlie_work.instrumentation  # noqa: F401  (registers the sink)

    from ci_fleet.observability import log_event

    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")

    log_event(state_path, "ci_fleet_seam_probe", {"probe": True}, repo="Senkichi/probe")

    db = tmp_path / "events.db"
    assert db.exists(), "no events.db was created alongside state.json"

    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT kind, repo FROM events WHERE kind = ?", ("ci_fleet_seam_probe",)
        ).fetchall()

    assert rows == [("ci_fleet_seam_probe", "Senkichi/probe")]


def test_importing_charlie_work_installs_the_event_reader() -> None:
    import charlie_work.instrumentation

    from ci_fleet.observability import get_event_query

    assert get_event_query() is charlie_work.instrumentation.query_events


def test_an_event_written_through_the_seam_is_readable_back_through_it(tmp_path: Path) -> None:
    import charlie_work.instrumentation  # noqa: F401  (registers both seams)

    from ci_fleet.observability import log_event, query_events

    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")

    log_event(state_path, "ci_fleet_seam_probe", {"probe": True}, repo="Senkichi/probe")
    rows = query_events(state_path, kind="ci_fleet_seam_probe", repo="Senkichi/probe")

    assert rows is not None, "query_events returned None -- no reader is installed"
    assert len(rows) == 1


def test_the_reader_distinguishes_absent_from_unknown(tmp_path: Path) -> None:
    import charlie_work.instrumentation  # noqa: F401

    from ci_fleet.observability import query_events

    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")

    rows = query_events(state_path, kind="a_kind_nobody_has_ever_written")

    assert rows is not None
    assert list(rows) == []


def test_importing_charlie_work_installs_the_provenance_anchor() -> None:
    import charlie_work.instrumentation  # noqa: F401  (registers the seam)

    from charlie_work.ci_fleet_anchor import declared_ci_fleet_root
    from ci_fleet.provenance import get_provenance_anchor

    assert get_provenance_anchor() is declared_ci_fleet_root


def test_the_installed_anchor_agrees_with_the_live_import_root() -> None:
    import charlie_work.instrumentation  # noqa: F401

    from charlie_work.ci_fleet_anchor import declared_ci_fleet_root
    from ci_fleet.provenance import check_provenance

    verdict = check_provenance()

    assert verdict.status != "mismatch", verdict.detail
    assert not verdict.blocks_actuation, verdict.detail

    if declared_ci_fleet_root() is not None:
        assert verdict.status == "ok", verdict.detail


def test_a_wrong_declaration_is_reported_as_mismatch(tmp_path: Path) -> None:
    from ci_fleet.provenance import check_provenance

    verdict = check_provenance(anchor=lambda: tmp_path)

    assert verdict.status == "mismatch", verdict.detail
    assert verdict.blocks_actuation


def test_the_anchor_reads_the_declaration_not_the_install_artifacts() -> None:
    import tomllib

    from charlie_work.ci_fleet_anchor import declared_ci_fleet_root, repo_root

    root = repo_root()
    with (root / "pyproject.toml").open("rb") as handle:
        sources = tomllib.load(handle).get("tool", {}).get("uv", {}).get("sources", {})
    declared = sources.get("ci-fleet", {}).get("path")

    if "ci-fleet" not in sources:
        import sysconfig

        assert declared_ci_fleet_root() == Path(sysconfig.get_path("purelib")).resolve()
    elif declared is None:
        assert declared_ci_fleet_root() is None
    else:
        expected = (root / declared / "src").resolve()
        assert declared_ci_fleet_root() == (expected if expected.is_dir() else None)


def test_an_unresolvable_declaration_abstains_instead_of_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.ci_fleet_anchor as anchor_mod

    from ci_fleet.provenance import check_provenance

    fake_repo = tmp_path / "worktrees" / "agent-something"
    fake_repo.mkdir(parents=True)
    (fake_repo / "pyproject.toml").write_text(
        '[tool.uv.sources]\nci-fleet = { path = "../ci_runners", editable = true }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)

    assert not (fake_repo.parent / "ci_runners").exists(), "control: the sibling must be absent"
    assert anchor_mod.declared_ci_fleet_root() is None

    verdict = check_provenance(anchor=anchor_mod.declared_ci_fleet_root)
    assert verdict.status == "no_anchor", verdict.detail
    assert not verdict.blocks_actuation, "an unresolvable declaration must never block the fleet"


def test_a_resolvable_declaration_is_still_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.ci_fleet_anchor as anchor_mod

    from ci_fleet.provenance import check_provenance

    fake_repo = tmp_path / "charlie-work"
    fake_repo.mkdir()
    (tmp_path / "ci_runners" / "src").mkdir(parents=True)
    (fake_repo / "pyproject.toml").write_text(
        '[tool.uv.sources]\nci-fleet = { path = "../ci_runners", editable = true }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)

    assert anchor_mod.declared_ci_fleet_root() == (tmp_path / "ci_runners" / "src").resolve()

    verdict = check_provenance(anchor=anchor_mod.declared_ci_fleet_root)
    assert verdict.status == "mismatch", verdict.detail
    assert verdict.blocks_actuation


def test_no_source_entry_anchor_names_the_interpreter_purelib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sysconfig

    import charlie_work.ci_fleet_anchor as anchor_mod

    fake_repo = tmp_path / "charlie-work"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text(
        '[project]\nname = "x"\ndependencies = ["ci-fleet>=0.1.0"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)

    declared = anchor_mod.declared_ci_fleet_root()

    assert declared == Path(sysconfig.get_path("purelib")).resolve()
    assert declared is not None and declared.is_dir()
    assert anchor_mod.declared_ci_fleet_sibling_root() is None


def test_purelib_anchor_is_not_derived_from_ci_fleet_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sysconfig

    import charlie_work.ci_fleet_anchor as anchor_mod

    import ci_fleet

    fake_repo = tmp_path / "charlie-work"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)
    monkeypatch.setattr(
        ci_fleet, "__file__", str(tmp_path / "elsewhere" / "ci_fleet" / "__init__.py")
    )

    assert anchor_mod.declared_ci_fleet_root() == Path(sysconfig.get_path("purelib")).resolve()


def test_purelib_anchor_still_reports_mismatch_for_repointed_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.ci_fleet_anchor as anchor_mod

    import ci_fleet.provenance
    from ci_fleet.provenance import check_provenance

    fake_repo = tmp_path / "charlie-work"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)

    stale_sibling_src = tmp_path / "stale-sibling" / "src"
    stale_sibling_src.mkdir(parents=True)
    monkeypatch.setattr(ci_fleet.provenance, "import_root", lambda: stale_sibling_src)

    verdict = check_provenance(anchor=anchor_mod.declared_ci_fleet_root)

    assert verdict.status == "mismatch", verdict.detail
    assert verdict.blocks_actuation


def test_source_entry_without_path_still_abstains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.ci_fleet_anchor as anchor_mod

    from ci_fleet.provenance import check_provenance

    fake_repo = tmp_path / "charlie-work"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text(
        "[tool.uv.sources]\nci-fleet = { workspace = true }\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)

    assert anchor_mod.declared_ci_fleet_root() is None
    assert anchor_mod.declared_ci_fleet_sibling_root() is None

    verdict = check_provenance(anchor=anchor_mod.declared_ci_fleet_root)
    assert verdict.status == "no_anchor", verdict.detail
    assert not verdict.blocks_actuation


def test_sibling_root_names_the_checkout_for_a_declared_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.ci_fleet_anchor as anchor_mod

    fake_repo = tmp_path / "charlie-work"
    fake_repo.mkdir()
    (tmp_path / "ci-fleet-src" / "src").mkdir(parents=True)
    (fake_repo / "pyproject.toml").write_text(
        '[tool.uv.sources]\nci-fleet = { path = "../ci-fleet-src", editable = true }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(anchor_mod, "repo_root", lambda: fake_repo)

    assert anchor_mod.declared_ci_fleet_sibling_root() == (tmp_path / "ci-fleet-src").resolve()
    assert anchor_mod.declared_ci_fleet_root() == (tmp_path / "ci-fleet-src" / "src").resolve()


def test_adapter_surface_matches_what_consumers_import() -> None:
    from ci_fleet import charlie_work_adapter

    missing = [n for n in charlie_work_adapter.__all__ if not hasattr(charlie_work_adapter, n)]

    assert missing == []


_ADAPTER_MODULE = "ci_fleet.charlie_work_adapter"

_ADAPTER_MODULE_NEEDLE = _ADAPTER_MODULE.rpartition(".")[2]


def _may_import_from_the_adapter(text: str) -> bool:
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
    return _ADAPTER_MODULE_NEEDLE in text


def _adapter_imports(tree: ast.AST) -> list[str]:
    return [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == _ADAPTER_MODULE
        for alias in node.names
    ]


def _names_imported_from_the_adapter() -> dict[str, str]:
    import charlie_work

    root = Path(next(iter(charlie_work.__path__)))

    found: dict[str, str] = {}
    for path in source_files(root):
        if not _may_import_from_the_adapter(source_text(path)):
            continue
        try:
            tree = parsed(path)
        except SyntaxError:  # pragma: no cover - a broken tree is a different failure
            continue
        for name in _adapter_imports(tree):
            found.setdefault(name, path.name)
    return found


def test_adapter_exports_every_name_the_consumers_import() -> None:
    from ci_fleet import charlie_work_adapter

    imported = _names_imported_from_the_adapter()

    assert imported, "no module imports from ci_fleet.charlie_work_adapter -- step 6 incomplete?"

    missing = {n: f for n, f in sorted(imported.items()) if not hasattr(charlie_work_adapter, n)}

    assert missing == {}, f"consumers import names the adapter does not export: {missing}"


_ADAPTER_IMPORT_SPELLINGS = {
    "plain": ("from ci_fleet.charlie_work_adapter import a, b\n", ["a", "b"]),
    "spaced_dot": ("from ci_fleet . charlie_work_adapter import a\n", ["a"]),
    "continued_after_dot": ("from ci_fleet.\\\n    charlie_work_adapter import a\n", ["a"]),
    "parenthesised": (
        "from ci_fleet.charlie_work_adapter import (\n    a,\n    b,\n)\n",
        ["a", "b"],
    ),
    "non_ascii_file": ("# café\nfrom ci_fleet.charlie_work_adapter import a\n", ["a"]),
    "fullwidth_identifier": ("from ci_fleet.charlie_work_adaptｅr import a\n", ["a"]),
}


@pytest.mark.parametrize(
    "source, expected", _ADAPTER_IMPORT_SPELLINGS.values(), ids=list(_ADAPTER_IMPORT_SPELLINGS)
)
def test_adapter_text_gate_never_drops_a_file_the_ast_matcher_finds(
    source: str, expected: list[str]
) -> None:
    assert _adapter_imports(ast.parse(source)) == expected

    assert _may_import_from_the_adapter(source) is True


@pytest.mark.parametrize(
    "source",
    [
        "import os\nx = 1\n",
        "from ci_fleet.provenance import check_provenance\n",
        "# café -- nothing here imports the adapter\n",
    ],
)
def test_adapter_text_gate_still_skips_unrelated_files(source: str) -> None:
    assert _adapter_imports(ast.parse(source)) == []

    assert _may_import_from_the_adapter(source) is False


def test_adapter_text_gate_needle_is_derived_from_the_matched_module() -> None:
    assert _ADAPTER_MODULE.endswith(_ADAPTER_MODULE_NEEDLE)
    assert "." not in _ADAPTER_MODULE_NEEDLE
