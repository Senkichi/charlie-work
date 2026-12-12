# ci_fleet hand-offs receive the Edge client; provisioning alone can mint

Accepted 2026-12-12; implemented by the gh-argv-edge series.

ci_fleet speaks a one-method `run(argv)` client protocol. charlie-work no longer hands that protocol the owner `GitHub` object. Every observation, allocation and start-up hand-off receives the read-only Edge client returned by `GitHub.ci_fleet_client()`. The Edge client serves exactly the REST GET reads ci_fleet sends and refuses every other argv, including both runner-token mint POSTs.

`ProvisioningGitHubClient` is the only client that can mint. It is constructed inline at the six provisioning and scale-down hand-offs and nowhere else. It sends only the registration-token and remove-token POSTs through the wrapped client's guarded transport; its reads relay through the wrapped client's Edge client. Minted tokens are credentials: they are never cached, logged, or written to `state.json` or the event log.

The hand-off census test parses `src/charlie_work/` and pins this division mechanically. A new observation, allocation or start-up hand-off cannot receive a bare `GitHub`, and a minting client cannot appear at another hand-off, without failing the suite.

ci_fleet's `GitHubClient` protocol is unchanged. Runner discovery, `managed_root`, and its resolved-path containment check are untouched, and `charlie runners allocate` remains the only controller of which listeners run.

## Considered Options

- **Change ci_fleet's protocol to typed operations.** Deferred. That protocol belongs to ci_fleet's own release, and this decision does not widen or narrow it.
- **Narrow `GitHub.run` instead.** Rejected. It would leave the untyped argv surface on every business-logic caller rather than making the read-only hand-off explicit at the ci_fleet seam.
- **Hand one minting client everywhere.** Rejected. Allocation would then be able to mint runner tokens even though minting belongs only to provisioning and scale-down.

## Consequences

- Observation, allocation and start-up cannot mint runner tokens through the client charlie-work hands them.
- Provisioning and scale-down retain exactly the two mint POSTs; every unsupported or mutating non-mint argv is refused by the Edge client.
- A new ci_fleet hand-off must name its client deliberately: the Edge client for reads, or `ProvisioningGitHubClient` at a provisioning or scale-down hand-off. The census test rejects a bare owner client.
- ci_fleet can later replace its one-method protocol with typed operations on its own release cadence; this record does not depend on that change.
