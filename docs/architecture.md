# Architecture

HazMatch separates chemical name extraction from identity and hazard lookup.
The optional model produces structured lookup inputs; PubChem provides the
returned identifiers and GHS classifications. Unresolved or incomplete
records are flagged for review. Verify the selected identity and hazard data
against the supplier's safety data sheet (SDS).

```
names or unstructured text -> (optional) LLM extraction, schema-validated, one retry
                    -> PubChem lookup: CID, CAS, formula, signal word, GHS hazards
                    -> Excel: source links, a storage-group dropdown, Danger rows in red
```

[README](../README.md)

## Pipeline

1. **Extract** (`extract_llm.py`, text-in mode only): the model returns a JSON
   array of `{mention, name, cas, confidence}`. `mention` is intended to
   contain the verbatim input span. The schema checks its type and nonempty
   value, not its presence in the input. Retry once with validation errors
   when schema validation fails.
2. **Look up** (`hazmatch_quick.py`): query the extracted CAS number when
   present, otherwise the normalized name. PubChem's PUG REST returns the
   CID, formula
   and synonyms (the CAS number is selected from synonyms matching the CAS pattern),
   and PUG View's nested GHS section is walked recursively for the signal word
   and hazard statements.
3. **Write** (`write_excel`): one row per chemical, a validated storage-group
   dropdown, a conditional-format rule that turns Danger rows red, and links to
   PubChem, CAS Common Chemistry and an SDS search.

## The model's boundary

```
free text -> extraction cache? --hit--> the list validated last time, no call
               | miss
               v
             Claude: 60 s timeout, thinking off, SDK retries a 429 or 5xx twice
               v
             JSON Schema --fail--> one correction round, errors attached
               | pass                  --fail again--> error, nothing cached
               v
             cache the list
               v
             each name -> PubChem cache? --hit--> row, no requests
                            | miss
                            v
                          4 requests, 0.25 s apart -> complete: cached 30 days
                                                      failed or partial: noted,
                                                      not cached
```

The model sees the system prompt and the input text, and on a retry its own
last answer with the validator's errors. It never sees PubChem data or the
sheet. Any key outside `{mention, name, cas, confidence}` fails the schema.
What it writes becomes a PubChem query (escaped as one URL path segment), the
display name (stored as text, never an Excel formula), and the mention and
confidence in the Note column. It cannot set a CID, a signal word or a hazard.

## Design decisions

| Decision | Why |
|---|---|
| PubChem decides identity and hazards, not the model | A model can be confidently wrong about a hazard; a database lookup is checkable |
| Retain missing values with a review note | Avoid unsupported classifications and make incomplete records visible |
| One correction round with the validator's errors, then stop | Use validator feedback for the second attempt; terminate after a second failure |
| 60 s timeout, thinking off, no sampling settings | The SDK's default timeout is 10 minutes; the schema and the PubChem check do the constraining |
| Extractions cached on model, prompt version and text; the version is a hash of the prompt and schema | Invalidate entries when the model, prompt or schema changes |
| Only validated extractions and complete PubChem rows are cached; cached extractions are validated again when read | Prevent repeated failed lookups and revalidate cached extraction structure |
| Failed lookups are not cached | A missing record and a dropped connection look the same |
| PubChem rows expire after 30 days | GHS classifications get revised |
| One request at a time, 0.25 s apart | At most 4 a second; PubChem asks for no more than 5 |
| Source links per record | Support manual identity and hazard verification |
| Storage-group dropdown | Restrict entry to predefined labels for consistent filtering; the user selects the group |

## Caching measurements

Measured with `python -m scripts.measure_cache data/sample_chemicals.txt`.
Network responses are simulated: the real 0.25 s pause and JSON parsing run, so
PubChem's own response time is not included.

| Run | Requests or model calls | Time |
|---|---|---|
| PubChem, 6 sample names, first run | 24 requests | 6.01 s |
| Same 6 names, second run (cache file read back) | 0 requests | 0.05 ms, plus 0.08 ms to load the file |
| 12 names, the sample plus an all-caps copy, first run | 24 requests instead of 48 | 6.01 s instead of 12.03 s |
| Extraction of the same text twice, model test double | 1 call instead of 2 | 0.18 ms for the cached answer |

Every model call adds its input and output tokens and its seconds to a `Usage`
record, including the correction round. Caches live in `.hazmatch_cache/`;
`HAZMATCH_CACHE_DIR=""` keeps them in memory. Excel export is not cached because it requires no external requests.

Schema validation does not prove extraction accuracy, chemical identity or
classification suitability. A syntactically valid lookup term can still
resolve to an unintended compound; the source links support manual review.
