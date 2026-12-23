from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .config_validation import field_specs


def project_scoped_keys(cls: type, section_data: Mapping[str, Any]) -> dict[str, Any]:
    scoped = {spec.name for spec in field_specs(cls) if spec.markers}
    return {k: v for k, v in section_data.items() if k in scoped}
