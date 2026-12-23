from __future__ import annotations

from charlie_work.devin_shell import (
    DEFAULT_COMMAND_TEMPLATE,
    _REVIEW_COMMAND_TEMPLATE,
    _sanitize_review_command_template,
)


def test_sanitize_review_command_template_strips_permission_mode() -> None:
    assert _sanitize_review_command_template(DEFAULT_COMMAND_TEMPLATE) == _REVIEW_COMMAND_TEMPLATE
    assert _sanitize_review_command_template(
        ("devin", "--permission-mode=dangerous", "--permission-mode", "dangerous", "--print")
    ) == ("devin", "--print")
    assert _sanitize_review_command_template(("devin", "--print")) == ("devin", "--print")
