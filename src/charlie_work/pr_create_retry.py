from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Protocol

from .github import GitHubError

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_SECONDS = 10.0
_BACKOFF_MULTIPLIER = 3.0


def _default_sleep(seconds: float) -> None:
    time.sleep(seconds)


class PrCreator(Protocol):
    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None: ...

    def pr_list(self) -> list[dict[str, Any]]: ...

    def invalidate_list_cache(self) -> None: ...


@dataclass(frozen=True)
class PrCreateRetryResult:
    ok: bool
    pr_number: int | None
    adopted_existing: bool
    attempts: int
    error: str | None


class PrecheckStatus(Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    PRECHECK_FAILED = "precheck_failed"


def _find_pr_for_head(gh: PrCreator, head: str) -> tuple[PrecheckStatus, int | None]:
    pr_list = getattr(gh, "pr_list", None)
    if pr_list is None:
        return (PrecheckStatus.NOT_FOUND, None)
    try:
        prs = pr_list()
    except GitHubError:
        return (PrecheckStatus.PRECHECK_FAILED, None)
    except Exception:
        return (PrecheckStatus.NOT_FOUND, None)
    for pr in prs:
        if pr.get("headRefName") == head:
            number = pr.get("number")
            if isinstance(number, int):
                return (PrecheckStatus.FOUND, number)
    return (PrecheckStatus.NOT_FOUND, None)


def _should_block_create_after_precheck_failure(status: PrecheckStatus, attempts: int) -> bool:
    return status is PrecheckStatus.PRECHECK_FAILED and attempts > 0


def create_pr_with_retry(
    gh: PrCreator,
    *,
    head: str,
    base: str,
    title: str,
    body: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_seconds: float = DEFAULT_BASE_SECONDS,
    sleep_fn: Callable[[float], None] | None = None,
) -> PrCreateRetryResult:
    last_error: str | None = None
    attempts = 0
    resolved_sleep_fn = sleep_fn if sleep_fn is not None else _default_sleep

    for attempt in range(max_retries + 1):
        if attempt > 0:
            try:
                gh.invalidate_list_cache()
            except Exception:
                pass
            status, existing = _find_pr_for_head(gh, head)
            if status is PrecheckStatus.FOUND:
                logger.info(
                    "gh pr create: adopting existing PR #%d for head=%s instead of retrying "
                    "(previous attempt's outcome was ambiguous)",
                    existing,
                    head,
                )
                return PrCreateRetryResult(
                    ok=True,
                    pr_number=existing,
                    adopted_existing=True,
                    attempts=attempts,
                    error=None,
                )

            delay = base_seconds * (_BACKOFF_MULTIPLIER ** (attempt - 1))

            if _should_block_create_after_precheck_failure(status, attempts):
                logger.warning(
                    "gh pr create: duplicate-PR precheck failed (attempt %d/%d, head=%s) "
                    "with a create already in flight this invocation -- not retrying blind; "
                    "consuming the attempt and re-checking next time instead",
                    attempt,
                    max_retries + 1,
                    head,
                )
                resolved_sleep_fn(delay)
                continue

            logger.warning(
                "gh pr create failed (attempt %d/%d, head=%s): %s; retrying in %gs",
                attempt,
                max_retries + 1,
                head,
                last_error,
                delay,
            )
            resolved_sleep_fn(delay)

        attempts += 1
        pr_number = gh.pr_create(head=head, base=base, title=title, body=body)
        if pr_number is not None:
            return PrCreateRetryResult(
                ok=True,
                pr_number=pr_number,
                adopted_existing=False,
                attempts=attempts,
                error=None,
            )
        last_error = "gh pr create failed or returned no PR number"

    return PrCreateRetryResult(
        ok=False,
        pr_number=None,
        adopted_existing=False,
        attempts=attempts,
        error=last_error,
    )
