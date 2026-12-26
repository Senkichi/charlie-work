from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CollectOnlyFinding:
    kind: str
    leaf_name: str
    source_module: str | None = None
    detail: str = ""
    base_count: int | None = None
    head_count: int | None = None

    @property
    def fails_gate(self) -> bool:
        if self.kind == "added":
            return False
        if self.kind == "count_mismatch":
            return (
                self.base_count is None
                or self.head_count is None
                or self.head_count < self.base_count
            )
        return True


@dataclass(frozen=True)
class CollectOnlyResult:
    base_leaf_counts: Counter[str]
    head_leaf_counts: Counter[str]
    base_module_leaves: dict[str, Counter[str]] = field(default_factory=dict)
    head_module_leaves: dict[str, Counter[str]] = field(default_factory=dict)
    findings: tuple[CollectOnlyFinding, ...] = ()

    @property
    def failures(self) -> tuple[CollectOnlyFinding, ...]:
        return tuple(f for f in self.findings if f.fails_gate)

    @property
    def ok(self) -> bool:
        return len(self.failures) == 0


@dataclass(frozen=True)
class CollectGateExemption:
    label: str
    active: bool
    detail: str


def resolve_collect_gate_exemption(
    *,
    exemption_label: str,
    pr_number: int | None,
    pr_labels: set[str] | None,
    query_error: str | None = None,
) -> CollectGateExemption | None:
    if pr_number is None:
        return None
    if pr_labels is None:
        return CollectGateExemption(
            label=exemption_label,
            active=False,
            detail=(
                f"labels query failed for PR #{pr_number}"
                + (f": {query_error}" if query_error else "")
                + " -- exemption not granted (fail closed)"
            ),
        )
    if exemption_label in pr_labels:
        return CollectGateExemption(
            label=exemption_label,
            active=True,
            detail=f"label `{exemption_label}` present on PR #{pr_number}",
        )
    return CollectGateExemption(
        label=exemption_label,
        active=False,
        detail=f"label `{exemption_label}` not present on PR #{pr_number}",
    )


EXEMPTION_LOG_MARKER = "COLLECT-GATE-EXEMPTION v1 "

COLLECT_ONLY_GATE_CHECK_NAME = "Collect-only gate"


def exemption_log_marker(
    exemption: CollectGateExemption,
    waived: Sequence[CollectOnlyFinding],
    head_sha: str | None = None,
) -> str:
    payload = {
        "v": 1,
        "label": exemption.label,
        "active": exemption.active,
        "detail": exemption.detail,
        "head_sha": head_sha,
        "waived": [
            {
                "kind": f.kind,
                "leaf_name": f.leaf_name,
                "source_module": f.source_module,
            }
            for f in waived
        ],
    }
    return EXEMPTION_LOG_MARKER + json.dumps(payload, separators=(",", ":"), sort_keys=True)


def parse_exemption_log_marker(log_text: str) -> dict[str, Any] | None:
    payload: Any = None
    for line in log_text.splitlines():
        idx = line.find(EXEMPTION_LOG_MARKER)
        if idx == -1:
            continue
        try:
            candidate = json.loads(line[idx + len(EXEMPTION_LOG_MARKER) :])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    return payload


def parse_collect_only_output(output: str) -> list[str]:
    node_ids: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.rstrip("\r\n").strip()
        if not line:
            continue
        if "::" not in line:
            continue
        idx = line.index("::")
        module_part = line[:idx].replace("\\", "/")
        leaf_part = line[idx:]
        node_ids.append(module_part + leaf_part)
    return node_ids


def extract_leaf_name(node_id: str) -> tuple[str, str] | None:
    idx = node_id.find("::")
    if idx == -1:
        return None
    module_path = node_id[:idx]
    leaf_name = node_id[idx + 2 :]
    return module_path, leaf_name


def collect_leaf_names(
    output: str,
) -> tuple[Counter[str], dict[str, Counter[str]]]:
    node_ids = parse_collect_only_output(output)
    leaf_counts: Counter[str] = Counter()
    module_leaves: dict[str, Counter[str]] = {}
    for nid in node_ids:
        parts = extract_leaf_name(nid)
        if parts is None:
            continue
        module_path, leaf_name = parts
        leaf_counts[leaf_name] += 1
        module_leaves.setdefault(module_path, Counter())[leaf_name] += 1
    return leaf_counts, module_leaves


_TESTS_PREFIX = "tests/"


def _is_under_tests(module_path: str) -> bool:
    return module_path.startswith(_TESTS_PREFIX)


def compare_collect_only(base_output: str, head_output: str) -> CollectOnlyResult:
    base_leaf_counts, base_module_leaves = collect_leaf_names(base_output)
    head_leaf_counts, head_module_leaves = collect_leaf_names(head_output)

    findings: list[CollectOnlyFinding] = []

    for leaf in sorted(set(base_leaf_counts) | set(head_leaf_counts)):
        bc = base_leaf_counts.get(leaf, 0)
        hc = head_leaf_counts.get(leaf, 0)
        if bc == hc:
            continue
        if bc == 0:
            kind = "added"
            detail = f"leaf name present at head but not at base (base count=0, head count={hc})"
        elif hc == 0:
            kind = "removed"
            detail = f"leaf name present at base but not at head (base count={bc}, head count=0)"
        else:
            kind = "count_mismatch"
            detail = f"base count={bc}, head count={hc}"
        findings.append(
            CollectOnlyFinding(
                kind=kind,
                leaf_name=leaf,
                base_count=bc,
                head_count=hc,
                detail=detail,
            )
        )

    for module_path in sorted(base_module_leaves):
        if not _is_under_tests(module_path):
            continue
        base_mod = base_module_leaves[module_path]
        head_mod = head_module_leaves.get(module_path, Counter())
        removed_from_module = base_mod - head_mod
        for leaf in sorted(removed_from_module):
            removed_count = removed_from_module[leaf]
            sibling_count = 0
            for other_path, other_leaves in head_module_leaves.items():
                if other_path == module_path:
                    continue
                if not _is_under_tests(other_path):
                    continue
                sibling_count += other_leaves.get(leaf, 0)
            if sibling_count < removed_count:
                findings.append(
                    CollectOnlyFinding(
                        kind="missing_sibling",
                        leaf_name=leaf,
                        source_module=module_path,
                        detail=(
                            f"leaf removed from {module_path} "
                            f"(removed count={removed_count}) but only "
                            f"{sibling_count} reappearance(s) in sibling "
                            f"modules under tests/"
                        ),
                    )
                )

    return CollectOnlyResult(
        base_leaf_counts=base_leaf_counts,
        head_leaf_counts=head_leaf_counts,
        base_module_leaves=base_module_leaves,
        head_module_leaves=head_module_leaves,
        findings=tuple(findings),
    )


def _render_finding_line(finding: CollectOnlyFinding) -> str:
    if finding.kind == "missing_sibling":
        return (
            f"- **{finding.kind}**: `{finding.leaf_name}` removed from "
            f"`{finding.source_module}` -- {finding.detail}"
        )
    return f"- **{finding.kind}**: `{finding.leaf_name}` -- {finding.detail}"


def render_gate_report(
    result: CollectOnlyResult,
    exemption: CollectGateExemption | None = None,
) -> str:
    base_total = sum(result.base_leaf_counts.values())
    head_total = sum(result.head_leaf_counts.values())

    def _exemption_note() -> str:
        assert exemption is not None
        return f"Operator exemption `{exemption.label}`: {exemption.detail}."

    if result.ok or (exemption is not None and exemption.active):
        waived = exemption is not None and exemption.active and bool(result.failures)
        if not result.findings:
            line = (
                f"collect-only gate: PASSED ({base_total} leaf names at base, "
                f"{head_total} at head; multisets match, all removed leaves "
                f"reappeared in siblings under tests/)"
            )
            if exemption is not None:
                line += (
                    f"\nexemption: {_exemption_note()} "
                    "Nothing to waive -- no enforced findings on this run "
                    "(a label left on a clean PR is stale and can be removed)."
                )
            return line
        reported = [f for f in result.findings if not f.fails_gate]
        if waived:
            assert exemption is not None
            lines = [
                f"collect-only gate: PASSED ({base_total} leaf names at base, "
                f"{head_total} at head; {len(result.failures)} enforced "
                f"finding(s) WAIVED by operator exemption label "
                f"`{exemption.label}`)",
                "",
            ]
            lines.extend(_render_finding_line(f) + "  *(waived)*" for f in result.failures)
        else:
            lines = [
                f"collect-only gate: PASSED ({base_total} leaf names at base, "
                f"{head_total} at head; no enforced findings)",
            ]
        if exemption is not None:
            lines.append("")
            note = f"exemption: {_exemption_note()}"
            if exemption.active and not result.failures:
                note += (
                    " Nothing to waive -- no enforced findings on this run "
                    "(a label left on a clean PR is stale and can be removed)."
                )
            lines.append(note)
        if reported:
            lines.append("")
            lines.append(f"{len(reported)} reported finding(s) (pass, not enforced):")
            lines.extend(_render_finding_line(f) for f in reported)
        return "\n".join(lines)

    failures = result.failures
    reported = [f for f in result.findings if not f.fails_gate]

    lines = [
        "## Collect-only gate (issue #1538)",
        "",
        f"Base: {base_total} leaf names",
        f"Head: {head_total} leaf names",
        "",
        f"**{len(failures)} failing finding(s):**",
        "",
    ]
    lines.extend(_render_finding_line(f) for f in failures)

    if reported:
        lines.append("")
        lines.append(f"{len(reported)} reported finding(s) (pass, not enforced):")
        lines.append("")
        lines.extend(_render_finding_line(f) for f in reported)

    if exemption is not None:
        lines.append("")
        lines.append(f"exemption: {_exemption_note()}")

    lines.append("")
    lines.append(
        "_This gate is enforcement (a required check), scoped per finding "
        "(issue #1538): `removed`, `missing_sibling`, and `count_mismatch` "
        "with head < base fail; `added` and `count_mismatch` with head > "
        "base are reported but pass. A verbatim test relocation (same leaf "
        "name, different module path) passes; a rename, deletion, dropped "
        "multiplicity, or class-wrapping dodge fails._"
    )
    return "\n".join(lines)
