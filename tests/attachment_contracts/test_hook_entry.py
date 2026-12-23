from __future__ import annotations

import io
import json
from pathlib import Path

from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.baseline import BASELINE_DIRNAME, generate
from charlie_work.attachment_contracts.excludes import load_excludes
from charlie_work.attachment_contracts.archetypes import scan_tree
from charlie_work.attachment_contracts.hook_entry import main
from charlie_work.attachment_contracts.outliers import saturate_all

_SMALL_CLASS_TEMPLATE = """
class {name}:
{methods}
"""

_BIG_CLASS_TEMPLATE = """
class Big:
{methods}
"""


def _big_class_source(count: int) -> str:
    methods = "\n".join(f"    def m{i}x(self): pass" for i in range(count))
    return _BIG_CLASS_TEMPLATE.format(methods=methods)


def _small_class_source(name: str, count: int) -> str:
    methods = "\n".join(f"    def s{i}x(self): pass" for i in range(count))
    return _SMALL_CLASS_TEMPLATE.format(name=name, methods=methods)


def _build_repo(root: Path, big_member_count: int = 25) -> None:
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "a.py").write_text(_small_class_source("A", 2), encoding="utf-8")
    (root / "src" / "pkg" / "b.py").write_text(_small_class_source("B", 3), encoding="utf-8")
    (root / "src" / "pkg" / "c.py").write_text(_small_class_source("C", 4), encoding="utf-8")
    (root / "src" / "pkg" / "big.py").write_text(
        _big_class_source(big_member_count), encoding="utf-8"
    )


def _freeze_baseline_at(root: Path, big_member_count: int) -> None:
    excludes = load_excludes(root)
    scan = scan_tree(root, excludes)
    kinds = sorted({p.kind for p in scan.points})
    verdicts = saturate_all(scan.points, kinds)
    document = generate(verdicts, generated_by="test", generated_at="t", floor=4)
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def _over_budget_repo(root: Path) -> Path:
    _build_repo(root, big_member_count=20)
    _freeze_baseline_at(root, big_member_count=20)
    (root / "src" / "pkg" / "big.py").write_text(_big_class_source(25), encoding="utf-8")
    return root / "src" / "pkg" / "big.py"


def _run(
    file_path: Path, root_env: dict[str, str] | None = None, tool_name: str = "Edit"
) -> tuple[int, str, str]:
    stdin = io.StringIO(
        json.dumps({"tool_name": tool_name, "tool_input": {"file_path": str(file_path)}})
    )
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = main(stdin=stdin, stdout=stdout, stderr=stderr, env=root_env or {})
    return code, stdout.getvalue(), stderr.getvalue()


def test_no_baseline_upward_is_fast_noop(tmp_path: Path) -> None:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    target = tmp_path / "src" / "pkg" / "target.py"
    target.write_text("def f(): pass\n", encoding="utf-8")

    code, out, err = _run(target)

    assert code == 0
    assert out == ""
    assert err == ""


def test_advisory_json_output_default_mode(tmp_path: Path) -> None:
    target = _over_budget_repo(tmp_path)

    code, out, err = _run(target)

    assert code == 0
    assert err == ""
    payload = json.loads(out)
    assert "additionalContext" in payload["hookSpecificOutput"]
    assert "Big" in payload["hookSpecificOutput"]["additionalContext"]

    log_path = tmp_path / ".var" / "attachment-contracts" / "advisories.jsonl"
    assert log_path.is_file()
    logged = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert any(entry["identity"] == "Big" for entry in logged)


def test_enforce_mode_interactive_exits_2(tmp_path: Path) -> None:
    target = _over_budget_repo(tmp_path)

    code, out, err = _run(target, root_env={"ATTACHMENT_CONTRACTS_MODE": "enforce"})

    assert code == 2
    assert out == ""
    assert "Big" in err


def test_unattended_never_blocks_even_in_enforce_mode(tmp_path: Path) -> None:
    target = _over_budget_repo(tmp_path)

    code, out, err = _run(
        target,
        root_env={"ATTACHMENT_CONTRACTS_MODE": "enforce", "CHARLIE_FLEET_WORKER": "1"},
    )

    assert code == 0
    assert err == ""
    payload = json.loads(out)
    assert "additionalContext" in payload["hookSpecificOutput"]


def test_unattended_via_claude_code_env_var(tmp_path: Path) -> None:
    target = _over_budget_repo(tmp_path)

    code, out, err = _run(
        target,
        root_env={"ATTACHMENT_CONTRACTS_MODE": "enforce", "CLAUDE_CODE_UNATTENDED": "1"},
    )

    assert code == 0
    assert err == ""


def test_g6_parse_failure_surfaces_as_advisory_finding(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=2)
    _freeze_baseline_at(tmp_path, big_member_count=2)
    broken = tmp_path / "src" / "pkg" / "broken.py"
    broken.write_text("def broken(:\n    pass\n", encoding="utf-8")

    code, out, err = _run(broken)

    assert code == 0
    payload = json.loads(out)
    assert "G6" in payload["hookSpecificOutput"]["additionalContext"]


def test_clean_file_produces_no_output(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=2)
    _freeze_baseline_at(tmp_path, big_member_count=2)

    code, out, err = _run(tmp_path / "src" / "pkg" / "a.py")

    assert code == 0
    assert out == ""
    assert err == ""


def _run_payload(payload: dict, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    stdin = io.StringIO(json.dumps(payload))
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = main(stdin=stdin, stdout=stdout, stderr=stderr, env=env or {})
    return code, stdout.getvalue(), stderr.getvalue()


def test_write_evaluates_proposed_content_not_stale_disk(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline_at(tmp_path, big_member_count=20)
    target = tmp_path / "src" / "pkg" / "big.py"
    assert target.read_text(encoding="utf-8") == _big_class_source(20)

    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(target), "content": _big_class_source(30)},
    }
    code, out, err = _run_payload(payload)

    assert code == 0
    assert err == ""
    payload_out = json.loads(out)
    assert "Big" in payload_out["hookSpecificOutput"]["additionalContext"]
    assert target.read_text(encoding="utf-8") == _big_class_source(20)


def test_edit_old_new_string_evaluates_proposed_content(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline_at(tmp_path, big_member_count=20)
    target = tmp_path / "src" / "pkg" / "big.py"
    on_disk = target.read_text(encoding="utf-8")
    extra_methods = "\n".join(f"    def n{i}x(self): pass" for i in range(10))
    new_text = on_disk + extra_methods + "\n"

    payload = {
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(target),
            "old_string": on_disk,
            "new_string": new_text,
        },
    }
    code, out, err = _run_payload(payload)

    assert code == 0
    payload_out = json.loads(out)
    assert "Big" in payload_out["hookSpecificOutput"]["additionalContext"]
    assert target.read_text(encoding="utf-8") == on_disk


def test_edit_with_unmatched_old_string_falls_back_to_on_disk(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=2)
    _freeze_baseline_at(tmp_path, big_member_count=2)
    target = tmp_path / "src" / "pkg" / "a.py"

    payload = {
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(target),
            "old_string": "this text is not in the file",
            "new_string": "replacement",
        },
    }
    code, out, err = _run_payload(payload)

    assert code == 0
    assert out == ""
    assert err == ""


def test_multiedit_evaluates_sequential_proposed_edits(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline_at(tmp_path, big_member_count=20)
    target = tmp_path / "src" / "pkg" / "big.py"
    on_disk = target.read_text(encoding="utf-8")

    payload = {
        "tool_name": "MultiEdit",
        "tool_input": {
            "file_path": str(target),
            "edits": [
                {
                    "old_string": on_disk,
                    "new_string": on_disk + "    def extra1x(self): pass\n",
                },
                {
                    "old_string": "    def extra1x(self): pass\n",
                    "new_string": "\n".join(f"    def extra{i}x(self): pass" for i in range(1, 11))
                    + "\n",
                },
            ],
        },
    }
    code, out, err = _run_payload(payload)

    assert code == 0
    payload_out = json.loads(out)
    assert "Big" in payload_out["hookSpecificOutput"]["additionalContext"]


def test_unforeseen_scan_error_fails_open(tmp_path: Path, monkeypatch) -> None:
    _build_repo(tmp_path, big_member_count=2)
    _freeze_baseline_at(tmp_path, big_member_count=2)
    target = tmp_path / "src" / "pkg" / "a.py"

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected scan failure")

    monkeypatch.setattr("charlie_work.attachment_contracts.hook_entry.check_file", _boom)

    code, out, err = _run(target)

    assert code == 0
    assert out == ""
    assert err == ""
