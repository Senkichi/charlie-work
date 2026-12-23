from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from . import layout, safe_path
from .state import StateLockBusy, load_state, save_state, state_lock
from .worktree import _list_worktrees_porcelain

_SQLITE_SIDE_FILE_SUFFIXES = ("-wal", "-shm")

Disposition = Literal["move", "blocked"]


@dataclass(frozen=True)
class MigrationChild:
    name: str
    src_path: Path
    dst_path: Path
    disposition: Disposition
    reasons: tuple[str, ...] = ()
    remediation: tuple[str, ...] = ()
    group: tuple[str, ...] = ()

    @property
    def movable(self) -> bool:
        return self.disposition == "move"

    @property
    def blocked(self) -> bool:
        return self.disposition == "blocked"


@dataclass(frozen=True)
class MigrationPlan:
    src_root: Path
    dst_root: Path
    children: tuple[MigrationChild, ...]
    ok: bool = True
    error: str | None = None

    @property
    def movable(self) -> tuple[MigrationChild, ...]:
        return tuple(child for child in self.children if child.movable)

    @property
    def blocked(self) -> tuple[MigrationChild, ...]:
        return tuple(child for child in self.children if child.blocked)


def _normalize_path_key(path: Path) -> str:
    return str(path).replace("\\", "/").rstrip("/").casefold()


def _is_equal_or_nested(inner: Path, outer: Path) -> bool:
    inner_key = _normalize_path_key(inner)
    outer_key = _normalize_path_key(outer)
    return inner_key == outer_key or inner_key.startswith(f"{outer_key}/")


def _relative_parts(outer: Path, inner: Path) -> tuple[str, ...]:
    outer_parts = Path(str(outer).replace("\\", "/")).parts
    inner_parts = Path(str(inner).replace("\\", "/")).parts
    if len(inner_parts) <= len(outer_parts):
        return ()
    for outer_part, inner_part in zip(outer_parts, inner_parts):
        if outer_part.casefold() != inner_part.casefold():
            return ()
    return tuple(inner_parts[len(outer_parts) :])


def _sqlite_group_base_name(name: str) -> str | None:
    for suffix in _SQLITE_SIDE_FILE_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return None


def _atomic_groups(children: Sequence[MigrationChild]) -> dict[str, tuple[str, ...]]:
    names_present = {child.name for child in children}
    groups: dict[str, set[str]] = {}
    for name in names_present:
        base = _sqlite_group_base_name(name)
        if base is not None and base in names_present:
            groups.setdefault(base, {base}).add(name)

    member_to_group: dict[str, tuple[str, ...]] = {}
    for base, members in groups.items():
        ordered = tuple(sorted(members))
        for member in members:
            member_to_group[member] = ordered
    return member_to_group


def _apply_atomic_groups(children: Sequence[MigrationChild]) -> tuple[MigrationChild, ...]:
    by_name = {child.name: child for child in children}
    member_to_group = _atomic_groups(children)

    result: list[MigrationChild] = []
    for child in children:
        group = member_to_group.get(child.name)
        if group is None:
            result.append(child)
            continue

        blocked_others = [
            by_name[other_name]
            for other_name in group
            if other_name != child.name and by_name[other_name].disposition == "blocked"
        ]
        if not blocked_others and child.disposition != "blocked":
            result.append(dataclasses.replace(child, group=group))
            continue

        cross_reasons = tuple(
            f"grouped with {other.name}, which is blocked: {'; '.join(other.reasons)}"
            for other in blocked_others
        )
        result.append(
            dataclasses.replace(
                child,
                disposition="blocked",
                reasons=child.reasons + cross_reasons,
                group=group,
            )
        )
    return tuple(result)


def plan_state_dir_migration(
    *,
    repo_root: Path,
    src_root: Path,
    dst_root: Path,
    src_children: Sequence[Path],
    dst_names: Sequence[str],
    registered_worktrees: Sequence[Path],
) -> MigrationPlan:
    dst_name_keys = {name.casefold() for name in dst_names}
    children: list[MigrationChild] = []

    for child in src_children:
        name = child.name
        dst_path = dst_root / name
        reasons: list[str] = []
        remediation: list[str] = []

        if not _is_lexically_contained(src_root, child):
            reasons.append(
                f"source {child} is not inside the source root {src_root} -- refusing to "
                "move a path from outside the tree being migrated"
            )
        if not _is_lexically_contained(dst_root, dst_path):
            reasons.append(
                f"destination {dst_path} escapes the destination root {dst_root} "
                f"(child name {name!r})"
            )

        nested = sorted(
            (reg for reg in registered_worktrees if _is_equal_or_nested(reg, child)),
            key=str,
        )
        if nested:
            offending = ", ".join(str(reg) for reg in nested)
            plural = "" if len(nested) == 1 else "s"
            reasons.append(
                f"{len(nested)} registered git worktree{plural} nested inside this "
                f"child: {offending}"
            )
            for reg in nested:
                relative = _relative_parts(child, reg)
                target = dst_path.joinpath(*relative) if relative else dst_path
                remediation.append(f'git -C "{repo_root}" worktree move "{reg}" "{target}"')

        if name.casefold() in dst_name_keys:
            reasons.append(f"name {name!r} already exists in the destination at {dst_path}")

        disposition: Disposition = "blocked" if reasons else "move"
        children.append(
            MigrationChild(
                name=name,
                src_path=child,
                dst_path=dst_path,
                disposition=disposition,
                reasons=tuple(reasons),
                remediation=tuple(remediation),
            )
        )

    grouped_children = _apply_atomic_groups(children)
    return MigrationPlan(src_root=src_root, dst_root=dst_root, children=grouped_children)


def gather_migration_inputs(*, repo_root: Path, src_root: Path, dst_root: Path) -> MigrationPlan:
    if not src_root.exists():
        return MigrationPlan(src_root=src_root, dst_root=dst_root, children=())

    src_children = list(src_root.iterdir())
    dst_names = [child.name for child in dst_root.iterdir()] if dst_root.exists() else []

    registered_entries, list_error = _list_worktrees_porcelain(repo_root)
    if list_error is not None:
        return MigrationPlan(
            src_root=src_root,
            dst_root=dst_root,
            children=(),
            ok=False,
            error=f"could not list registered git worktrees for {repo_root}: {list_error}",
        )

    registered_worktrees: list[Path] = []
    for entry in registered_entries:
        value = entry.get("worktree")
        if not isinstance(value, Path):
            return MigrationPlan(
                src_root=src_root,
                dst_root=dst_root,
                children=(),
                ok=False,
                error=(
                    f"git worktree listing for {repo_root} returned an entry with no usable "
                    f"path ({value!r}); refusing to plan as though nothing is registered"
                ),
            )
        registered_worktrees.append(value)

    return plan_state_dir_migration(
        repo_root=repo_root,
        src_root=src_root,
        dst_root=dst_root,
        src_children=src_children,
        dst_names=dst_names,
        registered_worktrees=registered_worktrees,
    )


def _is_lexically_contained(root: Path, candidate: Path) -> bool:
    root_key = os.path.normcase(os.path.normpath(str(root)))
    candidate_key = os.path.normcase(os.path.normpath(str(candidate)))
    return candidate_key == root_key or candidate_key.startswith(root_key.rstrip("\\/") + os.sep)


def _default_mover(src: Path, dst: Path) -> None:
    src.rename(dst)


@dataclass(frozen=True)
class StateRewriteResult:
    ok: bool
    rewritten: int = 0
    error: str | None = None


@dataclass(frozen=True)
class MigrationOutcome:
    ok: bool
    moved: tuple[str, ...] = ()
    error: str | None = None
    aborted_at: str | None = None
    rewritten_paths: int = 0


def _try_rewrite_path_string(
    value: str, src_root: Path, dst_root: Path
) -> tuple[str, int, str | None]:
    candidate = Path(value)
    if not _is_lexically_contained(src_root, candidate):
        return value, 0, None
    relative = _relative_parts(src_root, candidate)
    rewritten = dst_root.joinpath(*relative) if relative else dst_root
    if not rewritten.exists():
        return (
            value,
            0,
            (
                f"string {value!r} is under the old state root {src_root} but its "
                f"rewritten path {rewritten} does not exist -- refusing to rewrite "
                "a non-path or unmoved target"
            ),
        )
    return str(rewritten), 1, None


def _walk_and_rewrite(value: Any, src_root: Path, dst_root: Path) -> tuple[Any, int, str | None]:
    if isinstance(value, str):
        return _try_rewrite_path_string(value, src_root, dst_root)
    if isinstance(value, dict):
        new_dict: dict[str, Any] = {}
        total = 0
        for key, item in value.items():
            new_item, count, error = _walk_and_rewrite(item, src_root, dst_root)
            if error is not None:
                return value, 0, error
            new_dict[key] = new_item
            total += count
        return new_dict, total, None
    if isinstance(value, list):
        new_list: list[Any] = []
        total = 0
        for item in value:
            new_item, count, error = _walk_and_rewrite(item, src_root, dst_root)
            if error is not None:
                return value, 0, error
            new_list.append(new_item)
            total += count
        return new_list, total, None
    return value, 0, None


def _rewrite_state_json_paths(
    state_path: Path, src_root: Path, dst_root: Path
) -> StateRewriteResult:
    if not state_path.exists():
        return StateRewriteResult(ok=True, rewritten=0)

    try:
        with state_lock(state_path):
            data = load_state(state_path)
            new_data, count, error = _walk_and_rewrite(data, src_root, dst_root)
            if error is not None:
                return StateRewriteResult(ok=False, error=error)
            if count > 0:
                save_state(state_path, new_data)
            return StateRewriteResult(ok=True, rewritten=count)
    except StateLockBusy as exc:
        return StateRewriteResult(ok=False, error=f"could not acquire state lock: {exc}")
    except OSError as exc:
        return StateRewriteResult(ok=False, error=f"state rewrite I/O error: {exc}")


def apply_state_dir_migration(
    plan: MigrationPlan,
    *,
    mover: Callable[[Path, Path], None] | None = None,
    state_rewriter: Callable[[Path, Path, Path], StateRewriteResult] | None = None,
) -> MigrationOutcome:
    if not plan.ok:
        return MigrationOutcome(
            ok=False,
            error=f"refusing to apply migration: plan itself is not ok: {plan.error}",
        )

    blocked = plan.blocked
    if blocked:
        blocked_names = ", ".join(child.name for child in blocked)
        noun = "child" if len(blocked) == 1 else "children"
        return MigrationOutcome(
            ok=False,
            error=(
                f"refusing to apply migration: {len(blocked)} blocked {noun} "
                f"present (all-or-nothing): {blocked_names}"
            ),
        )

    move = mover if mover is not None else _default_mover
    rewrite = state_rewriter if state_rewriter is not None else _rewrite_state_json_paths
    movable = plan.movable
    moved: list[str] = []

    if movable:
        try:
            plan.dst_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return MigrationOutcome(
                ok=False,
                error=f"could not create destination root {plan.dst_root}: {exc}",
            )

    for child in movable:
        try:
            if not safe_path.contains(plan.src_root, child.src_path) or not safe_path.contains(
                plan.dst_root, child.dst_path
            ):
                return MigrationOutcome(
                    ok=False,
                    moved=tuple(moved),
                    aborted_at=child.name,
                    error=(
                        f"aborting migration: {child.name} resolves outside the migration "
                        f"roots on disk ({child.src_path} -> {child.dst_path}); a junction "
                        "or symlink escapes the tree"
                    ),
                )
            if not child.src_path.exists():
                return MigrationOutcome(
                    ok=False,
                    moved=tuple(moved),
                    aborted_at=child.name,
                    error=(
                        f"aborting migration: {child.name}'s source {child.src_path} no "
                        "longer exists -- plan is stale; nothing after it was moved"
                    ),
                )
            if child.dst_path.exists():
                return MigrationOutcome(
                    ok=False,
                    moved=tuple(moved),
                    aborted_at=child.name,
                    error=(
                        f"aborting migration: {child.name}'s destination {child.dst_path} "
                        "now exists -- plan is stale; nothing after it was moved"
                    ),
                )
            move(child.src_path, child.dst_path)
        except OSError as exc:
            return MigrationOutcome(
                ok=False,
                moved=tuple(moved),
                aborted_at=child.name,
                error=f"failed to move {child.name}: {exc}",
            )
        moved.append(child.name)

    state_path = plan.dst_root / layout.STATE_FILENAME
    rewrite_result = rewrite(state_path, plan.src_root, plan.dst_root)
    if not rewrite_result.ok:
        return MigrationOutcome(
            ok=False,
            moved=tuple(moved),
            error=(f"children moved but state.json path rewrite failed: {rewrite_result.error}"),
        )

    return MigrationOutcome(ok=True, moved=tuple(moved), rewritten_paths=rewrite_result.rewritten)
