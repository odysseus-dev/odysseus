import os
import time
from datetime import datetime, timedelta

from services.search.cache import cache_metrics, cleanup_cache


def test_cleanup_removes_expired_orphan_only(tmp_path, monkeypatch):
    monkeypatch.setitem(cache_metrics, "evictions", 0)
    old = tmp_path / "old.cache"
    fresh = tmp_path / "fresh.cache"
    indexed = tmp_path / "indexed.cache"
    non_cache = tmp_path / "keep.tmp"
    cache_dir_entry = tmp_path / "dir.cache"
    cache_dir_entry.mkdir()
    for path in (old, fresh, indexed, non_cache):
        path.write_text("x")
    past = time.time() - 7200
    os.utime(old, (past, past))
    os.utime(indexed, (past, past))
    os.utime(non_cache, (past, past))
    os.utime(cache_dir_entry, (past, past))

    cleanup_cache(tmp_path, {"indexed": datetime.now()}, timedelta(hours=1))

    assert not old.exists()
    assert fresh.exists()
    assert indexed.exists()
    assert non_cache.exists()
    assert cache_dir_entry.is_dir()
    assert cache_metrics["evictions"] == 1


def test_cleanup_skips_symlinks_and_does_not_count_missing_orphan(tmp_path, monkeypatch):
    monkeypatch.setitem(cache_metrics, "evictions", 0)
    target = tmp_path / "outside.txt"
    target.write_text("keep")
    past = time.time() - 7200
    os.utime(target, (past, past))
    link = tmp_path / "link.cache"
    link.symlink_to(target)
    broken = tmp_path / "broken.cache"
    broken.symlink_to(tmp_path / "does-not-exist.txt")

    raced = tmp_path / "raced.cache"
    raced.write_text("x")
    os.utime(raced, (past, past))

    orig_unlink = type(raced).unlink

    def racing_unlink(self, *args, **kwargs):
        if self == raced:
            orig_unlink(self)
            raise FileNotFoundError(self)
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(type(raced), "unlink", racing_unlink)

    cleanup_cache(tmp_path, {}, timedelta(hours=1))

    assert target.exists()
    assert link.is_symlink()
    assert broken.is_symlink()
    assert not raced.exists()
    assert cache_metrics["evictions"] == 0
