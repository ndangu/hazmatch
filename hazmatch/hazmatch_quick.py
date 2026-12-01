#!/usr/bin/env python3
"""Rate-limited PubChem lookup and Excel inventory export.

    python -m hazmatch.hazmatch_quick chemicals.txt [inventory.xlsx]

Lookup:
- Input: one chemical name or CAS number per line.
- fetch(): 4 requests -> CID, formula, CAS, signal word and GHS hazard
  statements (PUG REST, plus PUG View for the GHS section).
- CAS: the first PubChem synonym that matches the CAS pattern.
- Unresolved name -> a row with the name and a note, no inferred values.
- Partial answer -> the note names missing PubChem fields, so a
  blank hazard column cannot read as "no hazards".
- Hazards: bracketed classification dropped, then deduplicated.
- get_json(): 0.25 s pause before every request -> at most 4 a second;
  any network or parse error -> None.
- Name escaped with safe="" -> a "/" stays inside one URL path segment.

Cache:
- Key: LOOKUP_VERSION + the name with case and whitespace folded ->
  "Acetone " hits "acetone"; the row keeps the name as given.
- Only complete rows are cached, for 30 days (GHS classifications get
  revised). Failed or partial lookups are asked again: get_json cannot
  tell "not in PubChem" from a connection failure.
- Bump LOOKUP_VERSION when lookup's output or parsing changes.
- HAZMATCH_CACHE_DIR picks the folder (default .hazmatch_cache); ""
  uses an in-memory cache.

Sheet:
- One row per chemical, 11 columns, header row frozen.
- Storage group: a dropdown of 6 groups -> typed values, not free text.
- Signal word "Danger" -> the whole row is filled red.
- Links: PubChem safety page, CAS Common Chemistry, an SDS search.
- Text starting with "=" is stored as text, not an Excel formula,
  since names come from the user's file or the model.
- Confirm against the supplier's SDS before relying on a value.
"""

import json
import re
import sys
import time
import urllib.parse
import urllib.request

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from hazmatch.disk_cache import make_key, open_cache


BASE = "https://pubchem.ncbi.nlm.nih.gov/rest"
CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
STORAGE_GROUPS = (
    "Flammable,Corrosive-Acid,Corrosive-Base,Oxidizer,Toxic,General"
)

# bump on parsing or output contract changes to invalidate cached rows
LOOKUP_VERSION = "lookup-v1"
# GHS classifications on PubChem get revised; a month-old row is still
# checked against the SDS before anyone relies on it.
CACHE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60


# ----------------------------------------------------------------------
# PUBCHEM TRANSPORT
# ----------------------------------------------------------------------


def get_json(url):
    """Fetch and parse JSON after the rate-limit delay.

    Returns:
        the parsed JSON, or None on any network or parse error.
    """
    time.sleep(0.25)  # stay under PubChem's rate limit
    try:
        # every url is built from the https pubchem base, names url-encoded
        with urllib.request.urlopen(url, timeout=20) as r:  # nosec B310
            return json.load(r)
    except Exception:
        return None


# ----------------------------------------------------------------------
# LOOKUP AND CACHE
# ----------------------------------------------------------------------


def normalize_query(name):
    """Normalize case and whitespace for cache identity."""
    return " ".join(name.split()).casefold()


def lookup(name, cache=None):
    """Resolve a chemical through PubChem, reusing complete cached rows.

    Only a complete row (all four PubChem requests answered) is cached.
    Failed or partial lookups are not cached: get_json cannot distinguish
    an unresolved chemical from a connection failure. Caching a transient
    failure could hide its hazard data on subsequent runs.

    Args:
        name: a chemical name or CAS number.
        cache: a DiskCache, or None to always ask PubChem.

    Returns:
        name, CID, CAS, formula, signal word and hazard statements; when
        the name cannot be resolved, only the name and a note saying so.
    """
    key = make_key(LOOKUP_VERSION, normalize_query(name))
    if cache is not None:
        cached = cache.get(key)
        if cached is not None:
            # preserve input spelling independently of the cache key
            return {**cached, "name": name}
    row, complete = fetch(name)
    if cache is not None and complete:
        cache.put(key, {k: v for k, v in row.items() if k != "name"})
    return row


def fetch(name):
    """Retrieve chemical identity and hazards through four PubChem requests.

    Returns:
        (row, complete). complete is True only when every request came
        back; a missing piece is named in the row's note, because a
        blank hazard column must not read as "no hazards".
    """
    # encode slashes so untrusted chemical names remain one URL segment
    q = urllib.parse.quote(name, safe="")
    data = get_json(f"{BASE}/pug/compound/name/{q}/cids/JSON")
    if not data:
        return {
            "name": name,
            "note": "lookup failed: not in PubChem or no network",
        }, False
    cid = data["IdentifierList"]["CID"][0]

    props = get_json(
        f"{BASE}/pug/compound/cid/{cid}/property/MolecularFormula/JSON"
    )
    formula = (
        props["PropertyTable"]["Properties"][0].get("MolecularFormula")
        if props
        else ""
    )

    syn = get_json(f"{BASE}/pug/compound/cid/{cid}/synonyms/JSON")
    names = (
        syn["InformationList"]["Information"][0].get("Synonym", [])
        if syn
        else []
    )
    cas = next((s for s in names if CAS_RE.match(s)), "")

    ghs = get_json(
        f"{BASE}/pug_view/data/compound/{cid}/JSON?heading=GHS+Classification"
    )
    signal, hazards = "", []
    for info in walk_info(ghs or {}):
        texts = [
            m.get("String", "")
            for m in info.get("Value", {}).get("StringWithMarkup", [])
        ]
        if info.get("Name") == "Signal" and texts:
            signal = signal or texts[0]
        elif info.get("Name") == "GHS Hazard Statements":
            hazards.extend(t for t in texts if t.startswith("H"))
    hazards = sorted({short_hazard(h) for h in hazards})
    missing = [
        part
        for part, reply in (
            ("formula", props),
            ("synonyms", syn),
            ("GHS section", ghs),
        )
        if not reply
    ]
    note = (
        f"incomplete: PubChem returned no {', '.join(missing)} "
        "(none on file, or the request failed); check the SDS"
        if missing
        else ""
    )
    row = {
        "name": name,
        "cid": cid,
        "cas": cas,
        "formula": formula,
        "signal": signal,
        "hazards": "; ".join(hazards),
        "note": note,
    }
    return row, not missing


# ----------------------------------------------------------------------
# HAZARD NORMALIZATION
# ----------------------------------------------------------------------


def short_hazard(statement):
    """Remove the bracketed GHS classification from a hazard statement.

    "H225: Highly Flammable liquid and vapor [Danger Flammable liquids]"
    becomes "H225: Highly Flammable liquid and vapor", so the same
    statement from two sources collapses into one.
    """
    if ":" not in statement:
        return statement
    code, text = statement.split(":", 1)
    return f"{code}:{text.split('[')[0]}".rstrip()


def walk_info(node):
    """Yield Information entries recursively from PUG View sections."""
    if isinstance(node, dict):
        yield from node.get("Information", [])
        for v in node.values():
            yield from walk_info(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_info(v)


# ----------------------------------------------------------------------
# INVENTORY WORKBOOK
# ----------------------------------------------------------------------


def write_excel(rows, path):
    """Export inventory rows, verification links, and hazard formatting."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Inventory"
    headers = [
        "Chemical",
        "PubChem CID",
        "CAS",
        "Formula",
        "Signal word",
        "GHS hazard statements",
        "Storage group",
        "PubChem safety page",
        "CAS Common Chemistry",
        "SDS search",
        "Note",
    ]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    link_font = Font(color="0563C1", underline="single")
    for r in rows:
        ws.append(
            [
                r["name"],
                r.get("cid", ""),
                r.get("cas", ""),
                r.get("formula", ""),
                r.get("signal", ""),
                r.get("hazards", ""),
                "",
                "",
                "",
                "",
                r["note"],
            ]
        )
        row = ws.max_row
        # openpyxl stores any text starting with "=" as a formula. A name
        # comes from the user's file or the model, so keep it plain text.
        for cell in ws[row]:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"
        # one-click links so every value can be verified at its source
        links = {
            8: f"https://pubchem.ncbi.nlm.nih.gov/compound/{r['cid']}"
            "#section=Safety-and-Hazards"
            if r.get("cid")
            else None,
            9: f"https://commonchemistry.cas.org/detail?cas_rn={r['cas']}"
            if r.get("cas")
            else None,
            10: "https://www.google.com/search?q="
            + urllib.parse.quote(
                f"{r.get('cas') or r['name']} safety data sheet"
            ),
        }
        for col, url in links.items():
            if url:
                cell = ws.cell(row=row, column=col, value="open")
                cell.hyperlink, cell.font = url, link_font

    n = len(rows) + 1
    dv = DataValidation(
        type="list", formula1=f'"{STORAGE_GROUPS}"', allow_blank=True
    )
    ws.add_data_validation(dv)
    dv.add(f"G2:G{max(n, 2)}")
    red = PatternFill(
        start_color="FFC7CE", end_color="FFC7CE", fill_type="solid"
    )
    ws.conditional_formatting.add(
        f"A2:K{max(n, 2)}", FormulaRule(formula=['$E2="Danger"'], fill=red)
    )
    for col, width in zip(
        "ABCDEFGHIJK",
        (28, 12, 14, 14, 12, 70, 18, 20, 20, 12, 30),
        strict=True,
    ):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    wb.save(path)


if __name__ == "__main__":
    src, out = (
        sys.argv[1],
        (sys.argv[2] if len(sys.argv) > 2 else "inventory.xlsx"),
    )
    with open(src) as f:
        names = [line.strip() for line in f if line.strip()]
    cache = open_cache("pubchem.jsonl", CACHE_MAX_AGE_SECONDS)
    rows = []
    for i, name in enumerate(names, 1):
        print(f"[{i}/{len(names)}] {name}")
        rows.append(lookup(name, cache))
    write_excel(rows, out)
    print(
        f"Saved {out}: {len(rows)} chemicals, "
        f"{sum(r.get('signal') == 'Danger' for r in rows)} flagged Danger, "
        f"{sum(bool(r['note']) for r in rows)} need manual lookup; "
        f"PubChem cache: {cache.hits} hits, {cache.misses} looked up"
    )
