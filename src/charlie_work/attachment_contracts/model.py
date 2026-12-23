from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Kind = Literal[
    "typer_app",
    "click_group",
    "blueprint",
    "class",
    "migration_runner",
    "test_module",
]

Severity = Literal["block", "advise", "error"]


@dataclass(frozen=True)
class AttachmentPoint:
    kind: Kind
    identity: str
    file: str
    members: tuple[str, ...]
    is_linear_ledger: bool = False
    is_structurally_trivial: bool = False

    @property
    def member_count(self) -> int:
        return len(self.members)


@dataclass(frozen=True)
class ScanResult:
    root: str
    points: tuple[AttachmentPoint, ...]
    parse_failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class SaturationVerdict:
    point: AttachmentPoint
    saturated: bool
    q3: float
    iqr: float
    boundary: float
    population: int


@dataclass(frozen=True)
class KindStats:
    kind: Kind
    q3: float
    iqr: float
    boundary: float
    population: int


@dataclass(frozen=True)
class Finding:
    severity: Severity
    file: str
    identity: str
    message: str
    redirect: str | None = None


@dataclass(frozen=True)
class Bump:
    to: int
    reason: str
    actor: Literal["interactive", "worker"]
    ack: str = ""


@dataclass(frozen=True)
class BaselineEntry:
    kind: Kind
    identity: str
    file: str
    member_count: int
    boundary: float
    bumps: tuple[Bump, ...] = field(default_factory=tuple)
    pinned: bool = False


@dataclass(frozen=True)
class Redirect:
    destination: str
    rationale: str
    is_new_module: bool


@dataclass(frozen=True)
class AdvisoryRecord:
    severity: Severity
    file: str
    identity: str
    message: str
    redirect: str | None = None
    timestamp: str | None = None


@dataclass(frozen=True)
class ScaffoldPlan:
    path: str
    content: str
    registration_note: str
