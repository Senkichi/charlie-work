"""Windows-reserved device-name stray files in a worktree (issue #3226).

An MSYS/Git-Bash shell redirect such as ``python -m json.tool x.json > nul``
materializes a real file literally named ``nul`` at the redirect's working
directory instead of writing to the null device. Git can *list* the file —
``git status`` reports ``?? nul`` — but can never index it (``git add``
exits 128 with "short read while indexing nul" / "unable to index file"),
``git clean`` cannot unlink it ("failed to remove nul: Permission denied"),
and ``git worktree remove``/``shutil.rmtree`` fail on the directory that
holds it. One such file is enough to make every later launch on the
worktree fail the same way — the #3226 permanent-escalation bug.

Two properties make it safe to treat these files as strays rather than
work:

* A path git cannot index can never be worker-authored source. The #2019
  loss-averse default is unaffected because every special case here is
  gated on ``os.name == "nt"`` — on POSIX the same name is an ordinary,
  indexable file and keeps counting as ordinary dirt.
* The file is reachable only through the extended-length ``\\?\\<absolute
  path>`` form; every other spelling is normalized by Windows to the
  device itself, which is why ordinary deletes and git's own unlink both
  miss it.

The classification predicate (``_is_windows_reserved_name_path``) lives in
``non_worker_product.py`` with the rest of the "not worker product"
family; this module is the filesystem half — enumerate, spell, and delete.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .non_worker_product import _is_windows_reserved_name_path
from .safe_path import contains
from .subprocess_runner import run_captured

# Local to this module: enumerating untracked files is a fast, already-local
# ``git ls-files`` invocation, not the network-touching commands
# worktree.py's own timeout constants are tuned for.
_LS_FILES_TIMEOUT_SECONDS = 60


def untracked_reserved_name_paths(worktree_path: Path) -> list[str]:
    """Return the worktree-relative paths of untracked files whose final
    component is a Windows reserved device name.

    ``git ls-files --others --exclude-standard -z`` reports the same
    untracked set the dirty probe sees, but it only enumerates directory
    entries — it never opens the file, so listing succeeds where indexing
    would fail. ``-z`` keeps the output unambiguous (paths cannot contain
    NUL, so there is no quoting to undo).

    Platform-pure: the predicate alone decides membership, so on POSIX a
    file literally named ``nul`` is listed too — it is an ordinary,
    indexable file there, and whether to *act* on the list is each
    caller's ``os.name == "nt"`` decision. Never raises: a probe failure
    returns an empty list, degrading callers to exactly the pre-#3226
    behaviour (an unexcluded ``git add`` may still fail) rather than
    crashing the launch path.
    """
    result = run_captured(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree_path,
        timeout_seconds=_LS_FILES_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return []
    return [
        path for path in result.stdout.split("\0") if path and _is_windows_reserved_name_path(path)
    ]


def extended_length_form(path: Path) -> str:
    """Return the ``\\\\?\\<absolute path>`` extended-length form of ``path``.

    This is the only spelling that reaches a file whose name is a reserved
    device name: the prefix switches off the name normalization that
    otherwise resolves ``nul``/``con``/... to the device itself. Both
    creating and deleting a real ``nul`` on Windows go through this form
    (issue #3226).

    ``os.path.abspath`` must NOT be used to build the absolute part: since
    Python 3.13 it applies the same device-name normalization and returns
    ``\\\\.\\nul`` — the device itself — for a path ending in a reserved
    name. ``os.path.normpath`` is the lexical-only operation that keeps
    the literal spelling.
    """
    absolute = path if path.is_absolute() else Path.cwd() / path
    return "\\\\?\\" + os.path.normpath(str(absolute))


@dataclass(frozen=True)
class ReservedNameSweep:
    """Outcome of one reserved-name stray sweep.

    ``removed`` — worktree-relative paths deleted. ``failed`` — paths that
    matched but could not be deleted (permissions, an open handle, or a
    containment violation). A failed path stays on disk; callers that run
    ``git add``/``git clean`` re-enumerate and exclude it rather than
    letting it fail the whole command.
    """

    removed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def remove_reserved_name_strays(
    worktree_path: Path,
    *,
    state_file: Path | None = None,
    issue_number: int | None = None,
) -> ReservedNameSweep:
    """Delete untracked reserved-name strays inside ``worktree_path``.

    Windows-only: only there does the name make the file unindexable —
    and undeletable through the ordinary API. On POSIX the same name is an
    ordinary file the #2019 default counts as worker-authored dirt, so the
    sweep must not touch it. Tests drive the platform-unconditional core
    ``_sweep_reserved_name_strays`` instead.

    When ``state_file`` is provided and the sweep actually found strays, a
    best-effort ``worktree_reserved_name_strays_removed`` event names every
    path it removed or failed to remove (issue #3226): the deletion is the
    observable change an operator needs to see, and ``failed_paths`` flags a
    stray that may still wedge the git command the sweep ran ahead of. The
    instrumentation import stays deferred so this module never hard-depends
    on instrumentation's own import chain.
    """
    if os.name != "nt" or not worktree_path.is_dir():
        return ReservedNameSweep()
    sweep = _sweep_reserved_name_strays(worktree_path)
    if state_file is not None and (sweep.removed or sweep.failed):
        try:
            from .instrumentation import log_event

            log_event(
                state_file,
                "worktree_reserved_name_strays_removed",
                {
                    "issue_number": issue_number,
                    "worktree_path": str(worktree_path),
                    "removed_paths": list(sweep.removed),
                    "failed_paths": list(sweep.failed),
                },
            )
        except Exception:  # noqa: BLE001 — instrumentation is best-effort
            pass
    return sweep


def _sweep_reserved_name_strays(worktree_path: Path) -> ReservedNameSweep:
    """The platform-unconditional core of ``remove_reserved_name_strays``.

    Limited by construction to *untracked* reserved-name files *inside*
    the worktree: candidates come from ``git ls-files --others`` (never
    tracked content) and each is containment-checked on its resolved form
    before deletion — a symlink named ``nul`` pointing outside the
    worktree resolves outside ``base`` and lands on ``failed``, never on
    ``removed``. On Windows the unlink goes through
    ``extended_length_form``; elsewhere a plain unlink removes the
    (ordinary) file.
    """
    removed: list[str] = []
    failed: list[str] = []
    for rel_path in untracked_reserved_name_paths(worktree_path):
        target = worktree_path / rel_path
        if not contains(worktree_path, target):
            failed.append(rel_path)
            continue
        try:
            if os.name == "nt":
                os.unlink(extended_length_form(target))
            else:
                target.unlink()
        except OSError:
            failed.append(rel_path)
        else:
            removed.append(rel_path)
    return ReservedNameSweep(removed=tuple(removed), failed=tuple(failed))
