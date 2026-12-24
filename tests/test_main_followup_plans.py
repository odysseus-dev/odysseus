"""Same-batch followup plans observe exact evidence without executing effects."""
import copy
import json
import logging

import pytest

from backend.agent.tool_adapters import collections, email
from src.tool_types import ToolBlock

LOGGER = logging.getLogger(__name__)


def search_plan(*, topic=None, bulk=(), disabled=(), content='{}', **overrides):
    callbacks = dict(
        _last_user='inspect matching mail', ToolBlock=ToolBlock, logger=LOGGER,
        _parse_qwen_explicit_email_topic_bulk_action_request=lambda text: topic,
        _email_bulk_blocks_from_search_output=lambda *args, **kwargs: bulk,
        _single_email_uid_from_tool_output=lambda text: 'mail-007',
        _parse_qwen_explicit_email_search_request=lambda text: True,
        _is_explicit_latest_email_open_request=lambda text: False,
        _email_send_requested=lambda text: False,
    )
    callbacks.update(overrides)
    return email.search_email_effects(ToolBlock('search_emails', content), {'output': 'observed'}, '', set(disabled), **callbacks)


