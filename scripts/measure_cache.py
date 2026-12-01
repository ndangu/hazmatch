#!/usr/bin/env python3
"""Offline benchmark of PubChem and extraction cache reuse.

    python -m scripts.measure_cache [sample_chemicals.txt]

- Only urlopen is faked -> get_json's real 0.25 s pause and parsing
  still run; PubChem's own response time is not, so a real cold run is
  slower.
- PubChem: requests and seconds with no cache, a cold cache, and a
  second run that reads the cache file back.
- Extraction: a fake model -> counts avoided model calls, not real tokens or
  seconds.
- Cache files live in a temporary folder, not .hazmatch_cache.
"""

import io
import json
import os
import sys
import tempfile
import time
import urllib.request

from hazmatch import extract_llm, hazmatch_quick
from hazmatch.disk_cache import DiskCache


class FakeTransport:
    """Stands in for urlopen: answers every PubChem URL, counts requests."""

    def __init__(self):
        """Start with no requests seen."""
        self.requests = 0

    def __call__(self, url, timeout=None):
        """Return a fixture PubChem body for the kind of URL asked for."""
        self.requests += 1
        if "/cids/" in url:
            body = {"IdentifierList": {"CID": [180]}}
        elif "/property/" in url:
            body = {
                "PropertyTable": {"Properties": [{"MolecularFormula": ""}]}
            }
        elif "/synonyms/" in url:
            body = {"InformationList": {"Information": [{"Synonym": []}]}}
        else:
            body = {"Record": {"Section": []}}
        return io.BytesIO(json.dumps(body).encode())


class FakeModel:
    """A fake Anthropic client that always returns one valid extraction."""

    def __init__(self, names):
        """Answer with every name, as a model would after a clean read."""
        self.calls = 0
        answer = [
            {"mention": n, "name": n, "cas": "", "confidence": 0.9}
            for n in names
        ]
        text = json.dumps(answer)
        block = type("Block", (), {"text": text})()
        self.messages = self
        self._resp = type("Resp", (), {"content": [block]})()

    def create(self, **kwargs):
        """Count the call and return the fixture response."""
        self.calls += 1
        return self._resp


def run_lookups(names, cache, transport):
    """Look up every name; return (requests sent, seconds)."""
    before = transport.requests
    start = time.perf_counter()
    for name in names:
        hazmatch_quick.lookup(name, cache)
    return transport.requests - before, time.perf_counter() - start


def main(path, folder):
    """Print requests, calls and seconds with and without the caches.

    Args:
        path: a file with one chemical name or CAS number per line.
        folder: an empty folder for the cache files.
    """
    with open(path, encoding="utf-8") as f:
        names = [line.strip() for line in f if line.strip()]
    distinct = {hazmatch_quick.normalize_query(n) for n in names}
    transport = FakeTransport()
    urllib.request.urlopen = transport  # get_json still sleeps and parses

    cache_file = os.path.join(folder, "pubchem.jsonl")
    print(f"{path}: {len(names)} names, {len(distinct)} distinct")

    sent, secs = run_lookups(names, None, transport)
    print(f"PubChem, no cache:        {sent} requests, {secs:.2f} s")
    sent, secs = run_lookups(names, DiskCache(cache_file), transport)
    print(f"PubChem, cold cache:      {sent} requests, {secs:.2f} s")
    start = time.perf_counter()
    warm = DiskCache(cache_file)  # a second run reads the file back
    load = time.perf_counter() - start
    sent, secs = run_lookups(names, warm, transport)
    print(
        f"PubChem, second run:      {sent} requests, {secs * 1000:.2f} ms "
        f"(+{load * 1000:.2f} ms to load the cache file)"
    )

    text = "\n".join(names)
    model = FakeModel(names)
    extract_cache = DiskCache(os.path.join(folder, "extractions.jsonl"))
    extract_llm.extract(text, model, cache=extract_cache)
    start = time.perf_counter()
    extract_llm.extract(text, model, cache=extract_cache)
    hit = time.perf_counter() - start
    print(
        f"Extraction, fake model:   {model.calls} call for 2 runs of the "
        f"same text; the cache hit took {hit * 1000:.3f} ms"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        main(
            sys.argv[1] if len(sys.argv) > 1 else "data/sample_chemicals.txt",
            scratch,
        )
