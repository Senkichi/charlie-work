# The Lane opener owns the per-repo lock lifetime

Accepted 2026-12-17.

A Fleet pass Lane is opened only by the Lane opener. The opener resolves the repo's config, decides whether retirement skips the Lane, takes the repo's supervisor lock, constructs the client and app, and hands the lock to the Lane it returns. Once a Lane exists, its lock has exactly one release owner: `Lane.close()`. The Lane body calls `close()` from its `finally`, so normal completion, a lane failure, and a cooperative deadline exit all release the lock after the pass-close budget row is written. If `fleet_loop` cannot submit an opened Lane to its pool, `fleet_loop` calls `close()` itself before recording or re-raising the submission failure. If opening fails after the opener has taken the lock, the opener releases it before reporting the open failure.

`fleet_loop` shuts its pool down without `cancel_futures`. A queued Lane cancelled before it starts would never enter the Lane body, so its `finally` would never run and its supervisor lock would remain held for the life of the process. Leaving a started Lane running is the safe direction: the lock stays owned by that Lane and is released by its own close path.

The Reap sweep is not a Lane. It takes no per-repo supervisor lock and keeps its own construction rather than being forced through the Lane opener.

## Considered Options

- **Cancel queued futures and release their locks from `fleet_loop`.** Rejected. That gives two owners of one lock: the Lane close path and the loop's cancellation path. The owner cannot be determined from outside the executor, so a close and a cancellation release can race or both be skipped.
- **A mode argument on the opener for the Reap sweep.** Rejected by the Operator. The sweep is not a Lane, takes no lock, and should not carry Lane policy or lifetime machinery merely to share construction code.

## Consequences

- Code that opens a Lane never releases its lock directly; only the opener may do so while opening is still incomplete, and only `Lane.close()` may do so after a Lane exists.
- A submit failure records the Lane's zero-spend `"lane"` budget row before releasing the lock, because closing the Lane is part of submission-failure containment.
- Fleet passes cannot use executor cancellation as a lane-cleanup mechanism. Deadline and shutdown behavior must remain cooperative inside the Lane body.
- A future consumer that wants Lane construction must either be a real Lane with a lock lifetime or keep a separate construction, as the Reap sweep does.
