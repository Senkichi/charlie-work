"""The text a cloud session starts from.

The session is started by firing the repo's cloud scheduled task, whose
stored prompt (``TASK_PROMPT``) is the same for every launch. The fire text
names the prompt branch; everything else, the cloud protocol and the worker
prompt itself, travels in the prompt file on that branch.
"""

from __future__ import annotations

from .outcome import OUTCOME_FILENAME, PROMPT_FILENAME

STOP_TEXT = "FLEET-STOP: stop working now and push nothing further."

_PROTOCOL = """\
# Cloud session protocol (read this first)

You are running in a cloud VM, not on the fleet host. Your task is the section
after the line of dashes. These rules take precedence over anything in it that
assumes the fleet host.

1. Work on branch `{branch}`. It is already on origin; check it out first with
   `git fetch origin {branch} && git checkout -B {branch} FETCH_HEAD`.
   Commit there and push with `git push origin HEAD:refs/heads/{branch}`.
   Push to no other branch except the outcome branch in step 3.
2. Do not open a pull request. {pull_request_rule}
3. Where the task tells you to write `.worker-outcome.json`, write that JSON
   object to `/tmp/{outcome_filename}` instead and, after your final push of
   `{branch}`, deliver it as the only file on branch `{outcome_branch}`:

       blob=$(git hash-object -w /tmp/{outcome_filename})
       tree=$(printf '100644 blob %s\\t{outcome_filename}\\n' "$blob" | git mktree)
       commit=$(git commit-tree "$tree" -m outcome)
       git push origin "$commit:refs/heads/{outcome_branch}"

   A push outcome must carry `"push_succeeded": true`{new_pr_fields}
   and `"head_sha"` (the output of `git rev-parse HEAD` after your final push).
   A blocked outcome must carry `"outcome": "blocked"`, `"reason_kind"` and
   `"detail"`. Every outcome shape is delivered this way, including
   `verified_no_changes`, even where the task says to push nothing for it: the
   outcome branch is the only way the fleet hears of it. Delivering the outcome
   is the last thing you do.
4. Add a `"tests"` object to the outcome: the command you ran, how many tests
   passed and failed, and under `"environment_only"` the ids of tests that fail
   only because this VM lacks something the fleet host has. Do not change code
   to make those pass.
5. Where the task names a directory on the fleet host, use the root of your
   repository checkout instead.
6. If you receive the message `{stop_text}`, stop at once and push nothing more.
7. The task's scratch-file rule (`$TMPDIR` only, never a literal `/tmp/...` path)
   guards a host that sessions share. This VM is yours alone, so `/tmp` is private
   to this session: rule 3 uses it, and so do you whenever `$TMPDIR` is unset.
8. If the task's test command starts with the path of a fleet-host executable (as
   `ci-fleet test ... --` does), that tool is not installed here. Run the part
   after its `--` instead, on the test files your diff touches and the tests that
   cover the modules it changes. Run the full suite only when the diff changes a
   public signature, a return shape, an exception another module consumes, a DB
   schema or a module re-export.
9. A task step that runs the fleet's own tooling (for example
   `python -m charlie_work.attachment_contracts`) applies only if that command
   runs here; if it does not, skip it and say so in `{say_so_field}`. Post no comment on
   a pull request{comment_rule}

---

"""


# The parts of the protocol that depend on whether the pull request exists yet.
_NEW_PR_WORDING = {
    "pull_request_rule": "The fleet opens it from the outcome you report.",
    "new_pr_fields": ', `"pr_title"`, `"pr_body"`',
    "say_so_field": "pr_body",
    "comment_rule": ": none exists yet. Put what it would say in `pr_body`.",
}
_REWORK_WORDING = {
    "pull_request_rule": "This branch already has one; the fleet applies your outcome to it.",
    "new_pr_fields": "",
    "say_so_field": "pr_comment",
    "comment_rule": (
        " yourself: put what it would say in the outcome's `pr_comment`, and the\n"
        "   fleet posts it."
    ),
}


def build_prompt_file(
    prompt_text: str, *, branch: str, outcome_branch: str, rework: bool = False
) -> str:
    """The prompt-branch file: the cloud protocol, then the worker prompt unchanged.

    ``rework`` words the protocol for a branch whose pull request already exists.
    """
    header = _PROTOCOL.format(
        branch=branch,
        outcome_branch=outcome_branch,
        outcome_filename=OUTCOME_FILENAME,
        stop_text=STOP_TEXT,
        **(_REWORK_WORDING if rework else _NEW_PR_WORDING),
    )
    return header + prompt_text


PROMPT_BRANCH_PREFIX = "fleet-prompt/"

# The fixed prompt stored on each repo's cloud scheduled task. Every launch
# fires the same task; only the fire text (the prompt branch) differs.
TASK_PROMPT = (
    "Fleet task. The fire payload that follows this message holds one branch name "
    f"and nothing else. Fetch that branch from origin and read the file {PROMPT_FILENAME} "
    f"at its tip (git fetch origin BRANCH, then git show FETCH_HEAD:{PROMPT_FILENAME}), "
    "then follow that file exactly. If no payload follows, or it is not a single branch "
    f"name starting with {PROMPT_BRANCH_PREFIX}, reply NO-PAYLOAD and stop."
)


def build_fire_text(prompt_branch: str) -> str:
    """The text a launch fires the task with: the prompt branch name, nothing else."""
    if not prompt_branch.startswith(PROMPT_BRANCH_PREFIX) or any(
        ch.isspace() for ch in prompt_branch
    ):
        raise ValueError(f"not a prompt branch: {prompt_branch!r}")
    return prompt_branch
