"""``cloud:`` config section -- settings for the claude-cloud worker harness.

Lives outside ``config.py`` for the same reason ``opencode_config.py`` does,
and is re-exported there as the type of ``OrchestratorConfig.cloud``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from .cloud_session.billing import is_billing_variable
from .config_validation import Coerced, CommandTemplate, NonNeg, Positive, Typed


@dataclass(frozen=True)
class CloudConfig:
    """Settings for ``worker.harness: claude-cloud`` (or a ``claude-cloud``
    fallback entry).

    ``enabled``: kill switch. ``False`` behaves as a session cap of 0: the role
    chain moves to its next entry.

    ``max_concurrent_sessions``: how many cloud sessions may be live across the
    fleet. Cloud sessions are counted here and not against host session caps.

    ``command``: the ``claude`` CLI invocation the watcher uses; empty means
    ``("claude",)``. No placeholder is expanded.

    ``poll_seconds``: how often the watcher looks for the session's outcome;
    at least 1, since 0 would poll without pause.

    ``max_session_minutes``: how long the watcher waits before it tells the
    session to stop and exits as a failed launch; at least 1, since 0 would
    time out before the session could start.

    ``worker_env``: merged into the watcher's environment after sanitisation.
    A key naming a billing variable (see ``fire_token_env``) is rejected at
    construction, so config offers no route that restores one.

    ``trigger_id``: the repo's cloud scheduled task, fired to start each
    session. Empty behaves as a session cap of 0, as does an empty
    ``fire_token_env``. Set it in the repo's own config layer, never in this
    repo.

    ``fire_token_env``: the name of the environment variable that holds that
    task's token. The token itself never appears in config. A name that
    ``billing.is_billing_variable`` matches (``billing.BILLING_ENV``, ignoring
    case and surrounding whitespace) is rejected at construction: those
    variables are stripped from the environment of every cloud command.

    ``launch_prefix``: argv put before the watcher command, so a secret store
    can inject the token variable into the watcher alone (for example
    ``["<secret-wrapper>", "run", "<NAME>", "--"]``). The token has to reach
    the watcher through it: an empty prefix would leave the variable in the
    daemon's environment, which the daemon hands to every local worker it
    starts, so a ``fire_token_env`` with no prefix behaves as a session cap of
    0 and ``charlie doctor --adapter-probe`` reports it as an error. No
    placeholder is expanded.

    ``strip_session_footer``: whether the daemon removes the footer a cloud
    session leaves on issue/PR bodies and conversation comments it authored.

    ``allow_public_repo``: the watcher publishes the worker prompt on a branch of
    ``origin``, which anyone can read when the repo is public. It checks the
    repo's visibility before it publishes and refuses a public repo (or one it
    cannot read the visibility of) unless this is true. Off by default; setting
    it is the operator's approval to put worker prompts on a public repo.
    """

    enabled: Annotated[bool, Typed] = True
    max_concurrent_sessions: Annotated[int, Typed, NonNeg] = 5
    command: Annotated[tuple[str, ...], CommandTemplate(())] = ()
    poll_seconds: Annotated[int, Typed, Positive] = 60
    max_session_minutes: Annotated[int, Typed, Positive] = 120
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)
    trigger_id: Annotated[str, Typed] = ""
    fire_token_env: Annotated[str, Typed] = ""
    launch_prefix: Annotated[tuple[str, ...], CommandTemplate(())] = ()
    strip_session_footer: Annotated[bool, Typed] = True
    allow_public_repo: Annotated[bool, Typed] = False

    @property
    def has_launch_wrapper(self) -> bool:
        """Whether ``launch_prefix`` names a program to run the watcher through."""
        return bool(self.launch_prefix) and bool(self.launch_prefix[0].strip())

    def __post_init__(self) -> None:
        if is_billing_variable(self.fire_token_env):
            raise ValueError(
                f"cloud.fire_token_env must not be {self.fire_token_env.strip()}: "
                "that variable is removed so cloud sessions bill the subscription"
            )
        for key in self.worker_env:
            if is_billing_variable(key):
                raise ValueError(
                    f"cloud.worker_env must not set {key.strip()}: "
                    "that variable is removed so cloud sessions bill the subscription"
                )
