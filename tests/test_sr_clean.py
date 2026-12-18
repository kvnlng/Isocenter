"""PS3.15's Clean Structured Content Option, `clean_structured_content`
(#1139, CONFIG_VERSION 2.1; X13b-2).

Measured at 5f30dd7b (X13b-1 on main): `clean_structured_content` was
refused by name ("a PS3.15 option this version does not apply (DCM
113104)"); `basic@2026c` removed Content Sequence `(0040,A730)` and
emptied Acquisition Context `(0040,0555)` and Specimen Preparation
`(0040,0610)`; Waveform Annotation `(0040,B020)` had no rule.

The owner's rulings (X13b v2 of 2026-12-16, and the review of X13b-1):

- **Q1 A.** The code `113104` is written only if every cell of the
  column is honoured: its four C cells are the content-item walk
  (`CLEAN`), on all four sequences.
- **Q3 A.** A content item Table E.3.4-1 does not list is kept; the
  E.1-1 rules still apply inside it, and Text Value `(0040,A160)` is
  scrubbed with Q7's kinds.
- **Q6 A.** A retired SNOMED-RT style code (SRT, SNM3, 99SDM) matches the
  row of its SCT equivalent, from PS3.16 Annex O (2026c).
- **D2 A, D1 A.** The per-file withholding from the remediation record
  and the exact-policy gate apply to `113104` too.

Decided in the v2 brief and not asked: the match key is (Coding Scheme
Designator, Code Value, Value Type), exactly, never Code Meaning; X and
X/D remove the item and its children; D writes the value tag's dummy, the
keyed UID on UIDREF, and keeps an IMAGE, COMPOSITE or WAVEFORM item; a
chosen option's cell beats the Basic column; K keeps the item and exempts
its value tag; C scrubs it; `CLEAN` is written only by the option.
"""
import json
import logging
import sqlite3
from pathlib import Path

import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from isocenter import annex_e_options, config_manager, sr_clean
from isocenter.config_manager import ConfigLoader, claimed_profile_options
from isocenter.entities import DicomItem, Instance, PhiStatus
from isocenter.privacy import CONTENT_ITEM, PhiFinding, PhiRemediation
from isocenter.remediation import RemediationService
from isocenter.session import DicomSession

from support.annex_e_options import (KINDS, derive_retired, derive_rows,
                                     load_e341, load_o1, render_rows)
from test_an_export_says_how_it_was_de_identified import _config, _written

CODES = 0x00120064
CSC = "clean_structured_content"
OFFERED_ITEM_OPTIONS = ("clean_descriptors", "retain_long_full_dates",
                        "retain_patient_characteristics", "retain_device_identity")


@pytest.fixture(autouse=True)
def _threads_by_default(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


# -- rows picked from the vendored table, never typed --------------------------

def _row(basic, value_type, **cells):
    """The first Table E.3.4-1 row with this Basic cell and value type and
    exactly these offered option cells (blank for the rest)."""
    for row in load_e341()["rows"]:
        if (row["basic"], row["value_type"]) != (basic, value_type):
            continue
        if all(row[o] == cells.get(o, "") for o in OFFERED_ITEM_OPTIONS):
            return row["scheme"], row["code_value"], value_type
    raise AssertionError(f"no row {basic} {value_type} {cells}")


X_TEXT = _row("X", "TEXT")
D_TEXT = _row("D", "TEXT")
D_PNAME = _row("D", "PNAME")
D_UIDREF = _row("D", "UIDREF")
D_IMAGE = _row("D", "IMAGE")
XD_DATE = _row("X/D", "DATE", retain_long_full_dates="K")
K_DEVICE_TEXT = _row("X", "TEXT", retain_device_identity="K")
K_DATES_DATETIME = _row("D", "DATETIME", retain_long_full_dates="K")
C_TEXT = _row("X", "TEXT", clean_descriptors="C")
C_AND_K_TEXT = _row("X", "TEXT", clean_descriptors="C", retain_device_identity="K")
#: A Code Value the table lists only as another value type (Algorithm
#: Name, as the cohort SR codes it: `DCM 111526` is DateTime Started).
OTHER_TYPE = ("DCM", "111526", "TEXT")
UNLISTED = ("99D", "1", "TEXT")


def _item(key, value=None, meaning="Meaning", children=(), **more):
    """A content item with one Concept Name code."""
    scheme, code, value_type = key
    item = Dataset()
    item.RelationshipType = "CONTAINS"
    item.ValueType = value_type
    concept = Dataset()
    concept.CodeValue, concept.CodingSchemeDesignator = code, scheme
    concept.CodeMeaning = meaning
    item.ConceptNameCodeSequence = Sequence([concept])
    keyword = {"TEXT": "TextValue", "PNAME": "PersonName", "DATE": "Date",
               "TIME": "Time", "DATETIME": "DateTime", "UIDREF": "UID"}.get(value_type)
    if value is not None and keyword:
        setattr(item, keyword, value)
    if value_type == "IMAGE":
        ref = Dataset()
        ref.ReferencedSOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
        ref.ReferencedSOPInstanceUID = value or "1.2.826.0.1.3680043.8.498.1139.7"
        item.ReferencedSOPSequence = Sequence([ref])
    for name, held in more.items():
        setattr(item, name, held)
    if children:
        item.ContentSequence = Sequence(list(children))
    return item


def _sr(folder, items, **sequences):
    """A Comprehensive SR built on CT_small's header, its patient
    `Quill^Tamsin`, holding `items` in its Content Sequence and each of
    `sequences` (keyword -> items) beside it."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    for keyword in ("PixelData", "Rows", "Columns", "BitsAllocated", "BitsStored",
                    "HighBit", "PixelRepresentation", "SamplesPerPixel",
                    "PhotometricInterpretation"):
        if keyword in ds:
            delattr(ds, keyword)
    ds.remove_private_tags()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.88.33"
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.Modality = "SR"
    ds.PatientName = "Quill^Tamsin"
    ds.ValueType = "CONTAINER"
    if items is not None:
        ds.ContentSequence = Sequence(list(items))
    for keyword, held in sequences.items():
        setattr(ds, keyword, Sequence(list(held)))
    ds.save_as(str(folder / "sr.dcm"), enforce_file_format=True)
    return str(folder)


def _run(tmp_path, body, items, name="s", **sequences):
    """ingest, load_config, audit, anonymize, export: the written file."""
    source = _sr(tmp_path / f"{name}_in", items, **sequences)
    out = tmp_path / f"{name}_out"
    with DicomSession(str(tmp_path / f"{name}.db")) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, f"{name}.yaml", **body))
        session.anonymize(session.audit())
        session.export(str(out), use_compression=False, show_progress=False)
    return _written(out)


def _codes(ds):
    element = ds.get(CODES)
    return None if element is None else [i.CodeValue for i in element.value]


def _key(item):
    concept = item.ConceptNameCodeSequence[0]
    return (concept.CodingSchemeDesignator, concept.CodeValue, item.ValueType)


def _by_key(sequence):
    return [(_key(item), item) for item in sequence]


def _basic(*options):
    return {"privacy_profile": "basic", "profile_options": [CSC, *options]}


# -- the tables ------------------------------------------------------------------

def test_the_rows_are_the_derivation_of_the_vendored_table():
    """`ROWS` and `RETIRED` equal the fixtures' derivation, row for row,
    and the module holds `render_rows()`'s text."""
    assert sr_clean.ROWS == derive_rows()
    assert sr_clean.RETIRED == derive_retired()
    source = Path(sr_clean.__file__).read_text(encoding="utf-8")
    assert render_rows() in source


def test_the_retired_codes_cover_every_sct_row_and_collide_with_none():
    """Q6 A: one Annex O row per SCT Code Value of Table E.3.4-1, each
    under SRT, SNM3 and 99SDM; no retired pair is a pair the table lists
    under its own scheme."""
    sct = {row["code_value"] for row in load_e341()["rows"] if row["scheme"] == "SCT"}
    mapping = load_o1()
    assert {row["concept_id"] for row in mapping["rows"]} == sct
    assert len(mapping["rows"]) == len(sct) == 10
    assert mapping["edition"] == "2026c" and "/2026c/" in mapping["source"]
    assert mapping["table_rows"] == 8162
    assert len({row["snomed_id"] for row in mapping["rows"]}) == 10
    assert {scheme for scheme, _ in sr_clean.RETIRED} == {"SRT", "SNM3", "99SDM"}
    listed = {(scheme, code) for scheme, code, _ in sr_clean.ROWS}
    assert not listed & set(sr_clean.RETIRED)


def test_d_falls_only_on_a_value_type_the_walk_knows_and_c_only_on_text():
    """The brief's point 3: D on TEXT/PNAME/DATE/TIME/DATETIME (a dummy),
    UIDREF (the keyed UID), IMAGE/COMPOSITE/WAVEFORM (the item kept); an
    offered option's C on TEXT only; K anywhere."""
    for (_, _, value_type), (basic, cells) in sr_clean.ROWS.items():
        if basic == "D":
            assert value_type in set(sr_clean.VALUE_TAGS) | {"IMAGE", "COMPOSITE",
                                                            "WAVEFORM"}
        for cell in cells.values():
            assert cell in ("K", "C")
            if cell == "C":
                assert value_type == "TEXT"


# -- the configuration -----------------------------------------------------------

def test_the_option_resolves_to_clean_on_the_four_sequences_and_scrub_on_text_value(
        tmp_path):
    tags = ConfigLoader.load_unified_config(_config(
        tmp_path, "c.yaml", privacy_profile="basic",
        profile_options=["retain_device_identity", CSC]))[0]
    for tag in ("0040,a730", "0040,0555", "0040,0610", "0040,b020"):
        assert tags[tag]["action"] == "CLEAN"
        # The other chosen options ride the rule, so the v1 fingerprint
        # carries the item resolution (Q15 A).
        assert tags[tag]["with"] == ["retain_device_identity"]
    assert tags["0040,a160"] == {"action": "SCRUB", "target": KINDS,
                                 "name": "Text Value"}
    assert claimed_profile_options(tags, ["retain_device_identity", CSC])[0] == (
        CSC, "retain_device_identity")


def test_the_options_beside_it_are_in_the_fingerprint_through_the_rule(tmp_path):
    """The walk reads the chosen options from the CLEAN rule alone, so a
    policy differing only in `with` is another policy."""
    import copy
    from isocenter.configuration import IsocenterConfiguration
    alone = ConfigLoader.load_unified_config(_config(
        tmp_path, "a.yaml", **_basic()))[0]
    assert alone["0040,a730"]["with"] == []
    other = copy.deepcopy(alone)
    for tag in sr_clean.CONTAINERS:
        other[tag]["with"] = ["retain_device_identity"]
    one = IsocenterConfiguration(phi_tags=alone)._scan_policy().fingerprint
    two = IsocenterConfiguration(phi_tags=other)._scan_policy().fingerprint
    assert one != two


@pytest.mark.parametrize("rule", [
    {"action": "CLEAN"},
    {"action": "clean", "name": "Content Sequence"},
    {"action": "CLEAN", "with": []},
])
def test_a_users_clean_is_refused_at_load_naming_the_option(tmp_path, rule):
    with pytest.raises(ValueError, match="clean_structured_content") as raised:
        ConfigLoader.load_unified_config(_config(
            tmp_path, "c.yaml", privacy_profile="basic",
            phi_tags={"0040,a730": rule}))
    assert "profile_options" in str(raised.value)


def test_set_phi_tag_refuses_clean():
    from isocenter.configuration import IsocenterConfiguration
    configuration = IsocenterConfiguration()
    with pytest.raises(ValueError, match="clean_structured_content"):
        configuration.set_phi_tag("0040,a730", "CLEAN")


@pytest.mark.parametrize("rule", [
    {"action": "CLEAN", "with": ["clean_structured_content"]},
    {"action": "CLEAN", "with": ["retain_uids"]},
    {"action": "CLEAN", "with": ["clean_descriptors", "clean_descriptors"]},
    {"action": "CLEAN", "with": "clean_descriptors"},
    {"action": "CLEAN", "name": "Content Sequence"},
])
def test_a_clean_rule_assigned_by_hand_is_refused_unless_it_is_the_options(rule):
    with pytest.raises(ValueError, match="clean_structured_content"):
        config_manager.validate_phi_policy({"0040,a730": rule}, "test")
    with pytest.raises(ValueError, match="clean_structured_content"):
        config_manager.validate_phi_policy(
            {"0040,a160": {"action": "CLEAN", "with": []}}, "test")
    config_manager.validate_phi_policy(
        {"0040,a730": {"action": "CLEAN", "with": ["clean_descriptors"],
                       "name": "Content Sequence"}}, "test")


@pytest.mark.parametrize("rule, withdrawn", [
    ({"0040,a730": {"action": "REMOVE"}}, True),
    ({"0040,b020": {"action": "KEEP"}}, True),
    ({"0040,a160": {"action": "SCRUB", "target": ["names"]}}, True),
    ({"0010,1010": {"action": "REMOVE"}}, False),
])
def test_a_rule_over_one_of_its_cells_withdraws_113104(tmp_path, caplog, rule, withdrawn):
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        tags = ConfigLoader.load_unified_config(_config(
            tmp_path, "c.yaml", **_basic(), phi_tags=rule))[0]
    claimed = claimed_profile_options(tags, [CSC])[0]
    assert claimed == (() if withdrawn else (CSC,))
    said = [r.getMessage() for r in caplog.records if "113104" in r.getMessage()]
    assert len(said) == (1 if withdrawn else 0)


# -- the walk, item by item ------------------------------------------------------

def test_each_listed_item_gets_its_cell_and_an_unlisted_one_is_kept_and_scrubbed(
        tmp_path):
    """Each value is one the attribute rules would treat otherwise: "Plain
    words" survives the Text Value SCRUB, so only the walk removes the X
    item and dummies the D one."""
    items = [
        _item(X_TEXT, "Plain words"),
        _item(D_TEXT, "Plain words"),
        _item(D_PNAME, "Observer^One"),
        _item(D_UIDREF, "1.2.826.0.1.3680043.8.498.1139.1"),
        _item(D_IMAGE, "1.2.826.0.1.3680043.8.498.1139.2"),
        _item(XD_DATE, "20040119"),
        _item(UNLISTED, "GOLD MASS for 8675309421"),
        _item(UNLISTED, "A mass of"),
    ]
    ds = _run(tmp_path, _basic(), items)
    kept = _by_key(ds.ContentSequence)
    keys = [key for key, _ in kept]
    assert X_TEXT not in keys and XD_DATE not in keys
    held = dict(kept[:5])
    assert held[D_TEXT].TextValue == "ANONYMIZED"
    assert held[D_PNAME].PersonName == "ANONYMIZED"
    uid = held[D_UIDREF].UID
    assert uid != "1.2.826.0.1.3680043.8.498.1139.1" and uid.startswith("2.25.")
    reference = held[D_IMAGE].ReferencedSOPSequence[0].ReferencedSOPInstanceUID
    assert reference != "1.2.826.0.1.3680043.8.498.1139.2"
    assert [i.TextValue for k, i in kept if k == UNLISTED] == ["GOLD MASS", "A mass of"]
    assert _codes(ds) == ["113104"]


def test_the_scan_does_not_warn_about_its_own_rule(tmp_path, caplog):
    """The sequence-rule arm warns once on an action it cannot apply to a
    sequence; `CLEAN` is the walk's, so it says nothing."""
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        _run(tmp_path, _basic(), [_item(UNLISTED, "A mass of")])
    assert not [r for r in caplog.records if "CLEAN" in r.getMessage()]


def test_the_walk_crosses_a_process_boundary(tmp_path, monkeypatch):
    """Under spawned workers the findings come back without their entity
    and are rehydrated by `entity_path` (#57): the removal and the dummy
    reach the live items."""
    monkeypatch.delenv("ISOCENTER_FORCE_THREADS")
    monkeypatch.setenv("ISOCENTER_FORCE_PROCESSES", "1")
    ds = _run(tmp_path, _basic(), [_item(X_TEXT, "Plain words"),
                                   _item(D_TEXT, "Plain words")])
    assert [(_key(i), i.TextValue) for i in ds.ContentSequence] == [
        (D_TEXT, "ANONYMIZED")]
    assert _codes(ds) == ["113104"]


def test_without_the_option_basic_removes_the_tree(tmp_path):
    """The pin of today's output the option departs from."""
    ds = _run(tmp_path, {"privacy_profile": "basic"}, [_item(UNLISTED, "A mass of")])
    assert "ContentSequence" not in ds and _codes(ds) is None


def test_a_retain_options_k_keeps_the_item_and_its_value_as_found(tmp_path):
    """K beats the Basic column and the Text Value SCRUB; without the
    option the same rows are X (removed) and D (the DT dummy)."""
    items = [_item(K_DEVICE_TEXT, "SN 4826153907 by Dr Quill"),
             _item(K_DATES_DATETIME, "20040119120000")]
    ds = _run(tmp_path, _basic("retain_device_identity", "retain_long_full_dates"),
              items, name="k")
    held = dict(_by_key(ds.ContentSequence))
    assert held[K_DEVICE_TEXT].TextValue == "SN 4826153907 by Dr Quill"
    assert held[K_DATES_DATETIME].DateTime == "20040119120000"
    assert _codes(ds) == ["113104", "113106", "113109"]
    ds = _run(tmp_path, _basic(), items, name="plain")
    held = dict(_by_key(ds.ContentSequence))
    assert K_DEVICE_TEXT not in held
    assert held[K_DATES_DATETIME].DateTime == "19000101"


def test_clean_descriptors_c_scrubs_an_item_basic_removes(tmp_path):
    items = [_item(C_TEXT, "seen 2004-01-19 for 4826153907")]
    ds = _run(tmp_path, _basic("clean_descriptors"), items, name="c")
    assert [i.TextValue for _, i in _by_key(ds.ContentSequence)] == ["seen"]
    ds = _run(tmp_path, _basic(), items, name="plain")
    assert "ContentSequence" not in ds or not ds.ContentSequence


def test_the_match_is_scheme_code_and_value_type_never_code_meaning(tmp_path):
    two = _item(X_TEXT, "two names")
    second = Dataset()
    second.CodeValue, second.CodingSchemeDesignator = "2", "99D"
    second.CodeMeaning = "Other"
    two.ConceptNameCodeSequence.append(second)
    long_code = _item(X_TEXT, "a long code")
    concept = long_code.ConceptNameCodeSequence[0]
    del concept.CodeValue
    concept.LongCodeValue = X_TEXT[1]
    meaning_of_x = next(r["code_meaning"] for r in load_e341()["rows"]
                        if (r["scheme"], r["code_value"], r["value_type"]) == X_TEXT)
    items = [
        _item(OTHER_TYPE, "pylidc"),
        _item(X_TEXT, "Plain words", meaning="Anything at all"),
        _item(UNLISTED, "Plain words", meaning=meaning_of_x),
        _item((X_TEXT[0], X_TEXT[1], "CODE")),
        two,
        long_code,
    ]
    ds = _run(tmp_path, _basic(), items)
    held = list(ds.ContentSequence)
    assert len(held) == 5, "only the listed X item is removed"
    assert held[0].TextValue == "pylidc"
    assert held[1].TextValue == "Plain words"
    assert held[1].ConceptNameCodeSequence[0].CodeMeaning == meaning_of_x
    assert held[2].ValueType == "CODE"
    assert held[3].TextValue == "two names" and held[4].TextValue == "a long code"


@pytest.mark.parametrize("scheme", ["SRT", "SNM3", "99SDM"])
def test_a_retired_snomed_code_matches_its_sct_row(tmp_path, scheme):
    """Q6 A: Finding Site (SCT 363698007, D) sent as its SNOMED ID; an X
    row (SCT 116224001) likewise; a retired code under another value
    type is unlisted."""
    ids = {row["concept_id"]: row["snomed_id"] for row in load_o1()["rows"]}
    finding_site = (scheme, ids["363698007"], "TEXT")
    complication = (scheme, ids["116224001"], "TEXT")
    other_type = (scheme, ids["116224001"], "DATE")
    items = [_item(finding_site, "Plain words"), _item(complication, "Plain words"),
             _item(other_type, "20040119")]
    assert sr_clean.ROWS[("SCT", "363698007", "TEXT")][0] == "D"
    assert sr_clean.ROWS[("SCT", "116224001", "TEXT")][0] == "X"
    ds = _run(tmp_path, _basic(), items, name=scheme)
    held = _by_key(ds.ContentSequence)
    assert [key for key, _ in held] == [finding_site, other_type]
    assert held[0][1].TextValue == "ANONYMIZED"


def test_an_unlisted_report_keeps_every_text_as_written(tmp_path):
    """pydicom's test-SR.dcm: all 28 items are unlisted, and the scrub
    finds nothing in its texts (the v2 brief's probe), so the tree is
    exported with every Text Value as found."""
    source = pydicom.dcmread(get_testdata_file("test-SR.dcm"))

    def texts(sequence):
        found = []
        for item in sequence:
            if "TextValue" in item:
                found.append(item.TextValue)
            if "ContentSequence" in item:
                found += texts(item.ContentSequence)
        return found

    expected = texts(source.ContentSequence)
    assert len(expected) == 7
    folder = tmp_path / "in"
    folder.mkdir()
    source.save_as(str(folder / "sr.dcm"))
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(str(folder))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(session.audit())
        session.export(str(out), use_compression=False, show_progress=False)
    assert texts(_written(out).ContentSequence) == expected


def test_a_nested_listed_item_is_removed_and_a_removed_items_children_are_not_raised(
        tmp_path):
    inner = _item(X_TEXT, "Plain words")
    container = _item(("99D", "5", "CONTAINER"), children=[
        _item(UNLISTED, "kept"), _item(("99D", "6", "CONTAINER"), children=[inner])])
    removed = _item(X_TEXT, "Plain words", children=[_item(D_PNAME, "Observer^One")])
    source = _sr(tmp_path / "in", [container, removed])
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        under = [f for f in report.findings if f.entity_path[:1] == (("0040,a730", 1),)]
        assert [f.remediation_proposal.action_type for f in under] == ["REMOVE_ITEM"]
        session.anonymize(report)
        session.export(str(tmp_path / "out"), use_compression=False, show_progress=False)
    ds = _written(tmp_path / "out")
    assert len(ds.ContentSequence) == 1
    outer = ds.ContentSequence[0]
    assert outer.ContentSequence[0].TextValue == "kept"
    assert "ContentSequence" not in outer.ContentSequence[1] or \
        len(outer.ContentSequence[1].ContentSequence) == 0


def test_acquisition_context_and_specimen_preparation_are_walked(tmp_path):
    """E.3.4 names both; Specimen Preparation's content items sit in
    `(0040,0612)` of each of its items. Basic empties both sequences."""
    step = Dataset()
    step.SpecimenPreparationStepContentItemSequence = Sequence([
        _item(X_TEXT, "Plain words"), _item(UNLISTED, "kept step")])
    sequences = {
        "AcquisitionContextSequence": [_item(X_TEXT, "Plain words"),
                                       _item(UNLISTED, "kept context")],
        "SpecimenPreparationSequence": [step],
    }
    ds = _run(tmp_path, _basic(), [_item(UNLISTED, "A mass of")], name="o", **sequences)
    assert [i.TextValue for i in ds.AcquisitionContextSequence] == ["kept context"]
    steps = ds.SpecimenPreparationSequence[0].SpecimenPreparationStepContentItemSequence
    assert [i.TextValue for i in steps] == ["kept step"]
    ds = _run(tmp_path, {"privacy_profile": "basic"}, [], name="b", **sequences)
    assert len(ds.AcquisitionContextSequence) == 0
    assert len(ds.SpecimenPreparationSequence) == 0


def test_waveform_annotations_are_exported_as_basic_exports_them(tmp_path):
    """`0040,B020` was basic's no-rule DEVIATION; under the option its
    items, which hold no Value Type, are unlisted and kept, so the Murmur
    bridge reads what it read."""
    note = Dataset()
    note.UnformattedTextValue = "beat"
    note.ReferencedWaveformChannels = [1, 1]
    sequences = {"WaveformAnnotationSequence": [note]}
    with_option = _run(tmp_path, _basic(), [], name="o", **sequences)
    plain = _run(tmp_path, {"privacy_profile": "basic"}, [], name="b", **sequences)
    assert with_option.WaveformAnnotationSequence == plain.WaveformAnnotationSequence


# -- the pass ---------------------------------------------------------------------

def _items_for_the_pass():
    return [_item(X_TEXT, "Plain words"), _item(X_TEXT, "Plain words"),
            _item(UNLISTED, "kept"), _item(D_TEXT, "Plain words")]


def test_a_second_pass_finds_nothing(tmp_path):
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_sr(tmp_path / "in", _items_for_the_pass()))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(session.audit())
        again = session.audit()
        assert [f for f in again.findings if f.entity_path] == []


def test_a_removed_item_is_saved(tmp_path):
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", _items_for_the_pass()))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(session.audit())
        session.save(sync=True)
    with DicomSession(db) as session:
        [instance] = [i for p in session.store.patients for s in p.studies
                      for se in s.series for i in se.instances]
        held = instance.sequences["0040,a730"].items
        assert [i.attributes.get("0040,a160") for i in held] == ["kept", "ANONYMIZED"]


def test_removing_an_item_marks_a_persisted_instance_modified():
    """#173's shape: a stored instance whose item is removed by a direct
    service call (no session, no owner map) reports unsaved changes."""
    instance = Instance(sop_instance_uid="1.2.3", sop_class_uid="1.2",
                        instance_number=1)
    item = DicomItem()
    item.set_attr("0040,a040", X_TEXT[2])
    concept = DicomItem()
    concept.set_attr("0008,0100", X_TEXT[1])
    concept.set_attr("0008,0102", X_TEXT[0])
    item.add_sequence_item("0040,a043", concept)
    instance.add_sequence_item("0040,a730", item)
    instance.mark_persisted()
    assert not instance.has_unsaved_changes
    finding = PhiFinding(
        entity_uid="1.2.3", entity_type="Instance", field_name="Content Item",
        value="<CONTENT ITEM>", reason="test", tag="0040,a730", entity=item,
        entity_path=(("0040,a730", 0),),
        remediation_proposal=PhiRemediation(
            action_type="REMOVE_ITEM", target_attr="0040,a730",
            metadata={CONTENT_ITEM: X_TEXT}))
    assert RemediationService().apply_remediation([finding]) == 1
    assert instance.sequences["0040,a730"].items == []
    assert instance.has_unsaved_changes


def test_a_removal_whose_item_holds_another_concept_is_declined():
    instance = Instance(sop_instance_uid="1.2.3", sop_class_uid="1.2",
                        instance_number=1)
    item = DicomItem()
    item.set_attr("0040,a040", "TEXT")
    instance.add_sequence_item("0040,a730", item)
    finding = PhiFinding(
        entity_uid="1.2.3", entity_type="Instance", field_name="Content Item",
        value="<CONTENT ITEM>", reason="test", tag="0040,a730", entity=item,
        entity_path=(("0040,a730", 0),),
        remediation_proposal=PhiRemediation(
            action_type="REMOVE_ITEM", target_attr="0040,a730",
            metadata={CONTENT_ITEM: X_TEXT}))
    assert RemediationService().apply_remediation([finding]) == 0
    assert instance.sequences["0040,a730"].items == [item]


def test_a_report_handed_twice_removes_nothing_more(tmp_path):
    """The first pass removes the X items at 0 and 1, so the kept item
    moves to 0; handed the same report again, the address of the first
    removal names it, and it must stay."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_sr(tmp_path / "in", _items_for_the_pass()))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.anonymize(report)
        rows = sum(session.store_backend.get_audit_summary().values())
        session.anonymize(report)
        assert sum(session.store_backend.get_audit_summary().values()) == rows
        [instance] = [i for p in session.store.patients for s in p.studies
                      for se in s.series for i in se.instances]
        held = instance.sequences["0040,a730"].items
        assert [i.attributes.get("0040,a160") for i in held] == ["kept", "ANONYMIZED"]


def test_a_removal_row_names_no_text(tmp_path):
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_sr(tmp_path / "in", [_item(X_TEXT, "Secret 4826153907")]))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(session.audit())
        session.store_backend.flush_audit_queue()
    with sqlite3.connect(str(tmp_path / "s.db")) as conn:
        rows = [json.dumps(row, default=str) for row in
                conn.execute("SELECT action_type, entity_uid, details FROM audit_log")]
    removed = [row for row in rows if "content item" in row]
    assert len(removed) == 1
    assert not any("Secret" in row or "4826153907" in row for row in rows)


# -- the code ---------------------------------------------------------------------

def _two_passes(tmp_path, second, reopen, items, **sequences):
    out = tmp_path / "out"
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items, **sequences))
        session.load_config(_config(tmp_path, "a.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        if reopen:
            session.save(sync=True)
        else:
            session.load_config(_config(tmp_path, "b.yaml", **second))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
    if reopen:
        with DicomSession(db) as session:
            session.load_config(_config(tmp_path, "b.yaml", **second))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
    return _written(out)


@pytest.mark.parametrize("reopen", [False, True], ids=["same", "reopen"])
@pytest.mark.parametrize("held", ["content", "context"])
def test_113104_is_withheld_over_a_tree_an_earlier_pass_removed(tmp_path, reopen, held):
    """D2 A applied to 113104: basic removed the Content Sequence, or
    emptied Acquisition Context, which the option keeps and walks; the
    record names it, so the file carries the markers and no 113104."""
    if held == "content":
        ds = _two_passes(tmp_path, _basic(), reopen, [_item(UNLISTED, "A mass of")])
        assert "ContentSequence" not in ds
    else:
        ds = _two_passes(tmp_path, _basic(), reopen, None, AcquisitionContextSequence=[
            _item(UNLISTED, "kept context")])
        assert len(ds.AcquisitionContextSequence) == 0
    assert ds.PatientIdentityRemoved == "YES", "setup: the file carries markers"
    assert _codes(ds) is None


def test_113104_is_written_over_a_source_with_none_of_the_sequences(tmp_path):
    """The pin beside it: nothing taken, the code stands on a second pass."""
    ds = _two_passes(tmp_path, _basic(), False, None)
    assert _codes(ds) == ["113104"]


def test_113104_needs_the_policy_in_force_exactly(tmp_path):
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_sr(tmp_path / "in", [_item(UNLISTED, "A mass of")]))
        session.load_config(_config(tmp_path, "a.yaml", **_basic()))
        session.anonymize(session.audit())
        session.load_config(_config(tmp_path, "b.yaml",
                                    **_basic("retain_device_identity")))
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert ds.PatientIdentityRemoved == "YES"
    assert _codes(ds) is None


def test_a_cell_two_chosen_options_mark_differently_withholds_the_loser_on_that_file(
        tmp_path):
    """Equipment Identification (DCM 121122, TEXT) is the one row where
    Clean Descriptors' C and Retain Device Identity's K meet. By owner
    ruling O1 A (2026-12-17) C wins (the item is scrubbed), so a file
    holding such an item does not carry 113109; a file without one does."""
    every = _basic("clean_descriptors", "retain_device_identity")
    ds = _run(tmp_path, every, [_item(C_AND_K_TEXT, "unit 7 Quill 20040119")], name="h")
    assert [i.TextValue for i in ds.ContentSequence] == ["unit 7"]
    assert _codes(ds) == ["113104", "113105"]
    ds = _run(tmp_path, every, [_item(UNLISTED, "A mass of")], name="n")
    assert _codes(ds) == ["113104", "113105", "113109"]


# -- review of c8740552 ----------------------------------------------------------

def _instance(session):
    [instance] = [i for p in session.store.patients for s in p.studies
                  for se in s.series for i in se.instances]
    return instance


def _texts(session):
    return [i.attributes.get("0040,a160")
            for i in _instance(session).sequences["0040,a730"].items]


def _refs(session):
    return [i.sequences["0008,1199"].items[0].attributes.get("0008,1155")
            for i in _instance(session).sequences["0040,a730"].items]


def test_a_report_handed_again_after_a_reopen_leaves_a_kept_sibling_alone(tmp_path):
    """S1 (a) of the review: the X item's removal moves every later item up
    by one. After a reopen the entities are rebound by address, so the D
    item's finding (index 1) names the unlisted item that moved there: it
    must not write the dummy over its Text Value."""
    items = [_item(X_TEXT, "Plain words"), _item(D_TEXT, "Plain words"),
             _item(UNLISTED, "kept text")]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.anonymize(report)
        assert _texts(session) == ["ANONYMIZED", "kept text"], "setup"
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(report)
        assert _texts(session) == ["ANONYMIZED", "kept text"]


def test_a_report_kept_across_a_reopen_is_applied_once(tmp_path):
    """The pin beside it: a report audited, nothing applied, the session
    closed. Every address still names what the scan read, so every
    finding binds and applies."""
    items = [_item(X_TEXT, "Plain words"), _item(D_TEXT, "Plain words"),
             _item(UNLISTED, "kept text"), _item(X_TEXT, "Plain words 2")]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(report)
        assert _texts(session) == ["ANONYMIZED", "kept text"]


def test_a_reference_uid_is_not_moved_onto_a_shifted_sibling(tmp_path):
    """S1 (b) of the review: two D IMAGE items behind an X item. Handed the
    report again after a reopen, A's finding (index 1) names B's item:
    writing R(A) there would link B's reference to the wrong image, and
    `_foreign_uid_refused` passes it, because R(A) is this store's."""
    a = "1.2.826.0.1.3680043.8.498.1139.71"
    b = "1.2.826.0.1.3680043.8.498.1139.72"
    items = [_item(X_TEXT, "Plain words"), _item(D_IMAGE, a), _item(D_IMAGE, b)]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.anonymize(report)
        first = _refs(session)
        assert len(set(first)) == 2 and not {a, b} & set(first), "setup"
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(report)
        assert _refs(session) == first


def test_113104_is_withheld_over_an_item_kept_for_an_option_withdrawn_at_load(tmp_path):
    """S2 of the review: a rule over one of Retain Device Identity's cells
    withdraws 113109 at load, but the option is still named, so its K keeps
    Device Serial Number's item (DCM 110119, Basic X) as found. The item is
    kept, because the user named the option; the file holds an item kept
    by a cell no code on it claims, so 113104 is withheld too."""
    body = _basic("retain_device_identity")
    body["phi_tags"] = {"0018,1000": {"action": "REMOVE"}}
    ds = _run(tmp_path, body, [_item(K_DEVICE_TEXT, "SN 4826153907 unit 7")])
    assert [i.TextValue for i in ds.ContentSequence] == ["SN 4826153907 unit 7"]
    assert ds.PatientIdentityRemoved == "YES", "setup: the file carries markers"
    assert _codes(ds) is None


def test_113104_is_withheld_over_an_item_kept_for_an_option_withheld_on_the_file(
        tmp_path):
    """The per-file arm of S2: a JITTER on Birth Date makes the file
    MODIFIED, which withholds 113106 on it; Retain Longitudinal Temporal
    Information's K kept the DATE item, so 113104 goes with it. A file
    whose dates are not shifted keeps both."""
    def source(name, birth):
        ds = pydicom.dcmread(str(Path(_sr(tmp_path / name, [
            _item(XD_DATE, "20040119")])) / "sr.dcm"))
        if birth:
            ds.PatientBirthDate = "19700101"
        ds.save_as(str(tmp_path / name / "sr.dcm"), enforce_file_format=True)
        return str(tmp_path / name)

    def run(name, birth):
        out = tmp_path / f"{name}_out"
        with DicomSession(str(tmp_path / f"{name}.db")) as session:
            session.ingest(source(name, birth))
            session.load_config(_config(
                tmp_path, f"{name}.yaml", **_basic("retain_long_full_dates"),
                phi_tags={"0010,0030": {"action": "JITTER"}}))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
        return _written(out)

    ds = run("shifted", True)
    assert ds.ContentSequence[0].Date == "20040119"
    assert ds[0x00280303].value == "MODIFIED", "setup: a date was shifted"
    assert _codes(ds) is None
    ds = run("plain", False)
    assert ds.ContentSequence[0].Date == "20040119"
    assert _codes(ds) == ["113104", "113106"]


def test_the_precedence_applies_when_113104_is_withdrawn(tmp_path):
    """N4 of the review: a user rule on Text Value withdraws 113104 at
    load, while the CLEAN rules still walk with both options beside them,
    and C wins on DCM 121122. So 113109 is withheld from a file holding
    such an item, as it is when 113104 is claimed."""
    every = _basic("clean_descriptors", "retain_device_identity")
    every["phi_tags"] = {"0040,a160": {"action": "SCRUB", "target": ["names"]}}
    ds = _run(tmp_path, every, [_item(C_AND_K_TEXT, "unit 7 Quill 20040119")], name="h")
    assert [i.TextValue for i in ds.ContentSequence] == ["unit 7"]
    assert "113109" not in (_codes(ds) or [])
    assert "113104" not in (_codes(ds) or []), "setup: the rule withdrew it"
    ds = _run(tmp_path, every, [_item(UNLISTED, "A mass of")], name="n")
    assert "113109" in _codes(ds)


@pytest.mark.parametrize("reopen", [False, True], ids=["same", "reopen"])
def test_113104_stands_over_an_empty_sequence_an_earlier_pass_removed(tmp_path, reopen):
    """N3 of the review: basic removed a Content Sequence holding no
    items. Nothing the option keeps was taken, so the record names nothing
    and the code stands."""
    ds = _two_passes(tmp_path, _basic(), reopen, [])
    assert _codes(ds) == ["113104"]


def _other_x_text():
    """A second X TEXT row with no option cell, other than `X_TEXT`."""
    for row in load_e341()["rows"]:
        key = (row["scheme"], row["code_value"], "TEXT")
        if (row["basic"], row["value_type"]) == ("X", "TEXT") and key != X_TEXT and all(
                row[o] == "" for o in OFFERED_ITEM_OPTIONS):
            return key
    raise AssertionError("no second X TEXT row")


def _handed_in_part(tmp_path, items, first):
    """Audit, hand in only the findings `first` picks, save, reopen, hand in
    the whole report: the instance, as the second session left it."""
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.anonymize([f for f in report.findings if first(f)])
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(report)
        instance = _instance(session)
        return instance, [(_key_of(i), i.attributes.get("0040,a160"))
                          for i in instance.sequences["0040,a730"].items]


def _key_of(item):
    return sr_clean.concept_key(item)


def test_a_removal_whose_item_moved_follows_it(tmp_path):
    """A report handed in part leaves an item at another position. Only
    the first removal is handed in; after a reopen the second removal's
    source address (1) names the kept item. The store's record of the
    first removal translates the address to 0, the item the scan read, so
    the whole report removes it and completes the instance."""
    other = _other_x_text()
    items = [_item(X_TEXT, "Plain words"), _item(other, "Plain words"),
             _item(UNLISTED, "kept text")]
    instance, held = _handed_in_part(
        tmp_path, items, lambda f: f.remediation_proposal is not None
        and f.remediation_proposal.action_type == "REMOVE_ITEM"
        and tuple(f.remediation_proposal.metadata[CONTENT_ITEM]) == X_TEXT)
    assert held == [(UNLISTED, "kept text")]
    assert instance.phi_status == PhiStatus.REMEDIATED


def test_a_value_whose_item_moved_follows_it(tmp_path):
    """The same for a D item's dummy: the X removal alone is handed in, so
    the D item moves to index 0. Its finding's address (1) is translated
    to 0, so the dummy lands on the D item and the kept item's text
    stays."""
    items = [_item(X_TEXT, "Plain words"), _item(D_TEXT, "Plain words"),
             _item(UNLISTED, "kept text")]
    instance, held = _handed_in_part(
        tmp_path, items, lambda f: f.remediation_proposal is not None
        and f.remediation_proposal.action_type == "REMOVE_ITEM")
    assert held == [(D_TEXT, "ANONYMIZED"), (UNLISTED, "kept text")]
    assert instance.phi_status == PhiStatus.REMEDIATED


def test_an_equal_valued_sibling_is_not_taken_for_the_item(tmp_path):
    """Re-review of d586989b, case 1: content does not identify an item.
    The D item and the unlisted item after it hold the same text; handed
    the whole report again after a reopen, the D finding's address (1)
    names the unlisted item, which holds what the scan read. The address
    is translated instead, so the kept text stays."""
    items = [_item(X_TEXT, "Plain words"), _item(D_TEXT, "same"),
             _item(UNLISTED, "same")]
    instance, held = _handed_in_part(tmp_path, items, lambda f: True)
    assert held == [(D_TEXT, "ANONYMIZED"), (UNLISTED, "same")]
    assert instance.phi_status == PhiStatus.REMEDIATED


def test_a_report_already_applied_stays_a_no_op_after_a_reopen(tmp_path):
    """Re-review, case 2: the D item's source address (2) no longer
    resolves after the X item's removal, and an unlisted item holds the
    text it held. Handed again, the report must change nothing, write no
    row and leave the instance REMEDIATED (as
    test_the_same_findings_handed_twice_are_a_no_op.py asks of any
    report)."""
    items = [_item(UNLISTED, "same"), _item(X_TEXT, "Plain words"),
             _item(D_TEXT, "same")]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.anonymize(report)
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        before = dict(session.store_backend.get_audit_summary())
        session.anonymize(report)
        session.store_backend.flush_audit_queue()
        after = dict(session.store_backend.get_audit_summary())
        instance = _instance(session)
        assert _texts(session) == ["same", "ANONYMIZED"]
        assert instance.phi_status == PhiStatus.REMEDIATED
        assert {k: v for k, v in after.items() if "REMEDIATION" in str(k)} == {
            k: v for k, v in before.items() if "REMEDIATION" in str(k)}


def _with_participant(text):
    item = _item(UNLISTED, text)
    participant = Dataset()
    participant.ParticipationType = "ENT"
    participant.ObserverType = "DEV"
    item.ParticipantSequence = Sequence([participant])
    return item


def test_a_nested_removal_handed_after_a_reopen_reaches_its_item(tmp_path):
    """Re-review, case 3 (a privacy gap): the X item's removal alone is
    handed in, then after a reopen the rest. basic's REMOVE of Participant
    Sequence (0040,A07A) on the third item names index 2, which is now the
    fourth item, holding none. It must reach the third item, so no export
    carries it."""
    items = [_item(X_TEXT, "Plain words"), _item(UNLISTED, "u one"),
             _with_participant("u two"), _item(UNLISTED, "u three")]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        findings = list(session.audit().findings)
        removals = [f for f in findings if f.remediation_proposal is not None
                    and f.remediation_proposal.action_type == "REMOVE_ITEM"]
        assert any(f.remediation_proposal.target_attr == "0040,a07a"
                   for f in findings), "setup: basic raises the sequence"
        session.anonymize(removals)
        session.save(sync=True)
    out = tmp_path / "out"
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize([f for f in findings if f not in removals])
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert [i.TextValue for i in ds.ContentSequence] == ["u one", "u two", "u three"]
    assert not any("ParticipantSequence" in i for i in ds.ContentSequence)


def test_113104_is_withheld_over_an_item_scrubbed_for_an_option_withdrawn_at_load(
        tmp_path):
    """S2's C twin: a rule over one of Clean Descriptors' cells withdraws
    113105, but its C still scrubs an item basic removes (Basic X), so
    113104 is withheld. The same item under the option claimed carries
    both."""
    item = _item(C_TEXT, "A mass of")
    body = _basic("clean_descriptors")
    body["phi_tags"] = {"0008,1030": {"action": "REMOVE"}}
    ds = _run(tmp_path, body, [item], name="w")
    assert [i.TextValue for i in ds.ContentSequence] == ["A mass of"]
    assert ds.PatientIdentityRemoved == "YES", "setup: the file carries markers"
    assert _codes(ds) is None
    ds = _run(tmp_path, _basic("clean_descriptors"), [_item(C_TEXT, "A mass of")], name="c")
    assert _codes(ds) == ["113104", "113105"]


def test_a_value_already_written_at_its_address_binds_and_completes(tmp_path):
    """The pin beside the two above: nothing moved, the first item's dummy
    was written by the part handed in, and the second still holds the same
    text. The first finding's item holds the value it proposed, so it
    binds (and writes nothing) rather than declining over its sibling's
    text, and the whole report completes the instance."""
    items = [_item(D_TEXT, "Plain words"), _item(D_TEXT, "Plain words")]
    instance, held = _handed_in_part(
        tmp_path, items, lambda f: f.entity_path is not None
        and tuple(f.entity_path[:1]) == (("0040,a730", 0),))
    assert held == [(D_TEXT, "ANONYMIZED"), (D_TEXT, "ANONYMIZED")]
    assert instance.phi_status == PhiStatus.REMEDIATED


def test_an_address_read_after_a_removal_is_not_translated_through_it(tmp_path):
    """The removals logged before a scan are its frame: an audit run after
    a partial pass reads the items where they now stand, and its report,
    handed in after a reopen, must not be moved through the removal it
    already saw."""
    items = [_item(X_TEXT, "Plain words"), _item(D_TEXT, "first"),
             _item(D_TEXT, "second")]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize([f for f in session.audit().findings
                           if f.remediation_proposal is not None
                           and f.remediation_proposal.action_type == "REMOVE_ITEM"])
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        assert _texts(session) == ["first", "second"], "setup"
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(report)
        assert _texts(session) == ["ANONYMIZED", "ANONYMIZED"]
        assert _instance(session).phi_status == PhiStatus.REMEDIATED


def test_the_removal_log_survives_a_reopen_and_a_row_without_it_has_none(tmp_path):
    """Stored beside the remediation record only when set, so a row with
    no removal is written as before (no `_STORE_FORMAT` bump)."""
    items = [_item(UNLISTED, "kept"), _item(X_TEXT, "Plain words")]
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in", items))
        session.load_config(_config(tmp_path, "c.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        session.save(sync=True)
    with sqlite3.connect(db) as conn:
        [row] = conn.execute("SELECT attributes_json FROM instances").fetchall()
    assert "removed_items" not in row[0]
    db = str(tmp_path / "t.db")
    with DicomSession(db) as session:
        session.ingest(_sr(tmp_path / "in2", items))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.anonymize(session.audit())
        session.save(sync=True)
    with DicomSession(db) as session:
        assert _instance(session)._removed_items == ((("0040,a730", 1),),)


def test_a_removal_moves_only_the_items_of_its_own_sequence(tmp_path):
    """A removal inside the first item's content moves the items of that
    sequence only: the second item's children, at the same depth and
    index, stay where they were. Handed in part, then whole, after a
    reopen, every D child gets its dummy."""
    items = [_item(UNLISTED, "one", children=[_item(X_TEXT, "Plain words"),
                                              _item(D_TEXT, "a")]),
             _item(UNLISTED, "two", children=[_item(D_TEXT, "b"),
                                              _item(D_TEXT, "c")])]
    instance, _ = _handed_in_part(
        tmp_path, items, lambda f: f.remediation_proposal is not None
        and f.remediation_proposal.action_type == "REMOVE_ITEM")
    children = [[c.attributes.get("0040,a160") for c in i.sequences["0040,a730"].items]
                for i in instance.sequences["0040,a730"].items]
    assert children == [["ANONYMIZED"], ["ANONYMIZED", "ANONYMIZED"]]
    assert instance.phi_status == PhiStatus.REMEDIATED


def test_a_removal_whose_sequence_a_pass_removed_is_settled(tmp_path):
    """A content item's removal whose whole sequence a later pass removed
    (basic, which removes Content Sequence) names nothing: the item is not
    in the data, so the removal is settled and writes nothing, rather than
    declining over an item no export holds."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_sr(tmp_path / "in", [_item(X_TEXT, "Plain words")]))
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        report = session.audit()
        session.load_config(_config(tmp_path, "b.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        assert "0040,a730" not in _instance(session).sequences, "setup"
        session.load_config(_config(tmp_path, "c.yaml", **_basic()))
        session.store_backend.flush_audit_queue()
        before = dict(session.store_backend.get_audit_summary())
        session.anonymize([f for f in report.findings
                           if f.remediation_proposal is not None
                           and f.remediation_proposal.action_type == "REMOVE_ITEM"])
        session.store_backend.flush_audit_queue()
        assert dict(session.store_backend.get_audit_summary()) == before


def test_a_nested_removal_is_logged_with_its_steps_in_order(tmp_path):
    """Round 3 of the review: a removal's path is logged from the
    instance down. Here the removed X item sits at index 0 inside the
    second top-level item, so its path `((0040,a730, 1), (0040,a730, 0))`
    has steps that differ; logged in the other order it names the first
    item's first child, the D finding's address is not translated, and its
    dummy lands on the kept item after it."""
    items = [_item(UNLISTED, "first"),
             _item(UNLISTED, "second", children=[
                 _item(X_TEXT, "Plain words"), _item(D_TEXT, "Plain words"),
                 _item(UNLISTED, "kept text")])]
    instance, _ = _handed_in_part(
        tmp_path, items, lambda f: f.remediation_proposal is not None
        and f.remediation_proposal.action_type == "REMOVE_ITEM")
    assert instance._removed_items == ((("0040,a730", 1), ("0040,a730", 0)),)
    second = instance.sequences["0040,a730"].items[1]
    assert [(_key_of(c), c.attributes.get("0040,a160"))
            for c in second.sequences["0040,a730"].items] == [
        (D_TEXT, "ANONYMIZED"), (UNLISTED, "kept text")]
    assert instance.phi_status == PhiStatus.REMEDIATED
