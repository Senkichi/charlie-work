from __future__ import annotations

from pathlib import Path
from typing import Any

from ..atomic_write import write_text_atomic
from ..github import GitHubError, label_names
from ..issue_contract_lint import render_blocker_section
from ..labels import apply_issue_labels
from ..outbound_body_guard import (
    OutboundBodyGuardError,
    check_outbound_write,
    refusal_summary,
    scan_outbound_text,
)
from ..private_slug_gate import count_slug_mentions_in_text
from ..ratchet_baseline import BaselineFormatError, load_set_baseline
from .apply_context import (
    _SLUG_BASELINE_DIRNAME,
    _SLUG_SETS_DIRNAME,
    _body_hash,
    _marker_pattern,
    _Run,
)
from .charter import ARMING_AUTO
from .items import create_item
from .paths import state_path, turn_dir
from .state import AuthoredIssue, read_state_snapshot, save_state, with_updates


def _repo_check(run: _Run, repo: str) -> str | None:
    if repo not in run.charter.repos:
        return f"repo {repo!r}: not in the charter ({list(run.charter.repos)})"
    return None


def _slug_baseline(repo_root: Path | None) -> frozenset[str] | None:
    if repo_root is None:
        return None
    directory = repo_root / _SLUG_BASELINE_DIRNAME / _SLUG_SETS_DIRNAME
    try:
        return load_set_baseline(directory)
    except BaselineFormatError:
        return None


def _slug_refusal(run: _Run, parts: tuple[tuple[str, str], ...]) -> str | None:
    slugs = _slug_baseline(run.repo_root)
    if not slugs:
        return None
    for part_name, text in parts:
        if text and count_slug_mentions_in_text(text, sorted(slugs)):
            return (
                f"{part_name} names a private slug from "
                f"{_SLUG_BASELINE_DIRNAME}/{_SLUG_SETS_DIRNAME}/ -- private repo "
                "names never reach a public repo"
            )
    return None


def _outbound_refusal(
    run: _Run, surface: str, parts: tuple[tuple[str, str], ...], issue_number: int | None
) -> str | None:
    try:
        if run.dry_run:
            matches = tuple(
                match
                for part_name, text in parts
                for match in scan_outbound_text(text, part=part_name)
            )
        else:
            matches = check_outbound_write(
                surface=surface,
                parts=parts,
                repo_root=run.repo_root,
                state_dir=run.state_dir,
                issue_number=issue_number,
            )
    except OutboundBodyGuardError as exc:
        return f"outbound guard failure (refusing closed): {exc}"
    if matches:
        return refusal_summary(surface, matches)
    return None


def _live_authored(run: _Run, number: int) -> tuple[dict[str, Any], str | None]:
    issue = run.gh.issue_view(number)
    if not issue:
        return {}, f"issue #{number}: not found in {run.charter.repos[0]}"
    names = label_names(issue)
    if run.owner_label not in names:
        return {}, f"issue #{number}: lacks ownership label {run.owner_label!r}"
    if str(issue.get("state", "")).upper() != "OPEN":
        return {}, f"issue #{number}: not open (state {issue.get('state')!r})"
    if not _marker_pattern(run.charter.name).search(issue.get("body") or ""):
        return {}, f"issue #{number}: tracked, not authored (no foreman marker)"
    blocked = names & (run.labels.active | run.labels.terminal)
    if blocked:
        return {}, f"issue #{number}: in active/terminal state {sorted(blocked)}"
    return issue, None


def _check_outbound_and_slug(
    run: _Run, surface: str, parts: tuple[tuple[str, str], ...], issue_number: int | None
) -> str | None:
    refusal = _slug_refusal(run, parts)
    if refusal is not None:
        return refusal
    return _outbound_refusal(run, surface, parts, issue_number)


def _record_authored(run: _Run, number: int, body: str) -> None:
    state = read_state_snapshot(run.foreman_root)
    issues = dict(state.issues)
    issues[number] = AuthoredIssue(number=number, body_hash=_body_hash(body))
    # write-gate-exempt(issue=3119): name-matched only — foreman.state.save_state is the foreman's own store, not the orchestrator primitive; no write_gate receiver here.
    save_state(run.foreman_root, with_updates(state, issues=issues))


def _blocker_tail(blockers: frozenset[int], marker: str) -> str:
    return render_blocker_section(blockers).rstrip() + " " + marker


def _arm_or_raise(run: _Run, number: int, key: str, title: str) -> str:
    state = read_state_snapshot(run.foreman_root)
    why_unarmed: str | None = None
    if run.signal_marked:
        why_unarmed = "turn is signal-marked"
    elif state.forced_arming is not None:
        why_unarmed = "verdict forced arming: propose"
    elif run.charter.arming != ARMING_AUTO:
        why_unarmed = f"arming: {run.charter.arming}"
    elif state.state == "degraded":
        why_unarmed = "foreman is degraded"
    if why_unarmed is None:
        if run.dry_run:
            return "armed"
        # write-gate-exempt(issue=3119): the foreman Apply engine has no write_gate receiver; apply_issue_labels is itself the issue-#2226 label-write seam, and the emit lands on the foreman's own events.db.
        result = apply_issue_labels(
            run.gh,
            run.labels,
            number,
            add=(run.labels.ready,),
            state_path=state_path(run.foreman_root),
            repo=run.charter.repos[0] if run.charter.repos else None,
            cause="foreman_arm",
        )
        if result.ok:
            return "armed"
        why_unarmed = "ready label add failed"

    command = f'gh issue edit {number} --add-label "{run.labels.ready}"'
    item_id = f"{run.turn_id}:{key}:arm"
    if run.dry_run:
        return f"unarmed ({why_unarmed}); would raise arming item {item_id}"
    item = create_item(
        run.foreman_root,
        kind="decision",
        question=f"Arm issue #{number} ({title}) for dispatch?",
        options=(f"Arm it — add {run.labels.ready}", "Leave it unarmed"),
        recommended=0,
        command=command,
        item_id=item_id,
    )
    if item.ok:
        return f"unarmed ({why_unarmed}); arming item {item.value.id}"
    return f"unarmed ({why_unarmed}); arming item failed: {item.error}"


def _comment_body_file(run: _Run, index: int) -> Path:
    return turn_dir(run.foreman_root, run.turn_id) / f"comment-{index}.md"


def _post_comment(run: _Run, number: int, index: int, text: str) -> str | None:
    if _has_comment(run, number, text):
        return None
    path = _comment_body_file(run, index)
    write_text_atomic(path, text)
    try:
        run.gh.issue_comment(number, path)
    except GitHubError as exc:
        return f"comment on #{number} failed: {exc}"
    return None


def _comment_matches(stored: str, text: str) -> bool:
    stored = stored.strip().replace("\r\n", "\n")
    text = text.strip().replace("\r\n", "\n")
    return stored == text or stored.endswith("\n\n" + text)


def _has_comment(run: _Run, number: int, text: str) -> bool:
    live = run.gh.issue_view(number)
    existing = [str(c.get("body", "")) for c in live.get("comments", []) if isinstance(c, dict)]
    return any(_comment_matches(body, text) for body in existing)
