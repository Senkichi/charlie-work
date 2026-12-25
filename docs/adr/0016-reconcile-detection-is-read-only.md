# Reconcile detection is read-only

Accepted 2026-12-25.

Reconcile detection is read-only on the host by construction: every Reconcile round invokes `detect_drift` and the other detectors with host effects disabled. They may compare GitHub reality, the lifecycle labels, the State cache and Worker Sidecars, but detection sends no signal to any process and does not write, stamp or unlink a Worker Sidecar. Repairs are label and State cache writes inside `apply_fixes`, behind the caller's `fix and not dry_run` gate.

A dead Worker's disposition belongs to the dead-worker sweep: failure classification, Restart intensity, Park or Salvage, and the Sidecar reap. `charlie mop-up --fix` runs that sweep before detection, so a manual repair pass and a periodic Repo pass make the same dead-Worker decision in one owner.

The launch-stall Tripwire belongs to the Supervisor. It follows `watchdog.enabled`; a repo with that switch off has no launch-stall Tripwire. After the Supervisor kills a launch-stalled Worker, the dead-worker sweep owns what happens next.

`issue_active_label_no_open_pr` remains the label-keyed backstop. It skips any issue that still has a Worker Sidecar, whether that Worker is alive or not, so Reconcile does not relabel an issue whose Worker disposition is still owned elsewhere.

## Considered Options

- **Keep the kill inside detection behind a flag.** Rejected. A flag is one default away from killing under dry run again, and it leaves host mutation inside a component whose job is comparison.
- **Keep a second copy of dead-Worker disposition inside Reconcile.** Rejected. That copy had no Restart intensity cap, no cross-repo scope check and no Park path, so the same Worker fate could produce different dispositions depending on which pass noticed it first.
- **Keep a launch-stall Tripwire that ignores `watchdog.enabled`.** Rejected. One switch would then have two meanings: off for the Supervisor's Tripwire but still on for Reconcile's copy.

## Consequences

- Read-only `charlie mop-up` no longer previews what would happen to dead Workers. Use `charlie roll-call` for Worker health and dead-Worker visibility.
- After a launch-stall kill, the issue reaches Ready when the dead-worker sweep reclaims the Worker. That can be up to about 15 minutes later.
- Adding a process signal or a Sidecar write, stamp or unlink back into detection reverses this record and requires a new decision.
