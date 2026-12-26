from __future__ import annotations

import ast
import re
from datetime import UTC, datetime
from pathlib import Path

from _sessions_db_fixtures import make_sessions_db
from charlie_work.config import OrchestratorConfig, PostMortemConfig
from charlie_work.post_mortem import classify_and_record, real_activity_for_worker
from charlie_work.worker import WorkerView
from _src_ast import parsed, source_files


def test_make_sessions_db_schema_satisfies_post_mortem_queries(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    worktree_path = "C:/repo/.var/worktrees/issue-42"
    now = datetime(2026, 7, 11, 12, 0, 0, tzinfo=UTC)
    started_at = "2026-07-11T11:55:00+00:00"
    created_at = "2026-07-11T11:56:00"

    make_sessions_db(
        db_path,
        session_id="sess-1",
        working_directory=worktree_path,
        created_at=created_at,
        rows=[
            {
                "role": "tool",
                "content": (
                    'Tool blocked: {"decision": "block", "reason": "push-gate hook rejected"}'
                ),
                "created_at": created_at,
            }
        ],
    )

    config = OrchestratorConfig(post_mortem=PostMortemConfig(db_path=str(db_path)))
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=42,
        repo_key="",
        pid=None,
        started_at=started_at,
        process_start_time=None,
        log_path=str(Path(worktree_path) / "session.log"),
        worktree_path=worktree_path,
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=now)
    assert result == "worker_blocked"

    probe = real_activity_for_worker(
        config.post_mortem,
        worktree_path,
        started_at,
        pid=None,
        now=now,
    )
    assert probe.latest_source == "sessions.db"
    assert probe.latest_timestamp == datetime(2026, 7, 11, 11, 56, 0, tzinfo=UTC)


_MESSAGE_NODES_DDL_PATTERN = re.compile(
    r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+message_nodes\b",
    re.IGNORECASE,
)


class _StringLiteralCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.string_nodes: list[ast.Constant] = []

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.string_nodes.append(node)
        self.generic_visit(node)


def test_no_hand_rolled_message_nodes_ddl_in_tests() -> None:
    tests_dir = Path(__file__).resolve().parent

    offenders: list[str] = []
    for source_file in source_files(tests_dir):
        if source_file.name == "_sessions_db_fixtures.py":
            continue

        try:
            tree = parsed(source_file)
        except UnicodeDecodeError as exc:
            offenders.append(
                f"{source_file.relative_to(tests_dir.parent)}: "
                f"could not decode as UTF-8 to scan for hand-rolled DDL ({exc})"
            )
            continue

        collector = _StringLiteralCollector()
        collector.visit(tree)

        for node in collector.string_nodes:
            if _MESSAGE_NODES_DDL_PATTERN.search(node.value):
                rel_path = source_file.relative_to(tests_dir.parent)
                snippet = " ".join(node.value.split())
                if len(snippet) > 120:
                    snippet = snippet[:117] + "..."
                offenders.append(f"{rel_path}:{node.lineno}: {snippet!r}")

    assert not offenders, (
        "Hand-rolled message_nodes DDL found in tests. "
        "Use _sessions_db_fixtures.make_sessions_db instead:\n" + "\n".join(offenders)
    )
