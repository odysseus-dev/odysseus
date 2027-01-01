"""Reading order for local OCR: turns word boxes into plain text.

OCR engines return separate boxes in detection order. These helpers rebuild
lines, two-column pages, slanted photos and text that runs in several directions.
"""

from __future__ import annotations

import math
import re

_CJK_RE = re.compile(r"[\u3000-\u9fff\uff00-\uffef]")
_NO_LEAD_SPACE = set(",.;:!?%)]}\u3001\u3002\uff0c\uff1b\uff1a\uff01\uff1f")
_NO_TRAIL_SPACE = set("([{$\u3008\u300a\u300c\u300e\uff08")
# Text closer to level than this is left alone.
_MIN_TILT = 3.0


def _box_angle(box) -> float | None:
    """Direction a word box's text runs, in degrees; None when too squat to tell."""
    (x0, y0), (x1, y1) = (float(v) for v in box[0]), (float(v) for v in box[1])
    width = math.hypot(x1 - x0, y1 - y0)
    height = math.hypot(float(box[3][0]) - x0, float(box[3][1]) - y0)
    if width < 1.5 * max(height, 1.0):
        return None
    return math.degrees(math.atan2(y1 - y0, x1 - x0))


def _direction_groups(boxes, gap: float = 20.0) -> list[list[int]]:
    """Indexes of the boxes, grouped by the direction their text runs.

    A photo can hold text in several directions (a sign and a sideways label).
    Directions within `gap` degrees of each other form one group; squat boxes
    (single letters, numbers), whose direction can't be told, join the group
    of the nearest box that has one. Largest group first.
    """
    angled = sorted((a, i) for i, a in ((i, _box_angle(b)) for i, b in enumerate(boxes)) if a is not None)
    groups: list[list[int]] = []
    angles: list[list[float]] = []
    for angle, i in angled:
        if angles and angle - angles[-1][-1] <= gap:
            groups[-1].append(i)
            angles[-1].append(angle)
        else:
            groups.append([i])
            angles.append([angle])
    # The circle wraps: text at +179 and -179 degrees runs the same way.
    if len(groups) > 1 and angles[0][0] + 360 - angles[-1][-1] <= gap:
        groups[0] = groups.pop() + groups[0]
    if not groups:
        return [list(range(len(boxes)))]
    def center(i):
        return (sum(float(x) for x, _ in boxes[i]) / 4, sum(float(y) for _, y in boxes[i]) / 4)

    group_of = {i: g for g, members in enumerate(groups) for i in members}
    for i in (i for i, b in enumerate(boxes) if _box_angle(b) is None):
        cx, cy = center(i)
        nearest = min(group_of, key=lambda j: (center(j)[0] - cx) ** 2 + (center(j)[1] - cy) ** 2)
        groups[group_of[nearest]].append(i)
    groups.sort(key=len, reverse=True)
    return groups


def _text_tilt(boxes) -> float:
    """The median direction of the boxes' text, in degrees; 0 when too few tell."""
    angles = sorted(a for a in map(_box_angle, boxes) if a is not None)
    return angles[len(angles) // 2] if len(angles) >= 2 else 0.0


def _level(box, tilt: float):
    """Box corners rotated so text tilted by `tilt` degrees runs level."""
    if not tilt:
        return box
    a = math.radians(-tilt)
    cos, sin = math.cos(a), math.sin(a)
    return [(float(x) * cos - float(y) * sin, float(x) * sin + float(y) * cos) for x, y in box]


def _entry(text: str, box) -> dict:
    xs, ys = [float(x) for x, _ in box], [float(y) for _, y in box]
    return {"t": text, "min_x": min(xs), "max_x": max(xs), "min_y": min(ys), "max_y": max(ys),
            "cx": sum(xs) / len(xs), "cy": sum(ys) / len(ys), "h": max(1.0, max(ys) - min(ys))}


def _same_line(a, b) -> bool:
    overlap = min(a["max_y"], b["max_y"]) - max(a["min_y"], b["min_y"])
    return overlap >= 0.4 * min(a["h"], b["h"]) or abs(a["cy"] - b["cy"]) <= 0.5 * min(a["h"], b["h"])


def _needs_space(prev: str, nxt: str) -> bool:
    if not prev or not nxt:
        return False
    if prev[-1] in _NO_TRAIL_SPACE or nxt[0] in _NO_LEAD_SPACE:
        return False
    if _CJK_RE.match(prev[-1]) or _CJK_RE.match(nxt[0]):
        return False
    return True


def _join_line(parts: list[str]) -> str:
    out = ""
    for raw in parts:
        text = re.sub(r"[ \t]+", " ", str(raw or "")).strip()
        if not text:
            continue
        out = text if not out else (out + (" " if _needs_space(out, text) else "") + text)
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\s+([,.;:!?%)\]])", r"\1", out)
    return out.strip()


def _column_split(entries: list[dict]) -> float | None:
    """x of the empty gutter between two text columns, or None for one column.

    The gutter is the widest x-band in the middle of the page that (almost)
    no text box crosses, with real text on both sides.
    """
    if len(entries) < 8:
        return None
    left = min(e["min_x"] for e in entries)
    right = max(e["max_x"] for e in entries)
    width = right - left
    if width <= 0:
        return None
    bins = 200
    cover = [0] * bins
    for e in entries:
        a = int((e["min_x"] - left) / width * (bins - 1))
        b = int((e["max_x"] - left) / width * (bins - 1))
        for i in range(max(a, 0), min(b, bins - 1) + 1):
            cover[i] += 1
    allowed = max(1, len(entries) // 40)       # a few boxes may straddle it
    best = None
    i = int(bins * 0.2)
    while i < int(bins * 0.8):
        if cover[i] <= allowed:
            j = i
            while j < bins and cover[j] <= allowed:
                j += 1
            if j - i >= 2 and (best is None or j - i > best[1] - best[0]):
                best = (i, j)
            i = j
        else:
            i += 1
    if best is None:
        return None
    split = left + (best[0] + best[1]) / 2 / (bins - 1) * width
    left_side = [e["max_x"] - e["min_x"] for e in entries if e["max_x"] <= split]
    right_side = [e["max_x"] - e["min_x"] for e in entries if e["min_x"] >= split]
    if min(len(left_side), len(right_side)) < max(3, len(entries) // 6):
        return None
    # Text columns are wide on both sides; a receipt's prices or a table's
    # numbers form a narrow strip that must stay on its row.
    if min(sorted(side)[len(side) // 2] for side in (left_side, right_side)) < 0.25 * width:
        return None
    return split


def _page_text(entries: list[dict]) -> str:
    """Reading-order text: columns left to right, each top to bottom.

    Boxes that cross the gutter (a page header, a full-width line) divide the
    page into bands, so text above and below them keeps its place.
    """
    split = _column_split(entries)
    if split is None:
        return _rows_text(entries)
    spanning = sorted((e for e in entries if e["min_x"] < split < e["max_x"]), key=lambda e: e["cy"])
    columns = [e for e in entries if not (e["min_x"] < split < e["max_x"])]
    out, top = [], float("-inf")
    for divider in spanning + [None]:
        bottom = divider["cy"] if divider else float("inf")
        band = [e for e in columns if top <= e["cy"] < bottom]
        for side in ([e for e in band if e["cx"] < split], [e for e in band if e["cx"] >= split]):
            text = _rows_text(side)
            if text:
                out.append(text)
        if divider:
            out.append(_rows_text([divider]))
            top = bottom
    return "\n".join(part for part in out if part)


def _rows_text(entries: list[dict]) -> str:
    rows: list[dict] = []
    for entry in sorted(entries, key=lambda item: (item["cy"], item["min_x"])):
        for row in rows:
            if _same_line(entry, row):
                row["items"].append(entry)
                row["cy"] = sum(item["cy"] for item in row["items"]) / len(row["items"])
                row["h"] = max(row["h"], entry["h"])
                row["max_y"] = max(row["max_y"], entry["max_y"])
                row["min_y"] = min(row["min_y"], entry["min_y"])
                break
        else:
            rows.append({"cy": entry["cy"], "h": entry["h"], "min_y": entry["min_y"], "max_y": entry["max_y"], "items": [entry]})
    rows.sort(key=lambda row: row["cy"])
    lines = []
    for row in rows:
        row["items"].sort(key=lambda item: item["min_x"])
        text = _join_line([item["t"] for item in row["items"]])
        if text:
            lines.append(text)
    return "\n".join(lines)


def reading_text(items) -> str:
    """Plain text of (text, box) pairs, lines and columns in reading order.

    Lines are rebuilt along the text's own direction: on a slanted photo the
    upright bounds of neighbouring lines overlap and would all be joined.
    Text running in different directions is read as separate blocks.
    """
    items = list(items)
    if not items:
        return ""
    blocks = []
    for group in _direction_groups([box for _, box in items]):
        tilt = _text_tilt([items[i][1] for i in group])
        if abs(tilt) < _MIN_TILT:
            tilt = 0.0
        blocks.append(_page_text([_entry(items[i][0], _level(items[i][1], tilt)) for i in group]))
    return "\n".join(block for block in blocks if block)
