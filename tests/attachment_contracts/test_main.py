from __future__ import annotations

from pathlib import Path

from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.__main__ import main
from charlie_work.attachment_contracts.baseline import BASELINE_DIRNAME, generate
from charlie_work.attachment_contracts.check import check_tree
from charlie_work.attachment_contracts.excludes import load_excludes
from charlie_work.attachment_contracts.archetypes import scan_tree
from charlie_work.attachment_contracts.outliers import saturate_all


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


def _freeze_baseline(root: Path, generated_at: str = "t1") -> None:
    excludes = load_excludes(root)
    scan = scan_tree(root, excludes)
    kinds = sorted({p.kind for p in scan.points})
    verdicts = saturate_all(scan.points, kinds)
    document = generate(verdicts, generated_by="test", generated_at=generated_at, floor=4)
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def _load_baseline(root: Path) -> dict:
    return baseline_dir.load(root / BASELINE_DIRNAME)


def test_baseline_refreeze_recomputes_kind_stats_and_passes_check_tree(
    tmp_path: Path, capsys
) -> None:
    _build_freeze_repo(tmp_path)
    _freeze_baseline(tmp_path)

    previous = _load_baseline(tmp_path)
    assert previous["kind_stats"]["class"]["boundary"] == 17.0

    for name, count in (("M9", 9), ("M10", 10), ("M11", 11), ("Huge", 50)):
        (tmp_path / "src" / "pkg" / f"{name.lower()}.py").write_text(
            _class_source(name, count), encoding="utf-8"
        )

    rc = main(["baseline", "--refreeze", "--root", str(tmp_path)])

    assert rc == 0
    assert "refrozen baseline written" in capsys.readouterr().out

    refrozen = _load_baseline(tmp_path)
    assert refrozen["generated_at"] != "t1"
    assert refrozen["kind_stats"]["class"] == {
        "q3": 11.0,
        "iqr": 8.0,
        "boundary": 23.0,
        "population": 12,
    }
    assert [e["identity"] for e in refrozen["entries"]] == ["Huge"]

    findings = check_tree(tmp_path, previous_baseline_document=previous)
    assert findings == []


def test_baseline_refreeze_without_existing_baseline_fails(tmp_path: Path, capsys) -> None:
    _build_freeze_repo(tmp_path)

    rc = main(["baseline", "--refreeze", "--root", str(tmp_path)])

    assert rc == 1
    assert "no baseline" in capsys.readouterr().err
    assert baseline_dir.find_baseline(tmp_path) is None
