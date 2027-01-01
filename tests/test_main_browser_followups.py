"""Browser plans retain observed refs, ordering and native call identity."""
import copy
import json
import logging

import pytest

from src.tool_types import ToolBlock

LOGGER = logging.getLogger(__name__)


STORE = 'Detected page type: global store-selector landing page.\nLocal shopping link: @e17'
SEARCH = 'combobox "Search by product" [ref=e42]'


