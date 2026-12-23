from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work import layout, posix_processes, process_chain, quiesce
from charlie_work.instrumentation import log_event, query_events

logger = logging.getLogger(__name__)

UNAVAILABLE_EVENT_KIND = "host_load_unavailable"

_ORCHESTRATOR_SCOPE_MARKER = layout.DEFAULT_STATE_DIR

DEFAULT_UNAVAILABLE_INTERVAL_MINUTES = 30

_PYTEST_INVOCATION_RE = re.compile(
    r'(?:^|[\s"\'/\\])pytest(?:\.exe)?(?=[\s"\']|$)',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HostLoad:
    pytest_tree_count: int
    pytest_process_count: int


def pytest_tree_load(
    processes: Iterable[quiesce.ProcessInfo],
    *,
    self_pid: int | None = None,
    scope_paths: Iterable[str | Path] | None = None,
) -> HostLoad:
    resolved_self_pid = self_pid if self_pid is not None else os.getpid()
    snapshot = tuple(processes)
    rows = process_chain.proc_rows(snapshot)
    proc_by_pid: dict[int, quiesce.ProcessInfo] = {}
    children_by_ppid: dict[int, list[int]] = {}
    root_pids: set[int] = set()
    for proc in snapshot:
        proc_by_pid[proc.pid] = proc
        children_by_ppid.setdefault(proc.ppid, []).append(proc.pid)
        if _PYTEST_INVOCATION_RE.search(proc.command_line or ""):
            root_pids.add(proc.pid)

    excluded = _self_tree(children_by_ppid, rows, root_pids, resolved_self_pid)

    trees: list[set[int]] = []
    for pid in root_pids:
        if pid in excluded:
            continue
        merged = _subtree_pids(children_by_ppid, pid)
        disjoint = []
        for tree in trees:
            if tree & merged:
                merged |= tree
            else:
                disjoint.append(tree)
        trees = [*disjoint, merged]

    if scope_paths is not None:
        scope_re = _scope_matcher(scope_paths)
        trees = [
            tree
            for tree in trees
            if scope_re is not None and _tree_references_scope(tree, proc_by_pid, scope_re)
        ]

    seen = set().union(*trees) if trees else set()
    return HostLoad(pytest_tree_count=len(trees), pytest_process_count=len(seen))


def _normalize_scope_text(text: str) -> str:
    return re.sub(r"[/\\]+", "/", os.path.normcase(text))


def _scope_matcher(scope_paths: Iterable[str | Path]) -> re.Pattern[str] | None:
    needles = [
        needle
        for raw in scope_paths
        if (needle := _normalize_scope_text(str(raw)).strip().rstrip("/"))
    ]
    if not needles:
        return None
    body = "|".join(re.escape(needle) for needle in needles)
    return re.compile(r"(?:^|[\s/\"'=;(])(?:" + body + r")(?=[/\s\"';)]|$)")


def _tree_references_scope(
    tree_pids: set[int],
    proc_by_pid: dict[int, quiesce.ProcessInfo],
    scope_re: re.Pattern[str],
) -> bool:
    seen = set(tree_pids)
    stack = list(tree_pids)
    while stack:
        proc = proc_by_pid.get(stack.pop())
        if proc is None:
            continue
        if scope_re.search(_normalize_scope_text(proc.command_line or "")):
            return True
        if proc.ppid and proc.ppid not in seen:
            seen.add(proc.ppid)
            stack.append(proc.ppid)
    return False


def _self_tree(
    children_by_ppid: dict[int, list[int]],
    proc_rows: dict[int, process_chain.ProcRow],
    root_pids: set[int],
    self_pid: int,
) -> set[int]:
    top: int | None = None
    for pid in process_chain.ancestor_chain_pids(self_pid, proc_rows):
        if pid in root_pids:
            top = pid
    if top is None:
        return set()
    return _subtree_pids(children_by_ppid, top)


def _subtree_pids(children_by_ppid: dict[int, list[int]], root: int) -> set[int]:
    out: set[int] = set()
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid in out:
            continue
        out.add(pid)
        stack.extend(children_by_ppid.get(pid, ()))
    return out


def list_host_processes() -> tuple[Sequence[quiesce.ProcessInfo], str | None]:
    if sys.platform == "win32":
        return quiesce.list_processes()
    if sys.platform == "darwin":
        return posix_processes.list_processes_ps()
    return _list_processes_posix()


def _list_processes_posix(
    proc_root: Path = Path("/proc"),
) -> tuple[Sequence[quiesce.ProcessInfo], str | None]:
    if not proc_root.is_dir():
        return (), f"{proc_root} does not exist on this platform"
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        return (), f"cannot list {proc_root}: {exc}"
    procs: list[quiesce.ProcessInfo] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (
                (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            ).strip()
            stat_tail = (entry / "stat").read_text().rpartition(")")[2]
            ppid = int(stat_tail.split()[1])
        except (OSError, ValueError, IndexError):
            continue
        procs.append(
            quiesce.ProcessInfo(
                pid=int(entry.name),
                ppid=ppid,
                name="",
                command_line=cmdline,
            )
        )
    return tuple(procs), None


def measure_host_load(
    *,
    lister: quiesce.ProcessLister | None = None,
    self_pid: int | None = None,
    scope_paths: Iterable[str | Path] | None = None,
    diagnostic_state_path: Path | None = None,
    diagnostic_repo: str | None = None,
    now: datetime | None = None,
    min_interval_minutes: int = DEFAULT_UNAVAILABLE_INTERVAL_MINUTES,
) -> HostLoad | None:
    resolved_lister: quiesce.ProcessLister = lister if lister is not None else list_host_processes
    processes, error = resolved_lister()
    if error is not None:
        _log_unavailable(
            diagnostic_state_path,
            diagnostic_repo,
            "measurement_failed",
            f"process listing failed: {error}",
            now=now if now is not None else datetime.now(UTC),
            min_interval_minutes=min_interval_minutes,
        )
        return None
    scope = [_ORCHESTRATOR_SCOPE_MARKER, *(scope_paths or ())]
    return pytest_tree_load(processes, self_pid=self_pid, scope_paths=scope)


def _log_unavailable(
    state_path: Path | None,
    repo: str | None,
    reason: str,
    detail: str,
    *,
    now: datetime,
    min_interval_minutes: int,
) -> None:
    if state_path is None:
        logger.info("measure_host_load: unavailable (%s): %s", reason, detail)
        return
    if not _unavailable_should_emit(
        state_path, repo, reason, now=now, min_interval_minutes=min_interval_minutes
    ):
        return
    logger.info("measure_host_load(%s): unavailable (%s): %s", repo, reason, detail)
    log_event(
        state_path,
        UNAVAILABLE_EVENT_KIND,
        {"reason": reason, "detail": detail},
        repo=repo,
        level="warning",
    )


def _unavailable_should_emit(
    state_path: Path,
    repo: str | None,
    reason: str,
    *,
    now: datetime,
    min_interval_minutes: int,
) -> bool:
    previous = query_events(state_path, kind=UNAVAILABLE_EVENT_KIND, repo=repo, limit=1)
    if not previous:
        return True
    prior_payload = previous[0].get("payload")
    prior_reason = prior_payload.get("reason") if isinstance(prior_payload, dict) else None
    if prior_reason != reason:
        return True
    prior_time = _parse_event_ts(previous[0].get("ts"))
    if prior_time is None:
        return True
    return now - prior_time >= timedelta(minutes=min_interval_minutes)


def _parse_event_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed
