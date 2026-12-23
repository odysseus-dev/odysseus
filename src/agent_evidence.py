"""Compatibility alias for the canonical agent evidence contracts.

The canonical implementation lives in :mod:`backend.agent.evidence`. Replace
this legacy module entry with that same module object so imports and monkeypatches
through either path share one namespace.
"""

import sys as _sys

from backend.agent import evidence as _canonical

_sys.modules[__name__] = _canonical
