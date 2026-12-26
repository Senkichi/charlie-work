from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from . import now_cadence
from .now_shell import join_command
from .now_access import dict_list, label_set, pos_int, snapshot_data
from .now_types import (
    NEEDS_ME_GROUPS,
    FindingLike,
    GroupSummary,
    NeedsMeItem,
    RepoFreshness,
    RepoRead,
    SourcesRead,
)
from .sources import _parse_utc

_SEVERITY_RANK = {"anomaly": 0, "action": 1, "warn": 2}

_DECISION_PLACEHOLDER = "<approved|request_changes|blocked>"


def _cli(repo: RepoRead, *args: str) -> str:
    return join_command(["charlie", "--repo", repo.repo_root, *args])


def needs_me_items(
    sources: SourcesRead,
    fresh: tuple[RepoFreshness, ...],
    findings: Sequence[FindingLike],
    now: datetime,
    threshold: float,
    runners_stale_age: float | None,
) -> tuple[NeedsMeItem, ...]:
    labels = sources.labels
    items: list[NeedsMeItem] = []
    for repo in sources.repos:
        data = snapshot_data(repo)
        since = dict(repo.escalated_since)
        pr_by_issue = {
            n: pr_no
            for pr in dict_list(data, "prs")
            if (n := pos_int(pr.get("issue_number"))) and (pr_no := pos_int(pr.get("number")))
        }

        def age(number: int, _since: dict[int, datetime] = since) -> float | None:
            when = _since.get(number)
            return (now - when).total_seconds() if when is not None else None

        for issue in dict_list(data, "issues"):
            number = pos_int(issue.get("number"))
            have = label_set(issue)
            title = str(issue.get("title") or "")
            if number is None:
                if labels.operator_queue in have or labels.human_needed in have:
                    items.append(
                        NeedsMeItem(
                            "alarm",
                            "warn",
                            repo.key,
                            None,
                            "snapshot has a flagged issue with an unreadable number",
                            None,
                            True,
                        )
                    )
                continue
            if labels.operator_queue in have:
                items.append(
                    NeedsMeItem(
                        "operator_queue",
                        "action",
                        repo.key,
                        age(number),
                        f"Operator queue: #{number} {title}".rstrip(),
                        _cli(repo, "unescalate", "--issue", str(number)),
                        True,
                        number=number,
                    )
                )
            elif labels.human_needed in have:
                pr = pr_by_issue.get(number)
                if pr:
                    items.append(
                        NeedsMeItem(
                            "human_needed",
                            "action",
                            repo.key,
                            age(number),
                            f"Human needed: PR #{pr} (issue #{number}) awaits an operator verdict",
                            f"{_cli(repo, 'verdict', '--pr', str(pr), '--decision')} "
                            f"{_DECISION_PLACEHOLDER}",
                            True,
                            _cli(repo, "unescalate", "--pr", str(pr)),
                            number=number,
                        )
                    )
                else:
                    items.append(
                        NeedsMeItem(
                            "human_needed",
                            "action",
                            repo.key,
                            age(number),
                            f"Human needed: #{number} {title}".rstrip(),
                            _cli(repo, "unescalate", "--issue", str(number)),
                            True,
                            number=number,
                        )
                    )
    for item in sources.foreman_items:
        command = item.command
        if command is None:
            choose = str(item.recommended) if item.recommended is not None else "<answer>"
            command = join_command(
                ["charlie", "gang", "intervene", item.foreman, item.item_id, "--choose", choose]
            )
        items.append(
            NeedsMeItem(
                "foreman_item",
                "action",
                item.foreman,
                (now - item.created_at).total_seconds() if item.created_at else None,
                f"{item.kind.title()} item {item.item_id}: {item.text}".rstrip(": "),
                command,
                False,
            )
        )
    for finding in findings:
        if finding.severity in ("anomaly", "warn"):
            items.append(
                NeedsMeItem(
                    "alarm",
                    "anomaly" if finding.severity == "anomaly" else "warn",
                    finding.repo,
                    None,
                    f"{finding.check}: {finding.detail}",
                    None,
                    False,
                )
            )
    for row in fresh:
        if not row.stale:
            continue
        reason = (
            f"snapshot unreadable: {row.error}"
            if row.error
            else f"snapshot is {int(row.age_seconds or 0)}s old (stale after {int(threshold)}s)"
        )
        items.append(
            NeedsMeItem("stale_source", "warn", row.repo, row.age_seconds, reason, None, False)
        )
    if runners_stale_age is not None:
        items.append(
            NeedsMeItem(
                "stale_source",
                "warn",
                "fleet",
                runners_stale_age,
                f"runner_allocation is {int(runners_stale_age)}s old (stale after {int(threshold)}s)",
                None,
                False,
            )
        )
    if sources.pause:
        items.append(
            NeedsMeItem(
                "paused",
                "anomaly",
                "fleet",
                _since_age(sources.pause.get("paused_at"), now),
                f"Fleet paused: {sources.pause.get('reason') or 'no reason recorded'}",
                "charlie fleet resume",
                False,
            )
        )
    hb = sources.supervisor_heartbeat
    if hb is not None and hb.data is not None:
        beat = _since_age(hb.data.get("last_beat_at"), now)
        beat_limit = now_cadence.supervisor_beat_threshold_seconds(hb.data)
        if hb.data.get("exited_at") or (beat is not None and beat > beat_limit):
            items.append(
                NeedsMeItem(
                    "supervisor",
                    "anomaly",
                    "fleet",
                    beat,
                    f"Supervisor is not beating (exited or last beat older than {int(beat_limit)}s)",
                    None,
                    False,
                )
            )
    return tuple(
        sorted(
            (replace(i, group=_group(i)) for i in items),
            key=lambda i: (
                NEEDS_ME_GROUPS.index(i.group),
                _SEVERITY_RANK[i.severity],
                -(i.age_seconds if i.age_seconds is not None else -1.0),
                i.repo,
                i.number if i.number is not None else 0,
                i.reason,
            ),
        )
    )


def _group(item: NeedsMeItem) -> str:
    if item.kind == "operator_queue":
        return "Operator queue"
    if item.kind == "human_needed":
        return "Awaiting your verdict" if item.secondary_command else "Human needed"
    if item.kind == "foreman_item":
        return "Foremen"
    return "Exceptions"


def group_summaries(items: Sequence[NeedsMeItem]) -> tuple[GroupSummary, ...]:
    out: list[GroupSummary] = []
    for name in NEEDS_ME_GROUPS:
        rows = [i for i in items if i.group == name]
        ages = [i.age_seconds for i in rows if i.age_seconds is not None]
        out.append(GroupSummary(name, len(rows), max(ages) if ages else None))
    return tuple(out)


def _since_age(value: Any, now: datetime) -> float | None:
    when = _parse_utc(value)
    return (now - when).total_seconds() if when is not None else None
