from __future__ import annotations

from pathlib import Path

from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.baseline import (
    BASELINE_DIRNAME,
    BASELINE_FILENAME,
    generate,
)
from charlie_work.attachment_contracts.baseline import dump as dump_legacy
from charlie_work.attachment_contracts.baseline import load as load_legacy
from charlie_work.attachment_contracts.check import check_file, check_tree
from charlie_work.attachment_contracts.excludes import load_excludes
from charlie_work.attachment_contracts.archetypes import scan_tree
from charlie_work.attachment_contracts.outliers import saturate_all

_SMALL_CLASS_TEMPLATE = """
class {name}:
{methods}
"""

_BIG_CLASS_TEMPLATE = """
class Big:
{methods}
"""


def _big_class_source(count: int) -> str:
    methods = "\n".join(f"    def m{i}x(self): pass" for i in range(count))
    return _BIG_CLASS_TEMPLATE.format(methods=methods)


def _small_class_source(name: str, count: int) -> str:
    methods = "\n".join(f"    def s{i}x(self): pass" for i in range(count))
    return _SMALL_CLASS_TEMPLATE.format(name=name, methods=methods)


def _build_repo(root: Path, big_member_count: int = 20) -> None:
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "a.py").write_text(_small_class_source("A", 2), encoding="utf-8")
    (root / "src" / "pkg" / "b.py").write_text(_small_class_source("B", 3), encoding="utf-8")
    (root / "src" / "pkg" / "c.py").write_text(_small_class_source("C", 4), encoding="utf-8")
    (root / "src" / "pkg" / "big.py").write_text(
        _big_class_source(big_member_count), encoding="utf-8"
    )


def _freeze_baseline(root: Path) -> None:
    excludes = load_excludes(root)
    scan = scan_tree(root, excludes)
    kinds = sorted({p.kind for p in scan.points})
    verdicts = saturate_all(scan.points, kinds)
    document = generate(verdicts, generated_by="test", generated_at="t", floor=4)
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def _freeze_baseline_legacy(root: Path) -> None:
    excludes = load_excludes(root)
    scan = scan_tree(root, excludes)
    kinds = sorted({p.kind for p in scan.points})
    verdicts = saturate_all(scan.points, kinds)
    document = generate(verdicts, generated_by="test", generated_at="t", floor=4)
    dump_legacy(document, root / BASELINE_FILENAME)


def _load_baseline(root: Path) -> dict:
    return baseline_dir.load(root / BASELINE_DIRNAME)


def _dump_baseline(document: dict, root: Path) -> None:
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def test_check_tree_clean_when_matching_baseline(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)

    findings = check_tree(tmp_path)

    assert findings == []


def test_check_tree_blocks_when_saturated_point_grows_past_baseline(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline(tmp_path)

    (tmp_path / "src" / "pkg" / "big.py").write_text(_big_class_source(25), encoding="utf-8")

    findings = check_tree(tmp_path)

    block_findings = [f for f in findings if f.severity == "block"]
    assert len(block_findings) == 1
    assert block_findings[0].identity == "Big"
    assert block_findings[0].file == "src/pkg/big.py"
    assert block_findings[0].redirect in (
        "src/pkg/a.py",
        "src/pkg/b.py",
        "src/pkg/c.py",
    )


def test_check_file_filters_to_requested_path(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline(tmp_path)
    (tmp_path / "src" / "pkg" / "big.py").write_text(_big_class_source(25), encoding="utf-8")

    findings = check_file("src/pkg/big.py", tmp_path)
    other_findings = check_file("src/pkg/a.py", tmp_path)

    assert len(findings) == 1
    assert findings[0].file == "src/pkg/big.py"
    assert other_findings == []


def test_check_tree_g6_parse_failure_is_error_finding_never_silent(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)
    (tmp_path / "src" / "pkg" / "broken.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )

    findings = check_tree(tmp_path)

    parse_findings = [f for f in findings if f.file == "src/pkg/broken.py"]
    assert len(parse_findings) == 1
    assert parse_findings[0].severity == "error"
    assert "G6" in parse_findings[0].message


def test_check_file_g6_parse_failure_surfaces_for_single_file(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)
    (tmp_path / "src" / "pkg" / "broken.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )

    findings = check_file("src/pkg/broken.py", tmp_path)

    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "G6" in findings[0].message


def test_check_tree_no_baseline_yields_no_block_findings(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)

    findings = check_tree(tmp_path)

    assert all(f.severity != "block" for f in findings)


def test_check_tree_new_saturated_ap_with_existing_baseline_blocks(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=8)
    _freeze_baseline(tmp_path)

    (tmp_path / "src" / "pkg" / "new_big.py").write_text(
        _big_class_source(50).replace("class Big:", "class NewBig:"), encoding="utf-8"
    )

    findings = check_tree(tmp_path)

    block_findings = [f for f in findings if f.severity == "block"]
    assert len(block_findings) == 1
    assert block_findings[0].identity == "NewBig"
    assert block_findings[0].file == "src/pkg/new_big.py"


def test_check_tree_tamper_detects_hand_raised_baseline(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline(tmp_path)

    document = _load_baseline(tmp_path)
    document["entries"][0]["member_count"] = 999
    _dump_baseline(document, tmp_path)

    findings = check_tree(tmp_path)

    tamper_findings = [f for f in findings if f.severity == "error" and "tamper" in f.message]
    assert len(tamper_findings) == 1


def _class_source(name: str, count: int) -> str:
    methods = "\n".join(f"    def m{i}x(self): pass" for i in range(count))
    return f"\nclass {name}:\n{methods}\n"


def _build_freeze_repo(root: Path) -> None:
    (root / "src" / "pkg").mkdir(parents=True)
    for name, count in (
        ("A", 1),
        ("B", 2),
        ("C", 3),
        ("D", 4),
        ("E", 6),
        ("F", 8),
        ("P", 16),
        ("Big", 20),
    ):
        (root / "src" / "pkg" / f"{name.lower()}.py").write_text(
            _class_source(name, count), encoding="utf-8"
        )


def test_check_tree_frozen_fence_keeps_findings_stable_when_median_module_added(
    tmp_path: Path,
) -> None:
    _build_freeze_repo(tmp_path)
    _freeze_baseline(tmp_path)

    document = _load_baseline(tmp_path)
    assert "kind_stats" in document
    assert document["kind_stats"]["class"]["boundary"] == 17.0
    assert [e["identity"] for e in document["entries"]] == ["Big"]

    (tmp_path / "src" / "pkg" / "median.py").write_text(
        _class_source("Median", 8), encoding="utf-8"
    )

    findings = check_tree(tmp_path)

    block_findings = [f for f in findings if f.severity == "block"]
    assert block_findings == [], (
        "frozen fence must not surface a block finding for the unchanged P "
        f"(got {[f.identity for f in block_findings]})"
    )


def test_check_tree_live_fence_positive_control_when_kind_stats_absent(
    tmp_path: Path,
) -> None:
    _build_freeze_repo(tmp_path)
    _freeze_baseline(tmp_path)

    document = _load_baseline(tmp_path)
    document.pop("kind_stats", None)
    _dump_baseline(document, tmp_path)

    (tmp_path / "src" / "pkg" / "median.py").write_text(
        _class_source("Median", 8), encoding="utf-8"
    )

    findings = check_tree(tmp_path)

    block_findings = [f for f in findings if f.severity == "block"]
    p_findings = [f for f in block_findings if f.identity == "P"]
    assert len(p_findings) == 1, (
        "positive control: live recomputation must surface a spurious block "
        "for the unchanged P when the fence is not frozen"
    )
    assert p_findings[0].file == "src/pkg/p.py"


def test_check_tree_flags_forged_kind_stats_with_bumped_generated_at(
    tmp_path: Path,
) -> None:
    _build_freeze_repo(tmp_path)
    _freeze_baseline(tmp_path)

    previous_document = _load_baseline(tmp_path)
    assert previous_document["kind_stats"]["class"]["boundary"] == 17.0

    forged = _load_baseline(tmp_path)
    forged["kind_stats"]["class"]["boundary"] = 1000.0
    forged["generated_at"] = "t-forged"
    _dump_baseline(forged, tmp_path)

    assert check_tree(tmp_path) == []

    findings = check_tree(tmp_path, previous_baseline_document=previous_document)

    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].file == ".attachment-budgets/meta.json"
    assert findings[0].identity == "kind_stats:class"
    assert "tamper" in findings[0].message
    assert "17.0" in findings[0].message and "1000.0" in findings[0].message


def test_check_tree_on_legacy_single_file_layout(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline_legacy(tmp_path)
    assert not (tmp_path / BASELINE_DIRNAME).exists()

    assert check_tree(tmp_path) == []

    (tmp_path / "src" / "pkg" / "big.py").write_text(_big_class_source(25), encoding="utf-8")
    findings = check_tree(tmp_path)

    block_findings = [f for f in findings if f.severity == "block"]
    assert len(block_findings) == 1
    assert block_findings[0].identity == "Big"


def test_check_tree_legacy_tamper_still_detected(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline_legacy(tmp_path)

    document = load_legacy(tmp_path / BASELINE_FILENAME)
    document["entries"][0]["member_count"] = 999
    dump_legacy(document, tmp_path / BASELINE_FILENAME)

    findings = check_tree(tmp_path)

    tamper_findings = [f for f in findings if f.severity == "error" and "tamper" in f.message]
    assert len(tamper_findings) == 1


def test_check_tree_malformed_directory_baseline_is_error_finding(tmp_path: Path) -> None:
    _build_repo(tmp_path, big_member_count=20)
    _freeze_baseline(tmp_path)
    (tmp_path / BASELINE_DIRNAME / "meta.json").write_text("not json {{{", encoding="utf-8")

    findings = check_tree(tmp_path)

    error_findings = [f for f in findings if f.severity == "error" and "tamper" in f.message]
    assert len(error_findings) == 1
    assert error_findings[0].file == BASELINE_DIRNAME
