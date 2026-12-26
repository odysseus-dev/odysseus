"""Compatibility alias for canonical Harness V2 trace contracts.

The trace codecs and persistence format live in :mod:`backend.agent.trace`.
This module resolves to the canonical module object for legacy imports.
"""

import sys as _sys

from backend.agent import trace as _canonical

_sys.modules[__name__] = _canonical
