"""PS3.15 Table E.1-1's option columns as data, and the rule that turns
each offered column into `isocenter.annex_e_options.HONOUR` (#1135);
Table E.3.4-1 and PS3.16 Annex O as data, and the rule that turns them
into `isocenter.sr_clean.ROWS` and `RETIRED` (#1139).

`isocenter/annex_e_options.py` holds the result as a pasted literal, for
the reason `profiles.py` does (data only, 0 mutation sites); this module
derives it from the vendored fixture, and
`tests/test_profile_options.py` holds the literal equal to the
derivation. Regenerate by pasting `render_literal()` over the module's
`HONOUR` block.

The rule (owner ruling Q1 A on X13b, 2026-12-16): an option code is
written only if every cell of its column has an action that applies the
column as PS3.15 words it.

- **K** is applied by KEEP, and by nothing else.
- **C** is applied by a clean: SCRUB with Q7's kinds on text (LO, LT, SH,
  ST, UC, UT by pydicom's dictionary, or a standard tag pydicom does not
  know whose table name does not end in "Sequence").
- **C** is applied by the Basic action (`basic@2026c`'s rule for the tag)
  only where the option's own section allows removal: E.3.5 (Clean
  Descriptors: "specifies what needs to be removed") and E.3.8 (Retain
  Device Identity, for AE titles: retained "if these are to be
  retained"). E.3.6 and E.3.7 do not, so a C there with no clean would
  block the option: Retain Patient Characteristics' five C cells are all
  text, and Retain Longitudinal Full Dates has no C.
- Clean Structured Content's four C cells are its own clean, `CLEAN`:
  the content items of those sequences are cleaned by Table E.3.4-1
  (E.3.4). Text Value `(0040,A160)`, which no row of E.1-1 reaches, is
  scrubbed with Q7's kinds under it (owner ruling Q3 A on X13b v2).

No `isocenter` import at module scope: the mutation probe charges
coverage to the tests that use this.
"""
import json
import pathlib

from support.annex_e import load_table as _load_basic, rule_name

FIXTURE = (pathlib.Path(__file__).resolve().parent.parent
           / "fixtures" / "ps3.15-2026c-table-e1-1-options.json")
CID_FIXTURE = (pathlib.Path(__file__).resolve().parent.parent
               / "fixtures" / "ps3.16-2026c-cid-7050.json")
E341_FIXTURE = (pathlib.Path(__file__).resolve().parent.parent
                / "fixtures" / "ps3.15-2026c-table-e3-4-1.json")
O1_FIXTURE = (pathlib.Path(__file__).resolve().parent.parent
              / "fixtures" / "ps3.16-2026c-table-o-1-e341.json")

#: The options offered, in code order, by their fixture column: the four
#: of X13b-1 (owner ruling Q4 A on X13b) and Clean Structured Content
#: (X13b-2, #1139).
OFFERED = ("clean_structured_content", "clean_descriptors",
           "retain_long_full_dates", "retain_patient_characteristics",
           "retain_device_identity")

#: The option whose C cells are the content-item walk.
CLEAN_STRUCTURED = "clean_structured_content"

#: The offered options with a column in Table E.3.4-1: a chosen one's
#: cell beats the Basic column on an item.
ITEM_OPTIONS = ("clean_descriptors", "retain_long_full_dates",
                "retain_patient_characteristics", "retain_device_identity")

#: The SNOMED-RT style designators E.3.4 names for a retired SNOMED code.
RETIRED_SCHEMES = ("SRT", "SNM3", "99SDM")

#: Q7 A: Clean Descriptors' clean, and every option's clean on text.
KINDS = ["names", "dates", "ids", "phones", "addresses"]

#: The VRs SCRUB reads (`config_manager._SCRUB_VRS`).
TEXT_VRS = ("LO", "LT", "SH", "ST", "UC", "UT")

#: The sections whose wording allows a C cell to be applied by removal.
REMOVAL_ALLOWED = {
    "clean_descriptors": "E.3.5",
    "retain_device_identity": "E.3.8",
}


def load_options(path=FIXTURE):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_cid(path=CID_FIXTURE):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def is_text(row, vr):
    """Whether a C cell's element is text SCRUB can clean."""
    if vr in TEXT_VRS:
        return True
    return vr == "?" and not row["name"].endswith("Sequence")


def derive(options=None, basic_rows=None, basic_profile=None):
    """`{option: {tag: rule}}` for the offered options."""
    if basic_profile is None:
        from isocenter.profiles import BASIC_PROFILE  # pylint: disable=import-outside-toplevel
        basic_profile = BASIC_PROFILE
    options = options or load_options()
    vrs = {row["key"]: row["vr"] for row in (basic_rows or _load_basic()["rows"])}
    honour = {}
    for option in OFFERED:
        cells = {}
        for row in options["rows"]:
            code = row[option]
            if not code:
                continue
            key, name = row["key"], rule_name(row)
            if option == CLEAN_STRUCTURED:
                # Its own clean: the walk of Table E.3.4-1. The chosen
                # options it reads are added at resolution
                # (`config_manager`), so the data holds none.
                assert code == "C", key
                cells[key] = {"action": "CLEAN", "name": name}
            elif code == "K":
                cells[key] = {"action": "KEEP", "name": name}
            elif is_text(row, vrs[key]):
                cells[key] = {"action": "SCRUB", "target": list(KINDS), "name": name}
            elif option in REMOVAL_ALLOWED:
                cells[key] = dict(basic_profile[key])
            else:
                raise AssertionError(f"{option} {key}: a C with no clean, in a "
                                     f"section that does not allow removal")
        if option == CLEAN_STRUCTURED:
            # Q3 A on X13b v2: no E.1-1 row reaches Text Value.
            cells["0040,a160"] = {"action": "SCRUB", "target": list(KINDS),
                                  "name": "Text Value"}
        honour[option] = cells
    return honour


def codes():
    """`{option: (code value, code meaning)}` from the CID fixture."""
    meanings = {row["code_value"]: row["code_meaning"] for row in load_cid()["rows"]}
    by_meaning = {meaning: code for code, meaning in meanings.items()}
    named = {
        "clean_structured_content": "Clean Structured Content Option",
        "clean_descriptors": "Clean Descriptors Option",
        "retain_long_full_dates": ("Retain Longitudinal Temporal Information "
                                   "Full Dates Option"),
        "retain_patient_characteristics": "Retain Patient Characteristics Option",
        "retain_device_identity": "Retain Device Identity Option",
    }
    return {option: (by_meaning[meaning], meaning) for option, meaning in named.items()}


def render_literal(honour=None):
    """The `HONOUR = {...}` block of `isocenter/annex_e_options.py`."""
    honour = honour or derive()
    lines = ["HONOUR = {"]
    for option in OFFERED:
        lines.append(f'    "{option}": {{')
        for key in sorted(honour[option]):
            rule = honour[option][key]
            lines.append(f'        "{key}": {json.dumps(rule, ensure_ascii=False)},')
        lines.append("    },")
    lines.append("}")
    return "\n".join(lines) + "\n"


def load_e341(path=E341_FIXTURE):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_o1(path=O1_FIXTURE):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def derive_rows(table=None):
    """`isocenter.sr_clean.ROWS`: `{(scheme, code value, value type):
    (Basic cell, {option: cell})}`, the offered options' non-blank cells
    only."""
    table = table or load_e341()
    rows = {}
    for row in table["rows"]:
        cells = {option: row[option] for option in ITEM_OPTIONS if row[option]}
        rows[(row["scheme"], row["code_value"], row["value_type"])] = (row["basic"], cells)
    return rows


def derive_retired(mapping=None):
    """`isocenter.sr_clean.RETIRED`: `{(retired scheme, SNOMED ID): SCT
    Concept ID}` for every SCT row of Table E.3.4-1, under each of the
    three designators E.3.4 names."""
    mapping = mapping or load_o1()
    return {(scheme, row["snomed_id"]): row["concept_id"]
            for row in mapping["rows"] for scheme in RETIRED_SCHEMES}


def render_rows(rows=None, retired=None):
    """The `ROWS = {...}` and `RETIRED = {...}` blocks of
    `isocenter/sr_clean.py`."""
    rows = rows or derive_rows()
    retired = retired or derive_retired()
    lines = ["ROWS = {"]
    for key in sorted(rows):
        basic, cells = rows[key]
        lines.append(f"    {json.dumps(list(key))[1:-1].join('()')}: "
                     f"({json.dumps(basic)}, {json.dumps(cells)}),")
    lines.append("}")
    lines.append("")
    lines.append("RETIRED = {")
    for key in sorted(retired):
        lines.append(f"    {json.dumps(list(key))[1:-1].join('()')}: "
                     f"{json.dumps(retired[key])},")
    lines.append("}")
    return "\n".join(lines) + "\n"
