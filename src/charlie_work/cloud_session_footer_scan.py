"""Per-pass scan that removes Claude cloud-session footers (issue #3609).

The pass's ordinary open-issue/open-PR lists are the change detector: both
are already read by a normal pass and cached per pass by the ``GitHub``
facade, so an idle strip scan adds no remote list read. Only an item whose
``updatedAt`` differs from the durable per-item cursor is read in full; that
view carries the body, its conversation comments, and GitHub's
``viewerDidAuthor`` booleans, so no separate authenticated-login lookup is
needed and text by any other account is never edited.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import write_text_atomic
from .cloud_session_footer_text import strip_cloud_session_footer
from .state import load_state, state_lock

logger = logging.getLogger(__name__)

EVENT_KIND = "cloud_session_footer_stripped"
_STATE_KEY = "cloud_session_footer_strip"
ISSUE_FOOTER_VIEW_FIELDS = "number,body,viewerDidAuthor,comments,state"
PR_FOOTER_VIEW_FIELDS = "number,body,viewerDidAuthor,comments,state"


@dataclass(frozen=True)
class _Candidate:
    kind: str
    number: int
    updated_at: str | None


@dataclass(frozen=True)
class _Removal:
    item_kind: str
    number: int
    comment_id: str | None = None


@dataclass(frozen=True)
class _ItemResult:
    processed: bool
    removals: tuple[_Removal, ...]


def _candidates(gh: Any) -> tuple[list[_Candidate], bool]:
    candidates: list[_Candidate] = []
    complete = True
    try:
        issues = gh.issue_list(state="open")
    except Exception as exc:  # noqa: BLE001 - a failed read is retried next pass
        logger.warning("cloud_session_footer: open-issue list read failed: %s", exc)
        issues = []
        complete = False
    try:
        prs = gh.pr_list()
    except Exception as exc:  # noqa: BLE001 - a failed read is retried next pass
        logger.warning("cloud_session_footer: open-PR list read failed: %s", exc)
        prs = []
        complete = False
    for kind, rows in (("issue", issues), ("pr", prs)):
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            try:
                number = int(row.get("number"))
            except (TypeError, ValueError):
                continue
            updated_at = row.get("updatedAt")
            candidates.append(
                _Candidate(kind, number, updated_at if isinstance(updated_at, str) else None)
            )
    return candidates, complete


def _write_pr_body_file(state_file: Path, number: int, body: str) -> Path:
    path = state_file.parent / f".cloud-footer-pr-{number}-{uuid.uuid4().hex}.md"
    write_text_atomic(path, body)
    return path


def _edit_pr_body(gh: Any, state_file: Path, number: int, body: str) -> bool:
    path: Path | None = None
    try:
        path = _write_pr_body_file(state_file, number, body)
        gh.pr_edit(number, path)
        return True
    except Exception as exc:  # noqa: BLE001 - edit failures are retried next pass
        logger.warning("cloud_session_footer: PR #%d body edit failed: %s", number, exc)
        return False
    finally:
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("cloud_session_footer: temporary PR body file remained: %s", path)


def _scan_item(gh: Any, state_file: Path, candidate: _Candidate) -> _ItemResult:
    try:
        if candidate.kind == "issue":
            view = gh.issue_view(candidate.number, fields=ISSUE_FOOTER_VIEW_FIELDS)
        else:
            view = gh.pr_view(candidate.number, fields=PR_FOOTER_VIEW_FIELDS)
    except Exception as exc:  # noqa: BLE001 - read failures are retried next pass
        logger.warning(
            "cloud_session_footer: %s #%d view read failed: %s",
            candidate.kind,
            candidate.number,
            exc,
        )
        return _ItemResult(False, ())
    if not isinstance(view, dict):
        logger.warning(
            "cloud_session_footer: %s #%d view read returned %s",
            candidate.kind,
            candidate.number,
            type(view).__name__,
        )
        return _ItemResult(False, ())
    if str(view.get("state", "")).upper() != "OPEN":
        return _ItemResult(True, ())

    removals: list[_Removal] = []
    failed = False
    body = view.get("body")
    if view.get("viewerDidAuthor") is True and isinstance(body, str):
        stripped = strip_cloud_session_footer(body)
        if stripped is not None:
            if candidate.kind == "issue":
                try:
                    edited = bool(gh.edit_issue_body(candidate.number, stripped))
                except Exception as exc:  # noqa: BLE001 - retried next pass
                    logger.warning(
                        "cloud_session_footer: issue #%d body edit failed: %s",
                        candidate.number,
                        exc,
                    )
                    edited = False
            else:
                edited = _edit_pr_body(gh, state_file, candidate.number, stripped)
            if edited:
                removals.append(_Removal(f"{candidate.kind}_body", candidate.number))
            else:
                failed = True

    comments = view.get("comments")
    for comment in comments if isinstance(comments, list) else []:
        if not isinstance(comment, dict) or comment.get("viewerDidAuthor") is not True:
            continue
        comment_body = comment.get("body")
        comment_id = comment.get("id")
        if not isinstance(comment_body, str) or not isinstance(comment_id, str) or not comment_id:
            continue
        stripped = strip_cloud_session_footer(comment_body)
        if stripped is None:
            continue
        try:
            edited = bool(gh.edit_issue_comment(comment_id, stripped))
        except Exception as exc:  # noqa: BLE001 - retried next pass
            logger.warning(
                "cloud_session_footer: %s #%d comment edit failed: %s",
                candidate.kind,
                candidate.number,
                exc,
            )
            edited = False
        if edited:
            removals.append(
                _Removal(f"{candidate.kind}_comment", candidate.number, comment_id=comment_id)
            )
        else:
            failed = True
    return _ItemResult(not failed, tuple(removals))


def scan_cloud_session_footers(app: Any, *, state_file: Path) -> None:
    """Scan open issues/PRs whose cursor moved and strip matching footer tails."""
    candidates, complete = _candidates(app.gh)
    with state_lock(state_file):
        state = load_state(state_file)
        scan_state = state.get(_STATE_KEY)
        prior_items = scan_state.get("items", {}) if isinstance(scan_state, dict) else {}
        if not isinstance(prior_items, dict):
            prior_items = {}
        prior = dict(prior_items)

    current_keys = {f"{c.kind}:{c.number}" for c in candidates}
    next_items = {
        key: value for key, value in prior.items() if not complete or key in current_keys
    }
    removals: list[_Removal] = []
    changed = next_items != prior

    for candidate in candidates:
        key = f"{candidate.kind}:{candidate.number}"
        if candidate.updated_at is not None and next_items.get(key) == candidate.updated_at:
            continue
        result = _scan_item(app.gh, state_file, candidate)
        removals.extend(result.removals)
        if result.processed and candidate.updated_at is not None:
            if next_items.get(key) != candidate.updated_at:
                next_items[key] = candidate.updated_at
                changed = True
        elif key not in next_items:
            changed = True

    if not removals and not changed:
        return

    repo = getattr(getattr(app, "repo_root", None), "name", "") or getattr(
        getattr(app, "write_gate", None), "repo", ""
    )
    with state_lock(state_file):
        state = load_state(state_file)
        state[_STATE_KEY] = {"items": next_items}
        for removal in removals:
            payload: dict[str, Any] = {
                "repo": repo,
                "item_kind": removal.item_kind,
                "number": removal.number,
            }
            if removal.comment_id is not None:
                payload["comment_id"] = removal.comment_id
            state = app._record_event(
                state,
                # event-consumer: audit-only -- the edit is the remedy; this is the audit record
                EVENT_KIND,
                payload,
            )
        app.write_gate.save_state(state)
