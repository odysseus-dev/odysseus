"""Email tables keep their natural column sizing instead of collapsing cells."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_email_bubble_tables_use_auto_layout_and_soft_wrapping():
    css = (ROOT / "static/css/14-email.css").read_text(encoding="utf-8")
    table_blocks = re.findall(r"\.email-bubble-body table \{([^}]*)\}", css)
    layout_blocks = [b for b in table_blocks if "table-layout" in b]
    assert layout_blocks
    assert all("table-layout: auto !important;" in b for b in layout_blocks)
    cell_blocks = re.findall(r"\.email-bubble-body td,\n\.email-bubble-body th \{([^}]*)\}", css)
    wrap_blocks = [b for b in cell_blocks if "overflow-wrap" in b]
    assert wrap_blocks
    assert all("overflow-wrap: break-word !important;" in b for b in wrap_blocks)
    assert all("word-break: normal !important;" in b for b in wrap_blocks)
    assert "overflow-wrap: anywhere !important;" not in "\n".join(wrap_blocks)
    assert ".email-bubble-body {\n  overflow-x: auto;" in css
