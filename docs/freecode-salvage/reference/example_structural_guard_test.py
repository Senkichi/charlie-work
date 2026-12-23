from __future__ import annotations

import ast
from pathlib import Path

_REPO_SRC = Path(__file__).resolve().parents[1] / "src" / "freecode"


_CLAUDE_DIR_FRAGMENT = ".claude"
_CLAUDE_CREDENTIALS_FILE_FRAGMENT = ".credentials.json"


def _literal_is_claude_credential_path(s: str) -> bool:
    return _CLAUDE_DIR_FRAGMENT in s and _CLAUDE_CREDENTIALS_FILE_FRAGMENT in s


def _node_targets_claude_credential_path(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            if _literal_is_claude_credential_path(sub.value):
                return True
        if isinstance(sub, ast.JoinedStr):
            joined = "".join(
                v.value
                for v in sub.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
            if _literal_is_claude_credential_path(joined):
                return True
    return False


def _collect_python_files() -> list[Path]:
    return sorted(_REPO_SRC.rglob("*.py"))


_FORBIDDEN_CALLS = frozenset({"open", "read_text", "read_bytes"})


def _ast_call_names(path: Path, target_names: frozenset[str]) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fname: str | None = None
        if isinstance(node.func, ast.Name):
            fname = node.func.id
        elif isinstance(node.func, ast.Attribute):
            fname = node.func.attr
        if fname in target_names:
            hits.append((node.lineno, fname))
    return hits


def test_claude_code_tool_module_has_no_byte_reads() -> None:
    path = _REPO_SRC / "tooling" / "claude_code.py"
    assert path.exists(), f"claude_code.py not found at {path}"
    hits = _ast_call_names(path, _FORBIDDEN_CALLS)
    assert not hits, (
        "tooling/claude_code.py must remain stat-only on credential paths "
        f"(ADR 006C); found forbidden calls: {hits!r}"
    )


def test_claude_code_env_module_has_no_byte_reads() -> None:
    path = _REPO_SRC / "cli_lane" / "claude_code_env.py"
    assert path.exists(), f"claude_code_env.py not found at {path}"
    hits = _ast_call_names(path, _FORBIDDEN_CALLS)
    assert not hits, (
        "cli_lane/claude_code_env.py must not open files (ADR 006C Option B); "
        f"found forbidden calls: {hits!r}"
    )


def test_claude_code_credential_paths_ast_guard() -> None:
    offenders: list[str] = []
    for py in _collect_python_files():
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name: str | None = None
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name not in {"open", "read_bytes", "read_text"}:
                continue
            receivers: list[ast.AST] = []
            if isinstance(node.func, ast.Attribute):
                receivers.append(node.func.value)
            for arg in node.args:
                receivers.append(arg)
            for expr in receivers:
                if _node_targets_claude_credential_path(expr):
                    rel = py.relative_to(_REPO_SRC.parent.parent)
                    offenders.append(
                        f"{rel}:{node.lineno}: forbidden {func_name}() near "
                        f"Claude Code credential path literal"
                    )

    assert not offenders, (
        "ADR 006C structural guard found forbidden Claude Code credential byte reads:\n"
        + "\n".join(f"  {v}" for v in offenders)
        + "\n\nOnly stat/exists calls are permitted on Claude Code credential paths "
        "(ADR 006C Locked behaviors)."
    )


_CLAUDE_CODE_TOOL_MODULE = _REPO_SRC / "tooling" / "claude_code.py"


def _call_targets_claude_code_service(node: ast.Call) -> bool:
    if not node.args:
        return False
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value == "Claude Code"
    return False


def test_macos_keychain_deny_rule_no_get_password_for_claude_code() -> None:
    offenders: list[str] = []
    for py in _collect_python_files():
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name: str | None = None
            if isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            elif isinstance(node.func, ast.Name):
                func_name = node.func.id
            if func_name != "get_password":
                continue
            if _call_targets_claude_code_service(node):
                rel = py.relative_to(_REPO_SRC.parent.parent)
                offenders.append(
                    f"{rel}:{node.lineno}: forbidden keyring.get_password("
                    f"\"Claude Code\", ...) — ADR 006C OQ4 deny rule"
                )

    assert not offenders, (
        "ADR 006C OQ4 structural deny rule violated:\n"
        + "\n".join(f"  {v}" for v in offenders)
        + "\n\nfreecode's keyring usage for Claude Code must scope to the "
        "freecode-managed ANTHROPIC_API_KEY slot keyed by provider_id='claude_code', "
        "never to Anthropic's own 'Claude Code' service name."
    )


def test_claude_code_constants_in_known_credential_paths() -> None:
    from freecode.tooling import _known_credential_paths as kcp

    assert kcp.CLAUDE_DIR_FRAGMENT == ".claude"
    assert kcp.CLAUDE_CREDENTIALS_FILE_FRAGMENT == ".credentials.json"
    assert kcp.CLAUDE_DIR_FRAGMENT in kcp.CLI_CREDENTIAL_PATH_FRAGMENTS
    assert kcp.CLAUDE_CREDENTIALS_FILE_FRAGMENT in kcp.CLI_CREDENTIAL_PATH_FRAGMENTS


def test_claude_code_helper_paths_do_not_read_filesystem() -> None:
    from pathlib import Path as _P

    from freecode.tooling._known_credential_paths import (
        claude_config_dir,
        claude_credentials_path,
    )

    home = _P("/tmp/never-touched")
    cfg = claude_config_dir(home)
    creds = claude_credentials_path(home)
    assert cfg == home / ".claude"
    assert creds == home / ".claude" / ".credentials.json"
    assert not cfg.exists()


def test_guard_failure_template_references_006c() -> None:
    text = Path(__file__).read_text(encoding="utf-8")
    assert "006C" in text


def test_composite_rule_matches_fabricated_offender() -> None:
    assert _literal_is_claude_credential_path("/home/me/.claude/.credentials.json")
    assert not _literal_is_claude_credential_path("/etc/some/.credentials.json")
    assert not _literal_is_claude_credential_path("/home/me/.claude/config.yaml")
