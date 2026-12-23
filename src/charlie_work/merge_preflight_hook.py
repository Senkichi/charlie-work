from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

_GH_PR_MERGE = re.compile(r"\bgh(?:\s+[^\s;|&]+)*?\s+pr(?:\s+[^\s;|&]+)*?\s+merge\b")


def _strip_heredoc_bodies(command: str) -> str:
    out: list[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False
    while i < n:
        ch = command[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(command[i + 1])
            i += 2
            continue
        if ch == "<" and i + 1 < n and command[i + 1] == "<":
            heredoc_end = _try_strip_one_heredoc(command, i, out)
            if heredoc_end is not None:
                i = heredoc_end
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _try_strip_one_heredoc(command: str, lt_lt_start: int, out: list[str]) -> int | None:
    n = len(command)
    j = lt_lt_start + 2
    strip_tabs = False
    if j < n and command[j] == "-":
        strip_tabs = True
        j += 1
    while j < n and command[j] in " \t":
        j += 1
    delim_quote: str | None = None
    if j < n and command[j] in "'\"":
        delim_quote = command[j]
        j += 1
    delim_start = j
    while j < n and (command[j].isalnum() or command[j] == "_"):
        j += 1
    delim = command[delim_start:j]
    if delim_quote and j < n and command[j] == delim_quote:
        j += 1
    if not delim:
        return None
    rest_start = j
    while j < n and command[j] != "\n":
        j += 1
    line_end = j
    body_start = j + 1 if j < n else n
    k = body_start
    while k < n:
        line_start = k
        while k < n and command[k] != "\n":
            k += 1
        line = command[line_start:k]
        candidate = line.lstrip("\t") if strip_tabs else line
        if candidate.rstrip() == delim:
            after_close = k + 1 if k < n else n
            out.append(command[rest_start:line_end])
            if line_end < n:
                out.append("\n")
            return after_close
        if k < n:
            k += 1
    return None


def _load_fleet_roots() -> dict[str, Path] | None:
    from charlie_work import layout

    path = layout.fleet_registry_path()
    try:
        if not path.exists():
            return {}
        registry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(registry, dict):
        return None
    roots: dict[str, Path] = {}
    repos = registry.get("repos", {})
    if not isinstance(repos, dict):
        return None
    for name, entry in repos.items():
        if not isinstance(entry, dict):
            return None
        root = entry.get("repo_root")
        if not isinstance(root, str) or not root:
            return None
        roots[name.lower()] = Path(root)
    return roots


def _repo_for_cwd(roots: dict[str, Path], cwd: Path) -> str | None:
    resolved = cwd.resolve()
    for name, root in roots.items():
        try:
            root_resolved = root.resolve()
        except OSError:
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return name
    return None


_SHELL_SEPARATORS = frozenset({";", "|", "&", "&&", "||", "\n"})

_MERGE_VALUE_FLAGS = frozenset(
    {"t", "subject", "b", "body", "F", "body-file", "A", "author-email", "match-head-commit"}
)
_MERGE_BOOLEAN_FLAGS = frozenset(
    {
        "admin",
        "auto",
        "disable-auto",
        "delete-branch",
        "d",
        "merge",
        "m",
        "squash",
        "s",
        "rebase",
        "r",
        "help",
    }
)


def _parse_gh_merge_targets(command: str, cwd: Path | None = None) -> list[dict[str, Any]]:
    stripped = _strip_heredoc_bodies(command)
    try:
        lex = shlex.shlex(stripped, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return [{"pr": None, "repo": None, "cd_cwd": None}] if _GH_PR_MERGE.search(command) else []

    targets: list[dict[str, Any]] = []
    gh_repo_env: str | None = None
    effective_cwd: Path | None = None
    command_start_cwd: Path | None = None
    pipeline_depth = 0
    cwd_stack: list[tuple[Path | None, int, Path | None]] = []
    command_position = True
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "(":
            cwd_stack.append((effective_cwd, pipeline_depth, command_start_cwd))
            pipeline_depth = 0
            command_start_cwd = effective_cwd
            command_position = True
            idx += 1
            continue
        if tok == ")" or tok.startswith(")"):
            if cwd_stack:
                effective_cwd, pipeline_depth, command_start_cwd = cwd_stack.pop()
            command_position = True
            idx += 1
            continue
        if command_position and tok == "cd":
            if idx + 1 < len(tokens):
                next_tok = tokens[idx + 1]
                if (
                    next_tok not in _SHELL_SEPARATORS
                    and next_tok != "("
                    and not next_tok.startswith("-")
                ):
                    resolved = _resolve_cd_path(next_tok, cwd)
                    if resolved is not None:
                        effective_cwd = resolved
                    idx += 2
                    command_position = False
                    continue
            idx += 1
            command_position = False
            continue
        env_match = re.fullmatch(r"GH_REPO=(\S+)", tok)
        if env_match:
            gh_repo_env = env_match.group(1)
            idx += 1
            command_position = False
            continue
        if tok in _SHELL_SEPARATORS:
            if tok == "|":
                effective_cwd = command_start_cwd
                pipeline_depth += 1
            elif tok == "&":
                effective_cwd = command_start_cwd
                pipeline_depth = 0
            elif pipeline_depth > 0:
                effective_cwd = command_start_cwd
                pipeline_depth = 0
            command_start_cwd = effective_cwd
            command_position = True
            idx += 1
            continue
        matched_end, flag_repo = _match_gh_pr_merge(tokens, idx)
        if matched_end is None:
            idx += 1
            command_position = False
            continue
        pr: int | None = None
        pr_ambiguous = False
        repo: str | None = flag_repo
        i = matched_end
        while i < len(tokens):
            tok = tokens[i]
            if tok in _SHELL_SEPARATORS:
                break
            if tok in ("-R", "--repo") and i + 1 < len(tokens):
                repo = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--repo="):
                repo = tok.split("=", 1)[1]
            elif tok.startswith("-"):
                if "=" in tok or tok.lstrip("-") in _MERGE_BOOLEAN_FLAGS:
                    pass
                elif tok.lstrip("-") in _MERGE_VALUE_FLAGS and i + 1 < len(tokens):
                    i += 2
                    continue
                elif pr is None:
                    pr_ambiguous = True
            elif pr is None and not pr_ambiguous and re.fullmatch(r"\d+", tok):
                pr = int(tok)
            elif pr is None and not pr_ambiguous and tok.startswith("https://github.com/"):
                url_match = re.search(r"/pull/(\d+)", tok)
                if url_match:
                    pr = int(url_match.group(1))
                    repo_match = re.search(r"github\.com/([^/]+/[^/]+)/pull/", tok)
                    if repo_match:
                        repo = repo_match.group(1)
            i += 1
        if repo is None:
            repo = gh_repo_env
        if repo and repo.startswith("https://github.com/"):
            repo = "/".join(repo.rstrip("/").split("/")[-2:])
        targets.append({"pr": pr, "repo": repo, "cd_cwd": effective_cwd})
        idx = i
        command_position = False
    return targets


def _resolve_cd_path(raw: str, cwd: Path | None) -> Path | None:
    expanded = os.path.expanduser(os.path.expandvars(raw))
    path = Path(expanded)
    if path.is_absolute():
        return path
    if cwd is not None:
        return (cwd / path).resolve()
    return None


def _match_gh_pr_merge(tokens: list[str], start: int) -> tuple[int | None, str | None]:
    if tokens[start] != "gh":
        return None, None
    repo: str | None = None
    i = start + 1
    for expected_word in ("pr", "merge"):
        while i < len(tokens):
            tok = tokens[i]
            if tok in _SHELL_SEPARATORS:
                return None, None
            if tok in ("-R", "--repo") and i + 1 < len(tokens):
                repo = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--repo="):
                repo = tok.split("=", 1)[1]
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            break
        if i >= len(tokens) or tokens[i] != expected_word:
            return None, None
        i += 1
    return i, repo


def _run_merge_check(repo_root: Path, pr_number: int) -> tuple[bool, str]:
    import contextlib
    import io

    from charlie_work.cli import main as charlie_main

    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = charlie_main(["--repo", str(repo_root), "merge-check", str(pr_number)])
    except SystemExit as exc:
        rc = int(exc.code or 0)
    except Exception as exc:  # noqa: BLE001 - a broken preflight must deny, not crash the hook
        return False, f"merge-check raised {type(exc).__name__}: {exc}"
    return rc == 0, out.getvalue().strip()


def _deny(reason: str) -> None:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )


def _decide(tool_name: str, tool_input: dict[str, Any], cwd: Path) -> str | None:
    if tool_name == "mcp__github__merge_pull_request":
        owner = tool_input.get("owner")
        repo = tool_input.get("repo")
        pr = tool_input.get("pullNumber")
        name = f"{owner}/{repo}".lower() if owner and repo else None
        roots = _load_fleet_roots()
        if roots is None:
            return (
                "merge_pull_request intercepted but the fleet registry is "
                "unreadable; cannot verify merge authorization (#894). Fix "
                "fleet.json or merge via charlie ship-it."
            )
        if name is None or name not in roots:
            return None
        if not isinstance(pr, int) or isinstance(pr, bool):
            return f"cannot determine PR number from merge_pull_request input {pr!r}"
        ok, detail = _run_merge_check(roots[name], pr)
        if ok:
            return None
        return (
            f"merge-check denied PR #{pr} in {name}: {detail or 'not authorized'}. "
            f"Record a verdict (charlie verdict) or an operator override "
            f"(charlie merge-authorize) first."
        )

    if tool_name != "Bash":
        return None
    command = tool_input.get("command") or ""
    targets = _parse_gh_merge_targets(command, cwd)
    if not targets:
        return None

    roots = _load_fleet_roots()
    if roots is None:
        return (
            "gh pr merge intercepted but the fleet registry is unreadable; "
            "cannot verify merge authorization (#894). Fix fleet.json or "
            "merge via charlie ship-it."
        )
    for target in targets:
        name: str | None = None
        if target["repo"]:
            name = target["repo"].lower()
        elif target["cd_cwd"] is not None:
            name = _repo_for_cwd(roots, target["cd_cwd"])
        else:
            name = _repo_for_cwd(roots, cwd)
            if name is not None:
                print(
                    f"merge-check hook: no --repo flag and no cd in command; "
                    f"inferring repo from hook cwd {cwd}. If the merge targets "
                    f"a different repo, use --repo or cd.",
                    file=sys.stderr,
                )
        if name is None or name not in roots:
            continue
        pr = target["pr"]
        if pr is None:
            return (
                f"gh pr merge without an explicit PR number in fleet repo {name}; "
                f"cannot preflight authorization (#894). Re-run as "
                f"'gh pr merge <number> ...' so merge-check can verify it."
            )
        ok, detail = _run_merge_check(roots[name], pr)
        if not ok:
            return (
                f"merge-check denied PR #{pr} in {name}: {detail or 'not authorized'}. "
                f"Record a verdict (charlie verdict) or an operator override "
                f"(charlie merge-authorize) first."
            )
    return None


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return 0
    tool_name = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return 0
    try:
        reason = _decide(tool_name, tool_input, Path.cwd())
    except Exception as exc:  # noqa: BLE001 - hook crash must not deny unrelated tools
        command = tool_input.get("command") or ""
        is_merge_shaped = tool_name == "mcp__github__merge_pull_request" or (
            tool_name == "Bash"
            and bool(_GH_PR_MERGE.search(command) or _parse_gh_merge_targets(command))
        )
        if is_merge_shaped:
            _deny(f"merge preflight hook errored ({type(exc).__name__}: {exc}); failing closed")
            return 0
        return 0
    if reason is not None:
        _deny(reason)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via the hook subprocess
    sys.exit(main())
