"""Cache benchmark regression tests against the sample inventory.

- Runs main on sample_chemicals.txt with its fake transport and fake
  model -> no network, no API key.
- The 0.25 s rate-limit pause is skipped here -> the run takes about a
  second instead of twelve.
- Checks: 24 requests with no cache and cold, 0 on the second run, and 1
  model call for 2 runs of the same text.
"""

import urllib.request

from hazmatch import hazmatch_quick
from scripts import measure_cache


def test_second_run_sends_no_requests(tmp_path, monkeypatch, capsys):
    # main swaps urlopen for its fake; register the real one so it's put back
    monkeypatch.setattr(urllib.request, "urlopen", urllib.request.urlopen)
    monkeypatch.setattr(hazmatch_quick.time, "sleep", lambda s: None)

    measure_cache.main("data/sample_chemicals.txt", str(tmp_path))
    out = capsys.readouterr().out

    assert "6 names, 6 distinct" in out
    assert "no cache:        24 requests" in out
    assert "cold cache:      24 requests" in out
    assert "second run:      0 requests" in out
    assert "1 call for 2 runs of the same text" in out
