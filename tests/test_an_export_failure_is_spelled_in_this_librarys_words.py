"""An export failure, and an element the export cannot write, are spelled
in this library's words (X6: #1083, #1077, #1063, #1037, #1078, #1029,
#1079).

Measured at `main` 9646b338 on 3.12.14 and 3.14.7t (the X6 brief, section
0), and ruled by the owner on 2026-11-25 (every question answered with the
recommended option):

- **#1083, Q1.** A worker's failure is spelled once: its class and its
  message, cut at a traceback, never its cause. The worker spelled the live
  exception, whose `__cause__` it still held, and the parent the pickled
  one, whose `__cause__` was gone: a truncated sidecar gave a console line
  ending `(caused by RuntimeError: Integrity Error: ...)`, a repeat of the
  message the row did not carry. `ExportError` wrote `.. See` after a
  reason ending in a period.
- **#1077.** `write_tree()`'s closing `RuntimeError` quoted `str()` of the
  first exception: no class, and an `OSError`'s path. It is spelled as the
  row spells it.
- **#1063, #1078, Q6, Q7, Q8.** Under AE, AS, CS, DA, DT, TM, UI and UR
  pydicom 3.0.2 encodes text in ISO 8859-1 whatever `(0008,0005)` says,
  and decodes `bytes` as UTF-8 at `add_new`. A `str` holding a character
  above U+00FF, or `bytes` whose UTF-8 text holds one, failed the whole
  file with `TypeError: function takes exactly 5 arguments (1 given)`,
  naming nothing; `bytes` that do not decode were lost under a row in
  CPython's words, quoting a byte and its offset. Each now costs its
  element under one row in this library's words. An icon item that loses
  its label is withheld (Q6); a private element recorded under one of
  the eight loses its element under a PRIVATE row (Q8).
"""
import glob
import os
import re
import shutil
import sqlite3

import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from isocenter.io_handlers import ExportError, _export_failure_reason
from isocenter.session import DicomSession
from test_the_exporter_writes_the_python_value import (
    _PASS, TEXT_TAGS, _element, _merged, _run, _through_set_attr)

_REVIEW = ["REVIEW_REQUIRED"]

#: The eight VRs pydicom encodes in ISO 8859-1 whatever the file's
#: character set says, one standard tag each that CT_small's IOD does not
#: require (so losing it draws no Type 1 or Type 2 WARNING).
LATIN_1_TAGS = {vr: TEXT_TAGS[vr]
                for vr in ("AE", "AS", "CS", "DA", "DT", "TM", "UI", "UR")}

#: U+FF21, FULLWIDTH LATIN CAPITAL LETTER A.
FULLWIDTH_A = "\uff21"
#: U+212B, ANGSTROM SIGN: a `\w` character above U+00FF.
ANGSTROM = "\u212b"


@pytest.fixture(autouse=True)
def _two_workers(monkeypatch):
    """`session.export()` always hands its instances to the recycling
    process pool; two workers start faster than one per core."""
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")


def _instance(session):
    (patient,) = session.store.patients
    return patient.studies[0].series[0].instances[0]


def _ingested(folder, name="CT_small.dcm"):
    """A fresh store at `folder / s.db` holding one pydicom test file."""
    (folder / "in").mkdir(parents=True)
    shutil.copy(get_testdata_file(name), str(folder / "in" / "a.dcm"))
    session = DicomSession(str(folder / "s.db"))
    assert session.ingest(str(folder / "in")).ingested == 1
    return session


def _audit_rows(db, *actions):
    with sqlite3.connect(db) as conn:
        marks = ",".join("?" for _ in actions)
        return [(action, scope, details) for action, scope, details in
                conn.execute(
                    "SELECT action_type, loss_scope, details FROM audit_log "
                    f"WHERE action_type IN ({marks}) ORDER BY rowid",
                    actions)]


# -- #1083, Q1: one spelling of a worker's failure ----------------------------

def _truncate_the_sidecar(session):
    session.save(sync=True)
    root = os.path.dirname(os.path.abspath(session.persistence_file))
    (sidecar,) = glob.glob(os.path.join(root, "*_pixels.bin"))
    with open(sidecar, "r+b") as handle:
        handle.truncate(0)


_SIDECAR_REASON = (
    r"RuntimeError: Pixel Loader failed for {uid}: Integrity Error: Failed "
    r"to read/decompress frame for {uid}: OSError: Incomplete read from "
    r"sidecar\. Expected \d+, got 0\.")


def test_a_truncated_sidecars_console_line_is_the_rows_reason(tmp_path, capfd):
    """T1. The console line and the `ERROR` row say one thing, once.

    Red before: the worker's console line appended `(caused by
    RuntimeError: Integrity Error: ...)`, which repeats the message, and
    the row (built in the parent from the pickled exception, whose cause
    is gone) did not.
    """
    session = _ingested(tmp_path)
    try:
        uid = _instance(session).sop_instance_uid
        _truncate_the_sidecar(session)
        capfd.readouterr()
        with pytest.raises(ExportError):
            session.export(str(tmp_path / "out"), show_progress=False)
        err = capfd.readouterr().err
    finally:
        session.close()

    ((action, _scope, detail),) = _audit_rows(str(tmp_path / "s.db"),
                                               "ERROR")
    quoted = re.escape(uid)
    assert re.fullmatch(f"Export failed for instance {quoted}: "
                        + _SIDECAR_REASON.format(uid=quoted), detail), detail
    lines = [line for line in err.splitlines()
             if line.startswith("ERROR: Export failed")]
    assert lines == [f"ERROR: {detail}"], err
    assert "caused by" not in err


def test_a_cause_is_never_appended():
    """T2. The exception's own class and reason; its cause is the message's
    to quote or not."""
    try:
        try:
            raise KeyError("y")
        except KeyError as inner:
            raise RuntimeError("x") from inner
    except RuntimeError as exc:
        assert _export_failure_reason(exc) == "RuntimeError: x"


def test_an_os_error_is_still_spelled_without_its_path():
    """`_type_and_reason` still spells an `OSError` by its `strerror`."""
    exc = NotADirectoryError(20, "Not a directory", "/out/Subject_P1/x")
    assert _export_failure_reason(exc) == "NotADirectoryError: Not a directory"


def test_export_errors_message_adds_no_second_period(tmp_path, capfd):
    """T2b. A reason ending in a period is followed by ` See`, never
    `.. See`; one ending otherwise still gets its period."""
    session = _ingested(tmp_path)
    try:
        uid = _instance(session).sop_instance_uid
        _truncate_the_sidecar(session)
        with pytest.raises(ExportError) as raised:
            session.export(str(tmp_path / "out"), show_progress=False)
    finally:
        session.close()
    message = str(raised.value)
    assert ".. See" not in message, message
    ((_uid, detail),) = raised.value.failures
    assert message.endswith(f"First: {uid}: {detail} See the audit log for "
                            f"the rest."), message

    plain = ExportError([("1.2.3", "Export failed for instance 1.2.3: "
                          "ValueError: no")], 1)
    assert str(plain).endswith("First: 1.2.3: Export failed for instance "
                               "1.2.3: ValueError: no. See the audit log "
                               "for the rest.")


# -- #1077: write_tree() says what the row says -------------------------------

def _hand_built_patient(uid="1.2.826.0.1.1077", patient_id="PAT1077"):
    """One CT instance under a hand-built patient, for `write_tree()`."""
    from datetime import date

    import numpy as np

    from isocenter.entities import Instance, Patient, Series, Study

    inst = Instance(uid, "1.2.840.10008.5.1.4.1.1.2", 1)
    inst.file_path = None
    for tag, value in (
            ("0008,0020", "20230101"), ("0008,0030", "120000"),
            ("0008,0060", "CT"), ("0018,0050", "1.0"), ("0018,0060", "120"),
            ("0020,0032", ["0", "0", "0"]),
            ("0020,0037", ["1", "0", "0", "0", "1", "0"]),
            ("0028,0030", ["0.5", "0.5"])):
        inst.set_attr(tag, value)
    inst.set_pixel_data(np.zeros((8, 8), dtype=np.uint16))
    patient = Patient(patient_id, "Original Name")
    study = Study("1.2.826.0.2.1077", date(2023, 1, 1))
    study.study_time = "120000"
    series = Series("1.2.826.0.3.1077", "CT", 1)
    series.instances.append(inst)
    study.series.append(series)
    patient.studies.append(study)
    return patient, inst


def test_write_trees_error_names_the_class_and_no_path(tmp_path):
    """T3. A file in the way of the subject folder.

    Red before: `First error: [Errno 20] Not a directory: '<out>/Subject_
    PAT1077/Study_...'`, the path the row never carries, and no class.
    """
    from isocenter.io_handlers import DicomExporter

    patient, _inst = _hand_built_patient()
    out = tmp_path / "out"
    out.mkdir()
    (out / "Subject_PAT1077").write_text("in the way")

    with pytest.raises(RuntimeError) as raised:
        DicomExporter.write_tree(patient, str(out), show_progress=False)

    message = str(raised.value)
    assert message == ("Export incomplete. 1 failed. First error: "
                       "NotADirectoryError: Not a directory"), message
    assert "Subject_" not in message and str(out) not in message


def test_write_trees_first_error_is_the_rows_reason(tmp_path):
    """T4. One graph, both doors, one refused element: `write_tree()`'s
    first error is the `ERROR` row's reason after `Export failed for
    instance <uid>: `.

    Red before: `write_tree()` quoted the message with no class.
    """
    from isocenter.io_handlers import DicomExporter

    session = _ingested(tmp_path)
    try:
        inst = _instance(session)
        uid = inst.sop_instance_uid
        inst.set_attr("0008,1090", ["A", None])
        with pytest.raises(ExportError):
            session.export(str(tmp_path / "out"), show_progress=False)
        with pytest.raises(RuntimeError) as raised:
            DicomExporter.write_tree(session.store.patients[0],
                                     str(tmp_path / "tree"),
                                     show_progress=False)
    finally:
        session.close()

    ((_action, _scope, detail),) = _audit_rows(str(tmp_path / "s.db"),
                                                "ERROR")
    opening = f"Export failed for instance {uid}: "
    assert detail.startswith(opening), detail
    assert str(raised.value) == (f"Export incomplete. 1 failed. First error: "
                                 f"{detail[len(opening):]}")


def test_write_tree_quotes_a_string_error_as_it_stands(tmp_path, monkeypatch):
    """T4. An outcome whose `error` is already prose (X2b's stopped task)
    is quoted as it stands."""
    from isocenter import io_handlers
    from isocenter.io_handlers import DicomExporter, ExportOutcome

    said = "it was stopped after ISOCENTER_TASK_TIMEOUT (600 s)"

    def stopped(_worker, tasks, **_kwargs):
        return [ExportOutcome(ok=False, output_path="", error=said)
                for _ in tasks]

    monkeypatch.setattr(io_handlers, "run_parallel", stopped)
    patient, _inst = _hand_built_patient()
    with pytest.raises(RuntimeError) as raised:
        DicomExporter.write_tree(patient, str(tmp_path / "out"),
                                 show_progress=False)
    assert str(raised.value) == (f"Export incomplete. 1 failed. First error: "
                                 f"{said}")


# -- #1063, #1078: text the file cannot encode costs its element --------------

def _str_row(tag, vr):
    return ("DATA_LOSS", "STANDARD",
            f"Tag {tag} not exported (data loss): ValueError: a str holding "
            f"a character above U+00FF is not text {vr} can hold")


def _bytes_row(tag, vr, scope="STANDARD"):
    return ("DATA_LOSS", scope,
            f"Tag {tag} not exported (data loss): ValueError: bytes that do "
            f"not decode as UTF-8 to text {vr} can hold")


@pytest.mark.parametrize("vr, tag", sorted(LATIN_1_TAGS.items()))
def test_a_str_above_latin_1_costs_its_element(tmp_path, vr, tag):
    """T5. Red before: the whole file failed with `TypeError: function
    takes exactly 5 arguments (1 given)`."""
    result = _run(tmp_path / "out", _through_set_attr(tag, FULLWIDTH_A))
    assert result["written"] == 1, result
    assert _element(result, tag) is None
    assert result["rows"] == [_str_row(tag, vr)]
    assert result["grade"] == _PASS


@pytest.mark.parametrize("vr, tag", sorted(LATIN_1_TAGS.items()))
def test_bytes_whose_text_is_above_latin_1_cost_their_element(tmp_path, vr,
                                                              tag):
    """T5b. UTF-8 bytes of `W` and U+212B: pydicom decodes them at
    `add_new`, and the write failed as the `str` did. (U+00C5 would not
    test the rule: its text re-encodes, and is written transcoded.)"""
    given = ("W" + ANGSTROM).encode("utf-8")
    result = _run(tmp_path / "out", _through_set_attr(tag, given))
    assert result["written"] == 1, result
    assert _element(result, tag) is None
    assert result["rows"] == [_bytes_row(tag, vr)]
    assert result["grade"] == _PASS


@pytest.mark.parametrize("vr, tag", sorted(LATIN_1_TAGS.items()))
def test_bytes_that_do_not_decode_are_named_in_this_librarys_words(tmp_path,
                                                                  vr, tag):
    """T13 (#1078). The element was lost before too, under CPython's
    sentence: `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xdf in
    position 1: unexpected end of data`, a byte of the value and its
    offset."""
    result = _run(tmp_path / "out", _through_set_attr(tag, b"C\xdf"))
    assert result["written"] == 1, result
    assert _element(result, tag) is None
    assert result["rows"] == [_bytes_row(tag, vr)]
    detail = result["rows"][0][2]
    for word in ("0x", "position", "utf-8' codec", "\\xdf"):
        assert word not in detail, detail


@pytest.mark.parametrize("tag, vr", [("0008,1090", "LO"), ("0008,0094", "SH")])
def test_bytes_that_do_not_decode_under_lo_or_sh_are_written_as_held(
        tmp_path, tag, vr):
    """T14 (X5 ruling Q2, unchanged): outside the eight VRs pydicom keeps
    the bytes, and they are written as given."""
    result = _run(tmp_path / "out", _through_set_attr(tag, b"C\xdf"))
    assert result["written"] == 1, result
    assert _element(result, tag) == (vr, b"C\xdf")
    assert result["rows"] == []


def _merged_alone(tag, value):
    raw, losses, notes = _merged({tag: value})
    assert notes == []
    return raw(tag), losses


@pytest.mark.parametrize("tag, value, written", [
    ("0008,0061", "\xc5", ("CS", b"\xc5 ")),
    ("0008,0061", ["A", "B"], ("CS", b"A\\B ")),
    # Under LO pydicom writes `?` for each such character, with no row:
    # not this gate's (filed as #1212).
    ("0008,1090", FULLWIDTH_A + "B", ("LO", b"?B")),
    # UTF-8 text at or below U+00FF under the eight VRs is written
    # re-encoded in ISO 8859-1, as before (owner ruling Q7).
    ("0008,0061", "WX\xc5".encode("utf-8"), ("CS", b"WX\xc5 ")),
    ("0008,1090", "WX\xc5".encode("utf-8"), ("LO", b"WX\xc3\x85"))],
    ids=["latin-1-letter", "a-list", "lo-above-latin-1",
         "cs-utf-8-latin-1", "lo-utf-8-latin-1"])
def test_what_the_file_can_encode_is_written_as_before(tag, value, written):
    """T7. The controls: a gate that over-reaches is red here."""
    got, losses = _merged_alone(tag, value)
    assert got == written
    assert losses == []


@pytest.mark.parametrize("empty", [None, "", []], ids=["None", "str", "list"])
@pytest.mark.parametrize("vr, tag", sorted(LATIN_1_TAGS.items()))
def test_the_zero_length_element_is_written_under_each_of_the_eight(
        vr, tag, empty):
    """T7. The zero-length element passes the gate."""
    got, losses = _merged_alone(tag, empty)
    assert got == (vr, b"")
    assert losses == []


@pytest.mark.parametrize("vr, tag", sorted(LATIN_1_TAGS.items()))
def test_a_list_member_above_latin_1_costs_the_element(vr, tag):
    """A member of a list is judged as the value is."""
    got, losses = _merged_alone(tag, ["A", FULLWIDTH_A])
    assert got is None
    assert [("DATA_LOSS",) + loss for loss in losses] == [_str_row(tag, vr)]


def _with_ob(*elements):
    """A `source` editor: each `(tag, bytes)` stated OB in the input file,
    so the store holds `bytes` for a tag the dictionary calls text."""
    def edit(ds):
        for tag, raw in elements:
            ds.add_new(tag, "OB", raw)
    return edit


def _no_edit(_inst, _item, _session):
    return None


_BODY_PART_ABOVE = ("W" + ANGSTROM).encode("utf-8")
_CONTENT_DATE_FULLWIDTH = "２０２００１０１" \
    .encode("utf-8")


@pytest.mark.parametrize("reopen", [False, True], ids=["live", "reopened"])
@pytest.mark.parametrize("tag, raw, vr", [
    ("0018,0015", _BODY_PART_ABOVE, "CS"),
    ("0008,0023", _CONTENT_DATE_FULLWIDTH, "DA")],
    ids=["body-part-examined", "content-date"])
def test_a_source_file_stating_ob_for_such_text_is_exported(tmp_path, tag, raw,
                                                            vr, reopen):
    """T5c (owner ruling Q7). Red before: the whole file failed."""
    g, e = (int(part, 16) for part in tag.split(","))
    result = _run(tmp_path / "out", _no_edit, reopen=reopen,
                  source=_with_ob(((g << 16) | e, raw)))
    assert result["instance"].attributes[tag] == raw
    assert result["written"] == 1, result
    assert _element(result, tag) is None
    assert result["rows"] == [_bytes_row(tag, vr)]


@pytest.mark.parametrize("reopen", [False, True], ids=["live", "reopened"])
def test_a_source_file_stating_ob_for_latin_1_text_is_written_as_before(
        tmp_path, reopen):
    """T5d (owner ruling Q7: the re-encoding stays). Under CS the UTF-8
    bytes of `WX` and U+00C5 are written re-encoded in ISO 8859-1; under
    LO they are written as held. No row either way."""
    raw = "WX\xc5".encode("utf-8")
    result = _run(tmp_path / "out", _no_edit, reopen=reopen,
                  source=_with_ob((0x00180015, raw), (0x00081090, raw)))
    assert result["written"] == 1, result
    assert _element(result, "0018,0015") == ("CS", b"WX\xc5 ")
    assert _element(result, "0008,1090") == ("LO", raw)
    assert result["rows"] == []


def test_a_study_uid_owner_above_latin_1_fails_the_file_in_our_words(
        tmp_path):
    """T9. The owner's stamp goes through `_merge_stamp`, which fails the
    file in its own words (#1009). Red before: `function takes exactly 5
    arguments (1 given)`."""
    def edit(inst, _item, session):
        (patient,) = session.store.patients
        patient.studies[0].study_instance_uid = "1.2." + ANGSTROM
        return inst.sop_instance_uid

    result = _run(tmp_path / "out", edit)
    uid = result["edit"]
    assert isinstance(result["written"], ExportError), result
    assert result["file"] is None
    assert result["rows"] == [(
        "ERROR", None,
        f"Export failed for instance {uid}: ValueError: the owner's value for "
        f"0020,000d cannot be written (ValueError: a str holding a character "
        f"above U+00FF is not text UI can hold); the file is not written")]


# -- The label (0028,0004) ---------------------------------------------------

SR_STORAGE = "1.2.840.10008.5.1.4.1.1.88.11"


def _sr_without_pixels(ds):
    """Make CT_small a pixel-less SR-shaped instance: no pixel element and
    nothing in group 0028, so the pixel-less arm writes it."""
    del ds.PixelData
    for elem in [elem for elem in ds if elem.tag.group == 0x0028]:
        del ds[elem.tag]
    ds.SOPClassUID = SR_STORAGE
    ds.file_meta.MediaStorageSOPClassUID = SR_STORAGE
    ds.Modality = "SR"


def test_a_pixel_less_label_above_latin_1_costs_its_element(tmp_path):
    """T6c. A label without pixels describes nothing; it is dropped with
    one row and the file written. Red before: no file
    (`test_a_fallback_no_file_can_hold_is_left_to_fail`)."""
    fullwidth = "ＲＧＢ"
    result = _run(tmp_path / "out", _through_set_attr("0028,0004", fullwidth),
                  source=_sr_without_pixels)
    assert result["written"] == 1, result
    assert _element(result, "0028,0004") is None
    assert result["rows"] == [_str_row("0028,0004", "CS")]


def test_a_pixel_less_label_of_bytes_that_do_not_decode_has_one_row(tmp_path):
    """T6c, the bytes half: one row, in this library's words. Before X6
    `add_new` dropped the label under CPython's sentence, which quotes a
    byte and its offset."""
    result = _run(tmp_path / "out", _through_set_attr("0028,0004", b"rg\xdf"),
                  source=_sr_without_pixels)
    assert result["written"] == 1, result
    assert _element(result, "0028,0004") is None
    assert result["rows"] == [_bytes_row("0028,0004", "CS")]


@pytest.mark.parametrize("value, reason", [
    ("ＲＧＢ",
     "ValueError: a str holding a character above U+00FF is not text CS "
     "can hold"),
    (b"rg\xdf", "ValueError: bytes that do not decode as UTF-8 to text CS "
                "can hold"),
    ("R" + ANGSTROM, "ValueError: a str holding a character above U+00FF is "
                     "not text CS can hold"),
    (("R" + ANGSTROM).encode("utf-8"),
     "ValueError: bytes that do not decode as UTF-8 to text CS can hold")],
    ids=["fullwidth", "undecodable-bytes", "angstrom", "utf-8-above"])
def test_a_label_over_pixels_the_file_cannot_encode_fails_the_file(
        tmp_path, value, reason):
    """T11. Over pixels the label is Type 1, so the instance is not
    exported, and the `ERROR` row says why in this library's words. No
    `DATA_LOSS` row for the label sits beside a file never written.

    Red before: `TypeError: function takes exactly 5 arguments (1 given)`
    for text, and for undecodable bytes a `DATA_LOSS` row and an `ERROR`
    row each quoting CPython's `'utf-8' codec can't decode byte 0xdf in
    position 2`.
    """
    session = _ingested(tmp_path, "SC_rgb.dcm")
    try:
        inst = _instance(session)
        uid = inst.sop_instance_uid
        inst.set_attr("0028,0004", value)
        with pytest.raises(ExportError):
            session.export(str(tmp_path / "out"), show_progress=False)
    finally:
        session.close()
    assert not [path for _root, _dirs, files in os.walk(tmp_path / "out")
                for path in files]
    assert _audit_rows(str(tmp_path / "s.db"), "ERROR", "WARNING",
                       "DATA_LOSS") == [(
        "ERROR", None,
        f"Export failed for instance {uid}: ValueError: the label for "
        f"0028,0004 cannot be written over pixels ({reason}); the file is "
        f"not written")]


ICON = "0088,0200"


def _with_icon(ds):
    icon = Dataset()
    icon.Rows = icon.Columns = 2
    icon.BitsAllocated = icon.BitsStored = 8
    icon.HighBit, icon.SamplesPerPixel, icon.PixelRepresentation = 7, 1, 0
    icon.PhotometricInterpretation = "MONOCHROME2"
    icon.add_new(0x7FE00010, "OB", bytes(range(4)))
    ds.IconImageSequence = Sequence([icon])


def _icon_label(value):
    def edit(inst, _item, _session):
        inst.sequences[ICON].items[0].set_attr("0028,0004", value)
    return edit


def _icon_row(reason):
    return ("DATA_LOSS", "STANDARD",
            f"Icon Image Sequence item at 0088,0200[0] "
            f"was not exported: its Photometric Interpretation "
            f"(0028,0004) could not be written ({reason}), and an icon item's "
            f"pixels without their label describe no image (PS3.3 "
            f"C.7.6.1.1.6).")


@pytest.mark.parametrize("value, reason", [
    ("ＲＧＢ", "ValueError: a str holding a character above "
                           "U+00FF is not text CS can hold"),
    (b"rg\xdf", "ValueError: bytes that do not decode as UTF-8 to text CS "
                "can hold")],
    ids=["fullwidth", "undecodable-bytes"])
def test_an_icon_that_loses_its_label_is_withheld(tmp_path, value, reason):
    """T6b (owner ruling Q6). Red before: the fullwidth label failed the
    whole file, and the undecodable bytes (#1078 case C) wrote the icon
    with its pixels and no label."""
    result = _run(tmp_path / "out", _icon_label(value), source=_with_icon)
    assert result["written"] == 1, result
    assert "IconImageSequence" not in result["ds"]
    assert result["rows"] == [_icon_row(reason)]


def test_an_icon_with_its_label_is_written_as_before(tmp_path):
    """The control: an icon whose label is written keeps its item."""
    result = _run(tmp_path / "out", _no_edit, source=_with_icon)
    assert result["written"] == 1, result
    (icon,) = result["ds"].IconImageSequence
    assert icon.PhotometricInterpretation == "MONOCHROME2"
    assert result["rows"] == []


# -- Q8: a private element recorded under one of the eight --------------------

PRIVATE_TAG = "0011,1001"


def _private_cs(ds):
    ds.add_new(0x00110010, "LO", "ACME")
    ds.add_new(0x00111001, "CS", "A")


def test_a_private_element_recorded_cs_loses_its_element_under_a_private_row(
        tmp_path):
    """T8 (owner ruling Q8: no re-VR). Red before: the recorded VR was
    kept (`_value_fits_vr` skips the repertoire) and the whole file
    failed."""
    result = _run(tmp_path / "out",
                  _through_set_attr(PRIVATE_TAG, "ＸＹ"),
                  source=_private_cs)
    assert result["instance"].attribute_vrs.get(PRIVATE_TAG) == "CS"
    assert result["written"] == 1, result
    assert _element(result, PRIVATE_TAG) is None
    assert result["rows"] == [
        ("DATA_LOSS", "PRIVATE",
         f"Tag {PRIVATE_TAG} not exported (data loss): ValueError: a str "
         f"holding a character above U+00FF is not text CS can hold")]
    assert result["grade"] == _REVIEW


def _configured(key):
    def edit(inst, _item, session):
        config = os.path.join(os.path.dirname(session.persistence_file),
                              "config.yaml")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write(
                "privacy_profile: basic\nremove_private_tags: false\n"
                f"phi_tags:\n  '{key}':\n    action: REPLACE\n"
                "    value: \"ＸＹ\"\n")
        session.load_config(config)
        session.anonymize(session.audit())
        return inst.attributes.get(PRIVATE_TAG)
    return edit


@pytest.mark.parametrize("reopen", [False, True], ids=["live", "reopened"])
@pytest.mark.parametrize("key", [PRIVATE_TAG, '0011,"ACME",01'],
                         ids=["plain-key", "creator-key"])
def test_a_configurations_private_value_the_file_cannot_encode(tmp_path, key,
                                                               reopen):
    """T8b. The configuration door: both loaders accept a private value
    on purpose (`_dictionary_vr_refuses` returns None for an odd group),
    and the whole file failed. `CONFIG_VERSION` stays 2.0 (owner ruling
    Q9)."""
    result = _run(tmp_path / "out", _configured(key), reopen=reopen,
                  source=_private_cs)
    assert result["edit"] == "ＸＹ"
    assert result["written"] == 1, result
    assert _element(result, PRIVATE_TAG) is None
    private = [row for row in result["rows"] if row[1] == "PRIVATE"]
    assert private == [
        ("DATA_LOSS", "PRIVATE",
         f"Tag {PRIVATE_TAG} not exported (data loss): ValueError: a str "
         f"holding a character above U+00FF is not text CS can hold")]
    assert not [row for row in result["rows"] if row[0] == "ERROR"]


# -- #1037, Q2: a SOP UID the file cannot encode -------------------------------

def _sop_refusal(name, tag):
    return (f"ValueError: {name} ({tag}) holds text that a UI cannot hold, "
            f"and the file meta repeats it; the file is not written")


def _assign(attribute, value):
    def edit(inst, _item, _session):
        uid = inst.sop_instance_uid
        setattr(inst, attribute, value)
        return uid
    return edit


def _set(tag, value):
    def edit(inst, _item, _session):
        inst.set_attr(tag, value)
        return inst.sop_instance_uid
    return edit


@pytest.mark.parametrize("edit, name, tag", [
    (_assign("sop_instance_uid", "1.2." + ANGSTROM), "SOP Instance UID",
     "0008,0018"),
    (_set("0008,0018", "1.2." + FULLWIDTH_A), "SOP Instance UID",
     "0008,0018"),
    (_set("0008,0018", b"1.2.\xdf"), "SOP Instance UID", "0008,0018"),
    (_assign("sop_class_uid", "1.2." + ANGSTROM), "SOP Class UID",
     "0008,0016"),
    (_set("0008,0016", "1.2." + FULLWIDTH_A), "SOP Class UID", "0008,0016")],
    ids=["instance-field-and-attribute", "instance-attribute",
         "instance-attribute-bytes", "class-field", "class-attribute"])
def test_a_sop_uid_the_file_cannot_encode_fails_the_file_in_our_words(
        tmp_path, edit, name, tag):
    """T10 (#1037, owner ruling Q2). The file meta repeats each SOP UID,
    so the element cannot be dropped alone: the instance is refused, by
    name, before its dataset is built.

    Red before: `TypeError: function takes exactly 5 arguments (1 given)`
    (#1037 put it on the parent's unpickle; it is pydicom's
    `tag_in_exception` failing to rebuild a `UnicodeEncodeError`, in the
    worker), or for undecodable bytes CPython's sentence quoting a byte.
    """
    result = _run(tmp_path / "out", edit)
    uid = result["instance"].sop_instance_uid
    assert isinstance(result["written"], ExportError), result
    assert result["file"] is None
    assert result["rows"] == [
        ("ERROR", None,
         f"Export failed for instance {uid}: {_sop_refusal(name, tag)}")]
    assert not [path for _root, _dirs, files in os.walk(tmp_path / "out")
                for path in files if path.endswith(".tmp")]


def test_a_uid_that_cannot_name_a_file_is_refused_for_that_first(tmp_path):
    """T10, the fifth case: a SOP Instance UID that `clean_filename`
    changes is #1019's refusal, which answers first."""
    result = _run(tmp_path / "out", _assign("sop_instance_uid", "1.2.€"))
    uid = result["instance"].sop_instance_uid
    assert isinstance(result["written"], ExportError), result
    ((action, _scope, detail),) = result["rows"]
    assert action == "ERROR"
    assert detail.startswith(
        f"Export failed for instance {uid}: FileNameRefused: SOP Instance UID "
        f"(0008,0018) cannot name a file: it holds a character other than"), \
        detail


# -- Q3: a file pydicom's writer refuses names its elements ------------------

def _writer_refused(names):
    return (f"ValueError: pydicom's writer refused {names}; the file is not "
            f"written")


def _two_items_deep(tag, value):
    """An edit writing `value` under `tag` in an item of (0008,1199)
    nested in `_run`'s item of (0008,1140): two items deep."""
    def edit(_inst, item, _session):
        from isocenter.entities import DicomItem

        inner = DicomItem()
        item.add_sequence_item("0008,1199", inner)
        inner.set_attr(tag, value)
    return edit


@pytest.mark.parametrize("depth, names", [
    (0, "0008,1090"), (1, "(0008,1140) > 0008,1090"),
    (2, "(0008,1140) > (0008,1199) > 0008,1090")],
    ids=["top-level", "in-an-item", "two-items-deep"])
def test_a_file_the_writer_refuses_names_the_element(tmp_path, depth, names):
    """T11 (owner ruling Q3). A list holding `None` under LO (#1203, not
    X6's to write) still fails the file inside `dcmwrite`; the row names
    the element, outermost first, and quotes no word of pydicom's. Two
    items deep is the case that tells outermost first from innermost
    first (review of X6, round 1): one item deep reads the same both ways.

    Red before: `AttributeError: With tag (0008,1090) got exception:
    'NoneType' object has no attribute 'encode'` (`With tag (0008,1140)
    got exception: ...` before it in an item).
    """
    value = ["A", None]
    edit = (_two_items_deep("0008,1090", value) if depth == 2 else
            _through_set_attr("0008,1090", value, nested=depth == 1))
    result = _run(tmp_path / "out", edit)
    uid = result["instance"].sop_instance_uid
    assert isinstance(result["written"], ExportError), result
    assert result["rows"] == [
        ("ERROR", None,
         f"Export failed for instance {uid}: {_writer_refused(names)}")]
    assert not [path for _root, _dirs, files
                in os.walk(tmp_path / "out" / "out") for path in files]


def test_every_element_the_writer_refuses_is_named_in_tag_order(tmp_path):
    """Two refused elements, one row naming both, in tag order."""
    def edit(inst, item, _session):
        inst.set_attr("6000,1500", ["A", None])
        item.set_attr("0008,1090", ["A", None])

    result = _run(tmp_path / "out", edit)
    uid = result["instance"].sop_instance_uid
    assert result["rows"] == [
        ("ERROR", None,
         f"Export failed for instance {uid}: "
         f"{_writer_refused('(0008,1140) > 0008,1090, 6000,1500')}")]


def test_a_file_meta_element_the_writer_refuses_is_named_so():
    """Unit: the file meta is walked too, and named as such."""
    from pydicom.dataset import FileMetaDataset

    from isocenter.io_handlers import _elements_the_writer_refuses

    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = "1.2." + FULLWIDTH_A
    ds.Manufacturer = "fine"
    assert _elements_the_writer_refuses(ds) == [
        "0002,0002 in the file meta"]


def test_a_failure_the_writer_names_nothing_for_is_raised_as_it_was(
        tmp_path, monkeypatch):
    """T12. A full disk: no element is refused when written alone, so the
    original error is raised, spelled as the row spells it, and no
    temporary file is left."""
    from isocenter.io_handlers import DicomExporter

    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")

    def full(self, filename, *_args, **_kwargs):
        with open(filename, "wb") as handle:
            handle.write(b"partial")
        raise OSError(28, "No space left on device", filename)

    monkeypatch.setattr(pydicom.dataset.FileDataset, "save_as", full)
    patient, _inst = _hand_built_patient()
    with pytest.raises(RuntimeError) as raised:
        DicomExporter.write_tree(patient, str(tmp_path / "out"),
                                 show_progress=False)
    assert str(raised.value) == ("Export incomplete. 1 failed. First error: "
                                 "OSError: No space left on device")
    assert not [path for _root, _dirs, files in os.walk(tmp_path / "out")
                for path in files]


def test_the_pydicom_internals_the_bunch_relies_on_are_as_measured():
    """T21, premises (pydicom 3.0.2, capped `<4.0`). Red here means a
    pydicom release moved one of them: re-measure the X6 gate and the
    backstop before trusting either.

    - CS is encoded in ISO 8859-1 under ISO_IR 192, and the writer's
      re-raise cannot rebuild a `UnicodeEncodeError` from one string.
    - `add_new` decodes `bytes` under CS as UTF-8.
    - `write_data_element` and `DicomBytesIO` exist.
    """
    from io import BytesIO

    from pydicom.filebase import DicomBytesIO
    from pydicom.filewriter import write_data_element

    ds = Dataset()
    ds.SpecificCharacterSet = "ISO_IR 192"
    ds.Modality = FULLWIDTH_A
    ds.file_meta = pydicom.dataset.FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    with pytest.raises(TypeError, match="takes exactly 5 arguments"):
        ds.save_as(BytesIO(), enforce_file_format=False)

    with pytest.raises(UnicodeDecodeError):
        Dataset().add_new(0x00080060, "CS", b"C\xdf")
    held = Dataset()
    held.add_new(0x00080060, "CS", "W\xc5".encode())
    assert held.Modality == "W\xc5"

    fp = DicomBytesIO()
    fp.is_little_endian, fp.is_implicit_VR = True, False
    write_data_element(fp, ds["SpecificCharacterSet"], ["iso_ir_192"])
    assert fp.getvalue()


# -- #1078, Q5: a row about an element in an item names its sequence ---------

def test_a_nested_row_names_its_sequence(tmp_path):
    """T6. Red before: `Tag 0008,0060 not exported ...`, which names no
    sequence, beside a file whose top-level Modality was written."""
    result = _run(tmp_path / "out",
                  _through_set_attr("0008,0060", FULLWIDTH_A, nested=True))
    assert result["written"] == 1, result
    assert result["rows"] == [_str_row("(0008,1140) > 0008,0060", "CS")]


def test_two_items_losing_one_tag_for_one_reason_are_one_row(tmp_path):
    """Owner ruling Q5: path only, no item index. The same loss at the top
    level is a row of its own."""
    from isocenter.entities import DicomItem

    def edit(inst, item, _session):
        second = DicomItem()
        inst.add_sequence_item("0008,1140", second)
        for holder in (item, second, inst):
            holder.set_attr("0008,0061", FULLWIDTH_A)

    result = _run(tmp_path / "out", edit)
    assert result["written"] == 1, result
    assert sorted(result["rows"]) == sorted([
        _str_row("(0008,1140) > 0008,0061", "CS"),
        _str_row("0008,0061", "CS")])


# -- #1079, Q10: a bytes-like label is read as the bytes it holds -------------

def _rgb_tree(*labels):
    """A hand-built patient with one RGB instance per label, under one
    series, for `write_tree()`. Each label is set as given."""
    import datetime

    import numpy as np

    from isocenter.builders import DicomBuilder

    builder = DicomBuilder.start_patient("PAT1079", "Doe^Jane")
    series = (builder.add_study("1.2.826.0.2.1079", datetime.date(2023, 1, 2))
              .add_series("1.2.826.0.3.1079", "OT", 1))
    for index, _label in enumerate(labels, start=1):
        instance = series.add_instance(f"1.2.826.0.1.1079.{index}",
                                       "1.2.840.10008.5.1.4.1.1.7", index)
        instance.set_attribute("0028,0002", 3)
        instance.set_pixel_data(np.full((8, 8, 3), (100, 123, 214), np.uint8))
        instance.end_instance()
    series.end_series().end_study()
    patient = builder.build()
    instances = patient.studies[0].series[0].instances
    for inst, label in zip(instances, labels):
        inst.set_attr("0028,0004", label)
    return patient, instances


def _written_tree(tmp_path, patient, caplog):
    """`write_tree()` of `patient`: `(error or None, {uid: label bytes as
    the file holds them}, the warnings logged)`."""
    import logging

    from isocenter.io_handlers import DicomExporter

    out = tmp_path / "tree"
    error = None
    with caplog.at_level(logging.WARNING):
        try:
            DicomExporter.write_tree(patient, str(out), show_progress=False)
        except RuntimeError as exc:
            error = str(exc)
    held = {}
    for path in sorted(out.rglob("*.dcm")):
        ds = pydicom.dcmread(str(path))
        held[str(ds.SOPInstanceUID)] = ds["PhotometricInterpretation"].value
    warned = [record.getMessage() for record in caplog.records
              if record.levelno >= logging.WARNING]
    return error, held, warned


@pytest.mark.parametrize("make", [bytearray, memoryview],
                         ids=["bytearray", "memoryview"])
@pytest.mark.parametrize("listed", [True, False], ids=["in-a-list", "bare"])
def test_a_bytes_like_label_is_written_as_its_bytes_are(
        tmp_path, caplog, make, listed):
    """T17, T18, T19. `write_tree()` writes a `bytearray` or `memoryview`
    label exactly as it writes the `bytes` it holds: the same label in the
    file, and the same warnings (none).

    Red before (9646b338): `[bytearray(b"YBR_FULL_422")]` was written
    under a WARNING quoting `"BYTEARRAY(B'YBR_"`, a label the file does
    not hold; a bare `bytearray` was refused as 12 values (`'89', '66',
    ...`); a `memoryview` was lost with its whole chunk on 3.12 (`cannot
    pickle memoryview objects`) and quoted as `'<MEMORY AT 0X...'` on
    3.14t.
    """
    raw = b"YBR_FULL_422"
    twin_patient, _ = _rgb_tree([raw] if listed else raw)
    twin = _written_tree(tmp_path / "twin", twin_patient, caplog)
    caplog.clear()
    patient, _ = _rgb_tree([make(raw)] if listed else make(raw))
    got = _written_tree(tmp_path / "got", patient, caplog)
    assert twin[0] is None and len(twin[1]) == 1, twin
    assert got == twin
    assert not any(word in message.upper() for message in got[2]
                   for word in ("BYTEARRAY", "MEMORY", "<"))


def _with_an_rgb_icon(ds):
    icon = Dataset()
    icon.Rows = icon.Columns = 2
    icon.BitsAllocated = icon.BitsStored = 8
    icon.HighBit, icon.SamplesPerPixel, icon.PixelRepresentation = 7, 3, 0
    icon.PlanarConfiguration = 0
    icon.PhotometricInterpretation = "RGB"
    icon.add_new(0x7FE00010, "OB", bytes(range(12)))
    ds.IconImageSequence = Sequence([icon])


def _written_icon(folder, label, caplog):
    """`write_tree()` of CT_small with a three-sample icon whose label in
    the graph is `label`: `(the icon's label as the file holds it, whether
    the icon kept its Pixel Data, the warnings logged)`."""
    import logging

    from isocenter.io_handlers import DicomExporter

    (folder / "in").mkdir(parents=True)
    given = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    _with_an_rgb_icon(given)
    given.save_as(str(folder / "in" / "a.dcm"))
    session = DicomSession(str(folder / "s.db"))
    try:
        assert session.ingest(str(folder / "in")).ingested == 1
        item = _instance(session).sequences[ICON].items[0]
        item.set_attr("0028,0004", label)
        with caplog.at_level(logging.WARNING):
            DicomExporter.write_tree(session.store.patients[0],
                                     str(folder / "tree"),
                                     show_progress=False)
        # So the session can close on a value the store holds.
        item.set_attr("0028,0004", "RGB")
    finally:
        session.close()
    (path,) = (folder / "tree").rglob("*.dcm")
    (icon,) = pydicom.dcmread(str(path)).IconImageSequence
    warned = [record.getMessage() for record in caplog.records
              if record.levelno >= logging.WARNING]
    return icon.PhotometricInterpretation, "PixelData" in icon, warned


@pytest.mark.parametrize("make", [bytearray, memoryview],
                         ids=["bytearray", "memoryview"])
def test_a_bytes_like_icon_label_is_not_folded(tmp_path, caplog, make):
    """T17 on an icon item (review of X6, round 1). Over three samples the
    icon fold writes a text `YBR_FULL_422` as `YBR_FULL`, but a `bytes`
    label is written as held (#612, owner ruling of 2026-10-11), and a
    `bytearray` or `memoryview` is the `bytes` it holds (#1079): the icon
    keeps `YBR_FULL_422` and its pixels, as its `bytes` twin does.

    This is the one reader of `_holds_bytes`: the top level converts the
    label with `_as_bytes` before it asks anything, so a top-level test
    cannot tell a `bytearray` read as `bytes` from one that is not.
    """
    raw = b"YBR_FULL_422"
    twin = _written_icon(tmp_path / "twin", raw, caplog)
    caplog.clear()
    got = _written_icon(tmp_path / "got", make(raw), caplog)
    assert twin[:2] == ("YBR_FULL_422", True), twin
    assert got == twin


@pytest.mark.parametrize("raw", [b"RGB", b"RGB ", b"YBR_FULL"],
                         ids=["odd", "padded", "even"])
def test_a_memoryview_does_not_cost_its_siblings_or_the_graph(
        tmp_path, caplog, raw):
    """T19, Q10. Two instances, one holding `[memoryview(...)]`: both files
    are written, on both interpreters, with the label the bytes hold, and
    the live graph still holds the `memoryview` at the revision it had.

    Red before (9646b338): on 3.12 the chunk failed at pickling and
    neither file was written (`1 failed`); on 3.14t an odd-length view
    failed its file (`unsupported operand type(s) for +=: 'memoryview'
    and 'str'`).
    """
    view = memoryview(raw)
    patient, (clean, held) = _rgb_tree("RGB", [view])
    revision = held._revision
    error, labels, warned = _written_tree(tmp_path, patient, caplog)
    assert error is None, error
    assert labels == {clean.sop_instance_uid: "RGB",
                      held.sop_instance_uid: raw.decode().strip()}, labels
    assert not any("MEMORY" in message.upper() for message in warned), warned
    assert held.attributes["0028,0004"] == [view]
    assert held.attributes["0028,0004"][0] is view
    assert held._revision == revision


def test_a_memoryview_in_an_item_is_written_as_its_bytes(tmp_path, caplog):
    """Q10 reaches every item of the instance: a `memoryview` under an
    item's binary element is written as its bytes, and the item in the
    graph still holds the view."""
    from isocenter.entities import DicomItem

    patient, (inst,) = _rgb_tree("RGB")
    item = DicomItem()
    inst.add_sequence_item("0008,1140", item)
    item.set_attr("0008,1150", "1.2.840.10008.5.1.4.1.1.7")
    view = memoryview(b"\x01\x02")
    item.set_attr("0009,0010", "ACME")
    item.attribute_vrs["0009,1001"] = "OB"
    item.set_attr("0009,1001", view)
    error, labels, _warned = _written_tree(tmp_path, patient, caplog)
    assert error is None and list(labels) == [inst.sop_instance_uid], error
    (path,) = (tmp_path / "tree").rglob("*.dcm")
    written = pydicom.dcmread(str(path))
    assert written[0x00081140][0][0x00091001].value == b"\x01\x02"
    assert item.attributes["0009,1001"] is view


def test_the_copy_keeps_the_instances_icon_pixels(tmp_path, caplog):
    """Q10's copy is the instance's own fields, not an audit clone: an
    ingested instance with an icon holding pixels, and a `memoryview` at
    the top level, is written with its icon and the icon's Pixel Data."""
    import logging

    from isocenter.io_handlers import DicomExporter

    folder = tmp_path / "src"
    (folder / "in").mkdir(parents=True)
    given = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    _with_icon(given)
    given.save_as(str(folder / "in" / "a.dcm"))
    session = DicomSession(str(folder / "s.db"))
    try:
        assert session.ingest(str(folder / "in")).ingested == 1
        inst = _instance(session)
        view = memoryview(b"\x01\x02")
        inst.set_attr("0009,0010", "ACME")
        inst.attribute_vrs["0009,1001"] = "OB"
        inst.set_attr("0009,1001", view)
        with caplog.at_level(logging.WARNING):
            DicomExporter.write_tree(session.store.patients[0],
                                     str(tmp_path / "tree"),
                                     show_progress=False)
        assert inst.attributes["0009,1001"] is view
        # So the session can close on values the store holds.
        del inst.attributes["0009,1001"]
    finally:
        session.close()
    (path,) = (tmp_path / "tree").rglob("*.dcm")
    written = pydicom.dcmread(str(path))
    assert written[0x00091001].value == b"\x01\x02"
    (icon,) = written.IconImageSequence
    assert icon.PixelData == bytes(range(4))


# -- T20: no row in this file's runs quotes an object or a traceback ----------

_NOT_OUR_WORDS = ("<", "object at", "0x", "MEMORY", "Traceback",
                  "got exception", "function takes exactly")


@pytest.fixture(autouse=True)
def _every_row_is_in_our_words(request, tmp_path, caplog):
    """T20. After each test, every `ERROR`, `WARNING` and `DATA_LOSS` row
    any store under `tmp_path` holds, and every WARNING or ERROR logged,
    is free of an object's
    `repr`, an address, a traceback and pydicom's writer words."""
    yield
    said = [record.getMessage() for record in caplog.records
            if record.levelno >= 30]
    for db in tmp_path.rglob("*.db"):
        try:
            with sqlite3.connect(str(db)) as conn:
                said += [details or "" for (details,) in conn.execute(
                    "SELECT details FROM audit_log WHERE action_type IN "
                    "('ERROR', 'WARNING', 'DATA_LOSS')")]
        except sqlite3.DatabaseError:
            continue
    # The test's own folder can hold `0x` (macOS temp names); a row that
    # names an output folder is not quoting a value.
    for root in {str(tmp_path), os.path.realpath(str(tmp_path))}:
        said = [text.replace(root, "{D}") for text in said]
    quoted = [text for text in said
              if any(word.lower() in text.lower() for word in _NOT_OUR_WORDS)]
    assert quoted == [], quoted
