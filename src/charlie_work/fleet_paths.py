from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def _paths_equal(a: Path, b: Path) -> bool:
    return os.path.normcase(os.fspath(a)) == os.path.normcase(os.fspath(b))


def detect_path_virtualization(literal: Path) -> tuple[Path, Path] | None:
    try:
        resolved = literal.resolve()
    except OSError:
        return None
    if not _paths_equal(resolved, literal):
        return (literal, resolved)
    return None


_ADMIN_SHARE_WARNED: set[str] = set()

_FLEET_PROBE_CACHE_TTL_SECONDS = 30.0
_FLEET_PROBE_CACHE: dict[str, tuple[float, list[tuple[Path, Path]], Path | None | object]] = {}
_ROUTE_UNPROBED: object = object()
_MONOTONIC = time.monotonic


def _fleet_file_findings(literal: Path) -> list[tuple[Path, Path]]:
    try:
        entries = list(literal.iterdir())
    except OSError:
        return []
    findings: list[tuple[Path, Path]] = []
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        diverged = detect_path_virtualization(entry)
        if diverged is not None:
            findings.append(diverged)
    return findings


def _fleet_file_findings_cached(literal: Path) -> list[tuple[Path, Path]]:
    key = os.path.normcase(os.path.abspath(str(literal)))
    now = _MONOTONIC()
    cached = _FLEET_PROBE_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _FLEET_PROBE_CACHE_TTL_SECONDS:
        return cached[1]
    findings = _fleet_file_findings(literal)
    _FLEET_PROBE_CACHE[key] = (now, findings, _ROUTE_UNPROBED)
    return findings


def _administrative_route(literal: Path) -> Path | None:
    admin = _administrative_share_form(literal)
    if admin is None:
        return None
    try:
        return admin if admin.exists() else None
    except OSError:
        return None


def _route_for(literal: Path, findings: list[tuple[Path, Path]]) -> Path | None:
    if not findings:
        return None
    return _administrative_route(literal)


def _fleet_probe_cached(
    literal: Path,
) -> tuple[list[tuple[Path, Path]], Path | None]:
    key = os.path.normcase(os.path.abspath(str(literal)))
    now = _MONOTONIC()
    cached = _FLEET_PROBE_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _FLEET_PROBE_CACHE_TTL_SECONDS:
        _stamp, findings, route = cached
        if route is _ROUTE_UNPROBED:
            route = _route_for(literal, findings)
            _FLEET_PROBE_CACHE[key] = (cached[0], cached[1], route)
        return findings, route
    findings = _fleet_file_findings(literal)
    route = _route_for(literal, findings)
    _FLEET_PROBE_CACHE[key] = (now, findings, route)
    return findings, route


def _default_fleet_dir_literal() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "charlie-work"


def fleet_dir_virtualization(
    *, override: str | None = None
) -> tuple[Path, Path] | list[tuple[Path, Path]] | None:
    if override is not None:
        literal = Path(override)
    else:
        env_override = os.environ.get("CHARLIE_WORK_FLEET_DIR")
        literal = Path(env_override) if env_override else _default_fleet_dir_literal()
    dir_diverged = detect_path_virtualization(literal)
    if dir_diverged is not None:
        return dir_diverged
    return _fleet_file_findings(literal) or None


def _administrative_share_form(literal: Path) -> Path | None:
    drive = literal.drive
    if len(drive) != 2 or not drive.endswith(":"):
        return None
    try:
        rest = literal.relative_to(literal.anchor)
    except ValueError:
        return None
    if not rest.parts:
        return None
    return Path("\\\\localhost\\", drive[0] + "$", *rest.parts)


def _drive_letter_form(share: Path) -> Path:
    drive = share.drive
    if not drive.startswith("\\\\"):
        return share
    host, _, share_name = drive.lstrip("\\").partition("\\")
    if (
        host.lower() != "localhost"
        or len(share_name) != 2
        or not share_name.endswith("$")
        or not share_name[0].isalpha()
    ):
        return share
    return type(share)(f"{share_name[0]}:\\", *share.parts[1:])


def _route_around_fork(literal: Path) -> Path:
    findings, route = _fleet_probe_cached(literal)
    if not findings:
        return literal
    names = ", ".join(pair[0].name for pair in findings)
    if str(literal) not in _ADMIN_SHARE_WARNED:
        _ADMIN_SHARE_WARNED.add(str(literal))
        if route is not None:
            logger.warning(
                "Fleet dir per-file virtualization detected (%s resolve elsewhere "
                "in %s); routing host-wide fleet state to the non-redirected "
                "route %s instead (issue #2806).",
                names,
                literal,
                route,
            )
        else:
            logger.warning(
                "Fleet dir per-file virtualization detected (%s resolve elsewhere "
                "in %s), but the non-redirected route does not exist; keeping the "
                "literal path — reads and writes hit the private fork and will "
                "diverge from scheduled tasks and daemons (issue #2806).",
                names,
                literal,
            )
    result = route if route is not None else literal
    return result


def warn_fleet_dir_virtualization_on_write(literal: Path, *, context: str) -> None:
    diverged = detect_path_virtualization(literal)
    if diverged is not None:
        _literal, resolved = diverged
        logger.warning(
            "Fleet dir virtualization detected while %s: %s resolves to %s — "
            "this write lands in a private copy invisible to scheduled tasks and "
            "daemons reading the same path string (issue #624; see also #590). "
            "Daemon-visible state must be written via a non-redirected route "
            "(e.g. a UNC path).",
            context,
            literal,
            resolved,
        )
        return
    try:
        if not literal.is_dir():
            return
    except OSError:
        return
    if literal.drive.startswith("\\"):
        return
    for file_literal, resolved in _fleet_file_findings_cached(literal):
        logger.warning(
            "Fleet dir virtualization detected while %s: %s resolves to %s — "
            "a per-file MSIX fork (#2806): reading this path returns the private "
            "copy while scheduled tasks and daemons get the real file. "
            "Daemon-visible state must be written via a non-redirected route "
            "(e.g. a UNC path).",
            context,
            file_literal,
            resolved,
        )


def fleet_dir(*, override: str | None = None) -> Path:
    if override is not None:
        return Path(override)

    env_override = os.environ.get("CHARLIE_WORK_FLEET_DIR")
    if env_override:
        return Path(env_override)

    if sys.platform == "win32":
        return _route_around_fork(_default_fleet_dir_literal())

    return _default_fleet_dir_literal()
