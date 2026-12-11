"""Cross-repo gate: same-repo segment-boundary suffix fallback (issue #1757).

``_path_exists_in_repo`` used to check only the literal repo-root-relative
resolution of a candidate path. Issue bodies routinely cite paths in a
natural, module-relative form -- the way a developer discusses "the schema
module" or "the design system" -- rather than a full repo-root-relative
form. In a monorepo with nested project roots -- exactly swole's layout,
Python under ``server/src/swole/...`` and Kotlin under
``swole/app/<module>/src/main/kotlin/dev/senki/swole/...`` -- this made the
gate report a genuinely-existing file as "missing" and escalate a same-repo
issue as ``cross_repo_target`` (swole #92, #94, #213, #218).

The fix: when the direct repo-root-anchored resolution misses,
``_path_exists_in_repo`` segment-boundary suffix-matches the dispatching
repo's own tracked-file listing (:func:`_segment_boundary_suffix_match`,
the shared helper the sibling-ownership arm and this fix reuse) --
exactly one real file whose path ends with the candidate on a
path-segment boundary resolves it. An ambiguous suffix (2+ real files
share the candidate -- plausible once a real ``shared/`` module exists
alongside ``swole/app/mobile/``) must not silently pick one, so it
degrades to "missing" -- the conservative default the sibling arm and
the shorthand classifier already use. The listing is computed at most
once per :func:`cross_repo_gate` call (per-call ``file_listings``
memoization, mirroring the sibling search's own review-finding-1 cache).

Fixture bodies under ``tests/fixtures/cross_repo_gate_swole/`` are the
verbatim bodies of real swole issues, shared with
``test_cross_repo_gate_swole_regression.py``; the layout helper plants
the real nested monorepo shape those citations refer to.
"""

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
    """Plant a minimal swole-monorepo-shaped tree under ``root``.

    Nested project roots exactly as in the live repo: Python under
    ``server/src/swole/...``, Kotlin under
    ``swole/app/mobile/src/main/kotlin/dev/senki/swole/...``. Neither
    ``schemas/coach.py`` nor any of the other module-relative paths the
    issues cite exists at repo root. ``with_shared_settings`` adds a
    second real ``.../data/repo/SettingsRepository.kt`` under a
    ``shared/`` module -- the "plausible once a real ``shared/`` module
    exists alongside ``mobile/``" ambiguity the issue warns suffix
    matching must not silently resolve.
    """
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
    """Plant the base swole layout as test arrange (issue #3405).

    The ~19-mkdir/write ``_swole_layout`` plant is acquisition, not the
    property under test, so it is charged to ``setup``: the test ledger's
    slow-test alert reads the ``call`` phase only, and a host filesystem
    stall landing mid-plant (the GitHub-runner bursty-write stalls behind
    issue #3405's 57x flag) is then measured where acquisition belongs
    instead of against the gate calls the tests actually exercise. The
    test bodies keep the real ``cross_repo_gate``/``_path_exists_in_repo``
    calls and every assertion verbatim; extra per-scenario plants stay in
    ``call``, the same charge split #3327 took.
    """
    root = tmp_path / "swole"
    _swole_layout(root)
    return root


@pytest.fixture
def _swole_root_shared(tmp_path: Path) -> Path:
    """``_swole_root`` with the ambiguous ``shared/``-module file planted."""
    root = tmp_path / "swole"
    _swole_layout(root, with_shared_settings=True)
    return root


@pytest.fixture
def _direct_hit_root(tmp_path: Path) -> Path:
    """A ``swole`` root where ``schemas/coach.py`` exists at the cited path."""
    root = tmp_path / "swole"
    _planted_file(root / "schemas" / "coach.py", "# direct\n")
    return root


def test_real_swole_issue_92_module_relative_citations_resolve(
    _swole_root: Path,
) -> None:
    """Acceptance criterion: ``cross_repo_gate`` against #92's real body
    and a faithful swole-root fixture stops counting ``schemas/coach.py``
    as missing once the suffix-match fallback is in place -- the gate
    passes on the "at least one referenced path exists in the target
    repo" branch, with ``schemas/coach.py`` (real file:
    ``server/src/swole/schemas/coach.py``) and ``coach/config.yaml``
    (real file: ``server/src/swole/coach/config.yaml``) both resolved
    through the suffix fallback.

    ``docs/uat/feedback-2026-08-26.md`` stays missing here on purpose:
    per the maintainer's correction on this issue, that file exists in
    the diff of open sibling PR #91 only, absent from the checked-out
    default-branch tree -- a fourth citation shape neither the fallback
    nor any other gate arm addresses (PR #91's merge is #94's actual
    resolution path). The gate still passes: one existing survivor is
    pass evidence regardless of what else is missing.
    """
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
    """Function-level single match: a module-relative citation resolves
    against exactly one real nested file, on a path-segment boundary."""
    root = _swole_root

    assert cross_repo_gate_module._path_exists_in_repo("schemas/coach.py", root) is True
    assert cross_repo_gate_module._path_exists_in_repo("coach/config.yaml", root) is True


def test_kmp_module_relative_citation_resolves(_swole_root: Path) -> None:
    """The KMP shape from #213/#218: a citation missing only the
    ``swole/app/<module>/`` prefix (e.g. ``ui/design/Motion.kt`` for the
    real ``swole/app/mobile/src/main/kotlin/dev/senki/swole/ui/design/Motion.kt``)
    resolves through the same fallback, fixing the Python-nested-module
    and KMP-module cases with one shared rule and no per-repo
    configuration."""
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
    """Acceptance criterion: a candidate whose suffix matches more than
    one real file is still treated as unresolved (missing), not silently
    accepted. Once a real ``shared/`` module exists alongside ``mobile/``,
    both carry ``.../data/repo/SettingsRepository.kt``; the cited
    ``data/repo/SettingsRepository.kt`` is ambiguous, so the fallback
    returns nothing and the gate abstains with the candidate still
    counted in ``missing_paths``."""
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
    """The issue's own example: ``"ngs/coach.py"`` is a raw string suffix of
    ``".../settings/coach.py"`` but must not match it -- a suffix match
    has to start at a path-segment boundary, so the candidate stays
    missing."""
    root = _swole_root
    _planted_file(
        root / "server" / "src" / "swole" / "settings" / "coach.py",
        "# settings coach\n",
    )

    assert cross_repo_gate_module._path_exists_in_repo("ngs/coach.py", root) is False


def test_segment_boundary_match_helper_semantics() -> None:
    """Pin :func:`_segment_boundary_suffix_match`'s own contract:
    exact-path equality wins, a segment-boundary suffix resolves to the
    single matching file, a raw non-boundary suffix fails, and an
    ambiguous leaf name (2+ files share the candidate) resolves to
    nothing rather than guessing."""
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
    """Acceptance criterion: repos where the direct repo-root resolution
    already succeeds see no behavior change -- the listing is never even
    computed, so no suffix search can overturn a direct verdict."""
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
    """The issue's "cache the full file listing ... to keep this cheap":
    the dispatching root's listing is computed at most once per
    :func:`cross_repo_gate` call -- lazily on the first direct miss, then
    shared across every survivor checked against the same root within the
    call, the same per-call memoization the sibling search uses for its
    roots (review finding 1: an uncached listing per candidate was the
    37-second-per-call liveness hazard)."""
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
    # The listing is what this test pins, not the toplevel probe behind it:
    # stubbing _repo_is_toplevel keeps the run on _all_repo_files' walk of
    # the planted tree, so the measured cost stays independent of the
    # host's git-subprocess spawn time (the ledger regression of #3373).
    monkeypatch.setattr(
        cross_repo_gate_module, "_repo_is_toplevel", lambda root, cache=None: False
    )

    # Two candidates, both requiring the suffix fallback against the SAME
    # dispatching root within one gate call.
    body = "Fix `schemas/coach.py` and review `ui/design/Motion.kt`."

    result = cross_repo_gate(body, root)

    assert result.passed is True
    assert result.missing_paths == ()
    assert call_count == 1


def test_toplevel_probe_once_per_gate_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #3373: the ``_repo_is_toplevel`` verdict is a property of the
    root, not of the candidate, so one :func:`cross_repo_gate` call probes
    each root at most once -- the same per-call memoization the tracked-file
    listings already get. Before the cache, a two-candidate call on a
    non-repo root spawned three identical ``git rev-parse
    --show-toplevel`` probes (one per ``_is_gitignored`` check plus one
    inside ``_repo_tracked_files``); the probe is a subprocess spawn, so
    the whole call's cost scaled with the host's per-spawn time."""
    root = tmp_path / "swole"
    _swole_layout(root)

    probe_calls: list[Path] = []

    # Honors the cache contract like the real probe: a hit serves from the
    # caller's dict, a miss counts once and populates it -- so the count
    # measures actual probe executions, not function invocations.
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
    """Wrap ``_repo_tracked_files`` and return the list it appends each
    ``repo_root`` to -- an empty list afterwards proves no listing was ever
    computed."""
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
    """Containment gates the suffix fallback: a candidate that does not
    resolve inside ``root`` is "not in this repo" even though ``root``
    really does hold ``server/src/swole/schemas/coach.py``.

    ``_segment_boundary_suffix_match`` strips leading separators, so without
    the gate ``/schemas/coach.py`` (an absolute path OUTSIDE the repo) is
    re-read as the module-relative ``schemas/coach.py`` and resolves to the
    nested in-repo file -- which would also hide a genuinely foreign
    absolute path from ``_is_confirmed_foreign_absolute_path`` (the
    founding #1010/#953 protection). The ``..``-escaping candidate must not
    even trigger the listing, shared cache included."""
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
    """The suffix fallback is for module-relative citations only: an
    absolute candidate that IS contained in ``root`` but absent on disk is
    anchored, so it is "missing" -- it never reaches the tracked-file
    listing, even when ``root`` holds a same-named file elsewhere."""
    root = _swole_root
    listing_calls = _record_listing_calls(monkeypatch)
    absent_but_contained = (root / "schemas" / "coach.py").as_posix()

    assert cross_repo_gate_module._path_exists_in_repo(absent_but_contained, root) is False
    assert listing_calls == []


def test_contained_absolute_candidate_that_exists_still_resolves_directly(
    _swole_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for the two tests above: the guards must not break the
    direct arm -- an absolute candidate that is contained AND exists is
    still found, without computing a listing."""
    root = _swole_root
    listing_calls = _record_listing_calls(monkeypatch)
    real_file = (root / "server" / "src" / "swole" / "schemas" / "coach.py").as_posix()

    assert cross_repo_gate_module._path_exists_in_repo(real_file, root) is True
    assert listing_calls == []
