from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from charlie_work.safe_ref import require_valid_ref_name
from charlie_work.subprocess_runner import run_captured

logger = logging.getLogger(__name__)


class CrossPrRevertStatus(Enum):
    CLEAN = "clean"
    REVERT_DETECTED = "revert_detected"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True)
class CrossPrRevertResult:
    status: CrossPrRevertStatus
    reason: str | None = None

    @property
    def blocks_merge(self) -> bool:
        return self.status is not CrossPrRevertStatus.CLEAN


def detect_cross_pr_revert(
    pr: dict[str, Any],
    repo_root: Path | None,
    allow_marker: str = "allow-revert",
) -> CrossPrRevertResult:
    if not repo_root:
        return CrossPrRevertResult(CrossPrRevertStatus.CLEAN)

    repo_root_path = Path(repo_root)
    if not repo_root_path.is_dir() or not (repo_root_path / ".git").exists():
        return CrossPrRevertResult(CrossPrRevertStatus.CLEAN)

    body = str(pr.get("body") or "")
    marker_re = re.compile(
        rf"^{re.escape(allow_marker)}:\s*\S",
        re.IGNORECASE | re.MULTILINE,
    )
    if marker_re.search(body):
        return CrossPrRevertResult(CrossPrRevertStatus.CLEAN)

    head_ref = pr.get("headRefName")
    base_ref = pr.get("baseRefName")
    if not head_ref or not base_ref:
        return CrossPrRevertResult(CrossPrRevertStatus.CLEAN)

    try:
        head_ref = require_valid_ref_name(head_ref, context="detect_cross_pr_revert head_ref")
        base_ref = require_valid_ref_name(base_ref, context="detect_cross_pr_revert base_ref")

        fetch = run_captured(
            ["git", "fetch", "origin", str(head_ref), str(base_ref)],
            cwd=repo_root_path,
            timeout_seconds=60,
        )
        if not fetch.ok:
            return CrossPrRevertResult(
                CrossPrRevertStatus.UNDETERMINED,
                f"git fetch origin {head_ref} {base_ref} failed "
                f"({fetch.error or f'exit {fetch.returncode}'})",
            )

        commits = run_captured(
            [
                "git",
                "rev-list",
                "--no-merges",
                f"origin/{head_ref}",
                f"^origin/{base_ref}",
            ],
            cwd=repo_root_path,
            timeout_seconds=60,
        )
        if not commits.ok:
            return CrossPrRevertResult(
                CrossPrRevertStatus.UNDETERMINED,
                f"git rev-list origin/{head_ref} ^origin/{base_ref} failed "
                f"({commits.error or f'exit {commits.returncode}'})",
            )

        verification_incomplete = False
        for sha in commits.stdout.strip().splitlines():
            if not sha:
                continue
            subject_proc = run_captured(
                ["git", "log", "-1", "--format=%s", sha],
                cwd=repo_root_path,
                timeout_seconds=60,
            )
            if not subject_proc.ok:
                verification_incomplete = True
                continue
            subject = subject_proc.stdout.strip()
            if subject.startswith('Revert "') and subject.endswith('"'):
                original = subject[len('Revert "') : -1]
                match_proc = run_captured(
                    [
                        "git",
                        "log",
                        f"origin/{base_ref}",
                        "--format=%H",
                        "--fixed-strings",
                        "--grep",
                        original,
                    ],
                    cwd=repo_root_path,
                    timeout_seconds=60,
                )
                if not match_proc.ok:
                    verification_incomplete = True
                    continue
                for base_sha in match_proc.stdout.strip().splitlines():
                    if not base_sha:
                        continue
                    base_subject_proc = run_captured(
                        ["git", "log", "-1", "--format=%s", base_sha],
                        cwd=repo_root_path,
                        timeout_seconds=60,
                    )
                    if not base_subject_proc.ok:
                        verification_incomplete = True
                        continue
                    if base_subject_proc.stdout.strip() == original:
                        return CrossPrRevertResult(
                            CrossPrRevertStatus.REVERT_DETECTED,
                            f"PR branch contains revert commit {sha[:12]} ({subject}) which "
                            f"would silently undo base commit {base_sha[:12]}; add an explicit "
                            f"'{allow_marker}: <reason>' line to the PR body to proceed",
                        )
    except ValueError as exc:
        logger.warning("detect_cross_pr_revert ref validation failed: %s", exc)
        return CrossPrRevertResult(
            CrossPrRevertStatus.UNDETERMINED,
            f"ref validation failed: {exc}",
        )
    except OSError as exc:
        logger.warning("detect_cross_pr_revert git operation OS error: %s", exc)
        return CrossPrRevertResult(
            CrossPrRevertStatus.UNDETERMINED,
            f"OS error during git operation: {exc}",
        )

    if verification_incomplete:
        return CrossPrRevertResult(
            CrossPrRevertStatus.UNDETERMINED,
            "could not inspect every branch commit (git log non-zero exit); "
            "cross-PR revert gate not fully verified",
        )
    return CrossPrRevertResult(CrossPrRevertStatus.CLEAN)
