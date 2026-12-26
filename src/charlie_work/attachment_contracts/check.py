from __future__ import annotations

from pathlib import Path
from typing import Mapping

from charlie_work.attachment_contracts import baseline as baseline_mod
from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts import tamper as tamper_mod
from charlie_work.attachment_contracts.archetypes import scan_tree
from charlie_work.attachment_contracts.excludes import load_excludes
from charlie_work.attachment_contracts.model import Finding, ScanResult
from charlie_work.attachment_contracts.outliers import saturate_all, saturate_all_with_fences
from charlie_work.attachment_contracts.redirect import suggest

_SEVERITY_RANK: dict[str, int] = {"error": 0, "block": 1, "advise": 2}


def _parse_failure_finding(path: str) -> Finding:
    return Finding(
        severity="error",
        file=path,
        identity=path,
        message=f"G6: {path} failed to parse; findings for this file cannot be trusted.",
        redirect=None,
    )


def _enrich_with_redirect(finding: Finding, scan: ScanResult) -> Finding:
    point = next(
        (p for p in scan.points if p.file == finding.file and p.identity == finding.identity),
        None,
    )
    if point is None:
        return finding
    redirect = suggest(point, scan)
    message = (
        f"{finding.message} Redirect new growth to {redirect.destination}: {redirect.rationale}"
    )
    return Finding(
        severity=finding.severity,
        file=finding.file,
        identity=finding.identity,
        message=message,
        redirect=redirect.destination,
    )


def check_tree(
    root: Path,
    *,
    content_overrides: Mapping[str, str] | None = None,
    previous_baseline_document: dict[str, object] | None = None,
) -> list[Finding]:
    excludes = load_excludes(root)
    scan = scan_tree(root, excludes, content_overrides=content_overrides)

    findings: list[Finding] = [_parse_failure_finding(pf) for pf in scan.parse_failures]

    baseline_path = baseline_dir.find_baseline(root)
    if baseline_path is not None:
        try:
            document = baseline_dir.load(baseline_path)
        except baseline_mod.TamperError as exc:
            findings.append(
                Finding(
                    severity="error",
                    file=baseline_path.name,
                    identity=baseline_path.name,
                    message=f"tamper: baseline store is structurally invalid: {exc}",
                    redirect=None,
                )
            )
        else:
            kind_stats = baseline_mod.kind_stats_of(document)
            if kind_stats:
                verdicts = saturate_all_with_fences(scan.points, kind_stats)
                live_verdicts = (
                    saturate_all(scan.points, sorted({p.kind for p in scan.points}))
                    if previous_baseline_document is not None
                    else None
                )
            else:
                kinds = sorted({p.kind for p in scan.points})
                verdicts = saturate_all(scan.points, kinds)
                live_verdicts = verdicts
            compare_findings, _ratcheted = baseline_mod.compare(verdicts, document)
            findings.extend(
                _enrich_with_redirect(f, scan) if f.severity == "block" else f
                for f in compare_findings
            )
            findings.extend(tamper_mod.check_tamper(verdicts, document))
            findings.extend(
                tamper_mod.check_ratchet_tamper(
                    previous_baseline_document,
                    document,
                    live_verdicts=live_verdicts,
                    baseline_file=(
                        f"{baseline_path.name}/{baseline_dir.META_FILENAME}"
                        if baseline_path.name == baseline_mod.BASELINE_DIRNAME
                        else baseline_path.name
                    ),
                )
            )

    findings.sort(key=lambda f: (_SEVERITY_RANK.get(f.severity, 99), f.file, f.identity))
    return findings


def check_file(
    path: str,
    root: Path,
    *,
    content_overrides: Mapping[str, str] | None = None,
) -> list[Finding]:
    return [f for f in check_tree(root, content_overrides=content_overrides) if f.file == path]
