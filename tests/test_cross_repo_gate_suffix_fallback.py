from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.cross_repo_gate as cross_repo_gate_module
from charlie_work.cross_repo_gate import cross_repo_gate

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "cross_repo_gate_swole"


def _planted_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _swole_layout(root: Path, *, with_shared_settings: bool = False) -> None:
    _planted_file(
        root / "server" / "src" / "swole" / "schemas" / "coach.py",
        "# coach\n",
    )
    _planted_file(
        root / "server" / "src" / "swole" / "coach" / "config.yaml",
        "restPolicy:\n",
    )
    _planted_file(
        root
        / "swole"
        / "app"
        / "mobile"
        / "src"
        / "main"
        / "kotlin"
        / "dev"
        / "senki"
        / "swole"
        / "data"
        / "repo"
        / "SettingsRepository.kt",
        "// settings\n",
    )
    if with_shared_settings:
        _planted_file(
            root
            / "shared"
            / "src"
            / "commonMain"
            / "kotlin"
            / "dev"
            / "senki"
            / "swole"
            / "data"
            / "repo"
            / "SettingsRepository.kt",
            "// shared settings\n",
        )


@pytest.fixture
def _swole_root(tmp_path: Path) -> Path:
    root = tmp_path / "swole"
    _swole_layout(root)
    return root


@pytest.fixture
def _swole_root_shared(tmp_path: Path) -> Path:
    root = tmp_path / "swole"
    _swole_layout(root, with_shared_settings=True)
    return root


@pytest.fixture
def _direct_hit_root(tmp_path: Path) -> Path:
    root = tmp_path / "swole"
    _planted_file(root / "schemas" / "coach.py", "# direct\n")
    return root


def test_real_swole_issue_92_module_relative_citations_resolve(
    _swole_root: Path,
) -> None:
    root = _swole_root
    body = (FIXTURES_DIR / "swole_issue_92_body.txt").read_text(encoding="utf-8")

    result = cross_repo_gate(body, root)

    assert result.passed is True
    assert result.reason == "at least one referenced path exists in the target repo"
    assert result.referenced_paths == (
        "docs/uat/feedback-2026-08-26.md",
        "coach/config.yaml",
        "schemas/coach.py",
    )
    assert result.missing_paths == ("docs/uat/feedback-2026-08-26.md",)


def test_single_suffix_match_resolves_on_the_function(_swole_root: Path) -> None:
    root = _swole_root

    assert cross_repo_gate_module._path_exists_in_repo("schemas/coach.py", root) is True
    assert cross_repo_gate_module._path_exists_in_repo("coach/config.yaml", root) is True


def test_kmp_module_relative_citation_resolves(_swole_root: Path) -> None:
    root = _swole_root
    _planted_file(
        root
        / "swole"
        / "app"
        / "mobile"
        / "src"
        / "main"
        / "kotlin"
        / "dev"
        / "senki"
        / "swole"
        / "ui"
        / "design"
        / "Motion.kt",
        "// motion\n",
    )
    body = "Replace `ui/design/Motion.kt`'s clock read with an expect/actual seam."

    result = cross_repo_gate(body, root)

    assert result.passed is True
    assert result.referenced_paths == ("ui/design/Motion.kt",)
    assert result.missing_paths == ()


def test_ambiguous_suffix_still_counts_as_missing(_swole_root_shared: Path) -> None:
    root = _swole_root_shared
    body = "Move `data/repo/SettingsRepository.kt` into the shared module."

    result = cross_repo_gate(body, root)

    assert result.passed is True
    assert result.missing_paths == ("data/repo/SettingsRepository.kt",)
    assert "abstaining" in result.reason


def test_ambiguous_suffix_is_missing_on_the_function(_swole_root_shared: Path) -> None:
    root = _swole_root_shared

    assert (
        cross_repo_gate_module._path_exists_in_repo("data/repo/SettingsRepository.kt", root)
        is False
    )


def test_raw_string_suffix_never_crosses_segment_boundary(_swole_root: Path) -> None:
    root = _swole_root
    _planted_file(
        root / "server" / "src" / "swole" / "settings" / "coach.py",
        "# settings coach\n",
    )

    assert cross_repo_gate_module._path_exists_in_repo("ngs/coach.py", root) is False


def test_segment_boundary_match_helper_semantics() -> None:
    files = [
        "server/src/swole/schemas/coach.py",
        "swole/settings/coach.py",
        "src/real.py",
    ]
    match = cross_repo_gate_module._segment_boundary_suffix_match

    assert match("server/src/swole/schemas/coach.py", files) == (
        "server/src/swole/schemas/coach.py"
    )
    assert match("schemas/coach.py", files) == "server/src/swole/schemas/coach.py"
    assert match("settings/coach.py", files) == "swole/settings/coach.py"
    assert match("src/real.py", files) == "src/real.py"
    assert match("ngs/coach.py", files) is None
    assert match("coach.py", files) is None
    assert match("missing/only.py", files) is None


def test_repos_where_direct_resolution_succeeds_are_unchanged(
    _direct_hit_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _direct_hit_root

    call_count = 0
    real_repo_tracked_files = cross_repo_gate_module._repo_tracked_files

    def _counting_repo_tracked_files(
        repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
    ) -> list[str]:
        nonlocal call_count
        call_count += 1
        return real_repo_tracked_files(repo_root, toplevel_cache)

    monkeypatch.setattr(
        cross_repo_gate_module, "_repo_tracked_files", _counting_repo_tracked_files
    )

    assert cross_repo_gate_module._path_exists_in_repo("schemas/coach.py", root) is True
    assert call_count == 0


def test_listing_computed_once_per_gate_call(
    _swole_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _swole_root
    _planted_file(
        root
        / "swole"
        / "app"
        / "mobile"
        / "src"
        / "main"
        / "kotlin"
        / "dev"
        / "senki"
        / "swole"
        / "ui"
        / "design"
        / "Motion.kt",
        "// motion\n",
    )

    call_count = 0
    real_repo_tracked_files = cross_repo_gate_module._repo_tracked_files

    def _counting_repo_tracked_files(
        repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
    ) -> list[str]:
        nonlocal call_count
        call_count += 1
        return real_repo_tracked_files(repo_root, toplevel_cache)

    monkeypatch.setattr(
        cross_repo_gate_module, "_repo_tracked_files", _counting_repo_tracked_files
    )
    monkeypatch.setattr(
        cross_repo_gate_module, "_repo_is_toplevel", lambda root, cache=None: False
    )

    body = "Fix `schemas/coach.py` and review `ui/design/Motion.kt`."

    result = cross_repo_gate(body, root)

    assert result.passed is True
    assert result.missing_paths == ()
    assert call_count == 1


def test_toplevel_probe_once_per_gate_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "swole"
    _swole_layout(root)

    probe_calls: list[Path] = []

    def _counting_repo_is_toplevel(repo_root: Path, cache: dict[Path, bool] | None = None) -> bool:
        if cache is not None and repo_root in cache:
            return cache[repo_root]
        probe_calls.append(repo_root)
        if cache is not None:
            cache[repo_root] = False
        return False

    monkeypatch.setattr(cross_repo_gate_module, "_repo_is_toplevel", _counting_repo_is_toplevel)

    body = "Fix `schemas/coach.py` and review `ui/design/Motion.kt`."

    result = cross_repo_gate(body, root)

    assert result.passed is True
    assert probe_calls == [root]


def _record_listing_calls(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    real_repo_tracked_files = cross_repo_gate_module._repo_tracked_files

    def _recording_repo_tracked_files(
        repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
    ) -> list[str]:
        calls.append(repo_root)
        return real_repo_tracked_files(repo_root, toplevel_cache)

    monkeypatch.setattr(
        cross_repo_gate_module, "_repo_tracked_files", _recording_repo_tracked_files
    )
    return calls


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param("/schemas/coach.py", id="posix-absolute"),
        pytest.param(r"\schemas\coach.py", id="backslash-absolute"),
        pytest.param("../outside/coach.py", id="dotdot-escape"),
    ],
)
def test_uncontained_candidates_never_reach_the_suffix_fallback(
    candidate: str, _swole_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _swole_root
    listing_calls = _record_listing_calls(monkeypatch)
    cache: dict[Path, list[str]] = {}

    assert cross_repo_gate_module._path_exists_in_repo(candidate, root) is False
    assert cross_repo_gate_module._path_exists_in_repo(candidate, root, cache) is False

    assert listing_calls == []
    assert cache == {}


def test_contained_absolute_candidate_that_misses_directly_is_missing(
    _swole_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _swole_root
    listing_calls = _record_listing_calls(monkeypatch)
    absent_but_contained = (root / "schemas" / "coach.py").as_posix()

    assert cross_repo_gate_module._path_exists_in_repo(absent_but_contained, root) is False
    assert listing_calls == []


def test_contained_absolute_candidate_that_exists_still_resolves_directly(
    _swole_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _swole_root
    listing_calls = _record_listing_calls(monkeypatch)
    real_file = (root / "server" / "src" / "swole" / "schemas" / "coach.py").as_posix()

    assert cross_repo_gate_module._path_exists_in_repo(real_file, root) is True
    assert listing_calls == []
