"""Disk cache persistence, expiry, recovery, and key isolation tests.

- A fake clock checks expiry at the boundary: 60 s old hits, 61 s misses.
- Also: the later line wins, and a memory-only cache writes no file.
"""

from hazmatch.disk_cache import DiskCache, make_key


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_entry_survives_a_new_instance(tmp_path):
    path = tmp_path / "sub" / "cache.jsonl"
    DiskCache(path).put("k", {"cid": 180})
    assert DiskCache(path).get("k") == {"cid": 180}


def test_old_entry_is_a_miss():
    clock = FakeClock()
    cache = DiskCache(max_age_seconds=60, clock=clock)
    cache.put("k", 1)
    clock.now += 60
    assert cache.get("k") == 1
    clock.now += 1
    assert cache.get("k") is None
    assert (cache.hits, cache.misses) == (1, 1)


def test_torn_or_broken_lines_are_skipped(tmp_path):
    path = tmp_path / "cache.jsonl"
    DiskCache(path).put("k", "kept")
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"key": "half-writ\n["not", "an", "entry"]\n')
    assert DiskCache(path).get("k") == "kept"


def test_later_line_wins(tmp_path):
    path = tmp_path / "cache.jsonl"
    cache = DiskCache(path)
    cache.put("k", "old")
    cache.put("k", "new")
    assert DiskCache(path).get("k") == "new"


def test_key_changes_with_any_part():
    base = make_key("model-a", "v1", "acetone")
    assert base == make_key("model-a", "v1", "acetone")
    assert base != make_key("model-b", "v1", "acetone")
    assert base != make_key("model-a", "v2", "acetone")
    assert base != make_key("model-a", "v1", "acetone ")


def test_memory_only_cache_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cache = DiskCache(None)
    cache.put("k", 1)
    assert cache.get("k") == 1 and list(tmp_path.iterdir()) == []
