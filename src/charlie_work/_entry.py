from __future__ import annotations

import importlib.metadata
import os
import platform
import re
import sys
import tomllib
from pathlib import Path

_DIST_NAME = "charlie-work"
_EXIT_UNMET_REQUIREMENTS = 2

try:
    from packaging.requirements import Requirement as _PackagingRequirement
except ImportError:  # pragma: no cover - depends on the environment's packaging
    _PackagingRequirement = None


def _stdlib_version_key(version: str) -> tuple[int, ...] | None:
    source = version.split("+", 1)[0].strip().lower()
    if not source:
        return None
    segments: list[int] = []
    for chunk in re.split(r"[._-]", source):
        if not re.fullmatch(r"\d+", chunk):
            return None
        segments.append(int(chunk))
    return tuple(segments)


def _stdlib_spec_satisfied(installed: str, op: str, spec_version: str) -> bool | None:
    if op == "===":
        return None
    if "*" in installed or "*" in spec_version:
        return None
    left_raw = _stdlib_version_key(installed)
    right_raw = _stdlib_version_key(spec_version)
    if left_raw is None or right_raw is None:
        return None
    width = max(len(left_raw), len(right_raw))
    left = left_raw + (0,) * (width - len(left_raw))
    right = right_raw + (0,) * (width - len(right_raw))
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    if op == "~=":
        if len(right_raw) < 2:
            return None
        fixed = right_raw[:-1]
        return left >= right and left[: len(fixed)] == fixed
    return None


def _stdlib_marker_variable(name: str) -> str | None:
    if name == "extra":
        return ""
    if name == "sys_platform":
        return sys.platform
    if name == "platform_system":
        return platform.system()
    if name == "os_name":
        return os.name
    if name == "platform_machine":
        return platform.machine()
    if name == "platform_python_implementation":
        return platform.python_implementation()
    if name == "implementation_name":
        return sys.implementation.name
    if name == "python_version":
        return f"{sys.version_info[0]}.{sys.version_info[1]}"
    if name == "python_full_version":
        return platform.python_version()
    return None


_ORDERING_OPERATORS = (">=", "<=", ">", "<")


def _stdlib_marker_applies(marker: str) -> bool | None:
    text = marker.strip()
    if not text:
        return True
    if "(" in text or ")" in text or re.search(r"\bin\b", text):
        return None

    def condition_truth(condition: str) -> bool | None:
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(.+?)\s*$", condition)
        if match is None:
            return None
        variable, remainder = match.groups()
        value = _stdlib_marker_variable(variable)
        if value is None:
            return None
        operator = None
        for token in ("==", "!=", ">=", "<=", ">", "<", "~="):
            if remainder.startswith(token):
                operator = token
                break
        if operator is None:
            return None
        operand = remainder[len(operator) :].strip()
        if len(operand) >= 2 and operand[0] == operand[-1] and operand[0] in "'\"":
            operand = operand[1:-1]
        if operator in ("==", "!="):
            return (value == operand) if operator == "==" else (value != operand)
        if operator == "~=":
            return _stdlib_spec_satisfied(value, operator, operand)
        if operator in _ORDERING_OPERATORS and (
            not re.match(r"\d", value) or not re.match(r"\d", operand)
        ):
            return None
        return _stdlib_spec_satisfied(value, operator, operand)

    applies: bool | None = False
    for or_clause in re.split(r"\s+or\s+", text, flags=re.IGNORECASE):
        clause_truth: bool | None = True
        for condition in re.split(r"\s+and\s+", or_clause, flags=re.IGNORECASE):
            truth = condition_truth(condition)
            if truth is None:
                return None
            clause_truth = bool(clause_truth) and truth
        applies = bool(applies) or bool(clause_truth)
    return applies


def _stdlib_parse_requirement(
    text: str,
) -> tuple[str, list[tuple[str, str]], str | None] | None:
    body, _, marker = text.partition(";")
    match = re.match(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)", body)
    if match is None:
        return None
    name = match.group(1)
    rest = body[match.end() :].strip()
    if rest.startswith("["):
        close = rest.find("]")
        if close < 0:
            return None
        rest = rest[close + 1 :].strip()
    specs: list[tuple[str, str]] = []
    if rest:
        if rest.startswith("(") and rest.endswith(")"):
            rest = rest[1:-1].strip()
        for part in rest.split(","):
            spec = re.match(r"^(>=|<=|!=|~=|==|>|<)\s*(.+?)\s*$", part.strip())
            if spec is None:
                return None
            specs.append((spec.group(1), spec.group(2).strip("'\"")))
    return name, specs, marker.strip() or None


def _installed_version(name: str) -> str | None:
    for candidate in (name, name.replace("-", "_"), name.replace("_", "-")):
        try:
            return importlib.metadata.version(candidate)
        except importlib.metadata.PackageNotFoundError:
            continue
    return None


def _requirement_satisfied(text: str) -> tuple[bool, str, str | None]:
    if _PackagingRequirement is not None:
        requirement = _PackagingRequirement(text)
        name = requirement.name
        if requirement.marker is not None and not requirement.marker.evaluate({"extra": ""}):
            return True, name, None
        installed = _installed_version(name)
        if installed is None:
            return False, name, None
        return (
            bool(requirement.specifier.contains(installed, prereleases=True)),
            name,
            installed,
        )

    parsed = _stdlib_parse_requirement(text)
    if parsed is None:
        return True, text, None
    name, specs, marker = parsed
    if marker:
        applies = _stdlib_marker_applies(marker)
        if applies is None or not applies:
            return True, name, None
    installed = _installed_version(name)
    if installed is None:
        return False, name, None
    for operator, spec_version in specs:
        satisfied = _stdlib_spec_satisfied(installed, operator, spec_version)
        if satisfied is None:
            return True, name, installed
        if not satisfied:
            return False, name, installed
    return True, name, installed


def _declared_requirements() -> list[str]:
    requires = importlib.metadata.requires(_DIST_NAME)
    return list(requires or [])


def _unmet_requirements() -> list[tuple[str, str, str | None]]:
    unmet: list[tuple[str, str, str | None]] = []
    for text in _declared_requirements():
        if not text.strip():
            continue
        satisfied, name, installed = _requirement_satisfied(text)
        if not satisfied:
            unmet.append((name, text, installed))
    return unmet


def _is_uv_tool_environment(prefix: str) -> bool:
    parts = Path(prefix).parts
    return len(parts) >= 3 and parts[-2] == "tools" and parts[-3] == "uv"


def _project_root() -> Path | None:
    return _project_root_from(Path(__file__).resolve().parent)


def _project_root_from(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        pyproject = directory / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            continue
        if declared.get("project", {}).get("name") == _DIST_NAME:
            return directory
    return None


_RECOVERY_CHECKOUT_PLACEHOLDER = "<path to your charlie-work checkout>"


def _recovery_command(unmet: list[tuple[str, str, str | None]]) -> str:
    refresh = " ".join(f"--refresh-package {name}" for name, _, _ in unmet)
    root = _project_root()
    path = root if root is not None else _RECOVERY_CHECKOUT_PLACEHOLDER
    return f"uv tool install --editable {path} --force {refresh}".rstrip()


def _failure_message(unmet: list[tuple[str, str, str | None]]) -> str:
    lines = ["charlie cannot start: required dependencies are missing or too old.", ""]
    for name, text, installed in unmet:
        installed_text = installed or "<not installed>"
        lines.append(f"  {name}: declared {text}, installed {installed_text}")
    lines.append("")
    if _is_uv_tool_environment(sys.prefix):
        lines.extend(
            [
                "A uv tool environment tracks the checkout's source but never",
                "re-resolves its dependencies. Reinstall it to pick up what the",
                "checkout's pyproject.toml declares:",
                "",
                f"  {_recovery_command(unmet)}",
                "",
                "charlie does not run this for you: reinstalling a tool environment",
                "is a supply-chain-sensitive action that stays operator-initiated.",
            ]
        )
    else:
        lines.extend(
            [
                f"This is not a uv tool environment (prefix: {sys.prefix}).",
                "Re-sync the environment from the checkout that declares",
                "the versions listed above:",
                "",
                "  uv sync",
            ]
        )
    return "\n".join(lines)


def main() -> int:
    try:
        unmet = _unmet_requirements()
    except Exception:  # noqa: BLE001 - a check failure above must fail open
        unmet = []
    if unmet:
        print(_failure_message(unmet), file=sys.stderr)
        sys.exit(_EXIT_UNMET_REQUIREMENTS)
    from charlie_work.cli import main as cli_main  # noqa: PLC0415 - lazy by design

    return cli_main()
