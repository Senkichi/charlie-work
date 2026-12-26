from __future__ import annotations

import hashlib
import logging
import math
import re
import tomllib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import layout, markdown_fence, markdown_guard

logger = logging.getLogger(__name__)

REFUSAL_EVENT_KIND = "outbound_body_secret_refused"

_EXAMPLE_FENCE_INFO = "example-secret"

_NON_TERMINATOR_RUN_RE = re.compile(r"[^\r\n]+")

_RULES_PATH = Path(__file__).parent / "_vendor" / "gitleaks" / "secrets.toml"

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*(.*)$")


class OutboundBodyGuardError(RuntimeError): ...


@dataclass(frozen=True)
class SecretMatch:
    rule_id: str
    part: str
    line: int
    match_sha256: str


@dataclass(frozen=True)
class _Rule:
    rule_id: str
    pattern: re.Pattern[str]
    keywords: frozenset[str]
    entropy: float | None
    secret_group: int
    allowlist_regexes: tuple[re.Pattern[str], ...]


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _legacy_example_secret_line_indices(text: str) -> set[int]:
    lines = text.split("\n")
    masked: set[int] = set()
    in_fence = False
    exempt = False
    close_re: re.Pattern[str] | None = None
    for i, line in enumerate(lines):
        stripped = line.rstrip("\r")
        if not in_fence:
            m = _FENCE_OPEN_RE.match(stripped)
            if m is None:
                continue
            fence, info = m.group(1), m.group(2).strip()
            if fence[0] == "`" and "`" in info:
                continue
            in_fence = True
            exempt = info == _EXAMPLE_FENCE_INFO
            close_re = re.compile(rf"^[ \t]{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
            if exempt:
                masked.add(i)
        else:
            if exempt:
                masked.add(i)
            if close_re is not None and close_re.match(stripped):
                in_fence = False
                exempt = False
                close_re = None
    return masked


def _legacy_mask_ranges(text: str) -> list[tuple[int, int]]:
    masked = _legacy_example_secret_line_indices(text)
    ranges: list[tuple[int, int]] = []
    offset = 0
    for index, line in enumerate(text.split("\n")):
        if index in masked:
            ranges.extend(_content_runs(line, offset))
        offset += len(line) + 1
    return ranges


def _scan_mask_ranges(text: str) -> list[tuple[int, int]]:
    contents = markdown_fence.split_lines(text)
    masked: set[int] = set()
    for fence in markdown_fence.scan(text).fences:
        if fence.info == _EXAMPLE_FENCE_INFO:
            masked.update(range(fence.start, fence.end if fence.closed else len(contents)))
    ranges: list[tuple[int, int]] = []
    offset = 0
    for index, raw in enumerate(markdown_fence.split_lines(text, keepends=True)):
        if index in masked:
            ranges.extend(_content_runs(contents[index], offset))
        offset += len(raw)
    return ranges


def _legacy_masked_text(text: str) -> str:
    masked = _legacy_example_secret_line_indices(text)
    lines = text.split("\n")
    return "\n".join("" if i in masked else line for i, line in enumerate(lines))


def _content_runs(line: str, offset: int) -> list[tuple[int, int]]:
    return [(offset + m.start(), offset + m.end()) for m in _NON_TERMINATOR_RUN_RE.finditer(line)]


def _mask_example_secret_fences(
    text: str, *, on_disagreement: markdown_guard.DisagreementCallback | None = None
) -> str:
    ranges = markdown_guard.intersect_ranges(
        _legacy_mask_ranges(text),
        _scan_mask_ranges(text),
        guard=markdown_guard.GUARD_OUTBOUND_MASK,
        on_disagreement=on_disagreement,
    )
    pieces: list[str] = []
    cursor = 0
    for start, end in ranges:
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


@lru_cache(maxsize=1)
def _rules() -> tuple[_Rule, ...]:
    with _RULES_PATH.open("rb") as handle:
        doc = tomllib.load(handle)
    compiled: list[_Rule] = []
    for raw in doc.get("rules", []):
        allowlist = tuple(
            re.compile(pattern)
            for entry in raw.get("allowlists", [])
            for pattern in entry.get("regexes", [])
        )
        compiled.append(
            _Rule(
                rule_id=raw["id"],
                pattern=re.compile(raw["regex"]),
                keywords=frozenset(k.lower() for k in raw.get("keywords", [])),
                entropy=raw.get("entropy"),
                secret_group=int(raw.get("secretGroup") or 0),
                allowlist_regexes=allowlist,
            )
        )
    return tuple(compiled)


def _scan_masked(masked: str, *, part: str) -> tuple[SecretMatch, ...]:
    lowered = masked.lower()
    matches: list[SecretMatch] = []
    for rule in _rules():
        if rule.keywords and not any(kw in lowered for kw in rule.keywords):
            continue
        for m in rule.pattern.finditer(masked):
            secret = m.group(rule.secret_group) if rule.secret_group else m.group(0)
            if not secret:
                continue
            if rule.entropy is not None and _shannon_entropy(secret) < rule.entropy:
                continue
            if any(allow.search(m.group(0)) for allow in rule.allowlist_regexes):
                continue
            line = masked.count("\n", 0, m.start()) + 1
            matches.append(
                SecretMatch(
                    rule_id=rule.rule_id,
                    part=part,
                    line=line,
                    match_sha256=hashlib.sha256(secret.encode("utf-8")).hexdigest(),
                )
            )
    return tuple(matches)


def scan_outbound_text(
    text: str,
    *,
    part: str,
    on_disagreement: markdown_guard.DisagreementCallback | None = None,
) -> tuple[SecretMatch, ...]:
    if not text:
        return ()
    legacy_masked = _legacy_masked_text(text)
    composed_masked = _mask_example_secret_fences(text, on_disagreement=on_disagreement)
    composed = _scan_masked(composed_masked, part=part)
    if legacy_masked == composed_masked:
        return composed
    legacy = _scan_masked(legacy_masked, part=part)
    composed_keys = {(m.rule_id, m.line, m.match_sha256) for m in composed}
    extra = [m for m in legacy if (m.rule_id, m.line, m.match_sha256) not in composed_keys]
    return composed + tuple(extra)


def refusal_summary(surface: str, matches: tuple[SecretMatch, ...]) -> str:
    rule_ids = ",".join(sorted({m.rule_id for m in matches}))
    parts = ",".join(sorted({m.part for m in matches}))
    return (
        f"outbound {surface} refused: {len(matches)} credential-pattern "
        f"match(es) [{rule_ids}] in {parts} -- see "
        f"{REFUSAL_EVENT_KIND} event in events.db"
    )


def _state_path_for(repo_root: Path | None, state_dir: str | None) -> Path | None:
    if repo_root is None:
        return None
    from .paths import runtime_paths

    return runtime_paths(
        repo_root, state_dir or layout.DEFAULT_STATE_DIR, check_phantom=False
    ).state_file


def _disagreement_sink(
    repo_root: Path | None, state_dir: str | None
) -> markdown_guard.DisagreementCallback | None:
    if repo_root is None:
        return None

    def _emit(disagreement: markdown_guard.Disagreement) -> None:
        try:
            state_path = _state_path_for(repo_root, state_dir)
        except Exception:  # noqa: BLE001 -- telemetry only; fall back to the ambient sink
            state_path = None
        markdown_guard.emit_disagreement(disagreement, state_path=state_path, repo=repo_root.name)

    return _emit


def check_outbound_write(
    *,
    surface: str,
    parts: Iterable[tuple[str, str | None]],
    repo_root: Path | None,
    state_dir: str | None = None,
    issue_number: int | None = None,
    pr_number: int | None = None,
) -> tuple[SecretMatch, ...]:
    try:
        matches: list[SecretMatch] = []
        on_disagreement = _disagreement_sink(repo_root, state_dir)
        for part, text in parts:
            if text:
                matches.extend(
                    scan_outbound_text(text, part=part, on_disagreement=on_disagreement)
                )
        if not matches:
            return ()

        logger.warning(
            "outbound body write refused (%s): %d credential-pattern match(es) "
            "across %s; refusing before any API call",
            surface,
            len(matches),
            sorted({m.part for m in matches}),
        )
        state_path = _state_path_for(repo_root, state_dir)
        if state_path is not None:
            from .instrumentation import log_event

            payload: dict[str, object] = {
                "surface": surface,
                "rule_ids": sorted({m.rule_id for m in matches}),
                "parts": sorted({m.part for m in matches}),
                "match_count": len(matches),
                "matches": [
                    {
                        "rule_id": m.rule_id,
                        "part": m.part,
                        "line": m.line,
                        "match_sha256": m.match_sha256,
                    }
                    for m in matches[:20]
                ],
            }
            if issue_number is not None:
                payload["issue_number"] = issue_number
            if pr_number is not None:
                payload["pr_number"] = pr_number
            # write-gate-exempt(issue=1505): no WriteGate by design; log_event is documented here
            log_event(state_path, REFUSAL_EVENT_KIND, payload, repo=repo_root.name)
        return tuple(matches)
    except OutboundBodyGuardError:
        raise
    except Exception as exc:
        raise OutboundBodyGuardError(
            f"outbound body guard failed for {surface}: {type(exc).__name__}: {exc}"
        ) from exc
