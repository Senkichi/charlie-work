from __future__ import annotations

CONTEXT_VAR = "CI_FLEET_LEDGER_CONTEXT"
TICKET_VAR = "CI_FLEET_LEDGER_TICKET"


def ledger_env(context: str, issue_number: int) -> dict[str, str]:
    return {CONTEXT_VAR: context, TICKET_VAR: str(issue_number)}
