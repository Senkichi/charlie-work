"""Compatibility import path for the no-op checkpoint helpers.

The no-op checkpoint, window-start, timestamp-normalization and paired-death
helpers live in ``charlie_work.restart_intensity``, the module that owns the
Restart-intensity cap comparisons. This module keeps the old import path
working for existing consumers and monkeypatch targets.
"""

from .restart_intensity import (  # noqa: F401  (deliberate re-export)
    _no_op_checkpoint,
    _no_op_window_start,
    _normalized_timestamps,
    _paired_death_count,
)
