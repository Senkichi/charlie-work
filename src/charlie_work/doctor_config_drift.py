from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .config import OrchestratorConfig

TRIAGE_LABEL_MAP_PATH = Path("docs") / "agents" / "triage-labels.md"
AVIATOR_CONFIG_PATH = Path(".aviator") / "config.yml"
TRIAGE_READY_ROLE = "ready-for-agent"


def _triage_map_ready_label(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = stripped.split("|")
        if cells and not cells[0].strip():
            cells = cells[1:]
        if cells and not cells[-1].strip():
            cells = cells[:-1]
        cells = [cell.strip().strip("`").strip() for cell in cells]
        if len(cells) >= 2 and cells[0] == TRIAGE_READY_ROLE:
            return cells[1]
    return None


def _check_triage_label_map(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    if not (repo_root / TRIAGE_LABEL_MAP_PATH).is_file():
        add(
            "triage-label map",
            True,
            f"{TRIAGE_LABEL_MAP_PATH} not adopted — nothing to verify",
            severity="warning",
        )
        return

    path = repo_root / TRIAGE_LABEL_MAP_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        add("triage-label map", False, f"could not read {path}: {exc}")
        return

    mapped = _triage_map_ready_label(text)
    expected = config.labels.ready
    if mapped is None:
        add(
            "triage-label map",
            False,
            f"{TRIAGE_LABEL_MAP_PATH} has no `{TRIAGE_READY_ROLE}` row — the "
            f"skills plugin's ready role maps to nothing; the row must name "
            f"the configured ready label `{expected}`",
        )
        return
    if mapped != expected:
        add(
            "triage-label map",
            False,
            f"`{TRIAGE_READY_ROLE}` maps to `{mapped}` in "
            f"{TRIAGE_LABEL_MAP_PATH} but the configured ready label is "
            f"`{expected}` — issues a skill marks ready would sit on a label "
            "intake never dispatches on",
        )
        return
    add(
        "triage-label map",
        True,
        f"`{TRIAGE_READY_ROLE}` maps to `{mapped}`, matching labels.ready",
    )


def _check_aviator_required_checks(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    if not (repo_root / AVIATOR_CONFIG_PATH).is_file():
        add(
            "aviator required checks",
            True,
            f"{AVIATOR_CONFIG_PATH} absent — nothing to compare",
            severity="warning",
        )
        return

    path = repo_root / AVIATOR_CONFIG_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        add(
            "aviator required checks",
            False,
            f"could not parse {AVIATOR_CONFIG_PATH}: {exc}",
            severity="warning",
        )
        return

    rules = raw.get("merge_rules") if isinstance(raw, dict) else None
    preconditions = rules.get("preconditions") if isinstance(rules, dict) else None
    aviator_checks = (
        preconditions.get("required_checks") if isinstance(preconditions, dict) else None
    )
    if not isinstance(aviator_checks, list):
        add(
            "aviator required checks",
            True,
            f"{AVIATOR_CONFIG_PATH} declares no merge_rules.preconditions.required_checks list",
            severity="warning",
        )
        return

    aviator_set = {str(item) for item in aviator_checks}
    config_set = {str(item) for item in config.auto_merge.required_checks}
    if aviator_set == config_set:
        add(
            "aviator required checks",
            True,
            f"{len(aviator_set)} required check(s) match auto_merge.required_checks",
        )
        return

    parts: list[str] = []
    only_config = sorted(config_set - aviator_set)
    only_aviator = sorted(aviator_set - config_set)
    if only_config:
        parts.append(f"only in auto_merge.required_checks: {only_config}")
    if only_aviator:
        parts.append(f"only in {AVIATOR_CONFIG_PATH}: {only_aviator}")
    add(
        "aviator required checks",
        False,
        "required_checks differ — " + "; ".join(parts),
        severity="warning",
    )
