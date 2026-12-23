from __future__ import annotations

import argparse

import pytest

from charlie_work import cli as cli_module
from charlie_work.config import OrchestratorConfig
from charlie_work.mojibake_gate import (
    MojibakeFinding,
    find_mojibake_in_diff,
    is_mojibake,
    recover_mojibake,
)
from charlie_work.subprocess_runner import RunResult

_EM_DASH = "\u2014"
_MOJIBAKE_EM_DASH = _EM_DASH.encode("utf-8").decode("cp1252")


def test_em_dash_mojibake_from_issue_1057_is_detected() -> None:
    assert is_mojibake(_MOJIBAKE_EM_DASH) is True
    recovered = recover_mojibake(_MOJIBAKE_EM_DASH)
    assert recovered == _EM_DASH


def test_em_dash_mojibake_byte_sequence_matches_issue() -> None:
    assert _MOJIBAKE_EM_DASH.encode("utf-8") == b"\xc3\xa2\xe2\x82\xac\xe2\x80\x9d"


def test_pure_ascii_is_not_mojibake() -> None:
    assert is_mojibake("def foo(): return 42") is False
    assert is_mojibake("") is False
    assert recover_mojibake("def foo(): return 42") is None


def test_legitimate_latin1_accented_character_is_not_mojibake() -> None:
    assert is_mojibake("caf\u00e9") is False
    assert recover_mojibake("caf\u00e9") is None


def test_legitimate_em_dash_is_not_mojibake() -> None:
    assert is_mojibake(_EM_DASH) is False


def test_mojibake_inside_a_comment_line_is_detected() -> None:
    line = "# some text " + _MOJIBAKE_EM_DASH + " more text"
    assert is_mojibake(line) is True
    recovered = recover_mojibake(line)
    assert recovered == "# some text " + _EM_DASH + " more text"


def test_mojibake_mixed_with_emoji_is_detected() -> None:
    line = "# comment " + _MOJIBAKE_EM_DASH + " with emoji \U0001f600"
    assert is_mojibake(line) is True


def test_multiple_mojibake_sequences_in_one_line() -> None:
    line = "# a " + _MOJIBAKE_EM_DASH + " b " + _MOJIBAKE_EM_DASH + " c"
    assert is_mojibake(line) is True
    recovered = recover_mojibake(line)
    assert recovered == "# a " + _EM_DASH + " b " + _EM_DASH + " c"


def test_other_common_mojibake_sequences_are_detected() -> None:
    en_dash = "\u2013"
    mojibake_en_dash = en_dash.encode("utf-8").decode("cp1252")
    assert is_mojibake(mojibake_en_dash) is True
    assert recover_mojibake(mojibake_en_dash) == en_dash

    ldquo = "\u201c"
    mojibake_ldquo = ldquo.encode("utf-8").decode("cp1252")
    assert is_mojibake(mojibake_ldquo) is True
    assert recover_mojibake(mojibake_ldquo) == ldquo

    eacute = "\u00e9"
    mojibake_eacute = eacute.encode("utf-8").decode("cp1252")
    assert is_mojibake(mojibake_eacute) is True
    assert recover_mojibake(mojibake_eacute) == eacute


def test_mojibake_finding_is_a_frozen_dataclass() -> None:
    finding = MojibakeFinding(path="src/file.py", line_number=42, content="bad", recovered="good")
    with pytest.raises(AttributeError):
        finding.path = "other"  # type: ignore[misc]


def _make_diff(path: str, added_lines: list[str], context: str = "context line") -> str:
    lines = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        "@@ -1,3 +1,{} @@".format(2 + len(added_lines)),
        f" {context}",
    ]
    for added in added_lines:
        lines.append(f"+{added}")
    lines.append(f" {context}")
    return "\n".join(lines) + "\n"


def test_diff_with_mojibake_in_added_lines_is_flagged() -> None:
    diff = _make_diff("src/example.py", ["# comment " + _MOJIBAKE_EM_DASH + " here"])
    findings = find_mojibake_in_diff(diff)
    assert len(findings) == 1
    f = findings[0]
    assert f.path == "src/example.py"
    assert f.line_number == 2
    assert _EM_DASH in f.recovered


def test_diff_with_multiple_mojibake_lines() -> None:
    diff = _make_diff(
        "src/example.py",
        [
            "# line1 " + _MOJIBAKE_EM_DASH + " text",
            "# line2 " + _MOJIBAKE_EM_DASH + " text",
        ],
    )
    findings = find_mojibake_in_diff(diff)
    assert len(findings) == 2
    assert {f.line_number for f in findings} == {2, 3}


def test_clean_diff_has_no_findings() -> None:
    diff = _make_diff("src/example.py", ["# clean comment with em-dash " + _EM_DASH])
    findings = find_mojibake_in_diff(diff)
    assert findings == []


def test_context_and_removed_lines_are_not_scanned() -> None:
    diff = (
        "diff --git a/f.py b/f.py\n"
        "--- a/f.py\n"
        "+++ b/f.py\n"
        "@@ -1,3 +1,3 @@\n"
        " # context " + _MOJIBAKE_EM_DASH + " here\n"
        "-" + "# removed " + _MOJIBAKE_EM_DASH + " here\n"
        "+# clean added line\n"
    )
    findings = find_mojibake_in_diff(diff)
    assert findings == []


def test_multiple_files_in_diff() -> None:
    diff = (
        "diff --git a/file1.py b/file1.py\n"
        "--- a/file1.py\n"
        "+++ b/file1.py\n"
        "@@ -1,1 +1,2 @@\n"
        " # ctx\n"
        "+# file1 " + _MOJIBAKE_EM_DASH + " bad\n"
        "diff --git a/file2.py b/file2.py\n"
        "--- a/file2.py\n"
        "+++ b/file2.py\n"
        "@@ -1,1 +1,2 @@\n"
        " # ctx\n"
        "+# file2 " + _MOJIBAKE_EM_DASH + " bad\n"
    )
    findings = find_mojibake_in_diff(diff)
    assert len(findings) == 2
    assert {f.path for f in findings} == {"file1.py", "file2.py"}


def test_empty_diff_has_no_findings() -> None:
    assert find_mojibake_in_diff("") == []


def test_deleted_file_is_not_scanned() -> None:
    diff = (
        "diff --git a/gone.py b/gone.py\n"
        "--- a/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-" + "# removed " + _MOJIBAKE_EM_DASH + " here\n"
    )
    findings = find_mojibake_in_diff(diff)
    assert findings == []


def test_added_line_starting_with_plus_plus_is_scanned() -> None:
    diff = (
        "diff --git a/f.py b/f.py\n"
        "--- a/f.py\n"
        "+++ b/f.py\n"
        "@@ -1,2 +1,3 @@\n"
        " # ctx\n"
        "+++#bad " + _MOJIBAKE_EM_DASH + " here\n"
        " # ctx\n"
    )
    findings = find_mojibake_in_diff(diff)
    assert len(findings) == 1
    f = findings[0]
    assert f.path == "f.py"
    assert f.line_number == 2
    assert f.content == "++#bad " + _MOJIBAKE_EM_DASH + " here"
    assert f.recovered == "++#bad " + _EM_DASH + " here"


def test_added_line_starting_with_plus_plus_keeps_line_counter_in_sync() -> None:
    diff = (
        "diff --git a/f.py b/f.py\n"
        "--- a/f.py\n"
        "+++ b/f.py\n"
        "@@ -1,2 +1,4 @@\n"
        " # ctx\n"
        "+++#clean line starting with ++\n"
        "+#bad " + _MOJIBAKE_EM_DASH + " here\n"
        " # ctx\n"
    )
    findings = find_mojibake_in_diff(diff)
    assert len(findings) == 1
    f = findings[0]
    assert f.path == "f.py"
    assert f.line_number == 3


def _cli_args(base: str = "origin/main") -> argparse.Namespace:
    return argparse.Namespace(repo=None, config=None, fleet_dir=None, dry_run=False, base=base)


def _mock_git_diff(stdout: str, ok: bool = True) -> RunResult:
    if ok:
        return RunResult(returncode=0, stdout=stdout, stderr="", error=None)
    return RunResult(returncode=1, stdout="", stderr="boom", error="git diff failed")


def test_cli_mojibake_check_fails_on_corrupted_diff(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    diff_output = _make_diff("src/example.py", ["# bad " + _MOJIBAKE_EM_DASH + " line"])
    monkeypatch.setattr(
        cli_module,
        "run_captured",
        lambda *a, **k: _mock_git_diff(diff_output),
    )

    result = cli_module.run_mojibake_check_command(_cli_args())

    assert result.ok is False
    assert len(result.data["findings"]) == 1
    assert result.data["findings"][0]["path"] == "src/example.py"
    assert "mojibake-check" in result.message


def test_cli_mojibake_check_passes_on_clean_diff(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    diff_output = _make_diff("src/example.py", ["# clean line with " + _EM_DASH + " dash"])
    monkeypatch.setattr(
        cli_module,
        "run_captured",
        lambda *a, **k: _mock_git_diff(diff_output),
    )

    result = cli_module.run_mojibake_check_command(_cli_args())

    assert result.ok is True
    assert result.data["findings"] == []
    assert "clean" in result.message


def test_cli_mojibake_check_reports_git_failure(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(
        cli_module,
        "run_captured",
        lambda *a, **k: _mock_git_diff("", ok=False),
    )

    result = cli_module.run_mojibake_check_command(_cli_args("bad-ref"))

    assert result.ok is False
    assert "could not run git diff" in result.message
    assert result.data["base"] == "bad-ref"


def test_cli_mojibake_check_passes_base_to_git_diff(monkeypatch, tmp_path) -> None:
    captured_args: list[list[str]] = []

    def fake_run_captured(command, **kwargs):
        captured_args.append(command)
        return _mock_git_diff("")

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "run_captured", fake_run_captured)

    cli_module.run_mojibake_check_command(_cli_args("abc123"))

    assert len(captured_args) == 1
    assert captured_args[0] == ["git", "diff", "abc123..HEAD"]


def test_cli_mojibake_check_uses_two_dot_not_three_dot(monkeypatch, tmp_path) -> None:
    captured_args: list[list[str]] = []

    def fake_run_captured(command, **kwargs):
        captured_args.append(command)
        return _mock_git_diff("")

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "run_captured", fake_run_captured)

    cli_module.run_mojibake_check_command(_cli_args("b4d1bf3c37424ff943f9032020157067e1d28f69"))

    cmd = captured_args[0]
    assert cmd == [
        "git",
        "diff",
        "b4d1bf3c37424ff943f9032020157067e1d28f69..HEAD",
    ]
    ref_spec = cmd[2]
    assert "..." not in ref_spec, (
        f"three-dot diff would fail in shallow clones (CI exit 128); got {ref_spec!r}"
    )
