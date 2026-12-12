"""``fleet.max_concurrent_sessions_by_harness``: per-harness live-session ceilings (issue #2757).

``fleet.global_max_concurrent_sessions`` counts every live worker session on this host,
whatever its harness. But the quota it was sized for -- a shared Devin account's rate limit --
binds only the sessions that draw on that account, so a free-model worker (say an
``opencode`` entry) occupied a Devin-ceiling slot it did not spend. This map scopes a
ceiling to the harness it protects::

    fleet:
      global_max_concurrent_sessions: 10   # host-level total, all harnesses
      max_concurrent_sessions_by_harness:
        devin-shell: 3                     # the shared-account ceiling

Keys are harness names (``harnesses.HARNESS_REGISTRY``), values non-negative ints
(``0`` blocks the harness outright); a harness not named and not remote has no ceiling
of its own and is bounded only by the total. Absent or empty -- the default -- changes
nothing for a worker chain with no remote harness.

A harness whose registry entry is ``remote`` (sessions run off the fleet host, e.g.
``claude-cloud``) always has a cap of its own when it appears in the worker chain,
read from the ``cloud`` section unless the map names it (and 0 whenever the cloud is
disabled or lacks a trigger or a token variable, whatever the map says), and its
sessions are left out of the total; see :func:`effective_harness_caps`, the one
function through which a harness's cap is read. A fresh launch on such a harness is
not bound by the total either (``ConcurrencyGovernorResult.remote_limit``).

Where each half lives:

* the fleet-wide live count per harness is measured by the concurrency governor
  (``reap_dispatch._apply_concurrency_governor``) from sidecar ``adapter_kind`` mapped
  through the registry -- no harness list is hardcoded anywhere;
* the cap is enforced after role-chain selection, because only then is the launch's
  harness known: a selected entry on a full harness falls through to the next entry
  with room, else the launch is clamped to zero with ``clamped_by: harness_max``
  (``worker_launch_gate._apply_harness_caps``).

Only this module validates and freezes the map, so a parsed ``FleetConfig`` and a
hand-built one are held to the same rules.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from .config_validation import FieldError
from .harnesses import HARNESS_REGISTRY

if TYPE_CHECKING:
    from .config import OrchestratorConfig

KEY = "max_concurrent_sessions_by_harness"


def freeze_harness_caps(raw: object) -> Mapping[str, int]:
    """Validate ``raw`` and return it as an immutable ``{harness: cap}`` view.

    Raises :class:`FieldError` (keyed ``max_concurrent_sessions_by_harness``; the
    section parser prefixes ``fleet.``) for a non-mapping, an unregistered harness
    name, or a cap that is not a non-negative int (a bool is not an int here).
    """
    if not isinstance(raw, Mapping):
        raise FieldError(KEY, "mapping of harness name to non-negative int", raw, "type")
    caps: dict[str, int] = {}
    for harness, cap in raw.items():
        if not isinstance(harness, str) or harness not in HARNESS_REGISTRY:
            raise FieldError(
                KEY,
                f"a registered harness name (valid: {', '.join(sorted(HARNESS_REGISTRY))})",
                harness,
            )
        if isinstance(cap, bool) or not isinstance(cap, int):
            raise FieldError(f"{KEY}.{harness}", "non-negative int", cap, "type")
        if cap < 0:
            raise FieldError(f"{KEY}.{harness}", ">= 0", cap)
        caps[harness] = cap
    return MappingProxyType(caps)


def effective_harness_caps(config: OrchestratorConfig) -> Mapping[str, int]:
    """The live-session ceiling per harness for the repo ``config`` belongs to.

    The one place a harness's cap is read: the concurrency governor, the fleet launch
    lock gate and both per-harness gates call it, so they cannot disagree about which
    harnesses are capped. ``config`` is the dispatching repo's layered config, which
    is how the repo's own ``cloud.trigger_id`` reaches the fleet-level caps.

    A harness whose registry entry is ``remote`` -- one named in the map or in the
    worker chain -- has cap ``0`` when ``cloud.enabled`` is false, ``cloud.trigger_id``
    or ``cloud.fire_token_env`` is blank, or ``cloud.launch_prefix`` names no program
    (the kill switch, a repo with no cloud task to fire, a task with no token to fire
    it, and a token with no wrapper to keep it out of the daemon's environment),
    whatever the map says. When the cloud is enabled and has all of them, its cap is
    the map's entry, else
    ``cloud.max_concurrent_sessions``. Every other harness has the map's entry or no
    ceiling. A chain with no remote harness and an unset map therefore yields an empty
    mapping; a mapping whose caps are all ``0`` needs no live count to be enforced, so
    in both cases the fleet walk and the fleet lock stay off (see
    :func:`has_live_cap`).
    """
    caps = dict(config.fleet.max_concurrent_sessions_by_harness)
    cloud = config.cloud
    cloud_usable = (
        cloud.enabled
        and bool(cloud.trigger_id.strip())
        and bool(cloud.fire_token_env.strip())
        and cloud.has_launch_wrapper
    )
    for harness in [*caps, *(entry.harness for entry in config.worker.chain)]:
        capabilities = HARNESS_REGISTRY.get(harness)
        if capabilities is None or not capabilities.remote:
            continue
        if cloud_usable:
            caps.setdefault(harness, cloud.max_concurrent_sessions)
        else:
            caps[harness] = 0
    return MappingProxyType(caps)


def leading_remote_harnesses(config: OrchestratorConfig) -> tuple[str, ...]:
    """The ``remote`` harnesses ahead of the worker chain's first entry on this host.

    Role-chain selection moves past an entry only when the entry is unusable or its
    harness cap is full; a full host is not such a reason. So these are the only
    harnesses a launch can land on while the host has no room.
    """
    leading: dict[str, None] = {}
    for entry in config.worker.chain:
        capabilities = HARNESS_REGISTRY.get(entry.harness)
        if capabilities is None or not capabilities.remote:
            break
        leading[entry.harness] = None
    return tuple(leading)


def has_live_cap(caps: Mapping[str, int]) -> bool:
    """Whether any harness in ``caps`` has room that only a live count can bound.

    A cap of ``0`` blocks its harness whatever the live count is, so a mapping of
    zeros is enforced without the fleet-wide walk or the fleet launch lock that
    keep a positive ceiling honest across repos.
    """
    return any(cap > 0 for cap in caps.values())
