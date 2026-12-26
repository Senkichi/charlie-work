from __future__ import annotations

import sys
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _fakes_github import FakeGitHub
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp


def test_dry_run_dispatch_rework_leaves_state_unchanged(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert result.data["selected_count"] == 1
    assert len(result.data["sessions"]) == 1
    assert result.data["sessions"][0]["issue_number"] == 123
    assert result.data["dispatch_results"] == []

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    issue_entry = final_state["issues"]["123"]
    assert issue_entry["status"] == "rework_requested", (
        "dry-run must not advance the state machine to 'dispatched'"
    )
    assert issue_entry.get("dispatched_at") is None, "dry-run must not stamp a real dispatched_at"
    assert "redispatch_at" not in issue_entry, "dry-run must not advance the redispatch counter"
    assert final_state["events"] == [], "dry-run must not record dispatch_rework events"

    assert fake_gh.labels_added == [], "dry-run must not add GitHub labels"
    assert fake_gh.labels_removed == [], "dry-run must not remove GitHub labels"


def test_dry_run_dispatch_rework_no_op_escalation_does_not_escalate(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    now = datetime.now(UTC)
    redispatch_ts = [
        (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
    ]
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": redispatch_ts,
        }
        state["prs"]["456"] = {
            "number": 456,
            "status": "needs_rework",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert 123 in result.data["no_op_rework_escalated"]
    assert result.data["selected_count"] == 0

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    assert final_state["issues"]["123"]["status"] == "rework_requested", (
        "dry-run must not escalate the issue to 'escalated'"
    )
    assert "escalation_reason" not in final_state["issues"]["123"], (
        "dry-run must not stamp an escalation_reason"
    )
    assert final_state["events"] == [], "dry-run must not record escalation events"
    assert fake_gh.labels_added == [], "dry-run must not add GitHub labels"
    assert fake_gh.labels_removed == [], "dry-run must not remove GitHub labels"


def test_dry_run_dispatch_rework_review_routing_does_not_invoke_review(
    tmp_path: Path,
) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()

    reviewed_diff = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    reviewed_patch_id = _calculate_patch_id(reviewed_diff)
    assert reviewed_patch_id, "fixture must produce a non-empty reviewed_patch_id"

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        state["prs"]["456"] = {
            "number": 456,
            "status": "needs_rework",
            "reviewed_head_sha": "sha-abc123",
            "reviewed_patch_id": reviewed_patch_id,
        }
        save_state(paths.state_file, state)

    live_diff = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    live_patch_id = _calculate_patch_id(live_diff)
    assert live_patch_id != reviewed_patch_id, (
        "fixture must reproduce a genuine content change (distinct patch-ids)"
    )
    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = live_diff

    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    routing_calls: list[tuple[int, int, str | None]] = []

    def _spy_route_rework_candidate_to_review(
        issue_number: int, pr_number: int, reviewed_head_sha_before: str | None
    ):
        routing_calls.append((issue_number, pr_number, reviewed_head_sha_before))
        raise AssertionError(
            "dry-run must not invoke _route_rework_candidate_to_review "
            f"(called for issue {issue_number}, pr {pr_number})"
        )

    app._route_rework_candidate_to_review = _spy_route_rework_candidate_to_review  # type: ignore[method-assign]

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert 123 in result.data["routed_to_review"], (
        "dry-run must report the would-be review routing"
    )
    assert result.data["selected_count"] == 0
    assert result.data["sessions"] == []

    assert routing_calls == [], "dry-run must not invoke _route_rework_candidate_to_review"

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    assert final_state["issues"]["123"]["status"] == "rework_requested", (
        "dry-run must not transition the issue to 'reviewing'"
    )
    assert final_state["prs"]["456"]["reviewed_head_sha"] == "sha-abc123", (
        "dry-run must not advance reviewed_head_sha"
    )
    assert final_state["events"] == [], "dry-run must not record review-routing events"

    assert fake_gh.labels_added == [], "dry-run must not add GitHub labels"
    assert fake_gh.labels_removed == [], "dry-run must not remove GitHub labels"


def test_dry_run_dispatch_rework_worker_death_escalation_does_not_escalate(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    now = datetime.now(UTC)
    ts = [
        (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
    ]
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": ts,
            "worker_death_at": ts,
        }
        state["prs"]["456"] = {
            "number": 456,
            "status": "needs_rework",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert 123 in result.data["worker_death_escalated"], (
        "dry-run must report the would-be worker-death escalation"
    )
    assert 123 not in result.data.get("no_op_rework_escalated", []), (
        "deaths must not be classified as no-op escalations"
    )
    assert result.data["selected_count"] == 0

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    assert final_state["issues"]["123"]["status"] == "rework_requested", (
        "dry-run must not escalate the issue to 'escalated'"
    )
    assert "escalation_reason" not in final_state["issues"]["123"], (
        "dry-run must not stamp an escalation_reason"
    )
    assert final_state["events"] == [], "dry-run must not record escalation events"
    assert fake_gh.labels_added == [], "dry-run must not add GitHub labels"
    assert fake_gh.labels_removed == [], "dry-run must not remove GitHub labels"


def test_dry_run_dispatch_rework_conflict_bypass_direct_conflicting(
    tmp_path: Path,
) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()

    reviewed_diff = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    reviewed_patch_id = _calculate_patch_id(reviewed_diff)
    assert reviewed_patch_id, "fixture must produce a non-empty reviewed_patch_id"

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        state["prs"]["456"] = {
            "number": 456,
            "status": "needs_rework",
            "reviewed_head_sha": "sha-abc123",
            "reviewed_patch_id": reviewed_patch_id,
        }
        save_state(paths.state_file, state)

    live_diff = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    live_patch_id = _calculate_patch_id(live_diff)
    assert live_patch_id != reviewed_patch_id, (
        "fixture must reproduce a genuine content change (distinct patch-ids)"
    )
    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    fake_gh.prs[0]["mergeStateStatus"] = "DIRTY"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = live_diff

    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    routing_calls: list[tuple[int, int, str | None]] = []

    def _spy_route_rework_candidate_to_review(
        issue_number: int, pr_number: int, reviewed_head_sha_before: str | None
    ):
        routing_calls.append((issue_number, pr_number, reviewed_head_sha_before))
        raise AssertionError(
            "dry-run must not invoke _route_rework_candidate_to_review "
            f"(called for issue {issue_number}, pr {pr_number})"
        )

    app._route_rework_candidate_to_review = _spy_route_rework_candidate_to_review  # type: ignore[method-assign]

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert result.data["routed_to_review"] == [], (
        "dry-run must not report a conflict-bypassed candidate as routed_to_review"
    )
    assert result.data["selected_count"] == 1, (
        "dry-run must report the conflict-bypassed candidate as dispatch-eligible"
    )
    assert result.data["sessions"][0]["issue_number"] == 123

    assert routing_calls == [], "dry-run must not invoke _route_rework_candidate_to_review"

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    assert final_state["issues"]["123"]["status"] == "rework_requested"
    assert final_state["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"
    assert final_state["events"] == []

    assert fake_gh.labels_added == [], "dry-run must not add GitHub labels"
    assert fake_gh.labels_removed == [], "dry-run must not remove GitHub labels"


def test_dry_run_dispatch_rework_conflict_bypass_unknown_mergeable_pr_view_fallback(
    tmp_path: Path,
) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class PrViewConflictingGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

        def pr_view(self, number: int):
            pr_copy = dict(super().pr_view(number))
            pr_copy["mergeable"] = "CONFLICTING"
            pr_copy["mergeStateStatus"] = "DIRTY"
            return pr_copy

    fake_gh = PrViewConflictingGitHub()

    reviewed_diff = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    reviewed_patch_id = _calculate_patch_id(reviewed_diff)
    assert reviewed_patch_id, "fixture must produce a non-empty reviewed_patch_id"

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        state["prs"]["456"] = {
            "number": 456,
            "status": "needs_rework",
            "reviewed_head_sha": "sha-abc123",
            "reviewed_patch_id": reviewed_patch_id,
        }
        save_state(paths.state_file, state)

    live_diff = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    live_patch_id = _calculate_patch_id(live_diff)
    assert live_patch_id != reviewed_patch_id, (
        "fixture must reproduce a genuine content change (distinct patch-ids)"
    )
    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.prs[0]["mergeable"] = "UNKNOWN"
    fake_gh.prs[0]["mergeStateStatus"] = "CLEAN"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = live_diff

    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    routing_calls: list[tuple[int, int, str | None]] = []

    def _spy_route_rework_candidate_to_review(
        issue_number: int, pr_number: int, reviewed_head_sha_before: str | None
    ):
        routing_calls.append((issue_number, pr_number, reviewed_head_sha_before))
        raise AssertionError(
            "dry-run must not invoke _route_rework_candidate_to_review "
            f"(called for issue {issue_number}, pr {pr_number})"
        )

    app._route_rework_candidate_to_review = _spy_route_rework_candidate_to_review  # type: ignore[method-assign]

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert result.data["routed_to_review"] == [], (
        "dry-run must not report a pr_view-fallback conflict-bypassed "
        "candidate as routed_to_review"
    )
    assert result.data["selected_count"] == 1, (
        "dry-run must report the pr_view-fallback conflict-bypassed candidate as dispatch-eligible"
    )
    assert result.data["sessions"][0]["issue_number"] == 123

    assert routing_calls == [], "dry-run must not invoke _route_rework_candidate_to_review"

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    assert final_state["issues"]["123"]["status"] == "rework_requested"
    assert final_state["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"
    assert final_state["events"] == []

    assert fake_gh.labels_added == [], "dry-run must not add GitHub labels"
    assert fake_gh.labels_removed == [], "dry-run must not remove GitHub labels"
