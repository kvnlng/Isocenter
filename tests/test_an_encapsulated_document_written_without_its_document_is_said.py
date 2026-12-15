"""An Encapsulated Document instance written without its document is said
(#946).

Encapsulated Document (0042,0011) is Type 1 in the Encapsulated Document
module (PS3.3 C.24.2). Ingest holds a binary value up to 65534 bytes
(`BINARY_RETENTION_MAX_BYTES`), so a larger PDF is dropped there with a
STANDARD `DATA_LOSS` row, and the export then wrote the instance with no
document at all. Measured at e1d4b4a5: under KEEP and under `basic`
alike (a value-less REPLACE writes its dummy only over an element the
graph holds), the 100 KiB document was absent from the file, under PASS.

Owner ruling Q8 of 2026-12-15: one `WARNING` row per written instance of
an Encapsulated Document class whose graph holds no (0042,0011), from
`session.export()`. Retention of the document is #1252 and not built.
"""
import contextlib
import os
import sqlite3

import pydicom
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian

from isocenter import io_handlers
from isocenter.io_handlers import (ENCAPSULATED_DOCUMENT_CLASSES,
                                   DicomExporter, ExportError)
from isocenter.session import DicomSession as Session

from support.ct_small_files import write_ct

PDF = "1.2.840.10008.5.1.4.1.1.104.1"
ROOT = "1.2.826.0.1.3680043.10.946"
PASS_LINE = "| **Validation Status** | **PASS** |"
REVIEW_LINE = "| **Validation Status** | **REVIEW_REQUIRED** |"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _write_pdf(folder, size, sop_class=PDF, class_in_dataset=True):
    """An Encapsulated PDF whose document is `size` bytes, or none. A
    `size` of 0 is a zero-length element. With `class_in_dataset` False
    the class is stated only in the file meta's (0002,0002) (#998)."""
    os.makedirs(folder, exist_ok=True)
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = sop_class
    meta.MediaStorageSOPInstanceUID = f"{ROOT}.1.1.1"
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    if class_in_dataset:
        ds.SOPClassUID = sop_class
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.PatientID = "PAT-946"
    ds.PatientName = "Gee^G"
    ds.StudyInstanceUID = f"{ROOT}.1"
    ds.SeriesInstanceUID = f"{ROOT}.1.1"
    ds.Modality = "DOC"
    ds.MIMETypeOfEncapsulatedDocument = "application/pdf"
    if size == 0:
        ds.EncapsulatedDocument = b""
    elif size is not None:
        doc = b"%PDF-1.4\n" + b"x" * (size - 16) + b"\n%%EOF\n"
        if len(doc) % 2:
            doc += b"\n"
        ds.EncapsulatedDocument = doc
        ds.EncapsulatedDocumentLength = len(doc)
    ds.save_as(os.path.join(folder, "doc.dcm"), enforce_file_format=True)


def _config(tmp_path, text):
    path = tmp_path / "c.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _run(tmp_path, config_text):
    """Ingest, audit, anonymize, export, report. Returns (the written
    UID, the WARNING rows, the report text, the written dataset)."""
    out = tmp_path / "out"
    with Session(str(tmp_path / "s.db")) as session:
        session.load_config(_config(tmp_path, config_text))
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        summary = session.export(str(out), use_compression=False,
                                 show_progress=False)
        report = tmp_path / "r.md"
        session.generate_report(str(report))
        db = session.persistence_file
    # `closing`: sqlite3's own `with` commits and leaves the connection
    # open, which 3.14t reports as a ResourceWarning at a later gc.
    with contextlib.closing(sqlite3.connect(db)) as conn:
        warnings = conn.execute(
            "SELECT entity_uid, details FROM audit_log "
            "WHERE action_type='WARNING'").fetchall()
    [uid] = summary.written_uids
    [path] = [os.path.join(r, f) for r, _d, files in os.walk(out)
              for f in files if f.endswith(".dcm")]
    return uid, out, warnings, report.read_text(encoding="utf-8"), \
        pydicom.dcmread(path)


def _said(out, uid):
    return (f"DICOM export to {out} wrote instance {uid} without "
            f"Encapsulated Document (0042,0011), which is Type 1 for its SOP "
            f"Class (PS3.3 C.24.2): ingest did not hold the document, a rule "
            f"removed or emptied it, or the source carried none.")


def test_the_classes_are_the_five_encapsulated_documents():
    assert ENCAPSULATED_DOCUMENT_CLASSES == frozenset(
        f"1.2.840.10008.5.1.4.1.1.104.{n}" for n in range(1, 6))


def test_a_kept_document_over_64_kib_writes_a_warning_and_grades_review(
        tmp_path):
    """Red at e1d4b4a5: no row, PASS."""
    _write_pdf(str(tmp_path / "in"), 100 * 1024)
    uid, out, warnings, report, written = _run(
        tmp_path, "phi_tags:\n  '0042,0011': {action: KEEP}\n")
    assert "EncapsulatedDocument" not in written
    assert warnings == [(uid, _said(out, uid))]
    assert REVIEW_LINE in report


def test_basic_over_64_kib_writes_the_same_warning(tmp_path):
    """The issue assumed `basic` wrote its two-byte dummy here: it does not,
    because the graph holds no element to replace."""
    _write_pdf(str(tmp_path / "in"), 100 * 1024)
    uid, out, warnings, report, written = _run(tmp_path,
                                               "privacy_profile: basic\n")
    assert "EncapsulatedDocument" not in written
    assert warnings == [(uid, _said(out, uid))]
    assert REVIEW_LINE in report


def test_basic_under_64_kib_writes_the_dummy_and_no_row(tmp_path):
    """Guard: a document ingest held, replaced by the dummy."""
    _write_pdf(str(tmp_path / "in"), 1024)
    _uid, _out, warnings, report, written = _run(tmp_path,
                                                 "privacy_profile: basic\n")
    assert written.EncapsulatedDocument == b"\x00\x00"
    assert warnings == []
    assert PASS_LINE in report


def test_a_source_with_no_document_is_said(tmp_path):
    _write_pdf(str(tmp_path / "in"), None)
    uid, out, warnings, report, _written = _run(
        tmp_path, "phi_tags:\n  '0042,0011': {action: KEEP}\n")
    assert warnings == [(uid, _said(out, uid))]
    assert REVIEW_LINE in report


def test_a_rule_that_removes_the_document_is_said(tmp_path):
    _write_pdf(str(tmp_path / "in"), 1024)
    uid, out, warnings, _report, written = _run(
        tmp_path, "phi_tags:\n  '0042,0011': {action: REMOVE}\n")
    assert "EncapsulatedDocument" not in written
    assert warnings == [(uid, _said(out, uid))]


def test_a_rule_that_empties_the_document_is_said(tmp_path):
    """Review of X14 (owner ruling A): an `EMPTY` rule writes a zero-length
    element, which is no document."""
    _write_pdf(str(tmp_path / "in"), 1024)
    uid, out, warnings, report, written = _run(
        tmp_path, "phi_tags:\n  '0042,0011': {action: EMPTY}\n")
    assert not written.get("EncapsulatedDocument")
    assert warnings == [(uid, _said(out, uid))]
    assert REVIEW_LINE in report


def test_a_source_whose_document_is_zero_length_is_said(tmp_path):
    """Review of X14 (owner ruling A): a source's `b''` kept by KEEP."""
    _write_pdf(str(tmp_path / "in"), 0)
    uid, out, warnings, report, written = _run(
        tmp_path, "phi_tags:\n  '0042,0011': {action: KEEP}\n")
    assert not written.get("EncapsulatedDocument")
    assert warnings == [(uid, _said(out, uid))]
    assert REVIEW_LINE in report


def test_a_class_held_only_in_the_field_is_read(tmp_path):
    """With no (0008,0016) among the instance's attributes the file's class
    is written from `instance.sop_class_uid` (#998), and the row reads the
    same field. Ingest records the class as an attribute whatever the
    file held, so the attribute is taken away through the entity (the
    revision moves) before the export."""
    _write_pdf(str(tmp_path / "in"), None, class_in_dataset=False)
    out = tmp_path / "out"
    with Session(str(tmp_path / "s.db")) as session:
        session.load_config(_config(
            tmp_path, "phi_tags:\n  '0042,0011': {action: KEEP}\n"))
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        [instance] = [i for p in session.store.patients
                      for st in p.studies for se in st.series
                      for i in se.instances]
        assert instance.sop_class_uid == PDF
        del instance.attributes["0008,0016"]
        instance.mark_modified()
        summary = session.export(str(out), use_compression=False,
                                 show_progress=False)
        db = session.persistence_file
    with contextlib.closing(sqlite3.connect(db)) as conn:
        warnings = conn.execute(
            "SELECT entity_uid, details FROM audit_log "
            "WHERE action_type='WARNING'").fetchall()
    [uid] = summary.written_uids
    [path] = [os.path.join(r, f) for r, _d, files in os.walk(out)
              for f in files if f.endswith(".dcm")]
    # The file meta's class is written from the field; the dataset then
    # holds no (0008,0016), as the instance holds none.
    assert pydicom.dcmread(path).file_meta.MediaStorageSOPClassUID == PDF
    assert warnings == [(uid, _said(out, uid))]


def test_an_instance_whose_write_fails_has_its_error_row_and_no_warning(
        tmp_path):
    """Only a written instance is said to be written: a document-less PDF
    whose write fails draws its `ERROR` row and not this `WARNING`. The
    write fails because a directory already stands where its file goes."""
    _write_pdf(str(tmp_path / "in"), None)
    out = tmp_path / "out"
    with Session(str(tmp_path / "s.db")) as session:
        session.load_config(_config(
            tmp_path, "phi_tags:\n  '0042,0011': {action: KEEP}\n"))
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        [patient] = session.store.patients
        [study] = patient.studies
        [series] = study.series
        [instance] = series.instances
        uid = instance.sop_instance_uid
        path, refusal = io_handlers.export_output_path(
            os.path.join(str(out), *io_handlers.export_folder_names(
                patient, study, series)), instance)
        assert refusal is None or refusal == ""
        os.makedirs(path)
        with pytest.raises(ExportError):
            session.export(str(out), use_compression=False,
                           show_progress=False)
        db = session.persistence_file
    with contextlib.closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "WHERE action_type IN ('WARNING', 'ERROR')").fetchall()
    assert [(a, u) for a, u, _d in rows if a == "ERROR"] == [("ERROR", uid)]
    assert not [d for _a, _u, d in rows if "wrote instance" in d]


def test_another_sop_class_without_the_element_is_not_said(tmp_path):
    """Guard: a CT holds no (0042,0011) and is no Encapsulated Document."""
    write_ct(tmp_path / "in" / "ct.dcm", "PAT-946", "946")
    _uid, _out, warnings, report, _written = _run(
        tmp_path, "phi_tags:\n  '0042,0011': {action: KEEP}\n")
    assert warnings == []
    assert PASS_LINE in report


def test_write_tree_writes_no_row(tmp_path):
    """Guard: the serializer applies no gate, and this is one."""
    _write_pdf(str(tmp_path / "in"), 100 * 1024)
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "in"))
        for patient in session.store.patients:
            DicomExporter.write_tree(patient, str(tmp_path / "out"),
                                     show_progress=False,
                                     store_backend=session.store_backend)
        session.store_backend.flush_audit_queue()
        with contextlib.closing(
                sqlite3.connect(session.persistence_file)) as conn:
            warnings = conn.execute(
                "SELECT details FROM audit_log "
                "WHERE action_type='WARNING'").fetchall()
    assert not [w for w in warnings if "0042,0011" in w[0]]
