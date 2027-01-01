"""Harness email result adaptation; authority and dispatch remain server-owned.

Returned follow-ups re-enter the same engine batch through normal admission,
approval and evidence processing. The adapter only observes the pending list.
"""
from __future__ import annotations



