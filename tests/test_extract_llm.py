"""Offline extraction, schema validation, retry, and grounding tests.

- FakeClient returns queued responses and records each request -> the
  retry is checked to carry the validator's errors.
- Cache: hits skip the model and survive a new run; a new model or
  prompt is a miss; failures and invalid cached values are not served.
- Usage: the correction round's call and tokens count too (the fake
  reports synthetic token counts).
- hazmatch_quick.lookup is monkeypatched -> grounding never hits
  PubChem; unresolved and low-confidence rows must be flagged.
"""

import json
from types import SimpleNamespace

import pytest

from hazmatch import extract_llm, hazmatch_llm
from hazmatch.disk_cache import DiskCache
from hazmatch.extract_llm import (
    ExtractionError,
    Usage,
    extract,
    parse_and_validate,
)


class FakeResp:
    def __init__(self, text):
        self.content = [type("Block", (), {"text": text})()]
        # fixture token counts follow the API usage schema
        self.usage = type(
            "U", (), {"input_tokens": 300, "output_tokens": 40}
        )()


class FakeClient:
    """Returns queued responses in order and records the messages it received."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []

    class _Messages:
        def __init__(self, outer):
            self._outer = outer

        def create(self, **kwargs):
            self._outer.calls.append(kwargs["messages"])
            return FakeResp(self._outer._responses.pop(0))

    @property
    def messages(self):
        return self._Messages(self)


GOOD = json.dumps(
    [
        {
            "mention": "acetone (tech grade)",
            "name": "acetone",
            "cas": "67-64-1",
            "confidence": 0.98,
        },
        {
            "mention": "NaOH pellets",
            "name": "sodium hydroxide",
            "cas": "",
            "confidence": 0.9,
        },
    ]
)


# ----------------------------------------------------------------------
# PARSING / VALIDATION
# ----------------------------------------------------------------------


def test_valid_array_parses_and_validates():
    data, errors = parse_and_validate(GOOD)
    assert errors == []
    assert data[0]["name"] == "acetone"


def test_markdown_fence_is_stripped():
    fenced = f"```json\n{GOOD}\n```"
    data, errors = parse_and_validate(fenced)
    assert errors == [] and len(data) == 2


def test_empty_list_is_valid():
    data, errors = parse_and_validate("[]")
    assert data == [] and errors == []


def test_non_json_is_reported_not_crashed():
    data, errors = parse_and_validate("sorry, here are the chemicals:")
    assert data is None and errors and "not valid JSON" in errors[0]


def test_confidence_out_of_range_is_rejected():
    bad = json.dumps(
        [{"mention": "x", "name": "x", "cas": "", "confidence": 1.5}]
    )
    _, errors = parse_and_validate(bad)
    assert any("confidence" in e for e in errors)


def test_malformed_cas_is_rejected():
    bad = json.dumps(
        [{"mention": "x", "name": "x", "cas": "12-3", "confidence": 0.5}]
    )
    _, errors = parse_and_validate(bad)
    assert any("cas" in e for e in errors)


def test_missing_key_is_rejected():
    bad = json.dumps(
        [{"mention": "x", "name": "x", "cas": ""}]
    )  # missing required confidence field
    _, errors = parse_and_validate(bad)
    assert any("confidence" in e for e in errors)


def test_unexpected_key_is_rejected():
    bad = json.dumps(
        [
            {
                "mention": "x",
                "name": "x",
                "cas": "",
                "confidence": 0.5,
                "danger": "high",
            }
        ]
    )
    _, errors = parse_and_validate(bad)
    assert errors  # additionalProperties=False: reject undeclared fields


# ----------------------------------------------------------------------
# RETRY / REGENERATE
# ----------------------------------------------------------------------


def test_extract_succeeds_first_try():
    client = FakeClient(GOOD)
    out = extract("acetone and NaOH", client)
    assert len(out) == 2 and len(client.calls) == 1


def test_extract_rejects_then_regenerates():
    broken = json.dumps(
        [{"mention": "x", "name": "x", "cas": "", "confidence": 9}]
    )
    client = FakeClient(broken, GOOD)
    out = extract("whatever", client)
    assert len(out) == 2
    assert len(client.calls) == 2  # exactly one correction request
    # the retry must carry the validator's complaint back to the model
    retry_text = client.calls[1][-1]["content"]
    assert (
        "rejected by schema validation" in retry_text
        and "confidence" in retry_text
    )


def test_extract_raises_after_exhausting_retries():
    junk = "not json at all"
    client = FakeClient(junk, junk)
    with pytest.raises(ExtractionError):
        extract("whatever", client, max_retries=1)
    assert len(client.calls) == 2


# ----------------------------------------------------------------------
# CACHE AND USAGE
# ----------------------------------------------------------------------


def test_cached_extraction_skips_the_model():
    cache, usage = DiskCache(), Usage()
    first = extract(
        "acetone and NaOH", FakeClient(GOOD), cache=cache, usage=usage
    )
    client = FakeClient()  # no responses queued: any call would fail
    second = extract("acetone and NaOH", client, cache=cache, usage=usage)
    assert second == first and client.calls == []
    assert usage.calls == 1 and usage.cache_hits == 1


def test_cache_survives_a_new_run(tmp_path):
    path = tmp_path / "extractions.jsonl"
    extract("acetone and NaOH", FakeClient(GOOD), cache=DiskCache(path))
    client = FakeClient()
    out = extract("acetone and NaOH", client, cache=DiskCache(path))
    assert len(out) == 2 and client.calls == []


def test_failed_extraction_is_not_cached():
    cache = DiskCache()
    with pytest.raises(ExtractionError):
        extract("whatever", FakeClient("junk", "junk"), cache=cache)
    assert cache.entries == {}


def test_only_the_validated_retry_is_cached():
    broken = json.dumps(
        [{"mention": "x", "name": "x", "cas": "", "confidence": 9}]
    )
    cache = DiskCache()
    extract("whatever", FakeClient(broken, GOOD), cache=cache)
    (value,) = [v for _, v in cache.entries.values()]
    assert value == json.loads(GOOD)


def test_new_model_or_prompt_is_a_miss(monkeypatch):
    cache = DiskCache()
    extract("acetone", FakeClient(GOOD), cache=cache)
    monkeypatch.setattr(extract_llm, "MODEL", "another-model")
    client = FakeClient(GOOD)
    extract("acetone", client, cache=cache)
    assert len(client.calls) == 1
    monkeypatch.setattr(extract_llm, "PROMPT_VERSION", "edited")
    client = FakeClient(GOOD)
    extract("acetone", client, cache=cache)
    assert len(client.calls) == 1


def test_cached_value_that_fails_the_schema_is_ignored():
    cache = DiskCache()
    bad = [{"mention": "x", "name": "x", "cas": "", "danger": "high"}]
    cache.put(extract_llm.cache_key("acetone"), bad)
    client = FakeClient(GOOD)
    out = extract("acetone", client, cache=cache)
    assert len(client.calls) == 1 and len(out) == 2


def test_usage_counts_every_call_and_its_tokens():
    broken = json.dumps(
        [{"mention": "x", "name": "x", "cas": "", "confidence": 9}]
    )
    usage = Usage()
    extract("whatever", FakeClient(broken, GOOD), usage=usage)
    assert usage.calls == 2  # the correction round also contributes to token usage
    assert (usage.input_tokens, usage.output_tokens) == (600, 80)
    assert usage.seconds >= 0


# ----------------------------------------------------------------------
# PUBCHEM GROUNDING (HAZMATCH_QUICK.LOOKUP MONKEYPATCHED)
# ----------------------------------------------------------------------


def test_build_grounds_and_flags(monkeypatch):
    extracted = json.dumps(
        [
            {
                "mention": "acetone",
                "name": "acetone",
                "cas": "67-64-1",
                "confidence": 0.97,
            },
            {
                "mention": "unobtanium",
                "name": "unobtanium",
                "cas": "",
                "confidence": 0.8,
            },
            {
                "mention": "mystery goo",
                "name": "goo",
                "cas": "",
                "confidence": 0.2,
            },
        ]
    )

    def fake_lookup(query, cache=None):
        if query == "unobtanium":
            return {
                "name": query,
                "note": "lookup failed: not in PubChem or no network",
            }
        return {
            "name": query,
            "cid": 180,
            "cas": "",
            "formula": "C3H6O",
            "signal": "Danger",
            "hazards": "",
            "note": "",
        }

    monkeypatch.setattr(hazmatch_llm.hazmatch_quick, "lookup", fake_lookup)
    rows = hazmatch_llm.build("ignored", FakeClient(extracted))

    assert rows[0]["cid"] == 180 and "LLM confidence 0.97" in rows[0]["note"]
    # PubChem could not resolve #2 -> the failure stays visible, with its
    # mention
    assert (
        "lookup failed" in rows[1]["note"] and "unobtanium" in rows[1]["note"]
    )
    # #3 resolved-but-shaky -> flagged low confidence for human review
    assert "LOW CONFIDENCE" in rows[2]["note"]


def test_client_without_a_key_is_refused_up_front(monkeypatch):
    # newer SDKs build a keyless client and fail on every call instead
    pytest.importorskip("anthropic")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="API key"):
        extract_llm.make_client()


class _FakeMessages:
    """Records the keyword arguments of messages.create."""

    def __init__(self):
        self.sent = {}

    def create(self, **kwargs):
        self.sent = kwargs
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text='{"ok": 1}')],
            usage=SimpleNamespace(input_tokens=3, output_tokens=2),
        )


def test_request_turns_thinking_off_and_sends_no_sampling_settings():
    # thinking counts against max_tokens; current models reject temperature
    fake = _FakeMessages()
    extract_llm._call(SimpleNamespace(messages=fake),
                      [{"role": "user", "content": "x"}])
    sent = fake.sent
    assert sent["thinking"] == {"type": "disabled"}
    assert not {"temperature", "top_p", "top_k"} & set(sent)
