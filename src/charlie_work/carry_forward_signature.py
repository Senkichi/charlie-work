from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from charlie_work.janitor import DiffContentSignature


def stored_signature_matches(
    decision: Mapping[str, Any], live_signature: DiffContentSignature
) -> bool | None:
    reviewed_changed_lines = decision.get("reviewed_changed_lines")
    reviewed_changed_files = decision.get("reviewed_changed_files")
    if reviewed_changed_lines is None or reviewed_changed_files is None:
        return None
    return (
        tuple(reviewed_changed_lines) == live_signature.changed_lines
        and frozenset(reviewed_changed_files) == live_signature.changed_files
    )
