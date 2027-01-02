"""Local OCR returns its text in reading order, and the chat receives it."""

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import chat_handler
from src.agent_tools import ocr_engine
from src.agent_tools.media_tools import ExtractTextTool
from src.agent_tools.ocr_layout import reading_text
from src.tool_execution import _active_workspace


def _box(x, y, width, height=20, angle=0.0):
    """Corners of a word box at (x, y), turned by `angle` degrees about the origin."""
    a = math.radians(angle)
    corners = [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]
    return [(px * math.cos(a) - py * math.sin(a), px * math.sin(a) + py * math.cos(a)) for px, py in corners]


def _use_engine(monkeypatch, items):
    output = SimpleNamespace(txts=[t for t, _ in items], boxes=[b for _, b in items], scores=[0.99] * len(items))
    monkeypatch.setattr(ocr_engine, "_engine", lambda: lambda _path: output)


async def test_chat_gets_the_text_the_engine_read(monkeypatch):
    # Only the engine is replaced, so this covers the value passed between them.
    _use_engine(monkeypatch, [("Library opens at 9:30", _box(40, 40, 400)), ("Closed on Sunday", _box(40, 140, 300))])
    assert await chat_handler._local_ocr_text("sign.png") == "Library opens at 9:30\nClosed on Sunday"


def test_image_without_text_gives_an_empty_string(monkeypatch):
    monkeypatch.setattr(ocr_engine, "_engine", lambda: lambda _p: SimpleNamespace(txts=None, boxes=None, scores=None))
    assert ocr_engine.extract_image_text(Path("blank.png"))["text"] == ""


def test_number_filter_applies_to_the_text_too(monkeypatch):
    _use_engine(monkeypatch, [("Total", _box(0, 0, 60)), ("42.00", _box(80, 0, 60))])
    assert ocr_engine.extract_image_text(Path("r.png"), numeric_only=True)["text"] == "42.00"


async def test_extract_text_tool_does_not_send_the_text_twice(monkeypatch, tmp_path):
    image = tmp_path / "sign.png"
    image.write_bytes(b"png")
    _use_engine(monkeypatch, [("Closed on Sunday", _box(0, 0, 300))])
    token = _active_workspace.set(str(tmp_path))
    try:
        result = await ExtractTextTool().execute(json.dumps({"path": str(image)}), {})
    finally:
        _active_workspace.reset(token)
    assert result["exit_code"] == 0, result
    assert result["output"].count("Closed on Sunday") == 1


def test_words_on_one_row_become_one_line():
    words = [("world", _box(60, 2, 50)), ("line", _box(70, 40, 40)), ("Hello", _box(0, 0, 50)),
             ("Second", _box(0, 41, 60)), ("!", _box(114, 1, 5))]
    assert reading_text(words) == "Hello world!\nSecond line"


def test_cjk_words_are_joined_without_spaces():
    assert reading_text([("你好", _box(0, 0, 40)), ("世界", _box(45, 0, 40))]) == "你好世界"


def test_two_column_page_reads_each_column_top_to_bottom():
    page = [("Title across the page", _box(0, 0, 420))]
    for i in range(5):
        page += [(f"left {i}", _box(0, 40 + i * 30, 190)), (f"right {i}", _box(230, 40 + i * 30, 190))]
    assert reading_text(page).split("\n") == (
        ["Title across the page"] + [f"left {i}" for i in range(5)] + [f"right {i}" for i in range(5)])


def test_receipt_prices_stay_on_their_item_row():
    rows = []
    for i in range(6):
        rows += [(f"Item {i}", _box(0, i * 30, 200)), (f"{i}.50", _box(360, i * 30, 40))]
    assert reading_text(rows).split("\n") == [f"Item {i} {i}.50" for i in range(6)]


@pytest.mark.parametrize("angle", [-25, -10, 10, 25])
def test_slanted_photo_keeps_its_lines(angle):
    words = [(f"word{r}{c}", _box(c * 110, r * 30, 100, angle=angle)) for r in range(4) for c in range(4)]
    assert reading_text(words).split("\n") == [" ".join(f"word{r}{c}" for c in range(4)) for r in range(4)]


def test_sideways_label_is_its_own_block():
    sign = [("Main", _box(0, 0, 60)), ("Street", _box(70, 0, 80)), ("Open", _box(0, 30, 60)), ("daily", _box(70, 30, 70))]
    label = [("FIRE", _box(0, -300, 60, angle=90)), ("EXIT", _box(70, -300, 60, angle=90))]
    assert reading_text(label + sign) == "Main Street\nOpen daily\nFIRE EXIT"
