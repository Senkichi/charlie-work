from __future__ import annotations

import json
from pathlib import Path

from charlie_work.workflow import (
    _extract_verdict_from_text,
    _parse_review_verdict_from_files,
    _validate_review_verdict,
)

STARTED_AT = "2026-07-25T17:00:00Z"

INCIDENT_PROMPT_EXAMPLE = """## Decision output

Write your review summary to a Markdown file, then emit your final verdict as
a fenced JSON object.

```json
{
  "decision": "approved",
  "summary": "<concise summary of the review>",
  "required_changes": []
}
```
"""


def _packet(tmp_path: Path) -> Path:
    packet_dir = tmp_path / "prs" / "pr-1408"
    packet_dir.mkdir(parents=True)
    return packet_dir


def _log(tmp_path: Path, text: str = "") -> Path:
    log_path = tmp_path / "reviewer.log"
    log_path.write_text(text, encoding="utf-8")
    return log_path


def test_packet_prompt_is_never_a_verdict_source(tmp_path: Path) -> None:
    packet_dir = _packet(tmp_path)
    (packet_dir / "review-prompt.md").write_text(INCIDENT_PROMPT_EXAMPLE, encoding="utf-8")
    log_path = _log(tmp_path, "I have staged the verdict rather than emitting it.\n")

    assert _parse_review_verdict_from_files(log_path, packet_dir, STARTED_AT) is None


def test_packet_path_mentioned_by_the_reviewer_is_still_excluded(tmp_path: Path) -> None:
    packet_dir = _packet(tmp_path)
    prompt_path = packet_dir / "review-prompt.md"
    prompt_path.write_text(INCIDENT_PROMPT_EXAMPLE, encoding="utf-8")
    log_path = _log(tmp_path, f"My instructions are in {prompt_path}\n")

    assert _parse_review_verdict_from_files(log_path, packet_dir, STARTED_AT) is None


def test_reviewer_written_file_outside_the_packet_still_recovers(tmp_path: Path) -> None:
    packet_dir = _packet(tmp_path)
    review_file = tmp_path / "my-review.md"
    review_file.write_text(
        'Full review below.\n\n```json\n{"decision": "request_changes", '
        '"summary": "Unbounded serial retries in the fallback path.", '
        '"required_changes": ["Bound the retry count"]}\n```\n',
        encoding="utf-8",
    )
    log_path = _log(tmp_path, f"I wrote the full review to {review_file}\n")

    result = _parse_review_verdict_from_files(log_path, packet_dir, STARTED_AT)
    assert result is not None
    verdict, source = result
    assert verdict["decision"] == "request_changes"
    assert source == str(review_file)


def test_approved_with_no_summary_is_rejected() -> None:
    assert _validate_review_verdict({"decision": "approved", "summary": ""}) is None
    assert _validate_review_verdict({"decision": "approved", "summary": "   "}) is None


def test_unfilled_template_placeholder_summary_is_rejected() -> None:
    assert (
        _validate_review_verdict(
            {"decision": "approved", "summary": "<concise summary of the review>"}
        )
        is None
    )


def test_a_real_approval_still_validates() -> None:
    verdict = _validate_review_verdict(
        {"decision": "approved", "summary": "Clean fix, tests cover the regression."}
    )
    assert verdict is not None
    assert verdict["decision"] == "approved"
    assert verdict["required_changes"] == []


def test_incident_example_block_no_longer_parses_as_a_verdict() -> None:
    assert _extract_verdict_from_text(INCIDENT_PROMPT_EXAMPLE) is None


def test_no_orchestrator_authored_text_contains_a_parseable_verdict() -> None:
    package_root = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
    sources = sorted(package_root.joinpath("prompts").rglob("*.md")) + sorted(
        package_root.rglob("*.py")
    )
    assert sources, f"no orchestrator-authored sources found under {package_root}"

    offenders = []
    for source in sources:
        text = source.read_text(encoding="utf-8")
        if "```" not in text and "~~~" not in text:
            continue
        if _extract_verdict_from_text(text) is not None:
            offenders.append(source.relative_to(package_root).as_posix())

    assert not offenders, (
        f"orchestrator-authored file(s) contain a parseable verdict block: {offenders}. "
        "Use a non-parseable schema form instead, e.g. "
        '\'"decision": "approved" | "request_changes" | "blocked"\'.'
    )


def test_rescue_prompt_example_is_already_non_parseable() -> None:
    from charlie_work import rescue

    source = Path(rescue.__file__).read_text(encoding="utf-8")
    assert '"approved" | "request_changes" | "blocked"' in source
    assert _extract_verdict_from_text(source) is None


def test_validate_rejects_non_dict_and_bad_decision() -> None:
    assert _validate_review_verdict("approved") is None
    assert _validate_review_verdict({"decision": "lgtm", "summary": "fine"}) is None
    assert _validate_review_verdict(json.loads('{"summary": "no decision"}')) is None
