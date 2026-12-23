from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work import cli


def test_run_doctor_command_reports_structured_finding_on_unparseable_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    (tmp_path / "orchestrator.config.yaml").write_text(
        "labels:\n  ready: automated-ready\n  totally_unknown_key: true\n",
        encoding="utf-8",
    )

    args = cli.build_parser().parse_args(["--fleet-dir", str(tmp_path), "doctor"])
    result = cli.run_doctor_command(args)

    assert result.ok is False, "an unparseable config must fail the command, not crash it"
    assert "1 finding" in result.message
    checks = result.data["checks"]
    assert len(checks) == 1, f"expected exactly one synthetic finding, got: {checks!r}"
    check = checks[0]
    assert check["name"] == "config file"
    assert check["ok"] is False
    assert check["severity"] == "error", "a config parse failure must be blocking, not a warning"
    assert "totally_unknown_key" in check["detail"]
    assert "labels" in check["detail"]
