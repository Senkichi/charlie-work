"""Characterization pins for every write site of a Review claim.

A Review claim (CONTEXT.md) is the cluster of review-dispatch fields on a PR
record. These tests are deliberately behavioural snapshots, not prescriptions:
the refactor series that follows must leave them passing unedited unless it
declares and names a behaviour change.
"""

from __future__ import annotations

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _review_claim_sites_driver import (
    local_cap_attempts,
    local_cap_turn_limit,
    local_dispatched,
    local_failed,
    local_packet_new_head,
    local_packet_same_head,
    local_pending_claim,
    local_quota_refund,
    pr_cap_attempts,
    pr_cap_turn_limit,
    pr_dispatched,
    pr_failed,
    pr_pending_claim,
    pr_quota_refund,
    review_new_head,
    review_same_head,
)
from _review_claim_sites_sweep_driver import (
    deploy_interrupted,
    outage_past_bound,
    outage_within_bound,
    sweep_harness_auth_refund,
    sweep_not_throttled,
    sweep_stale_dispatched,
    sweep_stale_pending,
    sweep_throttled_counted,
    sweep_throttled_refund,
    sweep_unclaimed_packet,
    sweep_unreadable_counted,
    sweep_unreadable_refund,
    verdict_missed_turn_limit,
    verdict_recorded,
)


def _seeded_claim(**overrides):
    """The full pre-write Review claim projection, updated by literal overrides."""
    claim = {
        "review_dispatch_status": None,
        "review_dispatch_pending_at": "2026-02-03T04:05:06Z",
        "review_dispatched_at": "2026-02-03T04:06:07Z",
        "review_dispatch_failed_at": "2026-02-03T04:07:08Z",
        "reviewer_pid": 777,
        "reviewer_process_start_time": 77.0,
        "review_dispatch_attempt_count": 1,
        "review_dispatch_attempt_last_head": "seed-head",
        "review_turn_limit_miss_streak": 0,
        "review_log_unreadable_streak": 2,
        "review_api_error_streak": 2,
        "review_turn_limit_summary_posted": True,
        "review_miss_summary_posted": True,
        "review_dispatch_error": "seed error",
        "review_effort_arm": "seed-arm",
        "review_effort_used": "seed-effort",
        "review_turn_cap": 999,
        "review_reaped_for": "seed-reaped",
        "number": 100,
        "issue_number": 10,
        "status": "reviewing",
    }
    claim.update(overrides)
    return claim


# fmt: off

def test_pr_pending_claim(tmp_path, fake_host) -> None:
    result = pr_pending_claim(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_attempt_count': 2,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': '<now>',
 'review_dispatch_status': 'review_dispatch_pending',
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_claim',
  {'count': 1,
   'pr_numbers': [100],
   'review_effort_assignments': [{'pr_number': 100,
                                  'review_effort_arm': None,
                                  'review_effort_used': '',
                                  'review_interdiff_files': 0,
                                  'review_interdiff_lines': 0,
                                  'review_round_kind': None,
                                  'review_turn_cap': 40}]})]


def test_pr_dispatched(tmp_path, fake_host) -> None:
    result = pr_dispatched(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_attempt_count': 2,
 'review_dispatch_error': None,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_dispatched',
 'review_dispatched_at': '<now>',
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': 12345,
 'reviewer_process_start_time': 1.0})}
    assert result.events == [('review_dispatch',
  {'failed': [],
   'launched': [100],
   'quota_hit': False,
   'review_interdiff_counts': {'100': {'files': 0, 'lines': 0}},
   'review_round_kinds': {'100': None}})]


def test_pr_failed(tmp_path, fake_host) -> None:
    result = pr_failed(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_attempt_count': 2,
 'review_dispatch_error': 'synthetic launch failure',
 'review_dispatch_failed_at': '<now>',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch',
  {'failed': [100],
   'launched': [],
   'quota_hit': False,
   'review_interdiff_counts': {'100': {'files': 0, 'lines': 0}},
   'review_round_kinds': {'100': None}})]


def test_pr_quota_refund(tmp_path, fake_host) -> None:
    result = pr_quota_refund(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None}), '101': _seeded_claim(**{'issue_number': 11,
 'number': 101,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_quota_exhausted',
  {'consecutive_probe_failures': 1,
   'probe_after': '<now>',
   'reset_at': '<now>',
   'source': 'launch_quota_hit',
   'throttled_until': '<now>'}),
 ('review_dispatch',
  {'failed': [],
   'launched': [],
   'quota_hit': True,
   'review_interdiff_counts': {'100': {'files': 0, 'lines': 0},
                               '101': {'files': 0, 'lines': 0}},
   'review_round_kinds': {'100': None, '101': None}})]


def test_pr_cap_attempts(tmp_path, fake_host) -> None:
    result = pr_cap_attempts(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_attempt_count': 3,
 'review_dispatch_failed_at': '<now>',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None,
 'status': 'escalated'})}
    assert result.events == [('review_dispatch_escalated',
  {'attempt_count': 3,
   'issue_number': 10,
   'pr_number': 100,
   'reason': 'max_review_dispatch_attempts_exceeded',
   'turn_limit_miss_streak': 0})]
    assert result.context["escalation_reason"] == "max_review_dispatch_attempts_exceeded"


def test_pr_cap_turn_limit(tmp_path, fake_host) -> None:
    result = pr_cap_turn_limit(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': '<now>',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_turn_limit_miss_streak': 3,
 'reviewer_pid': None,
 'reviewer_process_start_time': None,
 'status': 'escalated'})}
    assert result.events == [('review_dispatch_escalated',
  {'attempt_count': 1,
   'issue_number': 10,
   'pr_number': 100,
   'reason': 'max_consecutive_turn_limit_misses_exceeded',
   'turn_limit_miss_streak': 3})]
    assert result.context["escalation_reason"] == "max_consecutive_turn_limit_misses_exceeded"


def test_review_same_head(tmp_path) -> None:
    result = review_same_head(tmp_path)
    assert result.claims == {'456': _seeded_claim(**{'issue_number': 123,
 'number': 456,
 'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 2,
 'review_dispatch_attempt_last_head': 'sha-abc123',
 'review_log_unreadable_streak': 0,
 'review_turn_limit_miss_streak': 1})}
    assert result.events == []


def test_review_new_head(tmp_path) -> None:
    result = review_new_head(tmp_path)
    assert result.claims == {'456': _seeded_claim(**{'issue_number': 123,
 'number': 456,
 'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 0,
 'review_dispatch_attempt_last_head': 'sha-abc123',
 'review_log_unreadable_streak': 0})}
    assert result.events == []


def test_local_packet_same_head(tmp_path) -> None:
    result = local_packet_same_head(tmp_path)
    claims = {key: dict(value) for key, value in result.claims.items()}
    assert claims["7"]["review_dispatch_attempt_last_head"] == result.context["head"]
    claims["7"]["review_dispatch_attempt_last_head"] = "<packet-head>"
    assert claims == {'7': _seeded_claim(**{'issue_number': 7,
 'number': 7,
 'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 2,
 'review_dispatch_attempt_last_head': '<packet-head>',
 'review_log_unreadable_streak': 0,
 'review_turn_limit_miss_streak': 1})}
    assert result.events == []


def test_local_packet_new_head(tmp_path) -> None:
    result = local_packet_new_head(tmp_path)
    claims = {key: dict(value) for key, value in result.claims.items()}
    assert claims["7"]["review_dispatch_attempt_last_head"] == result.context["head"]
    claims["7"]["review_dispatch_attempt_last_head"] = "<packet-head>"
    assert claims == {'7': _seeded_claim(**{'issue_number': 7,
 'number': 7,
 'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 0,
 'review_dispatch_attempt_last_head': '<packet-head>',
 'review_log_unreadable_streak': 0})}
    assert result.events == []


def test_local_pending_claim(tmp_path, fake_host) -> None:
    result = local_pending_claim(tmp_path, fake_host)
    assert result.claims == {'7': _seeded_claim(**{'issue_number': '<absent>',
 'number': 7,
 'review_dispatch_attempt_count': 2,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': '<now>',
 'review_dispatch_status': 'review_dispatch_pending',
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_claim',
  {'count': 1, 'local': True, 'pr_numbers': [7], 'review_round_kinds': {'7': 'first'}})]


def test_local_dispatched(tmp_path, fake_host) -> None:
    # Not observable at this settle: review_dispatch_pending_at and
    # review_dispatch_failed_at were already nulled by the pending claim in the same call.
    result = local_dispatched(tmp_path, fake_host)
    assert result.claims == {'7': _seeded_claim(**{'issue_number': '<absent>',
 'number': 7,
 'review_dispatch_attempt_count': 2,
 'review_dispatch_error': None,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_dispatched',
 'review_dispatched_at': '<now>',
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': 12345,
 'reviewer_process_start_time': 1.0})}
    assert result.events == [('review_dispatch',
  {'failed': [], 'launched': [7], 'local': True, 'pr_numbers': [7], 'quota_hit': False})]


def test_local_failed(tmp_path, fake_host) -> None:
    result = local_failed(tmp_path, fake_host)
    assert result.claims == {'7': _seeded_claim(**{'issue_number': '<absent>',
 'number': 7,
 'review_dispatch_attempt_count': 2,
 'review_dispatch_error': 'synthetic launch failure',
 'review_dispatch_failed_at': '<now>',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == []


def test_local_quota_refund(tmp_path, fake_host) -> None:
    result = local_quota_refund(tmp_path, fake_host)
    assert result.claims == {'7': _seeded_claim(**{'issue_number': '<absent>',
 'number': 7,
 'review_dispatch_attempt_count': 2,
 'review_dispatch_error': None,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_dispatched',
 'review_dispatched_at': '<now>',
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': 12345,
 'reviewer_process_start_time': 1.0}), '8': _seeded_claim(**{'issue_number': '<absent>',
 'number': 8,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_effort_arm': None,
 'review_effort_used': '',
 'review_miss_summary_posted': False,
 'review_turn_cap': 40,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch',
  {'failed': [], 'launched': [7], 'local': True, 'pr_numbers': [7], 'quota_hit': True})]
    assert result.context["reviewer_quota"] == "<absent>"


def test_local_cap_attempts(tmp_path, fake_host) -> None:
    result = local_cap_attempts(tmp_path, fake_host)
    assert result.claims == {'7': _seeded_claim(**{'issue_number': 7, 'number': 7, 'review_dispatch_attempt_count': 3, 'status': 'escalated'})}
    assert result.events == [('review_dispatch_escalated',
  {'issue_number': 7,
   'local': True,
   'pr_number': 7,
   'reason': 'max_review_dispatch_attempts_exceeded'})]
    assert result.context["escalation_reason"] == "max_review_dispatch_attempts_exceeded"


def test_local_cap_turn_limit(tmp_path, fake_host) -> None:
    result = local_cap_turn_limit(tmp_path, fake_host)
    assert result.claims == {'7': _seeded_claim(**{'issue_number': 7, 'number': 7, 'review_turn_limit_miss_streak': 3, 'status': 'escalated'})}
    assert result.events == [('review_dispatch_escalated',
  {'issue_number': 7,
   'local': True,
   'pr_number': 7,
   'reason': 'max_consecutive_turn_limit_misses_exceeded'})]
    assert result.context["escalation_reason"] == "max_consecutive_turn_limit_misses_exceeded"


def test_sweep_throttled_counted(tmp_path, fake_host) -> None:
    result = sweep_throttled_counted(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 0,
 'review_dispatch_failed_at': '2026-02-03T03:04:05Z',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 0,
 'review_reaped_for': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'backoff_suppressed': False,
   'pid': 99999,
   'pr_number': 100,
   'reason': 'provider_throttled_turn_limit_counted',
   'started_at': '2026-02-03T03:04:05Z',
   'throttled_until': '<now>'})]


def test_sweep_throttled_refund(tmp_path, fake_host) -> None:
    result = sweep_throttled_refund(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 0,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 0,
 'review_reaped_for': None,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'backoff_suppressed': False,
   'pid': 99999,
   'pr_number': 100,
   'reason': 'provider_throttled',
   'started_at': '2026-02-03T03:04:05Z',
   'throttled_until': '<now>'})]


def test_sweep_unreadable_counted(tmp_path, fake_host) -> None:
    result = sweep_unreadable_counted(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': '2026-02-03T03:04:05Z',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 4,
 'review_reaped_for': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'pid': 99999,
   'pr_number': 100,
   'reason': 'review_log_persistently_unreadable',
   'started_at': '2026-02-03T03:04:05Z',
   'streak': 4})]


def test_sweep_unreadable_refund(tmp_path, fake_host) -> None:
    result = sweep_unreadable_refund(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_attempt_count': 0,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 1,
 'review_reaped_for': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'pid': 99999,
   'pr_number': 100,
   'reason': 'review_log_unreadable',
   'started_at': '2026-02-03T03:04:05Z',
   'streak': 1})]


def test_sweep_harness_auth_refund(tmp_path, fake_host) -> None:
    result = sweep_harness_auth_refund(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 0,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 0,
 'review_reaped_for': None,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'evidence': (
   '{"type":"assistant","message":{"model":"<synthetic>","error":"authentication_failed",'
   '"content":[{"type":"text","text":"Failed to authenticate: this login reached its time limit and cannot be renewed"}],'
   '"usage":{"input_tokens":0,"output_tokens":0,"cache_creation_input_tokens":0,"cache_read_input_toke'),
   'harness': 'claude-code',
   'pid': 99999,
   'pr_number': 100,
   'reason': 'harness_auth_failed',
   'started_at': '2026-02-03T03:04:05Z'})]


def test_sweep_not_throttled(tmp_path, fake_host) -> None:
    result = sweep_not_throttled(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 0,
 'review_dispatch_failed_at': '2026-02-03T03:04:05Z',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 0,
 'review_reaped_for': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'pid': 99999, 'pr_number': 100, 'started_at': '2026-02-03T03:04:05Z'})]


def test_sweep_stale_pending(tmp_path, fake_host) -> None:
    result = sweep_stale_pending(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': '2026-02-03T04:05:06Z',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'pending_at': '2026-02-03T04:05:06Z', 'pr_number': 100, 'status': 'pending'})]


def test_sweep_stale_dispatched(tmp_path, fake_host) -> None:
    result = sweep_stale_dispatched(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': '2026-02-03T04:06:07Z',
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'dispatched_at': '2026-02-03T04:06:07Z', 'pr_number': 100, 'status': 'dispatched'})]


def test_sweep_unclaimed_packet(tmp_path, fake_host) -> None:
    result = sweep_unclaimed_packet(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': '2026-02-03T05:06:07Z',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'pr_number': 100, 'prompt_mtime': '2026-02-03T05:06:07Z', 'status': 'unclaimed'})]


def test_outage_within_bound(tmp_path, fake_host) -> None:
    result = outage_within_bound(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 1,
 'review_dispatch_attempt_count': 0,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 0,
 'review_reaped_for': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_provider_outage',
  {'api_error_status': 500,
   'consecutive_probe_failures': 1,
   'pr_number': 100,
   'probe_after': '<now>',
   'source': 'stalled_review_sweep',
   'throttled_until': '<now>'}),
 ('review_dispatch_stalled',
  {'api_error_status': 500,
   'pid': 99999,
   'pr_number': 100,
   'reason': 'provider_api_error',
   'started_at': '2026-02-03T03:04:05Z',
   'streak': 1})]


def test_outage_past_bound(tmp_path, fake_host) -> None:
    result = outage_past_bound(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 4,
 'review_dispatch_failed_at': '2026-02-03T03:04:05Z',
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_failed',
 'review_dispatched_at': None,
 'review_log_unreadable_streak': 0,
 'review_reaped_for': None,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_dispatch_stalled',
  {'api_error_status': 500,
   'pid': 99999,
   'pr_number': 100,
   'reason': 'provider_api_error_counted',
   'started_at': '2026-02-03T03:04:05Z',
   'streak': 4})]


def test_deploy_interrupted(tmp_path, fake_host, monkeypatch) -> None:
    result = deploy_interrupted(tmp_path, fake_host, monkeypatch)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatched_at': None,
 'review_miss_summary_posted': False,
 'review_reaped_for': '2026-02-03T04:06:07Z|2026-02-03T03:04:05Z|0',
 'review_turn_limit_miss_streak': 7,
 'review_turn_limit_summary_posted': False,
 'reviewer_pid': None,
 'reviewer_process_start_time': None})}
    assert result.events == [('review_interrupted_by_deploy',
  {'deployed_at': '<now>',
   'issue_number': 10,
   'pid': 99999,
   'pr_number': 100,
   'started_at': '2026-02-03T03:04:05Z'})]


def test_verdict_missed_turn_limit(tmp_path, fake_host) -> None:
    result = verdict_missed_turn_limit(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_dispatched',
 'review_reaped_for': '2026-02-03T04:06:07Z|2026-02-03T03:04:05Z|0',
 'review_turn_limit_miss_streak': 2,
 'reviewer_pid': 99999,
 'reviewer_process_start_time': 1.0})}
    assert result.events == [('review_verdict_missed',
  {'cause': {'cause': 'stream_cut_no_result_event',
             'last_event_type': 'assistant',
             'result_event': 'absent'},
   'issue_number': 10,
   'pr_number': 100,
   'reason': 'turn_limit_summary_posted',
   'tool_call_count': 3,
   'turn_count': 40,
   'turn_limit_miss_streak': 2})]


def test_verdict_recorded(tmp_path, fake_host) -> None:
    result = verdict_recorded(tmp_path, fake_host)
    assert result.claims == {'100': _seeded_claim(**{'review_api_error_streak': 0,
 'review_dispatch_attempt_count': 0,
 'review_dispatch_failed_at': None,
 'review_dispatch_pending_at': None,
 'review_dispatch_status': 'review_dispatch_completed',
 'review_log_unreadable_streak': 0,
 'review_reaped_for': '2026-02-03T04:06:07Z|2026-02-03T03:04:05Z|0',
 'reviewer_pid': None,
 'reviewer_process_start_time': None,
 'status': 'request_changes'})}
    assert result.events == [('record_review',
  {'decision': 'request_changes',
   'escalated': False,
   'issue_number': 10,
   'pr_number': 100,
   'required_changes': 'add null check',
   'session_metrics': {'review_effort_arm': 'seed-arm', 'review_effort_used': 'seed-effort'},
   'summary': 'fix the edge case',
   'verdict_provenance': 'fresh_llm_review'})]
