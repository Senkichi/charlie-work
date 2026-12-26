from __future__ import annotations

from pathlib import Path

import pytest

import _event_kind_scan
from _event_kind_scan import (
    ALL_EMIT_LIKE_NAMES,
    MARKER_PREFIX,
    SWEEP_APPEND_RECEIVER,
    _PRESENCE_TOKENS,
    _scan_emit_sites,
    _scan_emit_sites_in_tree,
    needs_emit_walk,
)


def _fixture_root_containing(tmp_path: Path, rel_path: str, body: str) -> Path:
    root = tmp_path / "src"
    parent = rel_path.rpartition("/")[0]
    if parent:
        package = root / parent
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    else:
        root.mkdir()
    (root / rel_path).write_text(body, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("rel_path", "body", "expected_func"),
    [
        (
            "file.py",
            'def go(path, payload):\n    log_event(path, "fixture_unconsumed_kind", payload)\n',
            "log_event",
        ),
        (
            "file.py",
            'def go(path, payload):\n    log_event (path, "fixture_unconsumed_kind", payload)\n',
            "log_event",
        ),
        (
            "file.py",
            'def go(path):\n    append_event(path, "fixture_unconsumed_kind", {})\n',
            "append_event",
        ),
        (
            "file.py",
            'def go():\n    _record_event({}, "fixture_unconsumed_kind")\n',
            "_record_event",
        ),
        (
            "file.py",
            'def go():\n    record_event({}, "fixture_unconsumed_kind")\n',
            "record_event",
        ),
        (
            "file.py",
            'def go(pr, a, b, c):\n    _route_to_rework(pr, a, b, c, "fixture_unconsumed_kind")\n',
            "_route_to_rework",
        ),
        (
            "file.py",
            'def flush():\n    sweep_events.append(("fixture_unconsumed_kind", {}))\n',
            "sweep_events.append",
        ),
        (
            "dead_worker_sweep/decide_fixture.py",
            'def decide():\n    return emit("fixture_unconsumed_kind", {})\n',
            "emit",
        ),
        (
            "dead_worker_sweep/decide_fixture.py",
            'def decide():\n    return StateTxn(event_kind="fixture_unconsumed_kind")\n',
            "event_kind",
        ),
        (
            "dead_worker_sweep/decide_fixture.py",
            'def decide():\n    return GuardedUpdate(event=("fixture_unconsumed_kind", {}))\n',
            "event_kind",
        ),
    ],
    ids=[
        "flagged_call",
        "flagged_call_name_paren_gap",
        "append_event",
        "record_event_underscored",
        "record_event_bare",
        "route_to_rework",
        "sweep_events_receiver",
        "decide_emit_call",
        "decide_event_kind_keyword",
        "decide_event_tuple_keyword",
    ],
)
def test_every_flagged_emit_form_reaches_the_presence_prefilter(
    tmp_path: Path, rel_path: str, body: str, expected_func: str
) -> None:
    root = _fixture_root_containing(tmp_path, rel_path, body)
    sites = [s for s in _scan_emit_sites(root) if s.func_name == expected_func]
    assert sites, f"{expected_func} form not reached by the walk (file: {rel_path})"
    assert len(sites) == 1, f"unexpected extra sites: {[(s.path, s.lineno) for s in sites]}"
    assert "fixture_unconsumed_kind" in sites[0].kind_source


_TOKEN_FREE_BODY = "def plain():\n    return 1\n"


def test_needs_emit_walk_is_false_for_non_decide_file_without_any_presence_token() -> None:
    assert needs_emit_walk("file.py", _TOKEN_FREE_BODY) is False


@pytest.mark.parametrize("token", sorted(_PRESENCE_TOKENS), ids=lambda t: repr(t))
def test_every_presence_token_alone_satisfies_needs_emit_walk(token: str) -> None:
    assert token
    assert needs_emit_walk("file.py", token + "\n") is True


def test_presence_tokens_come_from_the_scanners_own_flag_tables() -> None:
    assert _PRESENCE_TOKENS >= ALL_EMIT_LIKE_NAMES
    assert {SWEEP_APPEND_RECEIVER, MARKER_PREFIX} <= _PRESENCE_TOKENS


def test_needs_emit_walk_is_true_for_marker_file_and_decide_module() -> None:
    marker_text = f"{MARKER_PREFIX} audit-only - review telemetry only\n"
    assert needs_emit_walk("file.py", marker_text) is True
    assert needs_emit_walk("dead_worker_sweep/decide_flagged.py", _TOKEN_FREE_BODY) is True


def test_scan_emit_sites_skips_the_walk_on_non_matching_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fixture_root_containing(
        tmp_path,
        "flagged.py",
        'def go(path, payload):\n    append_event(path, "fixture_unconsumed_kind", payload)\n',
    )
    (root / "plain.py").write_text(_TOKEN_FREE_BODY, encoding="utf-8")
    (root / "marked.py").write_text(
        f"{MARKER_PREFIX} audit-only - review telemetry only\n", encoding="utf-8"
    )

    walked: list[str] = []
    original = _scan_emit_sites_in_tree

    def recording_walk(tree, rel_path: str):
        walked.append(rel_path)
        return original(tree, rel_path)

    monkeypatch.setattr(_event_kind_scan, "_scan_emit_sites_in_tree", recording_walk)

    sites = _scan_emit_sites(root)

    assert walked == ["flagged.py", "marked.py"], (
        f"the walk ran on files the prefilter should skip: {walked}"
    )
    assert [s.func_name for s in sites] == ["append_event"]
