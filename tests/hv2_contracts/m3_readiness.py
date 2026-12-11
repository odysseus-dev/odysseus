"""Explicit red M3 engineering probes, outside default test discovery.

These use present interfaces. They do not approve acknowledge-and-close UI,
mint a replacement authority or bypass missing durable engine hooks.
"""
from pathlib import Path

from src.agent_runtime.canonical_engine import check_supported
from src.agent_runtime.durability.inspection import read_only_database
from tests.test_hv2_lane_a_session_save import context  # noqa: F401


def test_m3_raw_multiturn_engine_support():
    # Desired raw-history-only capability. Today this raises before any producer.
    check_supported({'endpoint_url': 'http://invalid.test', 'model': 'synthetic',
                     'messages': [{'role': 'user', 'content': 'first'},
                                  {'role': 'assistant', 'content': 'answer'},
                                  {'role': 'user', 'content': 'second'}]})


def test_m3_wal_inspection_adapter(context):
    _, database, _, _, _, _ = context
    # Unlike inventory(query_only_connection), the supplied path adapter rejects
    # WAL. No header patching, checkpointing or journal-mode change is allowed.
    with read_only_database(Path(database.engine.url.database).resolve()) as raw:
        assert raw.execute('PRAGMA query_only').fetchone()[0] == 1
