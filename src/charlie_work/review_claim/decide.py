"""Pure Review claim decisions.

``step`` maps one claim step to the exact field writes it implies. It performs
no I/O and reads no clock; callers supply both the record projection and any
timestamps inside the step value.
"""

from charlie_work.review_claim.model import Any, Mapping, ClaimChange, ClaimStep
from charlie_work.state import without_review_dispatch_claim

__all__ = ["step"]


def step(record: Mapping[str, Any], s: ClaimStep) -> ClaimChange:
    """Decide the field writes for one Review claim step."""
    n = int(record.get("review_dispatch_attempt_count", 0))
    fields = dict(without_review_dispatch_claim({}))
    if n > 0:
        fields["review_dispatch_attempt_count"] = n - 1
    return ClaimChange(fields, counted=False, refunded=n > 0, reason=None, streak=None)
