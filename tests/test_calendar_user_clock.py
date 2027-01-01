import pytest

from src import user_time
from src.tools.calendar import _user_clock


@pytest.mark.parametrize("stored, shown", [
    ("2027-01-01T07:00:00Z", "2027-01-01T16:00:00"), ("2026-12-31T17:00:00Z", "2027-01-01T02:00:00"),
    ("2027-01-01T16:00:00", "2027-01-01T16:00:00"), ("", ""),
])
def test_listed_events_use_the_users_clock(stored, shown):
    user_time.set_user_tz_name("Asia/Tokyo")
    try:
        assert _user_clock(stored) == shown
    finally:
        user_time.clear_user_time_context()
