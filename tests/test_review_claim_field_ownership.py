"""Ratchet: hand-written Review claim fields only move into ``review_claim``.

The scan is deliberately syntactic and two-way exact: every literal claim-field
write outside the owning package is counted, so removing one must lower its
file's pin in the same change and adding one must be justified where it lands.
"""

from __future__ import annotations

import ast
from pathlib import Path

import charlie_work
from _src_ast import parsed, source_files, source_text
from charlie_work.review_claim import CLAIM_FIELDS, REARM_FIELDS
from charlie_work.unescalate_reset_fields import UNESCALATE_PR_RESET_FIELDS

PACKAGE_ROOT = Path(charlie_work.__file__).resolve().parent

PINNED: dict[str, int] = {
    # Resume metadata re-stamps the dispatched Reviewer identity.
    "devin_review_resume.py": 3,
    # The reap compare-and-set writes and clears review_reaped_for; the other
    # two literals copy review-effort telemetry into session metrics.
    "orchestration/misc_review_verdicts.py": 4,
    # The operator re-dispatch command resets the attempt count.
    "orchestration/state_operator_commands.py": 1,
    # The dry-run claim scan report literal names the Reviewer pid field.
    "orchestration/state_review_reap.py": 1,
    # Issue #3583: measured owner. LaunchAbandoned covers the claim rollback
    # but not the harness-auth classifier's reset of the three death-streak
    # counters and turn-limit summary latch, so those four writes remain here.
    "review_harness_auth.py": 4,
    # The release primitive's six literal None writes.
    "state.py": 6,
}


def _claim_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value if node.value in CLAIM_FIELDS else None
    return None


def _scan_file(path: Path) -> int:
    tree = parsed(path)
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            count += sum(1 for key in node.keys if key is not None and _claim_key(key))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            count += 1 if _claim_key(node.slice) else 0
    return count


def _scan_tree(root: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in source_files(root):
        relative = path.relative_to(root).as_posix()
        if relative.startswith("review_claim/"):
            continue
        text = source_text(path)
        if not any(field in text for field in CLAIM_FIELDS):
            continue
        count = _scan_file(path)
        if count:
            counts[relative] = count
    return counts


def _violations(counts: dict[str, int], pinned: dict[str, int]) -> list[str]:
    problems: list[str] = []
    for relative in sorted(set(counts) | set(pinned)):
        actual = counts.get(relative, 0)
        expected = pinned.get(relative, 0)
        if actual != expected:
            problems.append(
                f"{relative}: {actual} claim-field write(s), pinned at {expected} -- "
                "lower the entry in the same PR when you remove a write; "
                "raise or add one only with a comment citing the issue that needs it."
            )
    return problems


def test_claim_field_writes_match_the_pinned_census() -> None:
    problems = _violations(_scan_tree(PACKAGE_ROOT), PINNED)
    assert not problems, "\n".join(problems)


def test_final_owner_set_is_pinned() -> None:
    assert set(PINNED) == {
        "devin_review_resume.py",
        "orchestration/misc_review_verdicts.py",
        "orchestration/state_operator_commands.py",
        "orchestration/state_review_reap.py",
        "review_harness_auth.py",
        "state.py",
    }


def test_scanner_counts_dict_keys_and_subscript_stores(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text(
        """
record = {"review_dispatch_status": "review_dispatch_pending", "unrelated": 1}
record["review_dispatch_attempt_count"] = 2
del record["review_dispatch_error"]
payload = {"nested": {"reviewer_pid": None}}
read_only = record["reviewer_process_start_time"]
record["not_a_claim_field"] = 0
""",
        encoding="utf-8",
    )
    (tmp_path / "review_claim").mkdir()
    (tmp_path / "review_claim" / "owned.py").write_text(
        'fields = {"review_dispatch_status": "review_dispatch_pending"}\n', encoding="utf-8"
    )

    assert _scan_tree(tmp_path) == {"sample.py": 4}


def test_scanner_finds_reviewer_identity_only_claim_writes(tmp_path: Path) -> None:
    (tmp_path / "identity.py").write_text(
        "def clear(record):\n"
        '    record["reviewer_pid"] = None\n'
        '    record["reviewer_process_start_time"] = None\n',
        encoding="utf-8",
    )

    source = (tmp_path / "identity.py").read_text(encoding="utf-8")
    assert "review_" not in source
    assert _scan_tree(tmp_path) == {"identity.py": 2}


def test_scanner_fails_a_new_file(tmp_path: Path) -> None:
    (tmp_path / "new_lane.py").write_text(
        'def reap(record):\n    record["review_dispatch_attempt_count"] = 0\n', encoding="utf-8"
    )

    problems = _violations(_scan_tree(tmp_path), {})

    assert len(problems) == 1
    assert "new_lane.py: 1 claim-field write(s), pinned at 0" in problems[0]
    assert "lower the entry in the same PR" in problems[0]
    assert "comment citing the issue" in problems[0]


def test_rearm_fields_are_reset_by_unescalate() -> None:
    assert REARM_FIELDS <= set(UNESCALATE_PR_RESET_FIELDS)
