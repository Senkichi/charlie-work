from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class DeprecatedConfigKey:
    section: str
    key: str
    replacement: str | None
    removal_issue: int

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.key}"


DEPRECATED_CONFIG_KEYS: tuple[DeprecatedConfigKey, ...] = ()


def deprecated_keys_in(data: Mapping[str, Any]) -> list[DeprecatedConfigKey]:
    found: list[DeprecatedConfigKey] = []
    for entry in DEPRECATED_CONFIG_KEYS:
        section = data.get(entry.section)
        if isinstance(section, Mapping) and entry.key in section:
            found.append(entry)
    return found


def repo_state_path(repo_root: Path, state_dir: str) -> Path:
    from . import layout

    root = Path(state_dir)
    if not root.is_absolute():
        root = repo_root / root
    return layout.state_file_path(root)


def emit_deprecated_key_reads(
    data: Mapping[str, Any],
    *,
    source_path: Path,
    state_path: Path,
    repo: str | None = None,
) -> None:
    from .instrumentation import log_event

    for entry in deprecated_keys_in(data):
        try:
            # write-gate-exempt(issue=1976): read-time observability; config load has no write_gate and must fire under dry-run.
            log_event(
                state_path,
                "config_key_deprecated_read",
                {
                    "section": entry.section,
                    "key": entry.key,
                    "source": str(source_path),
                    "replacement": entry.replacement,
                    "issue_number": entry.removal_issue,
                },
                repo=repo,
            )
        except Exception:  # noqa: BLE001 — instrumentation never breaks config load
            pass
