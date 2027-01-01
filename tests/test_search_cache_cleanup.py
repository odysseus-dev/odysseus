import os
import time
from datetime import datetime, timedelta

from services.search.cache import cleanup_cache


def test_cleanup_removes_expired_orphan_only(tmp_path):
    old = tmp_path / "old.cache"
    fresh = tmp_path / "fresh.cache"
    indexed = tmp_path / "indexed.cache"
    for path in (old, fresh, indexed):
        path.write_text("x")
    past = time.time() - 7200
    os.utime(old, (past, past))
    cleanup_cache(tmp_path, {"indexed": datetime.now()}, timedelta(hours=1))
    assert not old.exists()
    assert fresh.exists()
    assert indexed.exists()
