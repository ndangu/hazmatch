#!/usr/bin/env python3
"""Chemical extraction and PubChem grounding pipeline.

    python -m hazmatch.hazmatch_llm notes.txt [inventory.xlsx]

1. extract_llm.extract(): JSON, schema-validated, one correction round;
   cached by model, prompt and text.
2. hazmatch_quick.lookup() per chemical: the CAS the text states, if
   any, else the model's cleaned name; complete rows cached 30 days.
3. write_excel(): the inventory; the Note column keeps the mention and
   the model's confidence.

- The model only cleans up names -> PubChem decides identity and hazards.
- Unresolved on PubChem -> the lookup's note stays, plus the mention.
- Resolved but confidence < 0.5 -> "LOW CONFIDENCE -- verify".
- Each run prints model calls, cache hits, tokens and seconds, and the
  PubChem cache's hits and lookups.
- ANTHROPIC_API_KEY is needed for the extraction step only.
"""

import sys

from hazmatch import extract_llm, hazmatch_quick
from hazmatch.disk_cache import open_cache


def build(text, client, extract_cache=None, lookup_cache=None, usage=None):
    """Extract chemicals from text and ground each one against PubChem.

    Args:
        text: the free text.
        client: an Anthropic client, or a test double.
        extract_cache: a DiskCache for validated extractions, or None.
        lookup_cache: a DiskCache for PubChem rows, or None.
        usage: an extract_llm.Usage to add calls, tokens and seconds to.
    """
    found = extract_llm.extract(text, client, cache=extract_cache, usage=usage)
    rows = []
    for item in found:
        # prefer the CAS Claude found verbatim; fall back to its normalized
        # name.
        query = item["cas"] or item["name"]
        row = hazmatch_quick.lookup(query, lookup_cache)
        row["name"] = item["name"]  # display the clean name, not the raw query
        conf = item["confidence"]
        tag = f'from text: "{item["mention"]}" (LLM confidence {conf:.2f})'
        if row.get("note"):
            # retain the unresolved PubChem lookup note
            row["note"] = f"{row['note']}; {tag}"
        elif conf < 0.5:
            row["note"] = f"LOW CONFIDENCE -- verify; {tag}"
        else:
            row["note"] = tag
        rows.append(row)
    return rows


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(
            "usage: python -m hazmatch.hazmatch_llm notes.txt "
            "[inventory.xlsx]"
        )
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else "inventory.xlsx"
    text = open(src, encoding="utf-8").read()

    client = extract_llm.make_client()
    usage = extract_llm.Usage()
    lookup_cache = open_cache(
        "pubchem.jsonl", hazmatch_quick.CACHE_MAX_AGE_SECONDS
    )
    rows = build(
        text, client, open_cache("extractions.jsonl"), lookup_cache, usage
    )
    hazmatch_quick.write_excel(rows, out)

    resolved = sum(1 for r in rows if r.get("cid"))
    low = sum(1 for r in rows if "LOW CONFIDENCE" in r.get("note", ""))
    print(
        f"Saved {out}: {len(rows)} chemicals extracted, {resolved} resolved "
        f"on "
        f"PubChem, {len(rows) - resolved} unresolved, {low} low-confidence."
    )
    print(
        f"Model: {usage.calls} calls, {usage.cache_hits} cache hits, "
        f"{usage.input_tokens} input + {usage.output_tokens} output tokens, "
        f"{usage.seconds:.1f} s. PubChem cache: {lookup_cache.hits} hits, "
        f"{lookup_cache.misses} looked up."
    )
