from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

import charlie_work.workflow as _wf

PROBE_ATTEMPT_CAP = 8

PER_PASS_PROBE_CAP = 5

_EXONERATED_CONCLUSIONS = frozenset({"success", "skipped", "neutral", "", None})

_FAILED_RUN_CONCLUSIONS = frozenset({"failure", "timed_out"})

_PENDING_STATES = frozenset({"queued", "in_progress"})

_TRIGGER_REF_PATTERN = re.compile(
    r"\b(revert(?:s|ed)?|fix(?:es|ed)?|follow-?up)\b[^#]{0,120}?#(\d+)\b",
    re.IGNORECASE,
)

_CI_PROBE_TERMINAL_OUTCOMES = ("clean", "failure")

_FOLLOWUP_TAG = "post_merge_followups"


def probe_merged_main_ci(app: Any, *, state_file: Any, now: datetime | None = None) -> None:
    resolved_now = now if now is not None else app.host.clock.now()
    probed_at = resolved_now.astimezone(UTC).isoformat().replace("+00:00", "Z")
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        candidates: list[tuple[str, "dict[str, Any]", int]] = []
        for key, entry in state.get("prs", {}).items():
            if entry.get("status") != "merged":
                continue
            probe = entry.get("post_merge_ci_probe")
            if isinstance(probe, dict) and probe.get("outcome") in _CI_PROBE_TERMINAL_OUTCOMES:
                continue
            attempts = probe.get("attempts", 0) if isinstance(probe, dict) else 0
            if not isinstance(attempts, int) or attempts < 0:
                attempts = 0
            if attempts >= PROBE_ATTEMPT_CAP:
                continue
            number = entry.get("number")
            if isinstance(number, bool) or not isinstance(number, (int, float)):
                continue
            candidates.append((key, entry, attempts))

    if not candidates:
        return
    log = logging.getLogger(__name__)
    rest_shas: "dict[int, str] | None" = None
    probed = 0
    for key, entry, attempts in candidates:
        if probed >= PER_PASS_PROBE_CAP:
            break
        number = int(entry["number"])
        sha = entry.get("merged_sha")
        if not (isinstance(sha, str) and sha):
            if rest_shas is None:
                rest_shas = _merge_commit_shas(app.gh)
            sha = rest_shas.get(number)
        if not (isinstance(sha, str) and sha):
            probed += 1
            _persist_probe_stamp(
                app,
                state_file,
                key,
                {"outcome": None, "reason": "sha_unresolved", "attempts": attempts + 1},
                probed_at=probed_at,
            )
            log.debug("post_merge_attribution: PR #%s has no merge-commit SHA yet", number)
            continue
        issue = entry.get("issue_number")
        checks = app.gh.commit_check_runs(sha)
        runs = app.gh.workflow_runs_for_head(sha)
        probed += 1
        if checks is None or runs is None:
            _persist_probe_stamp(
                app,
                state_file,
                key,
                {
                    "outcome": None,
                    "reason": "checks_unavailable",
                    "attempts": attempts + 1,
                    "merged_sha": sha,
                },
                probed_at=probed_at,
            )
            log.debug("post_merge_attribution: PR #%s probes unreadable", number)
            continue
        if _has_pending_runs(checks, runs):
            log.debug(
                "post_merge_attribution: PR #%s probes still running; re-probe next pass",
                number,
            )
            continue
        failures = sorted(set(_failed_check_names(checks)) | set(_failed_run_names(runs)))
        required = {str(name) for name in app.config.auto_merge.required_checks}
        defect_names = [name for name in failures if name in required] if required else failures
        stamp: "dict[str, Any]" = {
            "attempts": attempts + 1,
            "probed_at": probed_at,
            "merged_sha": sha,
            "observed_failures": failures,
        }
        if defect_names:
            stamp["outcome"] = "failure"
            stamp["failed_checks"] = defect_names
            _persist_probe_stamp(app, state_file, key, stamp, probed_at=probed_at)
            with _wf.state_lock(state_file):
                state = _wf.load_state(state_file)
                state = app._record_event(
                    state,
                    "post_merge_main_ci_failure",
                    {
                        "pr_number": number,
                        "issue_number": issue if isinstance(issue, int) and issue > 0 else None,
                        "merged_sha": sha,
                        "failed_checks": defect_names,
                        "observed_failures": failures,
                        "required_checks_applied": bool(required),
                    },
                )
                app.write_gate.save_state(state)
            log.info(
                "post_merge_attribution: merged PR #%s failed main-branch CI on %s",
                number,
                ", ".join(defect_names),
            )
        else:
            stamp["outcome"] = "clean"
            _persist_probe_stamp(app, state_file, key, stamp, probed_at=probed_at)


def scan_followup_pr_attribution(app: Any, *, state_file: Any) -> None:
    open_prs = app.gh.pr_list()
    if not isinstance(open_prs, list):
        return
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        merged_by_number: "dict[int, tuple[str, dict[str, Any]]]" = {}
        for key, entry in state.get("prs", {}).items():
            number = entry.get("number")
            if isinstance(number, bool) or not isinstance(number, (int, float)):
                continue
            if entry.get("status") == "merged":
                merged_by_number[int(number)] = (key, entry)
        hits = _followup_hits(open_prs, merged_by_number)

    for merged_number, (key, followup, trigger, matched) in hits:
        with _wf.state_lock(state_file):
            state = _wf.load_state(state_file)
            entry = state["prs"].get(key)
            if entry is None:
                continue
            already = entry.get(_FOLLOWUP_TAG)
            if not isinstance(already, list):
                already = []
            if followup in already:
                continue
            already.append(followup)
            entry[_FOLLOWUP_TAG] = already
            state["prs"][key] = entry
            state = app._record_event(
                state,
                "post_merge_followup_attribution",
                {
                    "pr_number": merged_number,
                    "issue_number": _stamped_issue(entry),
                    "followup_pr_number": followup,
                    "method": "keyword_mention",
                    "trigger": trigger,
                    "detail": matched,
                },
            )
            app.write_gate.save_state(state)


def _followup_hits(
    open_prs: "list[Any]",
    merged_by_number: "dict[int, tuple[str, dict[str, Any]]]",
) -> "list[tuple[int, tuple[str, int, str, str]]]":
    hits: "list[tuple[int, tuple[str, int, str, str]]]" = []
    for pr in open_prs:
        if not isinstance(pr, dict):
            continue
        number = pr.get("number")
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            continue
        title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        body = pr.get("body") if isinstance(pr.get("body"), str) else ""
        text = "\n".join(part for part in (title, body) if part)
        if not text:
            continue
        for match in _TRIGGER_REF_PATTERN.finditer(text):
            referenced = int(match.group(2))
            entry = merged_by_number.get(referenced)
            if entry is None:
                continue
            hits.append(
                (
                    referenced,
                    (entry[0], int(number), match.group(1).lower(), match.group(0)[:200]),
                )
            )
    return hits


def _persist_probe_stamp(
    app: Any, state_file: Any, pr_key: str, stamp: "dict[str, Any]", *, probed_at: str
) -> None:
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        entry = state["prs"].get(pr_key)
        if entry is None:
            return
        entry["post_merge_ci_probe"] = stamp | {"probed_at": probed_at}
        state["prs"][pr_key] = entry
        app.write_gate.save_state(state)


def _stamped_issue(entry: "dict[str, Any]") -> "int | None":
    issue = entry.get("issue_number")
    if isinstance(issue, int) and issue > 0:
        return issue
    return None


def _merge_commit_shas(gh: Any) -> "dict[int, str]":
    rows = gh.merged_pr_list()
    if not isinstance(rows, list):
        return {}
    shas: "dict[int, str]" = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = row.get("number")
        sha = row.get("mergeCommitOid")
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            continue
        if not (isinstance(sha, str) and sha):
            continue
        shas[int(number)] = sha
    return shas


def _failed_check_names(checks: Any) -> "list[str]":
    if not isinstance(checks, list):
        return []
    names: "list[str]" = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        if (
            check.get("status") != "completed"
            or check.get("conclusion") in _EXONERATED_CONCLUSIONS
        ):
            continue
        name = check.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _failed_run_names(run_rows: Any) -> "list[str]":
    if not isinstance(run_rows, list):
        return []
    names: "list[str]" = []
    for run in run_rows:
        if not isinstance(run, dict):
            continue
        if (
            run.get("status") != "completed"
            or run.get("conclusion") not in _FAILED_RUN_CONCLUSIONS
        ):
            continue
        name = run.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _has_pending_runs(checks: Any, run_rows: Any) -> bool:
    for payload in (checks, run_rows):
        if not isinstance(payload, list):
            continue
        for run in payload:
            if not isinstance(run, dict):
                continue
            if run.get("status") in _PENDING_STATES:
                return True
            if run.get("status") == "completed" and run.get("conclusion") is None:
                return True
    return False
