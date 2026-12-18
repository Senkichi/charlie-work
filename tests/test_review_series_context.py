"""Series-context derivation for review prompts (issue #3825)."""

from __future__ import annotations

from charlie_work.review_series_context import (
    build_series_context,
    issue_may_be_series,
    render_production_caller_rule,
    render_series_units_section,
)


def _issue(
    number: int,
    title: str,
    *,
    body: str = "",
    state: str = "OPEN",
) -> dict[str, object]:
    return {"number": number, "title": title, "body": body, "state": state}


def test_non_series_issue_is_not_a_series_candidate() -> None:
    issue = _issue(101, "fix: repair search", body="Search is broken")

    assert issue_may_be_series(issue) is False
    assert build_series_context(issue, [issue]) is None


def test_series_context_lists_only_later_open_units_of_the_same_series() -> None:
    current = _issue(
        101,
        "git-probes 07: add git_probes local probes",
        body="Unit 07 of the git probes series; migration continues in later units.",
    )
    later = _issue(102, "git-probes 08: adopt the probes in the Local path")
    earlier = _issue(103, "git-probes 06: characterize today's probe readings")
    closed_later = _issue(
        104,
        "git-probes 09: move worktree ancestry probes",
        state="CLOSED",
    )
    other_series = _issue(105, "fleet-registry-lane 08: read the typed registry")

    context = build_series_context(
        current,
        [current, later, earlier, closed_later, other_series],
    )

    assert context is not None
    assert context.series_name == "git-probes"
    assert context.ordinal == 7
    assert [(unit.number, unit.ordinal) for unit in context.later_units] == [(102, 8)]


def test_series_body_declaration_normalizes_spaces_to_the_title_series_name() -> None:
    current = _issue(
        101,
        "add the typed registry",
        body="Unit 10 of the fleet registry lane series; later units move readers.",
    )
    later = _issue(102, "fleet-registry-lane 11: adopt the typed registry")

    context = build_series_context(current, [current, later])

    assert context is not None
    assert [unit.number for unit in context.later_units] == [102]


def test_body_listed_later_units_make_a_noncanonical_issue_a_series_unit() -> None:
    current = _issue(
        101,
        "add the typed registry seam",
        body="## Later units\n\n- #202 adopts the seam.\n",
    )
    later = _issue(202, "adopt the typed registry")

    assert issue_may_be_series(current) is True
    context = build_series_context(current, [current, later])

    assert context is not None
    assert [unit.number for unit in context.later_units] == [202]


def test_conflicting_series_declarations_fail_closed() -> None:
    current = _issue(
        101,
        "git-probes 07: add git_probes local probes",
        body="Unit 07 of the fleet-registry-lane series; conflicting text.",
    )

    assert issue_may_be_series(current) is False
    assert build_series_context(current, [current]) is None


def test_series_rendering_carries_the_exception_and_citation_requirement() -> None:
    current = _issue(101, "git-probes 07: add git_probes local probes")
    later = _issue(102, "git-probes 08: adopt the probes")
    context = build_series_context(current, [current, later])

    assert context is not None
    section = render_series_units_section(context)
    rule = render_production_caller_rule(context)

    assert "### Later open units in this series" in section
    assert "#102" in section
    assert "git-probes 08: adopt the probes" in section
    assert "**Name the production caller.**" in rule
    assert (
        "unless a later open unit of the same series names it as something that unit will call or adopt"
        in rule
    )
    assert "cite that issue number next to the name" in rule
    assert "A name no later open unit claims stays blocking." in rule


def test_non_series_rendering_keeps_the_unqualified_blocking_rule() -> None:
    rule = render_production_caller_rule(None)

    assert "**Name the production caller.**" in rule
    assert '"Tested but never called" is a blocking (Important-or-higher) finding' in rule
    assert "unless a later open unit" not in rule
    assert render_series_units_section(None) == ""


def test_local_series_unit_review_packet_lists_later_open_units() -> None:
    from _local_lane_fixtures import (
        _app,
        _init_repo,
        _make_branch,
        _seed_issue_state,
        _write_issue,
        new_repo_root,
    )
    from charlie_work.labels import transition

    repo = new_repo_root()
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    branch = "agent/issue-7-git-probes"
    _make_branch(repo, branch, "git_probes.py", "def ref_tip():\n    return None\n")
    app = _app(repo, issues_dir)
    labels = app.config.labels
    title = "git-probes 07: add git_probes local probes"
    _write_issue(
        issues_dir,
        7,
        slug="git-probes-07",
        title=title,
        labels=(labels.ready, labels.in_progress),
    )
    transition(app.gh, labels, 7, "local_work_ready", state_path=app.paths.state_file)
    _seed_issue_state(app, 7, branch=branch, title=title)
    _write_issue(
        issues_dir,
        8,
        slug="git-probes-08",
        title="git-probes 08: adopt typed probes in the Local path",
    )
    _write_issue(
        issues_dir,
        9,
        slug="git-probes-09",
        title="git-probes 09: move worktree ancestry probes",
        state="closed",
    )

    result = app._local_review_packets()

    assert result["packets"] and result["packets"][0]["ok"] is True
    packet = (app.paths.prs / "pr-7" / "review-prompt.md").read_text(encoding="utf-8")
    assert "### Later open units in this series" in packet
    assert "#8" in packet
    assert "git-probes 08: adopt typed probes in the Local path" in packet
    assert "#9" not in packet
    assert "unless a later open unit of the same series" in packet


def test_body_listing_cannot_make_an_earlier_ordinal_a_later_unit() -> None:
    current = _issue(
        101,
        "git-probes 08: adopt typed probes",
        body="Later units:\n\n- #102 is listed as a later unit.\n",
    )
    earlier = _issue(102, "git-probes 07: add git_probes local probes")

    context = build_series_context(current, [current, earlier])

    assert context is not None
    assert context.later_units == ()


def test_later_units_prose_without_a_list_is_not_a_series_declaration() -> None:
    issue = _issue(
        101,
        "add the typed registry seam",
        body="Later units are out of scope here.\nSee #202 for background.\n",
    )

    assert issue_may_be_series(issue) is False


def test_series_title_may_carry_a_spaced_series_name() -> None:
    current = _issue(101, "typed registry 1: add the seam")
    later = _issue(102, "typed registry 2: adopt the seam")

    context = build_series_context(current, [current, later])

    assert context is not None
    assert context.series_name == "typed-registry"
    assert [unit.number for unit in context.later_units] == [102]
