# Review claim policy has one owner; path differences are declared inputs

Accepted 2026-12-19; records the ownership rule behind the Reviewer dispatch apply shell (issue #3578).

`review_claim` owns the Review claim transitions and predicates. `review_claim.apply.run_reviewer_dispatch` owns the one claim, launch and settle protocol shared by the Reviewer dispatch paths: pending claims are saved under one state lock, launches run outside that lock, and outcomes are settled under a second lock.

The PR path and the Local path differ only through the frozen `DispatchDifferences` value a caller supplies: how a branch and reviewed head resolve, whether the issue number is stamped, what a launch-time quota hit does, the permanent Event payload shape, and that shape's extra payload fields. No path may keep or grow a second copy of the protocol.

`QuotaConsequence.LEDGER_ONLY` remains the Local path's declared input while issue #2089 is open: its quota consequence is the Quota ledger write at the hit, outside any lock, with no reviewer-quota backoff. `DispatchEventShape.LOCAL` is permanent; the Operator declined converging the Local Events onto the PR shape.

## Considered Options

- **Amend ADR-0009.** Rejected. ADR-0009 records that reviewer launch exceptions are per-PR failure values at the launch-port boundary; ownership of the claim/launch/settle protocol is a different kind of decision.
- **No record.** Rejected. The shell only stays single-owner if future edits can point at an explicit decision; otherwise the two paths can re-grow private copies one convenience edit at a time.

## Consequences

- A new dispatch path declares its differences as data and calls the shell; it does not reimplement claim, launch or settle.
- A behavior shared by both paths has one edit site in `review_claim.apply`; a behavior that differs belongs in `DispatchDifferences`, not in a conditional scattered through the shell.
- Hand-written claim-field literals continue to ratchet down as callers move their writes through `review_claim.step`.
