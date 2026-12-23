from __future__ import annotations

import re
from pathlib import Path

import pytest

AUDIT_PATH = (
    Path(__file__).resolve().parents[1] / "docs" / "audits" / "issue-805-unescalation-audit.md"
)

EXPECTED_PRS = {540, 531, 503, 584, 585, 637, 630}

VALID_VERDICTS = {"SPURIOUS", "SUBSTANTIVE", "INSUFFICIENT-EVIDENCE"}


def _read_audit() -> str:
    return AUDIT_PATH.read_text(encoding="utf-8")


def _parse_table_verdicts(text: str) -> dict[int, str]:
    verdicts: dict[int, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\|\s*(\d{3})\s*\|[^|]*\|[^|]*\|\s*(\w[\w-]*)\s*\|", line)
        if m:
            pr = int(m.group(1))
            verdict = m.group(2)
            if pr in EXPECTED_PRS and verdict in VALID_VERDICTS:
                verdicts[pr] = verdict
    return verdicts


def _parse_section_verdicts(text: str) -> dict[int, str]:
    verdicts: dict[int, str] = {}
    for m in re.finditer(
        r"^### PR (\d{3}) \(issue #\d+\)\s*—\s*(\w[\w-]*)\s*$",
        text,
        re.MULTILINE,
    ):
        pr = int(m.group(1))
        verdict = m.group(2)
        if pr in EXPECTED_PRS and verdict in VALID_VERDICTS:
            verdicts[pr] = verdict
    return verdicts


def _section_text(text: str, pr: int) -> str:
    pattern = rf"### PR {pr} \(issue #\d+\).*?^---"
    m = re.search(pattern, text, re.DOTALL | re.MULTILINE)
    assert m is not None, f"No section found for PR {pr}"
    return m.group(0)


@pytest.fixture(scope="module")
def audit_text() -> str:
    return _read_audit()


class TestAuditCoverage:
    def test_all_7_prs_in_table(self, audit_text: str) -> None:
        verdicts = _parse_table_verdicts(audit_text)
        assert set(verdicts) == EXPECTED_PRS, (
            f"Table is missing PRs: {EXPECTED_PRS - set(verdicts)}"
        )

    def test_all_7_prs_have_sections(self, audit_text: str) -> None:
        verdicts = _parse_section_verdicts(audit_text)
        assert set(verdicts) == EXPECTED_PRS, (
            f"Sections missing for PRs: {EXPECTED_PRS - set(verdicts)}"
        )

    def test_table_and_section_verdicts_agree(self, audit_text: str) -> None:
        table = _parse_table_verdicts(audit_text)
        sections = _parse_section_verdicts(audit_text)
        assert table == sections, f"Table verdicts {table} != section verdicts {sections}"


class TestVerdictHonesty:
    @pytest.mark.parametrize("pr", sorted(EXPECTED_PRS))
    def test_spurious_row_has_independent_verification(self, audit_text: str, pr: int) -> None:
        verdicts = _parse_section_verdicts(audit_text)
        if verdicts.get(pr) != "SPURIOUS":
            pytest.skip(f"PR {pr} is {verdicts.get(pr)}, not SPURIOUS")
        section = _section_text(audit_text, pr)
        assert "git show" in section, (
            f"PR {pr} is SPURIOUS but the section has no independent "
            f"``git show`` verification — citing an operator review as "
            f"this audit's verification is a manufactured SPURIOUS "
            f"(issue #805 acceptance criterion 1)."
        )

    def test_pr_585_is_insufficient_evidence(self, audit_text: str) -> None:
        verdicts = _parse_section_verdicts(audit_text)
        assert verdicts[585] == "INSUFFICIENT-EVIDENCE", (
            f"PR 585 verdict is {verdicts[585]}, expected INSUFFICIENT-EVIDENCE"
        )

    def test_pr_585_section_does_not_claim_independent_verification(self, audit_text: str) -> None:
        section = _section_text(audit_text, 585)
        assert "did not independently" in section.lower(), (
            "PR 585 section must state the audit did not independently verify, "
            "not present the operator's self-report as this audit's verification."
        )


class TestHeadlineConsistency:
    def test_headline_mentions_insufficient_evidence_count(self, audit_text: str) -> None:
        verdicts = _parse_table_verdicts(audit_text)
        ie_count = sum(1 for v in verdicts.values() if v == "INSUFFICIENT-EVIDENCE")
        headline = audit_text.split("## Headline result")[1].split("##")[0]
        if ie_count > 0:
            assert "INSUFFICIENT-EVIDENCE" in headline, (
                f"{ie_count} row(s) are INSUFFICIENT-EVIDENCE but the headline "
                f"does not mention it — the count is inconsistent."
            )
            assert "confirmed" in headline.lower(), (
                "Headline must qualify the count as 'confirmed' when some rows "
                "are INSUFFICIENT-EVIDENCE (indeterminate), not claim all 7."
            )

    def test_headline_spurious_count_matches_table(self, audit_text: str) -> None:
        verdicts = _parse_table_verdicts(audit_text)
        spurious_count = sum(1 for v in verdicts.values() if v == "SPURIOUS")
        headline = audit_text.split("## Headline result")[1].split("##")[0]
        m = re.search(r"(\d+)\s+adjudicated SPURIOUS", headline)
        assert m is not None, "Headline must state the SPURIOUS count"
        assert int(m.group(1)) == spurious_count, (
            f"Headline says {m.group(1)} SPURIOUS, table has {spurious_count}"
        )
