"""Append-only JSONL cache for validated extractions and PubChem rows.

Storage and validity:
- One JSON object per line: key, saved timestamp, and value. Loading
  retains the last valid entry per key and skips malformed records.
- Append-only writes preserve earlier records if a write is interrupted;
  the final record may be incomplete.
- SHA-256 keys cover all request inputs that affect the response.
- Entries older than max_age_seconds are misses; None disables expiry.
- path=None enables in-process reuse without disk persistence.
- open_cache resolves HAZMATCH_CACHE_DIR (default .hazmatch_cache);
  an empty directory setting selects memory-only storage.

Callers enforce validity before insertion: complete PubChem rows or
schema-valid extractions.
"""

import hashlib
import json
import os
import time


# ----------------------------------------------------------------------
# CACHE KEYS
# ----------------------------------------------------------------------


def make_key(*parts):
    """Hash the parts of a request into a cache key.

    Args:
        *parts: JSON-serializable values that together decide the answer.

    Returns:
        a 64-character hex SHA-256 digest.
    """
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------
# PERSISTENCE AND EXPIRY
# ----------------------------------------------------------------------


class DiskCache:
    """A JSON-lines cache with an optional maximum age per entry."""

    def __init__(self, path=None, max_age_seconds=None, clock=time.time):
        """Load the cache file, if there is one.

        Args:
            path: a JSON-lines file; None uses an in-memory cache only,
                with reuse within the current run.
            max_age_seconds: entries older than this count as misses;
                None means they never expire.
            clock: current time in seconds; injectable for expiry tests.
        """
        self.path = path
        self.max_age_seconds = max_age_seconds
        self.clock = clock
        self.hits = 0
        self.misses = 0
        self.entries = {}
        if path and os.path.exists(path):
            self._load(path)

    def _load(self, path):
        """Load valid JSONL entries, skipping malformed or incomplete lines."""
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    self.entries[row["key"]] = (row["saved"], row["value"])
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue

    def get(self, key):
        """Return the cached value for a key, or None on a miss.

        Expired entries are misses; callers fetch and cache replacements.
        """
        entry = self.entries.get(key)
        if entry is not None:
            saved, value = entry
            age = self.clock() - saved
            if self.max_age_seconds is None or age <= self.max_age_seconds:
                self.hits += 1
                return value
        self.misses += 1
        return None

    def put(self, key, value):
        """Update the in-memory cache and append the entry to disk."""
        saved = self.clock()
        self.entries[key] = (saved, value)
        if not self.path:
            return
        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        line = json.dumps({"key": key, "saved": saved, "value": value})
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ----------------------------------------------------------------------
# CACHE CONFIGURATION
# ----------------------------------------------------------------------


def open_cache(filename, max_age_seconds=None):
    """Open a cache file in HAZMATCH_CACHE_DIR (default .hazmatch_cache).

    Setting HAZMATCH_CACHE_DIR to an empty string keeps the cache in
    memory, so nothing is written but repeats in one run still hit.
    """
    folder = os.environ.get("HAZMATCH_CACHE_DIR", ".hazmatch_cache")
    path = os.path.join(folder, filename) if folder else None
    return DiskCache(path, max_age_seconds)
