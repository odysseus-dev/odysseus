"""Tests for src/activity.py — in-flight heavy-image-op counters (safe restart)."""
from src import activity


def test_image_op_counter_increments_and_decrements():
    assert activity.heavy_image_ops_active() == 0
    activity.begin_image_op("a")
    activity.begin_image_op("a")
    assert activity.heavy_image_ops_active() == 2
    activity.end_image_op("a")
    assert activity.heavy_image_ops_active() == 1
    activity.end_image_op("a")
    assert activity.heavy_image_ops_active() == 0
    # never goes negative
    activity.end_image_op("a")
    assert activity.heavy_image_ops_active() == 0
