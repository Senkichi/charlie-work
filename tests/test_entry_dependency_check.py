from __future__ import annotations

import importlib
import importlib.metadata
import os
import pathlib
import subprocess
import sys
import tomllib
import types

import pytest

from charlie_work.supervise_loop import EXIT_RESTART_REQUESTED, PREFLIGHT_REFUSAL_EXIT_CODE

_ENTRY = importlib.import_module("charlie_work._entry")
_MODULE_MAIN = importlib.import_module("charlie_work.__main__")

_SRC = pathlib.Path(__file__).resolve().parents[1] / "src"

_FAKE_TOOL_PREFIX = str(pathlib.Path.home() / "uvshare" / "uv" / "tools" / "charlie-work")

_NON_TOOL_PREFIX = str(pathlib.Path.home() / "venvs" / "charlie-dev")

_DECLARED = [
    "pyyaml>=6.0",
    "psutil>=5.9",
    "tzdata>=2026.3",
    "ci-fleet>=0.7.6",
]
_SATISFYING = {"pyyaml": "6.0", "psutil": "5.9", "tzdata": "2026.4", "ci-fleet": "0.7.7"}
_STALE = {"pyyaml": "6.0", "psutil": "5.9", "tzdata": "2026.4", "ci-fleet": "0.2.0"}


def _install_metadata(
    monkeypatch: pytest.MonkeyPatch,
    installed: dict[str, str],
    declared: list[str] | None = None,
) -> list[str]:
    declared = _DECLARED if declared is None else declared
    looked_up: list[str] = []

    def fake_requires(name: str) -> list[str]:
        if name == "charlie-work":
            return list(declared)
        raise importlib.metadata.PackageNotFoundError(name)

    def fake_version(name: str) -> str:
        if name in installed:
            looked_up.append(name)
            return installed[name]
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "requires", fake_requires)
    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    return looked_up


def _stub_cli(monkeypatch: pytest.MonkeyPatch, return_value: int = 0) -> list[int]:
    calls: list[int] = []
    stub = types.ModuleType("charlie_work.cli")
    stub.main = lambda: calls.append(1) or return_value  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "charlie_work.cli", stub)
    return calls


def test_stale_dependency_exits_two_and_names_the_recovery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_metadata(monkeypatch, _STALE)
    monkeypatch.setattr(sys, "prefix", _FAKE_TOOL_PREFIX)

    with pytest.raises(SystemExit) as stop:
        _ENTRY.main()

    assert stop.value.code == 2
    stderr = capsys.readouterr().err
    assert "ci-fleet" in stderr
    assert "0.2.0" in stderr
    assert "ci-fleet>=0.7.6" in stderr
    assert "uv tool install --editable" in stderr
    assert "--force" in stderr
    assert "--refresh-package ci-fleet" in stderr


def test_stale_dependency_leaves_cli_unimported_in_a_fresh_interpreter() -> None:
    driver = (
        "import importlib.metadata as metadata\n"
        "import sys\n"
        "sys.prefix = sys.argv[1]\n"
        "def fake_requires(name):\n"
        f"    if name == 'charlie-work':\n"
        f"        return {_DECLARED!r}\n"
        "    raise metadata.PackageNotFoundError(name)\n"
        "def fake_version(name):\n"
        f"    versions = {_STALE!r}\n"
        "    if name in versions:\n"
        "        return versions[name]\n"
        "    raise metadata.PackageNotFoundError(name)\n"
        "metadata.requires = fake_requires\n"
        "metadata.version = fake_version\n"
        "code = 0\n"
        "try:\n"
        "    import charlie_work._entry as entry\n"
        "    entry.main()\n"
        "except SystemExit as stop:\n"
        "    code = stop.code\n"
        "print('CLI_IMPORTED' if 'charlie_work.cli' in sys.modules else 'CLI_NOT_IMPORTED')\n"
        "raise SystemExit(code)\n"
    )
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = str(_SRC) + (os.pathsep + existing if existing else "")
    result = subprocess.run(
        [sys.executable, "-c", driver, _FAKE_TOOL_PREFIX],
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(_SRC.parent),
    )

    assert result.returncode == 2, f"stderr={result.stderr[:500]}"
    assert "CLI_NOT_IMPORTED" in result.stdout, (
        f"charlie_work.cli was imported before the dependency check (stdout={result.stdout!r})"
    )
    for expected in ("ci-fleet", "0.2.0", "ci-fleet>=0.7.6", "uv tool install --editable"):
        assert expected in result.stderr, f"missing {expected!r} in: {result.stderr[:500]}"


def test_satisfied_requirements_reach_cli_main(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_metadata(monkeypatch, _SATISFYING)
    calls = _stub_cli(monkeypatch)

    assert _ENTRY.main() == 0
    assert calls == [1], "cli.main was never reached despite a satisfied environment"


@pytest.mark.parametrize(
    "cli_exit_code",
    [0, EXIT_RESTART_REQUESTED, PREFLIGHT_REFUSAL_EXIT_CODE],
    ids=["clean-exit-0", "restart-requested", "preflight-refusal"],
)
def test_main_returns_cli_exit_code_unchanged(
    monkeypatch: pytest.MonkeyPatch, cli_exit_code: int
) -> None:
    _install_metadata(monkeypatch, _SATISFYING)
    calls = _stub_cli(monkeypatch, return_value=cli_exit_code)

    assert _ENTRY.main() == cli_exit_code
    assert calls == [1], "cli.main was never reached despite a satisfied environment"


@pytest.mark.parametrize("force_fallback", [False, True], ids=["packaging", "stdlib-fallback"])
def test_non_matching_marker_requirement_is_ignored(
    monkeypatch: pytest.MonkeyPatch, force_fallback: bool
) -> None:
    if force_fallback:
        monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    declared = ["ci-fleet>=0.7.6", "haiku-only>=99.0; sys_platform == 'haiku'"]
    looked_up = _install_metadata(
        monkeypatch,
        {"ci-fleet": "0.7.7", "haiku-only": "0.0.1"},
        declared=declared,
    )
    calls = _stub_cli(monkeypatch)

    assert _ENTRY.main() == 0
    assert calls == [1]
    assert "haiku-only" not in looked_up, (
        "the non-matching marker requirement was version-checked, not skipped"
    )


def test_fallback_skips_non_matching_and_extra_markers_without_version_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    declared = [
        "ci-fleet>=0.7.6",
        "haiku-only>=99.0; sys_platform == 'haiku'",
        "dev-tool>=99.0; extra == 'dev'",
    ]
    looked_up = _install_metadata(
        monkeypatch,
        {"ci-fleet": "0.7.7", "haiku-only": "0.0.1", "dev-tool": "0.0.1"},
        declared=declared,
    )
    calls = _stub_cli(monkeypatch)

    assert _ENTRY.main() == 0
    assert calls == [1]
    assert looked_up == ["ci-fleet"], (
        f"non-matching/extra-marker requirements were version-probed: {looked_up}"
    )


@pytest.mark.parametrize("force_fallback", [False, True], ids=["packaging", "stdlib-fallback"])
def test_non_tool_environment_prints_uv_sync_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    force_fallback: bool,
) -> None:
    if force_fallback:
        monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    _install_metadata(monkeypatch, _STALE)
    monkeypatch.setattr(sys, "prefix", _NON_TOOL_PREFIX)

    with pytest.raises(SystemExit) as stop:
        _ENTRY.main()

    assert stop.value.code == 2
    stderr = capsys.readouterr().err
    assert "uv sync" in stderr
    assert "uv tool install" not in stderr
    assert _NON_TOOL_PREFIX in stderr


def test_uncheckable_metadata_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode() -> list:
        raise RuntimeError("corrupt dist-info")

    monkeypatch.setattr(_ENTRY, "_unmet_requirements", explode)
    calls = _stub_cli(monkeypatch)

    assert _ENTRY.main() == 0
    assert calls == [1]


def test_fallback_comparator_rejects_the_modeled_incident() -> None:
    assert _ENTRY._stdlib_spec_satisfied("0.2.0", ">=", "0.7.6") is False
    assert _ENTRY._stdlib_spec_satisfied("0.7.6", ">=", "0.7.6") is True
    assert _ENTRY._stdlib_spec_satisfied("0.7.7", ">=", "0.7.6") is True
    assert _ENTRY._stdlib_spec_satisfied("2026.4", ">=", "2026.3") is True
    assert _ENTRY._stdlib_spec_satisfied("0.7.6", "==", "0.7.6") is True
    assert _ENTRY._stdlib_spec_satisfied("0.7", "==", "0.7.0") is True
    assert _ENTRY._stdlib_spec_satisfied("0.7.6", "!=", "0.7.6") is False
    assert _ENTRY._stdlib_spec_satisfied("0.8.0", "<=", "0.7.6") is False
    assert _ENTRY._stdlib_spec_satisfied("0.7.7", "~=", "0.7.6") is True
    assert _ENTRY._stdlib_spec_satisfied("0.8.0", "~=", "0.7.6") is False
    assert _ENTRY._stdlib_spec_satisfied("0.8.0", "~=", "0.7") is True
    assert _ENTRY._stdlib_spec_satisfied("0.6.9", "~=", "0.7") is False


def test_fallback_marker_applies_and_skips() -> None:
    assert _ENTRY._stdlib_marker_applies("sys_platform == 'haiku'") is False
    assert _ENTRY._stdlib_marker_applies("extra == 'dev'") is False
    assert _ENTRY._stdlib_marker_applies("python_version >= '3.9'") is True
    assert _ENTRY._stdlib_marker_applies("") is True
    assert _ENTRY._stdlib_marker_applies("(sys_platform == 'haiku')") is None
    assert _ENTRY._stdlib_marker_applies("unknown_variable == 'x'") is None


def test_stale_dependency_exits_two_without_packaging(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    _install_metadata(monkeypatch, _STALE)
    monkeypatch.setattr(sys, "prefix", _FAKE_TOOL_PREFIX)

    with pytest.raises(SystemExit) as stop:
        _ENTRY.main()

    assert stop.value.code == 2
    stderr = capsys.readouterr().err
    for expected in ("ci-fleet", "0.2.0", "ci-fleet>=0.7.6", "uv tool install --editable"):
        assert expected in stderr, f"missing {expected!r} in: {stderr[:500]}"


def test_declared_suite_passes_without_packaging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    _install_metadata(
        monkeypatch,
        {"pyyaml": "6.0.3", "psutil": "7.2.2", "tzdata": "2026.5", "ci-fleet": "0.7.7"},
    )
    calls = _stub_cli(monkeypatch)

    assert _ENTRY.main() == 0
    assert calls == [1]


@pytest.mark.parametrize(
    ("installed", "operator", "spec_version", "why"),
    [
        ("0.7.3", "==", "0.7.*", "wildcard spec: impossible without wildcard semantics"),
        ("0.7.3", "!=", "0.7.*", "wildcard spec: old comparator dropped the * and judged"),
        ("0.7.3", ">=", "0.7.*", "wildcard spec, even for an op the answer seems obvious"),
        ("0.7.3", "===", "0.7.3", "arbitrary-precision equality: packaging territory"),
        ("0.7.3", "==", "0.7.3", "== stays judgeable and the pair genuinely matches"),
    ],
)
def test_fallback_fails_open_on_unjudgeable_specifiers(
    installed: str, operator: str, spec_version: str, why: str
) -> None:
    result = _ENTRY._stdlib_spec_satisfied(installed, operator, spec_version)
    if operator == "==" and spec_version == "0.7.3":
        assert result is True, why
    else:
        assert result is None, why


@pytest.mark.parametrize(
    ("installed", "plen_check"),
    [
        ("1.0.0rc1", "pre-release decoration: N.Y.ZrcM is not a parseable release tail"),
        ("1.0.post2", "post-release decoration"),
        ("2026.4.dev1", "dev decoration"),
        ("", "empty version: nothing to compare"),
        ("0.7.*", "wildcard installed side, defensive"),
    ],
)
def test_fallback_fails_open_on_fully_unparseable_versions(
    installed: str, plen_check: str
) -> None:
    assert _ENTRY._stdlib_spec_satisfied(installed, ">=", "0.1") is None, plen_check
    assert _ENTRY._stdlib_version_key("6.0") == (6, 0)


def test_fallback_wildcard_and_exact_precision_requirements_are_not_unmet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    declared = [
        "wildcard-eq==0.7.*",
        "wildcard-ne!=0.7.*",
        "exact===0.7.3",
    ]
    _install_metadata(
        monkeypatch,
        {"wildcard-eq": "0.7.3", "wildcard-ne": "0.7.3", "exact": "0.7.3"},
        declared=declared,
    )
    calls = _stub_cli(monkeypatch)

    assert _ENTRY.main() == 0
    assert calls == [1]


def test_project_root_requires_the_charlie_work_project_name(tmp_path: pathlib.Path) -> None:
    foreign = tmp_path / "some-operator-app"
    nested = foreign / "src" / "charlie_work"
    nested.mkdir(parents=True)
    (foreign / "pyproject.toml").write_text(
        '[project]\nname = "some-operator-app"\n', encoding="utf-8"
    )

    assert _ENTRY._project_root_from(nested) is None


def test_project_root_accepts_the_charlie_work_checkout(tmp_path: pathlib.Path) -> None:
    checkout = tmp_path / "charlie-work"
    nested = checkout / "src" / "charlie_work"
    nested.mkdir(parents=True)
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "charlie-work"\n', encoding="utf-8"
    )

    assert _ENTRY._project_root_from(nested) == checkout


def test_project_root_ignores_an_unparseable_pyproject_and_walks_on(
    tmp_path: pathlib.Path,
) -> None:
    broken = tmp_path / "broken"
    nested = broken / "src" / "charlie_work"
    nested.mkdir(parents=True)
    (broken / "pyproject.toml").write_text("not [valid toml", encoding="utf-8")

    assert _ENTRY._project_root_from(nested) is None


def test_recovery_command_names_the_verified_checkout_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(_ENTRY, "_project_root", lambda: tmp_path)
    unmet = [("ci-fleet", "ci-fleet>=0.7.6", "0.2.0"), ("pyyaml", "pyyaml>=6.0", "5.0")]

    command = _ENTRY._recovery_command(unmet)

    assert command == (
        f"uv tool install --editable {tmp_path} --force "
        "--refresh-package ci-fleet --refresh-package pyyaml"
    )


def test_recovery_command_without_a_root_prints_an_editable_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_ENTRY, "_project_root", lambda: None)

    command = _ENTRY._recovery_command([("ci-fleet", "ci-fleet>=0.7.6", "0.2.0")])

    assert command == (
        "uv tool install --editable <path to your charlie-work checkout> "
        "--force --refresh-package ci-fleet"
    )


def test_no_root_failure_message_prints_the_placeholder(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_ENTRY, "_PackagingRequirement", None)
    monkeypatch.setattr(_ENTRY, "_project_root", lambda: None)
    _install_metadata(monkeypatch, _STALE)
    monkeypatch.setattr(sys, "prefix", _FAKE_TOOL_PREFIX)

    with pytest.raises(SystemExit) as stop:
        _ENTRY.main()

    assert stop.value.code == 2
    stderr = capsys.readouterr().err
    assert "uv tool install --editable <path to your charlie-work checkout>" in stderr
    assert _FAKE_TOOL_PREFIX not in stderr, (
        "the tool environment's directory name leaked into the recovery command"
    )


def test_verified_root_failure_message_names_the_checkout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(_ENTRY, "_project_root", lambda: tmp_path)
    _install_metadata(monkeypatch, _STALE)
    monkeypatch.setattr(sys, "prefix", _FAKE_TOOL_PREFIX)

    with pytest.raises(SystemExit) as stop:
        _ENTRY.main()

    assert stop.value.code == 2
    stderr = capsys.readouterr().err
    assert f"uv tool install --editable {tmp_path}" in stderr
    assert "--refresh-package ci-fleet" in stderr


def test_console_scripts_declare_the_entry_module() -> None:
    scripts = tomllib.loads(
        (pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )["project"]["scripts"]

    assert scripts["charlie"] == "charlie_work._entry:main"
    assert scripts["charlie-work"] == "charlie_work._entry:main"


def test_module_entrypoint_is_the_entry_module() -> None:
    assert _MODULE_MAIN.main is _ENTRY.main


def test_python_dash_m_package_help_exits_zero() -> None:
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = str(_SRC) + (os.pathsep + existing if existing else "")
    result = subprocess.run(
        [sys.executable, "-m", "charlie_work", "--help"],
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(_SRC.parent),
    )

    assert result.returncode == 0, f"stderr={result.stderr[:400]}"
    assert result.stdout.strip(), "no usage text: the package form produced nothing"
    assert "usage" in result.stdout.lower()
