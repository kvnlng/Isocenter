"""A file's rows are written only once nothing but its link is left (#997, #995).

`DicomImporter.import_files` reads a file's header facts in the worker and
writes their rows in the parent: HighBit other than BitsStored - 1, a
lossy stream, bytes beyond the frames, frames beyond the declared count and
the rest, then the linkage rows (a generated Study or Series UID, a file
linked under an ID-less patient). Until 1.1 each row was written as the
fact was read, before the file was linked into the graph. A file refused
at its link (`Linkage Failed`) then left those rows in the trail, keyed by
a UID the store does not hold (#997). The comment above them said "a file
not linked gets no row".

The linkage rows had the opposite fault (#995): they were written after
the link, so a raise while writing them reported a held, saved and
exported file as refused. And a `Series` that could not be built came
after the patient and the study were attached, so the refused file left an
empty patient and study that the end-of-ingest save stored.

Now every object and every row a file owes is built first, the rows are
queued, and only then is the graph changed (owner ruling of 2026-11-25
on #997). A file refused anywhere before its link leaves no row of its own
but its `ERROR`, and nothing in the graph.

No natural input reaches the link's failure: each test injects it, as
`tests/test_ingest_failure_audit.py` does (`io_handlers.Patient` made to
raise). The worker runs in-process, so the patches reach it.

Names `isocenter.io_handlers` and `isocenter.session`.
"""
import os
import sqlite3

import pydicom
import pytest
from pydicom.data import get_testdata_file

from isocenter import io_handlers
from isocenter.session import DicomSession

from support.ct_small_files import row_counts, write_ct
from support.decode_doors import EXPLICIT_LE, dataset

EXPLICIT_BE = "1.2.840.10008.1.2.2"


def _in_process(monkeypatch):
    monkeypatch.setattr(io_handlers, "run_parallel",
                        lambda fn, items, *args, **kwargs: [fn(x) for x in items])


def _raising(exc_type):
    def raise_it(*_args, **_kwargs):
        raise exc_type("injected")
    return raise_it


def _ct(folder, name="a.dcm", patient_id="P-997", suffix=997, edit=None):
    path = write_ct(os.path.join(str(folder), name), patient_id, suffix)
    if edit is not None:
        ds = pydicom.dcmread(path)
        edit(ds)
        ds.save_as(path)
    return path


def _high_bit_11(ds):
    """HighBit 11 under CT_small's BitsStored 16: one WARNING row."""
    ds.HighBit = 11


def _rows(db):
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "ORDER BY id").fetchall()


def _ingest(tmp_path, src):
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        summary = session.ingest(str(src))
        instances = [i for p in session.store.patients for st in p.studies
                     for se in st.series for i in se.instances]
        graph = (len(session.store.patients),
                 sum(len(p.studies) for p in session.store.patients),
                 sum(len(st.series) for p in session.store.patients
                     for st in p.studies),
                 len(instances))
    return summary, graph, db


# ---------------------------------------------------------------------------
# T4a, T4b: the HighBit row of a file refused at its link, and linked
# ---------------------------------------------------------------------------

def test_a_file_refused_at_its_link_leaves_no_high_bit_row(tmp_path, monkeypatch):
    """T4a. Red before 1.1: the WARNING row stayed beside the ERROR row."""
    _in_process(monkeypatch)
    path = _ct(tmp_path / "in", edit=_high_bit_11)
    monkeypatch.setattr(io_handlers, "Patient", _raising(KeyError))

    summary, graph, db = _ingest(tmp_path, tmp_path / "in")

    assert summary.ingested == 0
    assert summary.failures == [(path, "Linkage Failed: KeyError: 'injected'")]
    assert graph == (0, 0, 0, 0)
    assert [(a, e) for a, e, _d in _rows(db)] == [("ERROR", path)]


def test_the_same_file_linked_keeps_its_high_bit_row_once(tmp_path, monkeypatch):
    """T4b, the control: the row is owed, and written once, keyed by UID."""
    _in_process(monkeypatch)
    _ct(tmp_path / "in", edit=_high_bit_11)

    summary, graph, db = _ingest(tmp_path, tmp_path / "in")

    assert summary.ingested == 1 and summary.failures == []
    assert graph == (1, 1, 1, 1)
    uid = pydicom.dcmread(os.path.join(str(tmp_path / "in"), "a.dcm")).SOPInstanceUID
    rows = _rows(db)
    assert [(a, e) for a, e, _d in rows] == [("WARNING", uid)]
    assert "HighBit" in rows[0][2]


# ---------------------------------------------------------------------------
# T4c: every owed-row site a real file reaches, refused at its link
# ---------------------------------------------------------------------------

def _native(**kwargs):
    return lambda: dataset(EXPLICIT_LE, **kwargs)


def _jpeg_baseline_with_no_lossy_claim():
    ds = pydicom.dcmread(get_testdata_file("SC_rgb_jpeg_dcmtk.dcm"), force=True)
    if "LossyImageCompression" in ds:
        del ds.LossyImageCompression
    return ds


def _big_endian_curve_of_ragged_length():
    """A curve whose 6 bytes are not whole 8-byte values, read big-endian.

    Kept as read, with a WARNING row (`_record_byte_order`, #657).
    """
    ds = dataset(EXPLICIT_BE, rows=2, cols=2, bits_allocated=8,
                 native=bytes(4))
    ds.add_new(0x50000103, "US", 3)
    ds.add_new(0x50003000, "OW", b"\x3f\xe0\x00\x00\x00\x00")
    return ds


SITES = {
    # HighBit 6 under BitsStored 8 (`_record_high_bit`).
    "high_bit": (_native(rows=4, cols=4, bits_allocated=8, high_bit=6,
                         native=bytes(16)), "WARNING"),
    # 22 bytes for a 16-byte frame (#1090, `native_trailing`).
    "trailing": (_native(rows=4, cols=4, bits_allocated=8,
                         native=bytes(range(22))), "DATA_LOSS"),
    # 3 whole frames where 2 are declared (#1094, `offset_table_excess`).
    "excess": (_native(rows=2, cols=2, bits_allocated=8, frames=2,
                       native=bytes(range(12))), "DATA_LOSS"),
    # A JPEG baseline stream with no LossyImageCompression (`_record_lossy`).
    "lossy": (_jpeg_baseline_with_no_lossy_claim, "WARNING"),
    # A big-endian value not converted (`_record_byte_order`).
    "big_endian": (_big_endian_curve_of_ragged_length, "WARNING"),
}


@pytest.mark.parametrize("site", sorted(SITES))
def test_no_owed_row_survives_a_refused_link(tmp_path, monkeypatch, site):
    """T4c. Each site's file is linked once (the row is owed) and refused
    once (no row but the ERROR). Red before 1.1 on the refused half."""
    _in_process(monkeypatch)
    build, action = SITES[site]
    for half in ("linked", "refused"):
        src = tmp_path / half / "in"
        os.makedirs(src)
        path = os.path.join(str(src), "one.dcm")
        ds = build()
        pydicom.dcmwrite(
            path, ds, enforce_file_format=False, implicit_vr=False,
            little_endian=ds.file_meta.TransferSyntaxUID != EXPLICIT_BE,
            force_encoding=True)
        with monkeypatch.context() as patch:
            if half == "refused":
                patch.setattr(io_handlers, "Patient", _raising(KeyError))
            summary, _graph, db = _ingest(tmp_path / half, src)
        actions = [a for a, _e, _d in _rows(db)]
        if half == "linked":
            assert summary.ingested == 1, summary.failures
            assert action in actions, (site, actions)
        else:
            assert summary.ingested == 0
            assert actions == ["ERROR"], (site, _rows(db))


# ---------------------------------------------------------------------------
# T4d: a raise while queuing a linkage row refuses the file whole (#995)
# ---------------------------------------------------------------------------

def test_a_raise_queuing_a_linkage_row_refuses_the_file_and_holds_nothing(
        tmp_path, monkeypatch):
    """T4d. A file with no Study Instance UID owes one linkage row (a UID
    generated for it). Its write raises.

    Red before 1.1: the row was written after the link, so the file was
    both counted ingested and reported failed, and the store saved it.
    """
    _in_process(monkeypatch)
    path = _ct(tmp_path / "in", edit=lambda ds: delattr(ds, "StudyInstanceUID"))
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        real = session.store_backend.log_audit

        def log_audit(*args, **kwargs):
            if "absent from the source" in kwargs.get("details", ""):
                raise KeyError("injected")
            return real(*args, **kwargs)

        monkeypatch.setattr(session.store_backend, "log_audit", log_audit)
        summary = session.ingest(str(tmp_path / "in"))
        held = [i for p in session.store.patients for st in p.studies
                for se in st.series for i in se.instances]
        assert summary.ingested == 0
        assert summary.failures == [(path, "Linkage Failed: KeyError: 'injected'")]
        assert held == []
        assert session.store.patients == []
    assert row_counts(db) == (0, 0, 0, 0)
    with DicomSession(persistence_file=db) as reopened:
        assert reopened.store.patients == []


# ---------------------------------------------------------------------------
# T4e: an object that cannot be built leaves nothing in the graph (#995)
# ---------------------------------------------------------------------------

def _no_patient_id(ds):
    del ds.PatientID


@pytest.mark.parametrize("cls, edit", [
    ("Series", None),
    ("Study", None),
    ("Series", _no_patient_id),
], ids=["series", "study", "series-id-less"])
def test_an_object_that_cannot_be_built_leaves_nothing_held(
        tmp_path, monkeypatch, cls, edit):
    """T4e. Red before 1.1 for `Series`: a new patient and study were
    attached before it was built, and the save stored them."""
    _in_process(monkeypatch)
    path = _ct(tmp_path / "in", edit=edit)
    monkeypatch.setattr(io_handlers, cls, _raising(KeyError))

    summary, graph, db = _ingest(tmp_path, tmp_path / "in")

    assert summary.ingested == 0
    assert summary.failures == [(path, "Linkage Failed: KeyError: 'injected'")]
    assert graph == (0, 0, 0, 0)
    assert row_counts(db) == (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# T4f: the rows are queued before the graph is changed
# ---------------------------------------------------------------------------

def test_the_rows_are_queued_before_the_link(tmp_path, monkeypatch):
    """T4f. When the link is entered, the file's HighBit row is already
    queued. Red if the rows are queued after `_apply_patient_link`."""
    _in_process(monkeypatch)
    _ct(tmp_path / "in", edit=_high_bit_11)
    seen = []
    queued = []

    def interrupted(*_args, **_kwargs):
        seen.append(list(queued))
        raise KeyboardInterrupt

    monkeypatch.setattr(io_handlers, "_apply_patient_link", interrupted)
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        real = session.store_backend.log_audit

        def log_audit(*args, **kwargs):
            queued.append(kwargs.get("action_type"))
            return real(*args, **kwargs)

        monkeypatch.setattr(session.store_backend, "log_audit", log_audit)
        with pytest.raises(KeyboardInterrupt):
            session.ingest(str(tmp_path / "in"))
    assert seen == [["WARNING"]]


# ---------------------------------------------------------------------------
# T4g: a refused file's rows do not ride on the next linked file
# ---------------------------------------------------------------------------

def test_a_refused_files_rows_do_not_ride_on_the_next_linked_file(
        tmp_path, monkeypatch):
    """T4g. File a is refused at its link and file b, read after it, is
    linked; each has a HighBit row owed. Only b's row is written, keyed by
    b's UID. Red if the owed rows are not reset per file: a's row then
    stays in the buffer and b's flush writes it, keyed by a UID the store
    does not hold (#997). The tests above each ingest one file, so they
    cannot see this."""
    _in_process(monkeypatch)
    a = _ct(tmp_path / "in", name="a.dcm", patient_id="P-REF", suffix=1,
            edit=_high_bit_11)
    b = _ct(tmp_path / "in", name="b.dcm", patient_id="P-OK", suffix=2,
            edit=_high_bit_11)
    real = io_handlers.Patient

    def patient(patient_id, *args, **kwargs):
        if patient_id == "P-REF":
            raise KeyError("injected")
        return real(patient_id, *args, **kwargs)

    monkeypatch.setattr(io_handlers, "Patient", patient)

    summary, graph, db = _ingest(tmp_path, tmp_path / "in")

    assert summary.ingested == 1
    assert summary.failures == [(a, "Linkage Failed: KeyError: 'injected'")]
    assert graph == (1, 1, 1, 1)
    b_uid = pydicom.dcmread(b).SOPInstanceUID
    assert [(x, e) for x, e, _d in _rows(db)] == [("ERROR", a),
                                                  ("WARNING", b_uid)]
