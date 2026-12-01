# HazMatch

[![tests](https://github.com/ndangu/hazmatch/actions/workflows/ci.yml/badge.svg)](https://github.com/ndangu/hazmatch/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

HazMatch builds an Excel chemical hazard inventory from chemical names, CAS
numbers or lab notes.

Optional LLM extraction identifies lookup terms; PubChem supplies chemical
identity and hazard data. The workbook includes reference links and flags
incomplete or unresolved lookups for review. The project extends scripts
originally developed for hazardous-materials records at UCLA's Electron
Imaging Center for Nanosystems.

```
names or unstructured text -> (optional) LLM extraction, schema-validated, one retry
                    -> PubChem lookup: CID, CAS, formula, signal word, GHS hazards
                    -> Excel: source links, a storage-group dropdown, Danger rows in red
```

**Contents:** [Features](#features) · [Installation](#installation) ·
[Usage](#usage) · [How it works](#how-it-works) ·
[Project structure](#project-structure) · [Testing](#testing) ·
[Dependencies](#dependencies) · [Security](#security) ·
[Scalability](#scalability) · [Contributing](#contributing) ·
[Limitations](#limitations) · [License](#license)

## Features

- **Source-grounded lookups:** retrieve chemical identity and GHS data from
  PubChem; flag unresolved or incomplete records instead of inventing values.
- **Validated extraction:** enforce required keys, types, CAS format and
  confidence range; allow one correction attempt with validation errors.
- **Persistent caching:** cache complete PubChem lookups for 30 days and
  validated extractions by model, prompt and input.
- **Excel output:** source links, storage-group dropdown, and conditional
  formatting for records with the Danger signal word.
- **Offline tests:** 40 tests using model test doubles and PubChem response fixtures.

In the recorded cache replay, the six-chemical sample required 24 PubChem
requests on the first run and none on the second. Network responses were
simulated; the result measures request reuse, not live service latency.

## Installation

Requires Python 3.12.

```bash
git clone https://github.com/ndangu/hazmatch.git
cd hazmatch
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-dev.txt    # development dependencies
```

## Usage

From a list (one chemical name or CAS number per line):

```bash
python -m hazmatch.hazmatch_quick data/sample_chemicals.txt inventory.xlsx
```

From unstructured text (trade names, spelling variations, concentrations), with
`ANTHROPIC_API_KEY` set:

```bash
python -m hazmatch.hazmatch_llm notes.txt inventory.xlsx
```

**Output columns:** Chemical, PubChem CID, CAS, Formula, Signal word, GHS
hazard statements, Storage group (dropdown), PubChem safety page, CAS Common
Chemistry, SDS search, Note.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | unset | Needed only for text-in mode |
| `HAZMATCH_CACHE_DIR` | `.hazmatch_cache/` | Where lookups and extractions are cached; `""` keeps them in memory |

**Safety:** Verify chemical identity and hazard information against the
supplier's safety data sheet (SDS) before making handling, storage or other
safety decisions. The workbook is an inventory aid, not a substitute for an SDS.

## How it works

1. **Extraction (optional):** convert unstructured text to
   `{mention, name, cas, confidence}` records. The mention is intended to
   preserve the source span; the schema checks its structure, not its
   presence in the input. Retry once with validation errors if necessary.
2. **Lookup:** query PubChem PUG REST for identity and PUG View for GHS data,
   pacing requests to respect the service limit. Flag unresolved or incomplete
   lookups and exclude them from the persistent lookup cache.
3. **Export:** write one row per chemical with source links, a storage-group
   dropdown and conditional formatting for the Danger signal word.

For each extraction, prefer its CAS value when present; otherwise use the
normalized name as the lookup term. The model does not supply the CID, signal
word or hazard classification. Its extracted name and confidence remain
subject to review.
See [architecture](docs/architecture.md) for extraction boundaries, caching
and recorded measurements.

## Project structure

```
hazmatch/
├── hazmatch/            PubChem lookups, Excel writer, LLM extractor, caches
├── scripts/             cache measurement
├── data/                sample chemical list
├── tests/               pytest suite, no network
├── docs/                architecture
├── requirements.txt     runtime dependencies
└── requirements-dev.txt test and lint tools
```

## Testing

```bash
python -m pytest         # no network, no API key
flake8
python -m scripts.measure_cache data/sample_chemicals.txt   # what the caches save
```

The recorded passing run reports `40 passed`. Tests cover the schema (bad types, keys,
CAS numbers, confidences), the correction round, grounding flags for
unresolved and low-confidence rows, the caches (hits, misses on a new model or
prompt, skipped failures, expiry, a torn last line), and the URL and Excel
guards. `measure_cache` should report 24 requests on the first run and 0 on
the second. GitHub Actions runs flake8 and the tests on every push and pull
request.

## Dependencies

| Package | Version | Used for |
|---|---|---|
| [openpyxl](https://openpyxl.readthedocs.io/) | ≥ 3.1 | Writing the Excel sheet |
| [jsonschema](https://python-jsonschema.readthedocs.io/) | ≥ 4.20 | Validating the model's extraction |
| [anthropic](https://github.com/anthropics/anthropic-sdk-python) | ≥ 0.40 | Optional text-in mode |

PubChem is called over HTTPS with the standard library. Test and lint tools
are pinned in [requirements-dev.txt](requirements-dev.txt).

## Security

- **Model output is untrusted:** any key outside
  `{mention, name, cas, confidence}` fails the schema, and a name is only ever
  a lookup query and display text.
- **URL and spreadsheet injection controls:** a model-written name is escaped as one URL
  path segment (a `/` cannot add segments) and written to Excel as text, so a
  name starting with `=` is stored as a literal value.
- **Hazards come from PubChem, not the model,** and every row links to its
  source for checking.
- The API key is read from the environment and never committed.

Report vulnerabilities privately through **Security → Report a vulnerability**
on GitHub. Do not include sensitive details in public issues.

## Scalability

- PubChem's rate limit is the bottleneck: a complete uncached lookup uses four requests with a 0.25 s delay before
  each request, or at least one second of pacing plus network latency.
- Repeated lookups avoid network requests: complete lookups are cached for 30 days, keyed on the
  normalized name, so a lab's re-runs hit the cache.
- For thousands of chemicals, the next step would be batching requests where
  PubChem allows it and running lookups as a background job.

## Contributing

Add regression tests for schema, lookup, cache or spreadsheet changes. Use
PubChem response fixtures and injected model clients rather than live network
calls. Run `flake8` and `python -m pytest` before opening a pull request. Update
the documented output schema and safety constraints when those contracts change.

Follow the repository's [.flake8](.flake8) configuration (79-character line
limit, subject to configured exemptions) and Google-style docstrings.

## Limitations

- Extraction accuracy on real lab text is not measured yet. That also decides
  whether the extractor should stay an LLM (informal text, trade names) or
  become a scientific NER model such as scispaCy (formal prose).
- All measurements use a simulated network transport; real PubChem response time
  is not included.
- Hazard statements come from PubChem's aggregated sources, so a percentage
  like "H225 (99.7%)" is kept as reported.
- A chemical with no GHS classification is looked up again on every run,
  because a missing section looks the same as a failed request.

## Credits

- Data from [PubChem](https://pubchem.ncbi.nlm.nih.gov/) (NCBI).

## License

[MIT](LICENSE)
