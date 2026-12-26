#!/usr/bin/env python3

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BLOCK_EXIT_CODE = 2

MAX_BLOCKS_PER_SESSION = 3

EXHAUSTED_MARKER = "WORKER_STOP_GATE_EXHAUSTED"

GIT_TIMEOUT_SECONDS = 30
RUFF_TIMEOUT_SECONDS = 120
PYTEST_TIMEOUT_SECONDS = 300

STATE_FILE_MAX_AGE_SECONDS = 14 * 24 * 60 * 60

INSTRUMENTATION_TEST_PATH = "tests/test_instrumentation_event_kind_registry.py"

_EMIT_SITE_RE = re.compile(r"\b(?:log_event|append_event|_record_event)\(")

_SESSION_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
_FALLBACK_SESSION_ID = "unknown-session"

IMPORT_ANCHOR_FAILURE = "import-anchor check failed"

_IMPORT_ANCHOR_PROBE = (
    "import pathlib, charlie_work; "
    "print(pathlib.Path(charlie_work.__file__).resolve() if charlie_work.__file__ else '')"
)


class GateError(Exception): ...


@dataclass(frozen=True)
class ChangedFile:
    path: str
    deleted: bool
    untracked: bool = False


@dataclass(frozen=True)
class GateResult:
    block: bool
    reason: str = ""


def _state_dir() -> Path:
    path = Path(tempfile.gettempdir()) / "worker_stop_gate"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_session_id(raw: Any) -> str:
    if not isinstance(raw, str) or not raw:
        return _FALLBACK_SESSION_ID
    cleaned = _SESSION_ID_SAFE_RE.sub("_", raw)[:128]
    return cleaned or _FALLBACK_SESSION_ID


def _counter_path(session_id: str) -> Path:
    return _state_dir() / f"{session_id}.count"


def _log_path(session_id: str) -> Path:
    return _state_dir() / f"{session_id}.log"


def _read_block_count(path: Path) -> int:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    count = raw.get("count") if isinstance(raw, dict) else None
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return 0
    return count


def _write_block_count(path: Path, count: int) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"count": count}), encoding="utf-8")
    tmp.replace(path)


def _append_invocation_log(session_id: str, message: str) -> None:
    try:
        with _log_path(session_id).open("a", encoding="utf-8") as handle:
            handle.write(message.rstrip("\n") + "\n")
    except OSError:
        pass


def _prune_stale_state_files(state_dir: Path) -> None:
    try:
        cutoff = time.time() - STATE_FILE_MAX_AGE_SECONDS
        for entry in state_dir.iterdir():
            if entry.suffix not in (".count", ".log"):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue
    except OSError:
        pass


def _run(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GateError(f"{' '.join(cmd)!r} failed to run: {exc}") from exc


def _repo_root(cwd: Path) -> Path:
    proc = _run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, timeout=GIT_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        raise GateError(f"git rev-parse --show-toplevel failed: {proc.stderr.strip()}")
    return Path(proc.stdout.strip())


def _changed_files(repo_root: Path) -> tuple[ChangedFile, ...]:
    proc = _run(
        ["git", "-c", "core.quotePath=false", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo_root,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        raise GateError(f"git status --porcelain failed: {proc.stderr.strip()}")
    files: list[ChangedFile] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        status, rest = line[:2], line[3:]
        if " -> " in rest:
            rest = rest.split(" -> ", 1)[1]
        files.append(ChangedFile(path=rest, deleted="D" in status, untracked=status == "??"))
    return tuple(files)


def _parse_diff_name_status(output: str) -> list[ChangedFile]:
    files: list[ChangedFile] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        path = parts[-1] if status[:1] in ("R", "C") else (parts[1] if len(parts) > 1 else "")
        if not path:
            continue
        files.append(ChangedFile(path=path, deleted=status.startswith("D")))
    return files


def _committed_diff_files(repo_root: Path) -> tuple[ChangedFile, ...]:
    try:
        head_ref = _run(
            ["git", "symbolic-ref", "-q", "HEAD"], cwd=repo_root, timeout=GIT_TIMEOUT_SECONDS
        )
        if head_ref.returncode != 0:
            return ()

        origin_main = _run(
            ["git", "rev-parse", "--verify", "origin/main"],
            cwd=repo_root,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        if origin_main.returncode != 0:
            return ()

        base_proc = _run(
            ["git", "merge-base", "HEAD", "origin/main"],
            cwd=repo_root,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0:
            return ()
        base_sha = base_proc.stdout.strip()
        if not base_sha:
            return ()

        diff_proc = _run(
            ["git", "-c", "core.quotePath=false", "diff", "--name-status", base_sha, "HEAD"],
            cwd=repo_root,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        if diff_proc.returncode != 0:
            return ()
        return tuple(_parse_diff_name_status(diff_proc.stdout))
    except GateError:
        return ()


def _all_changed_files(repo_root: Path) -> tuple[ChangedFile, ...]:
    committed = _committed_diff_files(repo_root)
    working_tree = _changed_files(repo_root)
    by_path: dict[str, ChangedFile] = {cf.path: cf for cf in committed}
    by_path.update((cf.path, cf) for cf in working_tree)
    return tuple(by_path[path] for path in sorted(by_path))


def _touches_emit_site(repo_root: Path, changed: tuple[ChangedFile, ...]) -> bool:
    for cf in changed:
        if cf.deleted or not cf.path.startswith("src/") or not cf.path.endswith(".py"):
            continue
        try:
            text = (repo_root / cf.path).read_text(encoding="utf-8")
        except OSError:
            return True
        if _EMIT_SITE_RE.search(text):
            return True
    return False


def _targeted_tests(repo_root: Path, changed: tuple[ChangedFile, ...]) -> tuple[str, ...]:
    targets = {
        cf.path
        for cf in changed
        if not cf.deleted and cf.path.startswith("tests/") and cf.path.endswith(".py")
    }
    if _touches_emit_site(repo_root, changed):
        targets.add(INSTRUMENTATION_TEST_PATH)
    return tuple(sorted(targets))


def _ruff_lint_paths(changed: tuple[ChangedFile, ...]) -> tuple[str, ...]:
    return tuple(
        sorted(
            cf.path
            for cf in changed
            if not cf.deleted and cf.path.endswith(".py") and not cf.untracked
        )
    )


def _run_ruff(repo_root: Path, py_files: tuple[str, ...]) -> GateResult:
    if not py_files:
        return GateResult(block=False)
    check = _run(
        [sys.executable, "-m", "ruff", "check", "--force-exclude", *py_files],
        cwd=repo_root,
        timeout=RUFF_TIMEOUT_SECONDS,
    )
    if check.returncode != 0:
        return GateResult(
            block=True, reason="ruff check failed:\n" + (check.stdout + check.stderr).strip()
        )
    fmt = _run(
        [sys.executable, "-m", "ruff", "format", "--check", "--force-exclude", *py_files],
        cwd=repo_root,
        timeout=RUFF_TIMEOUT_SECONDS,
    )
    if fmt.returncode != 0:
        return GateResult(
            block=True,
            reason="ruff format --check failed:\n" + (fmt.stdout + fmt.stderr).strip(),
        )
    return GateResult(block=False)


def _gated_tree_env(repo_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    src = str(repo_root / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
    return env


def _path_within(child: Path, root: Path) -> bool:
    resolved_child = Path(os.path.normcase(os.path.realpath(child)))
    resolved_root = Path(os.path.normcase(os.path.realpath(root)))
    return resolved_child.is_relative_to(resolved_root)


def _assert_import_anchor(repo_root: Path) -> GateResult | None:
    src = repo_root / "src"
    probe = _run(
        [sys.executable, "-c", _IMPORT_ANCHOR_PROBE],
        cwd=repo_root,
        timeout=GIT_TIMEOUT_SECONDS,
        env=_gated_tree_env(repo_root),
    )
    if probe.returncode != 0:
        return GateResult(
            block=True,
            reason=(
                f"{IMPORT_ANCHOR_FAILURE}: `import charlie_work` failed under "
                f"PYTHONPATH={src} (exit {probe.returncode}):\n"
                + (probe.stdout + probe.stderr).strip()
            ),
        )
    reported = next((line.strip() for line in probe.stdout.splitlines() if line.strip()), "")
    if not reported:
        return GateResult(
            block=True,
            reason=(
                f"{IMPORT_ANCHOR_FAILURE}: `import charlie_work` under "
                f"PYTHONPATH={src} reported no __file__ location "
                "(namespace package?) -- cannot anchor the gated tree"
            ),
        )
    loaded = Path(reported)
    if not _path_within(loaded, repo_root):
        return GateResult(
            block=True,
            reason=(
                f"{IMPORT_ANCHOR_FAILURE}: charlie_work.__file__ resolved to "
                f"{loaded}, which is outside the gated tree {repo_root}. "
                "Targeted tests would exercise a different checkout than the "
                "one being gated -- refusing to trust that result (issue #1793)."
            ),
        )
    return None


def _run_targeted_tests(repo_root: Path, targets: tuple[str, ...]) -> GateResult:
    if not targets:
        return GateResult(block=False)
    anchor_failure = _assert_import_anchor(repo_root)
    if anchor_failure is not None:
        return anchor_failure
    proc = _run(
        [sys.executable, "-m", "pytest", "-q", "--tb=short", *targets],
        cwd=repo_root,
        timeout=PYTEST_TIMEOUT_SECONDS,
        env=_gated_tree_env(repo_root),
    )
    if proc.returncode != 0:
        return GateResult(
            block=True,
            reason=(
                f"targeted tests failed ({', '.join(targets)}):\n"
                + (proc.stdout + proc.stderr).strip()
            ),
        )
    return GateResult(block=False)


def _evaluate(repo_root: Path) -> GateResult:
    changed = _all_changed_files(repo_root)
    if not changed:
        return GateResult(block=False)
    py_files = _ruff_lint_paths(changed)
    ruff_result = _run_ruff(repo_root, py_files)
    if ruff_result.block:
        return ruff_result
    targets = _targeted_tests(repo_root, changed)
    return _run_targeted_tests(repo_root, targets)


def _decide_and_report(session_id: str, result: GateResult) -> int:
    counter_path = _counter_path(session_id)
    if not result.block:
        if _read_block_count(counter_path) != 0:
            _write_block_count(counter_path, 0)
        return 0
    count = _read_block_count(counter_path) + 1
    if count > MAX_BLOCKS_PER_SESSION:
        _write_block_count(counter_path, 0)
        message = (
            f"{EXHAUSTED_MARKER}: gate blocked {MAX_BLOCKS_PER_SESSION} consecutive "
            f"times; allowing stop. Last reason:\n{result.reason}"
        )
        sys.stderr.write(message + "\n")
        _append_invocation_log(session_id, f"exhausted count={count} reason={result.reason!r}")
        return 0
    _write_block_count(counter_path, count)
    _append_invocation_log(session_id, f"block count={count} reason={result.reason!r}")
    sys.stderr.write(result.reason.rstrip("\n") + "\n")
    return BLOCK_EXIT_CODE


def main() -> int:
    try:
        raw_stdin = sys.stdin.read()
    except OSError:
        raw_stdin = ""
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except json.JSONDecodeError:
        payload = {}

    session_id = _safe_session_id(payload.get("session_id"))
    stop_hook_active = bool(payload.get("stop_hook_active", False))

    try:
        _prune_stale_state_files(_state_dir())
        counter_path = _counter_path(session_id)
        already = _read_block_count(counter_path)
        if already >= MAX_BLOCKS_PER_SESSION:
            _write_block_count(counter_path, 0)
            message = (
                f"{EXHAUSTED_MARKER}: prior consecutive blocks={already}; "
                "allowing stop without re-check."
            )
            sys.stderr.write(message + "\n")
            _append_invocation_log(session_id, message)
            return 0

        try:
            cwd_value = payload.get("cwd")
            cwd = Path(cwd_value) if isinstance(cwd_value, str) and cwd_value else Path.cwd()
            repo_root = _repo_root(cwd)
            result = _evaluate(repo_root)
        except GateError as exc:
            result = GateResult(block=True, reason=f"internal gate error: {exc}")
        except Exception as exc:  # noqa: BLE001 - any unexpected failure must fail CLOSED
            result = GateResult(
                block=True, reason=f"internal gate error: {type(exc).__name__}: {exc}"
            )

        _append_invocation_log(
            session_id, f"invocation stop_hook_active={stop_hook_active} block={result.block}"
        )
        return _decide_and_report(session_id, result)
    except Exception as exc:  # noqa: BLE001 - ultimate fail-closed backstop
        sys.stderr.write(f"worker_stop_gate: unhandled error, failing closed: {exc}\n")
        return BLOCK_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
