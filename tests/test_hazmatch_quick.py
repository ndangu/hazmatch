"""Offline PubChem lookup, cache, and workbook regression tests.

- get_json is monkeypatched with fixture acetone responses -> no network.
- Lookup and sheet: every field, hazard dedup, the failed-lookup note,
  the links, the storage dropdown and the Danger rule.
- Cache: a repeat sends no requests; case and spacing share an entry;
  failed or partial (no GHS section) lookups are not cached.
- Guards: "/" stays one URL segment; "=" text is not a formula.
"""

from openpyxl import load_workbook

from hazmatch import hazmatch_quick
from hazmatch.disk_cache import DiskCache


# ----------------------------------------------------------------------
# CANNED PUBCHEM RESPONSES
# ----------------------------------------------------------------------

ACETONE_GHS = {
    "Record": {
        "Section": [
            {
                "Section": [
                    {
                        "Information": [
                            {
                                "Name": "Signal",
                                "Value": {
                                    "StringWithMarkup": [{"String": "Danger"}]
                                },
                            },
                            {
                                "Name": "GHS Hazard Statements",
                                "Value": {
                                    "StringWithMarkup": [
                                        {
                                            "String": "H225: Highly Flammable"
                                            " liquid and vapor [Danger"
                                            " Flammable liquids]"
                                        },
                                        {
                                            "String": "H225: Highly Flammable"
                                            " liquid and vapor [Danger"
                                            " Flammable liquids]"
                                        },
                                        {"String": "Not a hazard code"},
                                    ]
                                },
                            },
                        ]
                    }
                ]
            }
        ]
    }
}


def fake_pubchem(url):
    """Answer the four requests lookup() makes for acetone."""
    if "/name/acetone/cids/" in url:
        return {"IdentifierList": {"CID": [180]}}
    if "/property/MolecularFormula/" in url:
        return {"PropertyTable": {"Properties": [{"MolecularFormula": "C3H6O"}]}}
    if "/synonyms/" in url:
        return {
            "InformationList": {
                "Information": [{"Synonym": ["acetone", "67-64-1"]}]
            }
        }
    if "pug_view" in url:
        return ACETONE_GHS
    return None


# ----------------------------------------------------------------------
# LOOKUP
# ----------------------------------------------------------------------

def test_lookup_fills_every_field(monkeypatch):
    monkeypatch.setattr(hazmatch_quick, "get_json", fake_pubchem)
    row = hazmatch_quick.lookup("acetone")
    assert row["cid"] == 180
    assert row["cas"] == "67-64-1"  # the synonym that matches the CAS pattern
    assert row["formula"] == "C3H6O"
    assert row["signal"] == "Danger"
    assert row["note"] == ""


def test_duplicate_hazards_collapse_without_brackets(monkeypatch):
    monkeypatch.setattr(hazmatch_quick, "get_json", fake_pubchem)
    # two sources, one statement; "Not a hazard code" does not start with H
    assert hazmatch_quick.lookup("acetone")["hazards"] == (
        "H225: Highly Flammable liquid and vapor"
    )


def test_unknown_name_is_flagged_not_guessed(monkeypatch):
    monkeypatch.setattr(hazmatch_quick, "get_json", lambda url: None)
    row = hazmatch_quick.lookup("not-a-chemical")
    assert "cid" not in row
    assert row["note"].startswith("lookup failed")


def test_short_hazard_keeps_text_without_a_colon():
    assert hazmatch_quick.short_hazard("H300") == "H300"


def test_walk_info_finds_nested_entries():
    names = [info["Name"] for info in hazmatch_quick.walk_info(ACETONE_GHS)]
    assert names == ["Signal", "GHS Hazard Statements"]


# ----------------------------------------------------------------------
# CACHE
# ----------------------------------------------------------------------

class CountingPubChem:
    """fake_pubchem, plus a list of every URL requested."""

    def __init__(self, answer=fake_pubchem):
        self.answer = answer
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.answer(url)


def test_second_lookup_sends_no_requests(monkeypatch):
    pubchem = CountingPubChem()
    monkeypatch.setattr(hazmatch_quick, "get_json", pubchem)
    cache = DiskCache()
    first = hazmatch_quick.lookup("acetone", cache)
    assert len(pubchem.urls) == 4
    assert hazmatch_quick.lookup("acetone", cache) == first
    assert len(pubchem.urls) == 4 and cache.hits == 1


def test_case_and_spacing_share_an_entry_but_keep_their_name(monkeypatch):
    pubchem = CountingPubChem()
    monkeypatch.setattr(hazmatch_quick, "get_json", pubchem)
    cache = DiskCache()
    hazmatch_quick.lookup("acetone", cache)
    row = hazmatch_quick.lookup("  Acetone ", cache)
    assert len(pubchem.urls) == 4
    assert row["name"] == "  Acetone " and row["cid"] == 180


def test_failed_lookup_is_not_cached(monkeypatch):
    # get_json returns None for "not in PubChem" and for a dropped
    # connection alike, so a failure must be retried on the next lookup.
    monkeypatch.setattr(hazmatch_quick, "get_json", lambda url: None)
    cache = DiskCache()
    hazmatch_quick.lookup("acetone", cache)
    assert cache.entries == {}


def test_missing_ghs_is_noted_and_not_cached(monkeypatch):
    pubchem = CountingPubChem(
        lambda url: None if "pug_view" in url else fake_pubchem(url)
    )
    monkeypatch.setattr(hazmatch_quick, "get_json", pubchem)
    cache = DiskCache()
    row = hazmatch_quick.lookup("acetone", cache)
    assert row["cid"] == 180 and row["hazards"] == ""
    assert "no GHS section" in row["note"]  # missing hazard data must not imply safety
    assert cache.entries == {}


def test_slash_in_name_stays_one_path_segment(monkeypatch):
    pubchem = CountingPubChem(lambda url: None)
    monkeypatch.setattr(hazmatch_quick, "get_json", pubchem)
    hazmatch_quick.lookup("x/../../cid/1")
    assert "/name/x%2F..%2F..%2Fcid%2F1/cids/" in pubchem.urls[0]


# ----------------------------------------------------------------------
# EXCEL SHEET
# ----------------------------------------------------------------------

def test_sheet_has_links_dropdown_and_danger_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(hazmatch_quick, "get_json", fake_pubchem)
    rows = [hazmatch_quick.lookup("acetone"), {"name": "mystery", "note": "lookup failed"}]
    path = tmp_path / "inventory.xlsx"
    hazmatch_quick.write_excel(rows, path)

    ws = load_workbook(path)["Inventory"]
    assert ws["A1"].value == "Chemical"
    assert ws["C2"].value == "67-64-1"
    assert "compound/180" in ws["H2"].hyperlink.target
    assert ws["H3"].value is None  # omit the PubChem link when CID resolution fails
    assert ws["K3"].value == "lookup failed"

    (dv,) = ws.data_validations.dataValidation
    assert "Oxidizer" in dv.formula1
    assert "G2:G3" in str(dv.sqref)

    rules = [r.formula[0] for cf in ws.conditional_formatting for r in cf.rules]
    assert rules == ['$E2="Danger"']


def test_text_starting_with_equals_is_not_a_formula(tmp_path):
    path = tmp_path / "inventory.xlsx"
    hazmatch_quick.write_excel(
        [{"name": '=HYPERLINK("http://x")', "note": ""}], path
    )
    cell = load_workbook(path)["Inventory"]["A2"]
    assert cell.data_type == "s" and cell.value.startswith("=HYPERLINK")
