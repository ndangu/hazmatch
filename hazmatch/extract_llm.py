#!/usr/bin/env python3
"""Schema-validated chemical extraction from free text.

Flow:
1. Cache hit for (model, PROMPT_VERSION, text) that still passes the
   schema -> returned without a model call.
2. The model returns only a JSON array of {mention, name, cas,
   confidence}; a json code fence around it is tolerated.
3. parse_and_validate(): jsonschema checks types, required keys, no
   extra keys, the CAS pattern (or empty) and confidence in 0-1.
4. On validation failure, return the response and schema errors to the
   model for one corrective retry.
5. Pass -> cached; still invalid -> ExtractionError, nothing cached.

Design:
- mention: intended verbatim input span for source review; the schema
  checks for a nonempty string, not a match against the input.
  name: the cleaned PubChem query.
- The prompt forbids invented CAS numbers, but the output stays
  untrusted -> hazmatch_llm.py grounds every chemical on PubChem.
- PROMPT_VERSION: a hash of the prompt and schema -> editing either is
  a cache miss, without a manual version bump.
- Cached answers are revalidated on read (a manually edited cache file
  cannot bypass schema validation) and copied in and out.
- Usage: calls, cache hits, the API's reported tokens and seconds,
  correction round included.
- Disable thinking to reserve max_tokens for the extraction. Omit
  temperature for model compatibility; validate the output separately.
- make_client(): 60 s timeout instead of the SDK's 10-minute default;
  the SDK retries a 429 or server error twice.
- The client is injected -> tests run offline with a test double.
"""

import json
import re
import time
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from hazmatch.disk_cache import make_key


CAS_PATTERN = r"^$|^\d{2,7}-\d{2}-\d$"  # empty, or a well-formed CAS number

# one extracted chemical. mention is intended to preserve the input span;
# the schema does not check source membership. name is the cleaned query.
EXTRACTION_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "mention": {"type": "string", "minLength": 1},
            "name": {"type": "string", "minLength": 1},
            "cas": {"type": "string", "pattern": CAS_PATTERN},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        },
        "required": ["mention", "name", "cas", "confidence"],
        "additionalProperties": False,
    },
}
_VALIDATOR = Draft202012Validator(EXTRACTION_SCHEMA)

MODEL = "claude-sonnet-4-5"
SYSTEM_PROMPT = (
    "You extract chemical substances from unstructured lab text for a safety "
    "inventory. Return ONLY a JSON array; no prose, no markdown. Each "
    "element is "
    "an object with keys: mention (the exact substring naming the chemical), "
    "name (its normalized chemical name suitable for a PubChem search, "
    "expanding "
    "trade names and fixing obvious typos), cas (its CAS number if the text "
    "states one, else an empty string), and confidence (0.0-1.0, your "
    "certainty "
    "that this is a real, resolvable chemical). Do NOT invent CAS numbers. "
    "Ignore equipment, quantities, and concentrations. If there are no "
    "chemicals, return []."
)
# hash both the prompt and schema to invalidate cached extractions on edit
PROMPT_VERSION = make_key(SYSTEM_PROMPT, EXTRACTION_SCHEMA)[:12]
# seconds before one API call gives up. the SDK itself retries a rate
# limit (429) or a server error twice, with backoff.
TIMEOUT_SECONDS = 60.0


# ----------------------------------------------------------------------
# EXTRACTION CONTRACT
# ----------------------------------------------------------------------


class ExtractionError(Exception):
    """Raised when extraction remains invalid after corrective retries."""


@dataclass
class Usage:
    """Accumulated model calls, cache hits, token counts, and latency."""

    calls: int = 0
    cache_hits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


# ----------------------------------------------------------------------
# RESPONSE VALIDATION
# ----------------------------------------------------------------------


def _strip_fences(text):
    """Return the JSON inside a ```json fence, or the text as is."""
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    return (m.group(1) if m else text).strip()


def _validation_errors(data):
    """Return schema violations, or an empty list for valid data."""
    errors = sorted(_VALIDATOR.iter_errors(data), key=lambda e: list(e.path))
    out = []
    for e in errors:
        where = "/".join(str(p) for p in e.path) or "(root)"
        out.append(f"{where}: {e.message}")
    return out


def parse_and_validate(raw_text):
    """Parse the model's text as JSON and validate it.

    Returns:
        (data, errors). data is None when JSON parsing fails;
        errors lists the schema violations, empty when validation succeeds.
    """
    body = _strip_fences(raw_text)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        return None, [f"not valid JSON: {e.msg} at pos {e.pos}"]
    return data, _validation_errors(data)


# ----------------------------------------------------------------------
# MODEL TRANSPORT
# ----------------------------------------------------------------------


def _call(client, messages, usage=None):
    """Send messages to Claude and return the response text.

    Tokens come from the API's own usage report; seconds are measured
    around the call. Both are added to `usage` when provided.
    """
    start = time.perf_counter()
    resp = client.messages.create(
        model=MODEL,
        max_tokens=2048,
        # disable extended thinking for schema-constrained extraction
        thinking={"type": "disabled"},
        system=SYSTEM_PROMPT,
        messages=messages,
    )
    if usage is not None:
        usage.calls += 1
        usage.seconds += time.perf_counter() - start
        reported = getattr(resp, "usage", None)
        usage.input_tokens += getattr(reported, "input_tokens", 0)
        usage.output_tokens += getattr(reported, "output_tokens", 0)
    return resp.content[0].text


# ----------------------------------------------------------------------
# VALIDATED EXTRACTION AND CACHE
# ----------------------------------------------------------------------


def cache_key(text):
    """Hash the model, prompt version, and input text."""
    return make_key(MODEL, PROMPT_VERSION, text)


def extract(text, client, max_retries=1, cache=None, usage=None):
    """Extract a validated list of chemicals from free text.

    A cached answer for the same model, prompt version and text is
    returned without a call. Otherwise, on a schema failure, the
    validator's errors go back to the model and the call is retried, up
    to `max_retries` times. Only an answer that passed is cached; a
    failure is not, so the next run asks again.

    Args:
        text: the free text to extract chemicals from.
        client: an Anthropic client, or a test double.
        max_retries: correction rounds after the first try.
        cache: a DiskCache, or None to always call the model.
        usage: a Usage record to add calls, tokens and seconds to.

    Raises:
        ExtractionError: If no valid response is returned within the budget.
    """
    key = cache_key(text)
    if cache is not None:
        cached = cache.get(key)
        if cached is not None and not _validation_errors(cached):
            if usage is not None:
                usage.cache_hits += 1
            return [dict(item) for item in cached]
    messages = [
        {"role": "user", "content": f"Extract the chemicals:\n\n{text}"}
    ]
    last_errors = []
    for _ in range(max_retries + 1):
        raw = _call(client, messages, usage)
        data, errors = parse_and_validate(raw)
        if data is not None and not errors:
            if cache is not None:
                # isolate the cached extraction from caller mutation
                cache.put(key, [dict(item) for item in data])
            return data
        last_errors = errors
        # include schema violations in the corrective request
        messages.append({"role": "assistant", "content": raw})
        messages.append(
            {
                "role": "user",
                "content": "That response was rejected by schema validation:\n"
                + "\n".join(f"- {e}" for e in errors)
                + "\nReturn ONLY the corrected JSON array.",
            }
        )
    raise ExtractionError(
        f"no valid extraction after {max_retries + 1} attempts; "
        f"last errors: {last_errors}"
    )


# ----------------------------------------------------------------------
# CLIENT CONFIGURATION
# ----------------------------------------------------------------------


def make_client():
    """Initialize Anthropic transport from ANTHROPIC_API_KEY.

    The timeout is set here instead of the SDK's 10-minute default, so a
    stuck call fails in a minute instead of stalling the run.
    """
    import anthropic

    client = anthropic.Anthropic(timeout=TIMEOUT_SECONDS, max_retries=2)
    # fail at initialization rather than on each unauthenticated request
    if not (client.api_key or client.auth_token):
        raise RuntimeError("no API key: set ANTHROPIC_API_KEY")
    return client
