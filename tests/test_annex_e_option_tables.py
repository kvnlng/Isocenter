"""The Annex E option tables vendored from the 2026c edition (#1135, #1139).

Four fixtures, each fetched from the archived 2026c pages (never from
recall, and never from `current`, which moves):

- `ps3.15-2026c-table-e1-1-options.json`: Table E.1-1 with every
  column. Its Basic column, names and Retd. flags must equal the
  fixture `basic@2026c` is derived from, row for row and in the same
  order, so the two files cannot describe two editions.
- `ps3.15-2026c-table-e3-4-1.json`: Table E.3.4-1, the Concept Name
  codes of the Clean Structured Content Option.
- `ps3.16-2026c-cid-7050.json`: the De-identification Method codes
  `(0012,0064)` items take.
- `ps3.16-2026c-table-o-1-e341.json`: the rows of PS3.16 Annex O, Table
  O-1, for the SCT codes of Table E.3.4-1: the retired SNOMED-RT style
  code each was sent under (owner ruling Q6 A on X13b v2).

No `isocenter` import: these pin the data, not the library.
"""
import collections
import json
import pathlib

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _load(name):
    with open(FIXTURES / name, encoding="utf-8") as handle:
        return json.load(handle)


OPTION_COLUMNS = ("retain_safe_private", "retain_uids", "retain_device_identity",
                  "retain_institution_identity", "retain_patient_characteristics",
                  "retain_long_full_dates", "retain_long_modified_dates",
                  "clean_descriptors", "clean_structured_content", "clean_graphics")


def test_the_option_columns_match_the_basic_fixture():
    base = _load("ps3.15-2026c-table-e1-1.json")
    options = _load("ps3.15-2026c-table-e1-1-options.json")
    assert options["edition"] == base["edition"] == "2026c"
    assert "/2026c/" in options["source"]
    assert [r["key"] for r in options["rows"]] == [r["key"] for r in base["rows"]]
    for new, old in zip(options["rows"], base["rows"]):
        assert (new["name"], new["basic"], new["retired"]) == \
            (old["name"], old["basic"], old["retired"]), new["key"]


def test_every_option_column_holds_only_k_c_or_blank():
    options = _load("ps3.15-2026c-table-e1-1-options.json")
    assert set(options["columns"]) >= set(OPTION_COLUMNS)
    for row in options["rows"]:
        for column in OPTION_COLUMNS:
            assert row[column] in ("", "K", "C"), (row["key"], column)


def test_the_option_columns_hold_the_counts_read_from_the_page():
    # Counted from the 2026c page when it was vendored: a fixture
    # truncated or shifted by a column changes one of these.
    options = _load("ps3.15-2026c-table-e1-1-options.json")
    counts = {column: collections.Counter(r[column] for r in options["rows"] if r[column])
              for column in OPTION_COLUMNS}
    assert counts == {
        "retain_safe_private": {"C": 1},
        "retain_uids": {"K": 60},
        "retain_device_identity": {"K": 48, "C": 11},
        "retain_institution_identity": {"K": 10},
        "retain_patient_characteristics": {"K": 14, "C": 5},
        "retain_long_full_dates": {"K": 169},
        "retain_long_modified_dates": {"C": 169},
        "clean_descriptors": {"C": 140},
        "clean_structured_content": {"C": 4},
        "clean_graphics": {"C": 4},
    }


def test_the_structured_content_table_is_the_page():
    table = _load("ps3.15-2026c-table-e3-4-1.json")
    rows = table["rows"]
    assert table["edition"] == "2026c" and "/2026c/" in table["source"]
    assert len(rows) == 214
    assert collections.Counter(r["basic"] for r in rows) == {"X": 135, "D": 60, "X/D": 19}
    # No row of the 2026c table is retired, and none has K in its Basic
    # column: an item is kept only through a retain option.
    assert not any(r["retired"] for r in rows)
    # (scheme, code, value type) is unique; (scheme, code) is not.
    triples = collections.Counter((r["scheme"], r["code_value"], r["value_type"]) for r in rows)
    assert max(triples.values()) == 1
    pairs = collections.Counter((r["scheme"], r["code_value"]) for r in rows)
    assert sorted(p for p, n in pairs.items() if n > 1) == [
        ("DCM", "121080"), ("DCM", "121112"), ("DCM", "121435"),
        ("DCM", "128414"), ("DCM", "128425"), ("DCM", "128470"),
        ("SCT", "371524004")]


def test_the_cid_7050_fixture_holds_the_thirteen_codes():
    cid = _load("ps3.16-2026c-cid-7050.json")
    assert cid["uid"] == "1.2.840.10008.6.1.925" and cid["version"] == "20170914"
    assert [(r["scheme"], r["code_value"]) for r in cid["rows"]] == [
        ("DCM", str(code)) for code in range(113100, 113113)]
    meanings = {r["code_value"]: r["code_meaning"] for r in cid["rows"]}
    assert meanings["113104"] == "Clean Structured Content Option"
    assert meanings["113106"] == ("Retain Longitudinal Temporal Information "
                                  "Full Dates Option")


def test_the_annex_o_rows_are_the_page_for_each_sct_row_of_e341():
    # Spot-checked against the 2026c page when vendored (X13b-2): a
    # shifted column or a row of another concept changes one of these.
    mapping = _load("ps3.16-2026c-table-o-1-e341.json")
    assert mapping["edition"] == "2026c" and "/2026c/" in mapping["source"]
    assert mapping["source"].endswith("chapter_O.html#table_O-1")
    rows = {r["concept_id"]: (r["snomed_id"], r["fully_specified_name"])
            for r in mapping["rows"]}
    sct = {r["code_value"] for r in _load("ps3.15-2026c-table-e3-4-1.json")["rows"]
           if r["scheme"] == "SCT"}
    assert set(rows) == sct
    assert rows["363698007"] == ("G-C0E3", "Finding site (attribute)")
    assert rows["371524004"] == ("R-42B89", "Clinical report (record artifact)")
    assert rows["116224001"] == ("DD-60002", "Complication of procedure (disorder)")
    assert rows["398201009"] == ("G-D321", "Start time (qualifier value)")
