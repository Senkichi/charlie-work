from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class JunitCount:
    testcase_count: int
    suite_tests_attr: int
    internal_consistency_ok: bool


@dataclass(frozen=True)
class JunitRecordedFinding:
    kind: str
    detail: str


@dataclass(frozen=True)
class JunitRecordedResult:
    recorded: int
    collected: int
    suite_tests_attr: int
    findings: tuple[JunitRecordedFinding, ...] = ()

    @property
    def ok(self) -> bool:
        return len(self.findings) == 0


def count_junit_testcases(junit_xml: str) -> JunitCount:
    try:
        root = ET.fromstring(junit_xml)
    except ET.ParseError:
        return JunitCount(
            testcase_count=0,
            suite_tests_attr=0,
            internal_consistency_ok=False,
        )
    testcase_count = sum(1 for _ in root.iter("testcase"))
    suite_tests_attr = 0
    for suite in root.iter("testsuite"):
        attr = suite.get("tests")
        if attr is None:
            continue
        try:
            suite_tests_attr += int(attr)
        except ValueError:
            continue
    if suite_tests_attr == 0 and testcase_count > 0:
        suite_tests_attr = testcase_count
    internal_ok = testcase_count == suite_tests_attr
    return JunitCount(
        testcase_count=testcase_count,
        suite_tests_attr=suite_tests_attr,
        internal_consistency_ok=internal_ok,
    )


_COLLECTED_SUMMARY_RE = re.compile(
    r"^\s*(\d+)\s+tests?\s+(?:collected|in\s+[\d.]+s|deselected)",
    re.IGNORECASE,
)

_FILE_COUNT_RE = re.compile(r"^.+?:\s*(\d+)\s*$")


def count_collected_tests(collect_output: str) -> int:
    file_count_total = 0
    file_count_lines = 0
    node_id_lines = 0
    for raw_line in collect_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _COLLECTED_SUMMARY_RE.match(line)
        if m:
            return int(m.group(1))
        m = _FILE_COUNT_RE.match(line)
        if m:
            file_count_total += int(m.group(1))
            file_count_lines += 1
            continue
        if "::" in line:
            node_id_lines += 1
    if file_count_lines > 0:
        return file_count_total
    return node_id_lines


def compare_recorded_vs_collected(
    junit_xml: str,
    collect_output: str,
) -> JunitRecordedResult:
    return _result_from(
        count_junit_testcases(junit_xml), count_collected_tests(collect_output), ()
    )


def _result_from(
    junit: JunitCount,
    collected: int,
    extra_findings: tuple[JunitRecordedFinding, ...],
) -> JunitRecordedResult:
    findings: list[JunitRecordedFinding] = []

    if junit.testcase_count == 0 and junit.suite_tests_attr == 0:
        findings.append(
            JunitRecordedFinding(
                kind="empty_junit",
                detail=(
                    "junit document parsed but contained 0 <testcase> "
                    "elements and a 0 tests attribute -- likely a wrong "
                    "file path or an empty run, not truncation"
                ),
            )
        )
    if collected == 0:
        findings.append(
            JunitRecordedFinding(
                kind="empty_collect",
                detail=(
                    "collect-only output yielded 0 tests -- collection "
                    "failed or the wrong output was captured"
                ),
            )
        )
    if not junit.internal_consistency_ok:
        findings.append(
            JunitRecordedFinding(
                kind="junit_internal",
                detail=(
                    f"junit <testcase> count ({junit.testcase_count}) != "
                    f"<testsuite tests=...> attribute sum "
                    f"({junit.suite_tests_attr}) -- the junit writer itself "
                    f"lost records, independent of the collected comparison"
                ),
            )
        )
    if junit.testcase_count != collected:
        findings.append(
            JunitRecordedFinding(
                kind="recorded_vs_collected",
                detail=(
                    f"recorded <testcase> count ({junit.testcase_count}) != "
                    f"collected count ({collected}) -- "
                    f"{abs(junit.testcase_count - collected)} test(s) "
                    f"{'missing from junit' if junit.testcase_count < collected else 'extra in junit'}; "
                    f"under load this is the truncated-tail failure mode "
                    f"of issue #1621 (exit 0, zero failures, silent omission)"
                ),
            )
        )
    findings.extend(extra_findings)

    return JunitRecordedResult(
        recorded=junit.testcase_count,
        collected=collected,
        suite_tests_attr=junit.suite_tests_attr,
        findings=tuple(findings),
    )


def junit_testcase_keys(junit_xml: str) -> tuple[tuple[str, str], ...]:
    try:
        root = ET.fromstring(junit_xml)
    except ET.ParseError:
        return ()
    return tuple(
        (case.get("classname", ""), case.get("name", "")) for case in root.iter("testcase")
    )


def compare_recorded_vs_collected_multi(
    junit_xmls: Sequence[str],
    collect_output: str,
) -> JunitRecordedResult:
    if len(junit_xmls) == 1:
        return compare_recorded_vs_collected(junit_xmls[0], collect_output)
    counts = [count_junit_testcases(xml) for xml in junit_xmls]
    total = JunitCount(
        testcase_count=sum(c.testcase_count for c in counts),
        suite_tests_attr=sum(c.suite_tests_attr for c in counts),
        internal_consistency_ok=all(c.internal_consistency_ok for c in counts),
    )
    seen_in: Counter[tuple[str, str]] = Counter()
    for xml in junit_xmls:
        for key in set(junit_testcase_keys(xml)):
            seen_in[key] += 1
    duplicates = tuple(
        JunitRecordedFinding(
            kind="duplicate_testcase",
            detail=(
                f"{classname}::{name} recorded in {n} junit files -- two shards ran the same test"
            ),
        )
        for (classname, name), n in sorted(seen_in.items())
        if n > 1
    )
    return _result_from(total, count_collected_tests(collect_output), duplicates)


def render_gate_report(result: JunitRecordedResult) -> str:
    if result.ok:
        return (
            f"junit-recorded-check: PASSED ({result.recorded} <testcase> "
            f"elements == {result.collected} collected; suite tests attr "
            f"sum={result.suite_tests_attr})"
        )

    lines: list[str] = [
        "## Recorded-vs-collected gate (issue #1621)",
        "",
        f"Recorded (junit `<testcase>` count): {result.recorded}",
        f"Collected (pytest --collect-only): {result.collected}",
        f"Suite `tests=` attribute sum: {result.suite_tests_attr}",
        "",
        f"**{len(result.findings)} finding(s):**",
        "",
    ]
    for finding in result.findings:
        lines.append(f"- **{finding.kind}**: {finding.detail}")
    lines.append("")
    lines.append(
        "_This gate is enforcement (a step of the required 'Tests' job). "
        "A junit file that records fewer tests than were collected fails "
        "the merge even when pytest exits 0 with zero failures -- the "
        "truncated-tail failure mode of issue #1621._"
    )
    return "\n".join(lines)
