"""Behavioral contracts for main request preparation at the new domain seams."""
import json
import logging

import pytest

from backend.agent.tool_adapters import collections, email, media, workspace
from src.tool_types import ToolBlock


def _notes(blocks, forced, expected=frozenset({'search'}), body=False, snapshot=True):
    return collections.classify_notes_batch(
        blocks, ('manage_notes', forced) if forced is not None else None,
        snapshot, 'show note contents',
        _notes_expected_actions=lambda text: set(expected),
        _notes_body_requested=lambda text: body,
    )


def _email_callbacks(trace, results=None):
    results = results or {}
    names = ['_is_email_account_identity_request', '_parse_qwen_explicit_download_attachment_request',
             '_parse_qwen_explicit_unsubscribe_email_request', '_parse_qwen_explicit_unsubscribe_scan_request',
             '_parse_qwen_explicit_spam_scan_request', '_recent_spam_candidates_from_tool_context',
             '_parse_qwen_explicit_block_sender_request', '_parse_qwen_explicit_bulk_email_request',
             '_parse_qwen_explicit_email_topic_bulk_action_request']
    def callback(name):
        def run(value):
            trace.append(name)
            return results.get(name)
        return run
    return {name: callback(name) for name in names}


