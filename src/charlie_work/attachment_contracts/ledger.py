from __future__ import annotations

import re
from collections import Counter
from typing import Sequence

_LEDGER_MEMBER_RE = re.compile(r"^(?P<prefix>[A-Za-z_]+?)(?P<n>\d+)$")

MIN_MATCHING_MEMBERS = 3
DOMINANCE_THRESHOLD = 0.8
_MAX_STEP = 2


def classify_ledger(members: Sequence[str]) -> bool:
    total = len(members)
    if total == 0:
        return False

    matches: list[tuple[str, int]] = []
    for name in members:
        m = _LEDGER_MEMBER_RE.match(name)
        if m is not None:
            matches.append((m.group("prefix"), int(m.group("n"))))

    if len(matches) < MIN_MATCHING_MEMBERS:
        return False

    prefix_counts = Counter(prefix for prefix, _ in matches)
    dominant_prefix, dominant_count = prefix_counts.most_common(1)[0]
    if dominant_count / total < DOMINANCE_THRESHOLD:
        return False

    numbers = sorted(n for prefix, n in matches if prefix == dominant_prefix)
    if len(numbers) < MIN_MATCHING_MEMBERS:
        return False

    for prev, curr in zip(numbers, numbers[1:]):
        step = curr - prev
        if step < 1 or step > _MAX_STEP:
            return False

    return True
