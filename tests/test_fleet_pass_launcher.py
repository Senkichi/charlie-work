from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

_SUPERVISE_INVOCATION = re.compile(r"\bfleet\s+supervise\b")

_CONSOLE_SCRIPT_CALL = re.compile(r"(?<![\w./\\-])charlie(?:-work)?\s+fleet\s+supervise\b")

_MODULE_CALL = re.compile(r"python\s+-m\s+charlie_work\s+fleet\s+supervise\b")


def _launcher_scripts() -> list[Path]:
    if not SCRIPTS_DIR.is_dir():
        return []
    return [
        path
        for path in sorted(SCRIPTS_DIR.glob("*.ps1"))
        if _SUPERVISE_INVOCATION.search(_command_lines(path))
    ]


def _command_lines(path: Path) -> str:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_at_least_one_launcher_is_discovered() -> None:
    assert _launcher_scripts(), (
        "no scripts/*.ps1 invoking `fleet supervise` was found; if the launcher "
        "moved, update this module rather than leaving the guards inert"
    )


@pytest.mark.parametrize("script", _launcher_scripts(), ids=lambda p: p.name)
def test_launcher_does_not_use_console_script(script: Path) -> None:
    offending = [
        line for line in _command_lines(script).splitlines() if _CONSOLE_SCRIPT_CALL.search(line)
    ]
    assert not offending, (
        f"{script.name} launches the supervisor through a console script:\n"
        + "\n".join(f"    {line.strip()}" for line in offending)
        + "\n\nThis re-creates the issue #854 deadlock: the running charlie.exe is "
        "the file `uv sync` must delete, so self-deploy fails permanently with "
        "os error 5. Use `python -m charlie_work fleet supervise` instead."
    )


@pytest.mark.parametrize("script", _launcher_scripts(), ids=lambda p: p.name)
def test_launcher_uses_module_entry_point(script: Path) -> None:
    assert _MODULE_CALL.search(_command_lines(script)), (
        f"{script.name} does not invoke `python -m charlie_work fleet supervise`; "
        "see issue #854 for why the module entry point is required."
    )


def test_module_entry_point_exists() -> None:
    main_module = REPO_ROOT / "src" / "charlie_work" / "__main__.py"
    assert main_module.is_file(), "src/charlie_work/__main__.py is required by the launcher"
    source = main_module.read_text(encoding="utf-8")
    assert "main" in source, "__main__.py must dispatch to the CLI entry point"


_SECRETENV_LAUNCH_RE = re.compile(
    r"\$secretenv\s*=\s*Join-Path\s+\$env:USERPROFILE\s+'\.local\\bin\\secretenv\.exe'"
    r"[^{}]*?\$secretenvOk\s*=\s*\$false\b"
    r"[^{}]*?if\s*\([^\n\(]*-not\s+\[Environment\]::GetEnvironmentVariable\('EMPERICUS_ANTHROPIC_API_KEY'\)"
    r"[^{}]*-and[^{}]*?Test-Path\s+-LiteralPath\s+\$secretenv"
    r"[^{}]*?\)[^\n{]*\{\s*\n\s*"
    r"&\s*\$secretenv\s+verify\s+EMPERICUS_ANTHROPIC_API_KEY\s+\*>\s*\$null\s*\n\s*"
    r"\$secretenvOk\s*=\s*\(\s*\n?\s*\$LASTEXITCODE\s+-eq\s+0\s*\)\s*\n"
    r"\}\s*\n"
    r"if\s*\(\s*\$secretenvOk\s*\)\s*\{\s*\n\s*"
    r"&\s*\$secretenv\s+run\s+EMPERICUS_ANTHROPIC_API_KEY\s+--\s+cmd\s+/c\s+\$cmdLine\s*\n"
    r"\}\s*else\s*\{\s*\n\s*"
    r"&\s*cmd\s+/c\s+\$cmdLine\s*\n?"
    r"\}",
)


def test_fleet_pass_launch_structure_ties_secretenv_wrap_to_its_guards() -> None:
    script = SCRIPTS_DIR / "fleet-pass.ps1"
    code = _command_lines(script)
    assert _SECRETENV_LAUNCH_RE.search(code), (
        "fleet-pass.ps1's secretenv launch must keep the full guarded structure: "
        "$secretenv per-user path, $secretenvOk=$false, an if-condition with BOTH "
        "the key-absence and Test-Path guards, $secretenvOk=($LASTEXITCODE -eq 0) "
        "right after the verify call, and the wrap/`& cmd /c $cmdLine` split as "
        "if/else (issue #2795)"
    )


def test_fleet_pass_keeps_plain_launch_fallback() -> None:
    script = SCRIPTS_DIR / "fleet-pass.ps1"
    assert "exit=$LASTEXITCODE" in script.read_text(encoding="utf-8"), (
        "fleet-pass.ps1 must keep the trailing `exit=$LASTEXITCODE` log marker "
        "(secretenv propagates the child exit code)"
    )
