from __future__ import annotations

import locale
from pathlib import Path

import pytest
import yaml

CI_YML = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def test_ci_yml_sets_utf8_env_block() -> None:
    assert CI_YML.exists(), f"ci.yml not found at {CI_YML}"
    workflow = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))

    env = workflow.get("env")
    assert env is not None, (
        "ci.yml has no top-level 'env:' block -- PYTHONUTF8/PYTHONIOENCODING "
        "are not set for CI jobs (issue #1071)"
    )
    assert env.get("PYTHONUTF8") == "1", (
        f"ci.yml env.PYTHONUTF8 is {env.get('PYTHONUTF8')!r}, expected '1'"
    )
    assert env.get("PYTHONIOENCODING") == "utf-8:surrogateescape", (
        f"ci.yml env.PYTHONIOENCODING is {env.get('PYTHONIOENCODING')!r}, "
        "expected 'utf-8:surrogateescape' -- a bare 'utf-8' is actively harmful "
        "(see fleet-pass.ps1:53-60)"
    )


@pytest.mark.parametrize(
    "text",
    [
        "em-dash: \u2014 and en-dash: \u2013",
        "CJK: \u4e2d\u6587\u6d4b\u8bd5",
        "mixed: caf\u00e9 \u2014 \u4e2d\u6587 \u00fc\u00f1",
    ],
    ids=["em-dash", "cjk", "mixed"],
)
def test_default_open_round_trips_non_ascii(text: str, tmp_path: Path) -> None:
    preferred = locale.getpreferredencoding(False)
    assert preferred.lower() in ("utf-8", "utf8"), (
        f"locale.getpreferredencoding is {preferred!r}, expected utf-8 -- "
        "PYTHONUTF8 is not active in this process"
    )

    path = tmp_path / "non_ascii.txt"
    with open(path, "w") as f:
        f.write(text)
    with open(path, "r") as f:
        round_tripped = f.read()

    assert round_tripped == text, (
        f"non-ASCII round-trip failed: wrote {text!r}, read {round_tripped!r}"
    )
