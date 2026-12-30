"""Which models are Ajax, and the behaviour Ajax was measured with."""

from __future__ import annotations

import os
import re
from typing import Any


# How Ajax was benchmarked. At temperature 0 it can repeat itself without end.
TEMPERATURE = 1.0
TOP_P = 0.95


def is_ajax_model(model: Any) -> bool:
    """True for Ajax in any packaging ("Ajax", "org/Ajax-GGUF", "/models/ajax-base-4bit")."""
    leaf = str(model or "").rstrip("/").split("/")[-1]
    return bool(re.search(r"(?:^|[-_.])ajax(?:[-_.:]|$)", leaf, re.I))


def round_granularity(model: Any = None) -> bool:
    """True when the router picks tools before every step instead of once per turn.

    Ajax was measured that way, so it is the default there; the setting wins.
    """
    value = os.getenv("ODYSSEUS_SPEC_GRANULARITY", "").strip().lower()
    return value == "round" if value else is_ajax_model(model)
