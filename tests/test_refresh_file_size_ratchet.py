from __future__ import annotations

from pathlib import Path

import pytest
from _script_loader import load_script_module

from charlie_work.ratchet_baseline import load_count_baseline

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "refresh_file_size_ratchet.py"


@pytest.fixture()
def refresh_mod():
    return load_script_module(_SCRIPT_PATH, "refresh_file_size_ratchet_under_test")


def _write_baseline_dir(path: Path, data: dict[str, int]) -> None:
    for key, value in data.items():
        entry = path / (key + ".count")
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(f"{value}\n", encoding="utf-8")


def _read_baseline_dir(path: Path) -> dict[str, int]:
    return load_count_baseline(path)


def _entry_payloads(path: Path) -> list[str]:
    return sorted(p.read_text(encoding="utf-8") for p in path.rglob("*") if p.is_file())


def test_quantize_mark_rounds_up_and_preserves_exact_multiples(refresh_mod) -> None:
    q = refresh_mod.MARK_QUANTUM
    assert refresh_mod._quantize_mark(q) == q
    assert refresh_mod._quantize_mark(q + 1) == 2 * q
    assert refresh_mod._quantize_mark(2 * q - 1) == 2 * q
    assert refresh_mod._quantize_mark(26400) == 26400
    assert refresh_mod._quantize_mark(26401) == 26600
    for lines in (801, 999, 1000, 1001, 54082):
        assert refresh_mod._quantize_mark(lines) >= lines


def test_mark_quantum_matches_the_shared_test_constant(refresh_mod) -> None:
    from _ratchet_constants import MARK_QUANTUM

    assert refresh_mod.MARK_QUANTUM == MARK_QUANTUM


def test_init_writes_quantized_marks(refresh_mod, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        refresh_mod,
        "_scan_over_cap",
        lambda repo_root: {"src/charlie_work/workflow.py": 26490, "src/big.py": 801},
    )
    baseline_path = tmp_path / "file_size_ratchet_baseline"

    rc = refresh_mod._init(tmp_path, baseline_path, dry_run=False)

    assert rc == 0
    written = _read_baseline_dir(baseline_path)
    assert written == {"src/charlie_work/workflow.py": 26600, "src/big.py": 1000}
    assert not list(baseline_path.rglob("*.tmp"))


def test_init_refuses_when_baseline_exists(refresh_mod, monkeypatch, tmp_path) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(baseline_path, {"src/big.py": 1000})
    original = _entry_payloads(baseline_path)
    monkeypatch.setattr(refresh_mod, "_scan_over_cap", lambda repo_root: {"src/big.py": 900})

    rc = refresh_mod._init(tmp_path, baseline_path, dry_run=False)

    assert rc == 1
    assert _entry_payloads(baseline_path) == original


def test_lower_quantizes_and_only_lowers(refresh_mod, monkeypatch, tmp_path) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(
        baseline_path,
        {
            "src/shrunk_cross_bucket.py": 2000,
            "src/shrunk_same_bucket.py": 1600,
            "src/under_cap.py": 1000,
            "src/grown.py": 1000,
            "src/legacy_exact_mark.py": 1234,
        },
    )
    monkeypatch.setattr(
        refresh_mod,
        "_scan_over_cap",
        lambda repo_root: {
            "src/shrunk_cross_bucket.py": 1500,
            "src/shrunk_same_bucket.py": 1450,
            "src/grown.py": 1100,
            "src/legacy_exact_mark.py": 900,
        },
    )

    rc = refresh_mod._lower(tmp_path, baseline_path, dry_run=False)

    assert rc == 0
    written = _read_baseline_dir(baseline_path)
    assert written == {
        "src/shrunk_cross_bucket.py": 1600,
        "src/shrunk_same_bucket.py": 1600,
        "src/grown.py": 1000,
        "src/legacy_exact_mark.py": 1000,
    }
    assert "src/under_cap.py" not in written
    assert not (baseline_path / "src" / "under_cap.py.count").exists()


def test_lower_reports_no_changes_when_current(refresh_mod, monkeypatch, tmp_path, capsys) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(baseline_path, {"src/a.py": 1600, "src/b.py": 1000})
    original = _entry_payloads(baseline_path)
    monkeypatch.setattr(
        refresh_mod,
        "_scan_over_cap",
        lambda repo_root: {"src/a.py": 1401, "src/b.py": 1000},
    )

    rc = refresh_mod._lower(tmp_path, baseline_path, dry_run=False)

    assert rc == 0
    assert _entry_payloads(baseline_path) == original
    assert "no changes" in capsys.readouterr().out


def test_lower_dry_run_does_not_write(refresh_mod, monkeypatch, tmp_path, capsys) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(baseline_path, {"src/a.py": 2000})
    original = _entry_payloads(baseline_path)
    monkeypatch.setattr(refresh_mod, "_scan_over_cap", lambda repo_root: {"src/a.py": 1500})

    rc = refresh_mod._lower(tmp_path, baseline_path, dry_run=True)

    assert rc == 0
    assert _entry_payloads(baseline_path) == original
    assert "[dry-run]" in capsys.readouterr().out


def test_check_passes_at_fixed_point(refresh_mod, monkeypatch, tmp_path, capsys) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(baseline_path, {"src/a.py": 1600, "src/b.py": 1000})
    original = _entry_payloads(baseline_path)
    monkeypatch.setattr(
        refresh_mod,
        "_scan_over_cap",
        lambda repo_root: {"src/a.py": 1401, "src/b.py": 1000},
    )

    rc = refresh_mod._check(tmp_path, baseline_path)

    assert rc == 0
    assert "fixed point" in capsys.readouterr().out
    assert _entry_payloads(baseline_path) == original


def test_check_fails_on_pending_lowerings_and_drops(
    refresh_mod, monkeypatch, tmp_path, capsys
) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(
        baseline_path,
        {"src/shrunk.py": 2000, "src/deleted.py": 1000, "src/holds.py": 1000},
    )
    original = _entry_payloads(baseline_path)
    monkeypatch.setattr(
        refresh_mod,
        "_scan_over_cap",
        lambda repo_root: {"src/shrunk.py": 1500, "src/holds.py": 1000},
    )

    rc = refresh_mod._check(tmp_path, baseline_path)

    assert rc == 1
    out = capsys.readouterr().out
    assert "not a fixed point" in out
    assert "~ src/shrunk.py: 2000 -> 1600 (lowered; live=1500)" in out
    assert "- src/deleted.py: dropped (no longer over cap)" in out
    assert "src/holds.py" not in out
    assert _entry_payloads(baseline_path) == original


def test_check_growth_only_is_not_a_fixed_point_violation(
    refresh_mod, monkeypatch, tmp_path, capsys
) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(baseline_path, {"src/grown.py": 1000})
    original = _entry_payloads(baseline_path)
    monkeypatch.setattr(
        refresh_mod,
        "_scan_over_cap",
        lambda repo_root: {"src/grown.py": 1100},
    )

    rc = refresh_mod._check(tmp_path, baseline_path)

    assert rc == 0
    assert "! src/grown.py" in capsys.readouterr().out
    assert _entry_payloads(baseline_path) == original


def test_check_fails_when_baseline_missing(refresh_mod, tmp_path, capsys) -> None:
    rc = refresh_mod._check(tmp_path, tmp_path / "file_size_ratchet_baseline")

    assert rc == 1
    assert "--init" in capsys.readouterr().err


def test_check_fails_closed_on_malformed_entry(refresh_mod, tmp_path, capsys) -> None:
    baseline_path = tmp_path / "file_size_ratchet_baseline"
    _write_baseline_dir(baseline_path, {"src/a.py": 1000})
    (baseline_path / "src" / "a.py.count").write_text("oops\n", encoding="utf-8")

    rc = refresh_mod._check(tmp_path, baseline_path)

    assert rc == 1


def test_main_routes_check_flag_to_check_not_lower(refresh_mod, monkeypatch, tmp_path) -> None:
    called: dict[str, object] = {}

    def fake_check(repo_root, baseline_path):
        called["check"] = baseline_path
        return 0

    monkeypatch.setattr(refresh_mod, "_check", fake_check)
    monkeypatch.setattr(
        refresh_mod, "_lower", lambda *a, **k: pytest.fail("--check must not reach _lower")
    )
    monkeypatch.setattr(refresh_mod, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr("sys.argv", ["refresh_file_size_ratchet.py", "--check"])

    assert refresh_mod.main() == 0
    assert called["check"] == tmp_path / "file_size_ratchet_baseline"


def test_main_rejects_check_with_dry_run(refresh_mod, monkeypatch) -> None:
    monkeypatch.setattr("sys.argv", ["refresh_file_size_ratchet.py", "--check", "--dry-run"])

    with pytest.raises(SystemExit):
        refresh_mod.main()
