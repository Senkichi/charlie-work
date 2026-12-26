from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from charlie_work import merge_preflight_hook as hook


def test_parse_heredoc_body_with_merge_prose_is_not_an_invocation() -> None:
    command = "gh issue create --body-file - <<'EOF'\nThis report describes\ngh pr merge 123\nbehavior.\nEOF"
    assert hook._parse_gh_merge_targets(command) == []


def test_parse_heredoc_body_unquoted_delimiter_is_not_an_invocation() -> None:
    command = "gh issue create --body-file - <<EOF\ngh pr merge 123\nEOF"
    assert hook._parse_gh_merge_targets(command) == []


def test_parse_heredoc_strip_dash_preserves_real_merge_after_body() -> None:
    command = (
        "gh issue create --body-file - <<'EOF'\ngh pr merge 999\nEOF\ngh pr merge 42 --squash"
    )
    targets = hook._parse_gh_merge_targets(command)
    assert len(targets) == 1
    assert targets[0]["pr"] == 42


def test_parse_heredoc_with_command_continuation_on_same_line() -> None:
    command = "cat <<'EOF'\nbody\ngh pr merge 999\nEOF\ngh pr merge 42 --squash"
    targets = hook._parse_gh_merge_targets(command)
    assert len(targets) == 1
    assert targets[0]["pr"] == 42


def test_parse_heredoc_inside_double_quotes_not_stripped() -> None:
    command = 'echo "a << b gh pr merge 123"'
    assert hook._parse_gh_merge_targets(command) == []


def test_parse_unclosed_heredoc_left_intact_fail_closed() -> None:
    command = "cat <<EOF\ngh pr merge 123"
    targets = hook._parse_gh_merge_targets(command)
    assert len(targets) == 1
    assert targets[0]["pr"] == 123


def test_parse_heredoc_strip_dash_delimiter() -> None:
    command = "cat <<-EOF\n\tbody\ngh pr merge 999\n\tEOF\ngh pr merge 7"
    targets = hook._parse_gh_merge_targets(command)
    assert len(targets) == 1
    assert targets[0]["pr"] == 7


def test_decide_bash_heredoc_body_does_not_deny_issue_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(hook, "_load_fleet_roots", lambda: {"o/repo": root})
    calls: list[Any] = []
    monkeypatch.setattr(
        hook,
        "_run_merge_check",
        lambda repo_root, pr: calls.append((repo_root, pr)) or (True, "ok"),
    )
    command = (
        "gh issue create --body-file - <<'EOF'\n"
        "This report describes gh pr merge 123 behavior.\n"
        "EOF"
    )
    reason = hook._decide("Bash", {"command": command}, root)
    assert reason is None
    assert calls == []
