from __future__ import annotations

import ast

import pytest

from _verdict_decision_scan import (
    _may_write_review_decision,
    _review_decision_write_sites,
)


@pytest.mark.parametrize(
    ("source", "has_site"),
    [
        pytest.param(
            "def f(pr_dir) -> None:\n    record_decision(pr_dir, {})\n", True, id="bare_name"
        ),
        pytest.param(
            "from charlie_work.review_decision import record_decision\n"
            "def f(pr_dir):\n"
            "    record_decision(pr_dir, {}, None)\n",
            True,
            id="bare_name_in_function",
        ),
        pytest.param(
            "def f(pr_dir) -> None:\n    _wf.record_decision(pr_dir, {})\n",
            True,
            id="attribute_form",
        ),
        pytest.param(
            "# — note\ndef f(pr_dir) -> None:\n    _wf.record_decision(pr_dir, {})\n",
            True,
            id="non_ascii_file",
        ),
        pytest.param(
            "def f(pr_dir) -> None:\n    _wf.ｒecord_decision(pr_dir, {})\n",
            True,
            id="fullwidth_identifier",
        ),
        pytest.param("app.record_review(1)\n", False, id="other_name"),
        pytest.param("def f():\n    return 1\n", False, id="unrelated"),
    ],
)
def test_review_decision_text_gate_never_drops_a_site_the_ast_matcher_finds(
    source: str, has_site: bool
) -> None:
    checked, exempted = _review_decision_write_sites(ast.parse(source))
    assert bool(checked or exempted) is has_site
    assert _may_write_review_decision(source) is has_site


def test_review_decision_text_gate_admits_the_exempt_site_it_must_still_collect() -> None:
    source = "def merge_authorize(pr_dir):\n    _wf.record_decision(pr_dir, payload, None)\n"
    checked, exempted = _review_decision_write_sites(ast.parse(source))
    assert checked == []
    assert len(exempted) == 1, (checked, exempted)
    assert _may_write_review_decision(source) is True
