from __future__ import annotations

import os
import pathlib
import subprocess
import sys

_SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def _run(*args: str) -> "subprocess.CompletedProcess[str]":
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(_SRC) + (os.pathsep + existing if existing else "")
    return subprocess.run(
        [sys.executable, "-m", "charlie_work.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_SRC.parent),
    )


def test_module_form_actually_executes() -> None:
    result = _run("--help")

    assert result.returncode == 0, (
        f"--help exited {result.returncode}; stderr={result.stderr[:400]}"
    )
    assert result.stdout.strip(), (
        "module form produced no stdout -- cli.py is not executing as __main__ "
        f"(stderr={result.stderr[:400]})"
    )
    assert "usage" in result.stdout.lower(), (
        f"expected argparse usage text, got: {result.stdout[:300]!r}"
    )


def test_module_form_propagates_a_nonzero_exit_code() -> None:
    result = _run("definitely-not-a-real-subcommand")

    assert result.returncode != 0, (
        "a bogus subcommand exited 0 -- the module form is swallowing the exit "
        f"code (stdout={result.stdout[:200]!r})"
    )


def test_console_script_and_module_form_agree() -> None:
    module_help = _run("--help")
    direct = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, r'''%s'''); "
            "from charlie_work.cli import build_parser; "
            "print(build_parser().format_help())" % str(_SRC),
        ],
        capture_output=True,
        text=True,
    )

    assert direct.returncode == 0, f"control failed to run: {direct.stderr[:300]}"
    assert direct.stdout.strip(), "control produced no output -- test is inert"
    assert module_help.stdout.split() == direct.stdout.split(), (
        "module form's help differs from build_parser()'s own help"
    )
