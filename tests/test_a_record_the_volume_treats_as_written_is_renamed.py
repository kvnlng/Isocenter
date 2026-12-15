"""A WFDB record is never written over a record this export wrote (#1036).

Two subjects whose folder names differ only in a way the volume folds
(Patient IDs `ecg` and `ECG` on a case-insensitive volume, with the same
study and series folder names and no `anonymize()`) built two record paths
the volume resolves to one file. `used_names` is keyed by the exact
`out_dir` text, so it saw no collision, and the second record's `.hea`,
`.dat` and `annotations.json` replaced the first's. Measured on main at
52f74724 (the X12 probe, case D): one `.hea` on disk under the first
subject's name, its record line `ECG_1_1` (the second subject's), two
paths returned for one file, no row, grade PASS.

The fix asks the volume before the write, through the one seam #1020's
DICOM check asks (`session._delivered_file_identity`; owner ruling Q4):
a candidate name whose `.hea` the volume says is one this export already
wrote is passed over for the next suffix. Keying by `casefold()` or NFC
would rename on a case-sensitive volume, where nothing collides, and
still miss a fold rule it did not copy. One count-only WARNING row per
export says it happened, and the run grades REVIEW_REQUIRED (ruling Q3):
the renamed record sits in the other subject's folder.

The seams here never patch `os.stat`, and the folding seam compares the
casefold of the path relative to the export root with each file that
exists, so it folds on a case-sensitive volume (the Linux runners) too.
"""
import os
import sqlite3

import pydicom
import pytest

from isocenter import Session
from isocenter import session as session_module

STUDY_DATE = "20200101"
SUBJECTS = [
    # (Patient ID, Study Instance UID, Series Instance UID): the folder
    # names `export_folder_names` builds from these are equal but for the
    # subject's letter case.
    ("ecg", "1.2.826.1.1.12345", "1.2.826.1.2.67890"),
    ("ECG", "1.2.826.2.1.12345", "1.2.826.2.2.67890"),
]


def _dataset(patient_id, study_uid, series_uid):
    from scripts.generate_waveform_test_data import build_ecg_dataset
    ds = build_ecg_dataset(num_samples=64, patient_id=patient_id,
                           channels=[("2:2", "Lead II")])
    ds.WaveformSequence[0].ChannelDefinitionSequence[0] \
        .ChannelSourceSequence[0].CodingSchemeDesignator = "MDC"
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.StudyDate = STUDY_DATE
    return ds


def _session(tmp_path, subjects=SUBJECTS):
    source = tmp_path / "src"
    source.mkdir()
    for index, subject in enumerate(subjects):
        pydicom.dcmwrite(str(source / f"x{index}.dcm"), _dataset(*subject),
                         enforce_file_format=True)
    session = Session(str(tmp_path / "s.db"))
    session.ingest(str(source))
    return session


def _folding_seam(root):
    """A volume that folds letter case, whatever the real one does: the
    asked path is the file whose path relative to `root` has the same
    casefold, when one exists."""
    root = str(root)

    def identity(path):
        asked = os.path.relpath(path, root).casefold()
        for directory, _dirs, files in os.walk(root):
            for name in files:
                held = os.path.relpath(os.path.join(directory, name), root)
                if held.casefold() == asked:
                    return ("fold", asked)
        return None
    return identity


def _exact_seam(path):
    """A volume that folds nothing: a path is its own identity."""
    return ("exact", path) if os.path.exists(path) else None


def _record_name(hea):
    return os.path.splitext(os.path.basename(hea))[0]


def _assert_both_records_kept(records):
    assert len(records) == 2, records
    assert len(set(records)) == 2, records
    assert sorted(_record_name(p) for p in records) == ["ECG_1_1_2",
                                                        "ecg_1_1"]
    for hea in records:
        assert os.path.exists(hea), hea
        with open(hea, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        record_line = lines[0].split()
        # The record line names its own file, not the other subject's.
        assert record_line[0] == _record_name(hea), (hea, lines[0])
        n_signals, n_samples = int(record_line[1]), int(record_line[3])
        signal = lines[1].split()
        assert signal[0] == f"{_record_name(hea)}.dat", lines[1]
        dat = os.path.join(os.path.dirname(hea), signal[0])
        # Format 16: two bytes per sample per signal.
        assert os.path.getsize(dat) == 2 * n_signals * n_samples, dat


def _warning_rows(session):
    session.store_backend.flush_audit_queue()
    with sqlite3.connect(session.store_backend.db_path) as conn:
        return conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "WHERE action_type IN ('WARNING', 'ERROR', 'DATA_LOSS') "
            "ORDER BY id").fetchall()


def _grade(session, tmp_path):
    report = tmp_path / "report.md"
    session.generate_report(str(report))
    return [line for line in report.read_text().splitlines()
            if "Validation Status" in line]


def test_a_folding_volume_keeps_both_records(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setattr(session_module, "_delivered_file_identity",
                        _folding_seam(out))
    with _session(tmp_path) as session:
        records = session.export(str(out), format="wfdb")
    # Measured at 52f74724: two returned paths, one `.hea` on disk, its
    # record line `ECG_1_1`.
    _assert_both_records_kept(records)


def test_a_case_sensitive_volume_renames_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(session_module, "_delivered_file_identity",
                        _exact_seam)
    with _session(tmp_path) as session:
        records = session.export(str(tmp_path / "out"), format="wfdb")
        rows = _warning_rows(session)
    assert sorted(_record_name(p) for p in records) == ["ECG_1_1", "ecg_1_1"]
    assert rows == []


def test_an_unknown_identity_changes_nothing(tmp_path, monkeypatch):
    # `(st_ino == 0)` or an `OSError`: the volume cannot be asked, which is
    # no evidence that two names are one file.
    monkeypatch.setattr(session_module, "_delivered_file_identity",
                        lambda path: None)
    with _session(tmp_path) as session:
        records = session.export(str(tmp_path / "out"), format="wfdb")
        rows = _warning_rows(session)
    assert sorted(_record_name(p) for p in records) == ["ECG_1_1", "ecg_1_1"]
    assert rows == []


def test_a_stale_record_from_an_earlier_export_is_overwritten(tmp_path):
    """The set of files written is per export, not per folder: a record an
    earlier export left is overwritten under its own name, as before."""
    out = tmp_path / "out"
    with _session(tmp_path, SUBJECTS[:1]) as session:
        first = session.export(str(out), format="wfdb")
        second = session.export(str(out), format="wfdb")
        rows = _warning_rows(session)
    assert first == second
    assert [_record_name(p) for p in second] == ["ecg_1_1"]
    assert sorted(p.name for p in out.rglob("*.hea")) == ["ecg_1_1.hea"]
    assert rows == []


def test_the_rename_row_holds_counts_only(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setattr(session_module, "_delivered_file_identity",
                        _folding_seam(out))
    with _session(tmp_path) as session:
        session.export(str(out), format="wfdb")
        rows = _warning_rows(session)
        grade = _grade(session, tmp_path)
    # Measured at 52f74724: no row, grade PASS.
    assert len(rows) == 1, rows
    action, entity_uid, details = rows[0]
    assert action == "WARNING"
    assert "1 record" in details, details
    for text in (entity_uid, details):
        assert "ecg" not in text.casefold(), text
        assert "Subject_" not in text, text
        assert "/" not in text and os.sep not in text, text
    assert grade == ["| **Validation Status** | **REVIEW_REQUIRED** |"]


def _volume_folds_case(directory):
    probe = directory / "a"
    probe.mkdir()
    try:
        return os.path.exists(directory / "A")
    finally:
        probe.rmdir()


def test_a_real_folding_volume_keeps_both_records(tmp_path):
    if not _volume_folds_case(tmp_path):
        pytest.skip("this volume does not fold letter case")
    with _session(tmp_path) as session:
        records = session.export(str(tmp_path / "out"), format="wfdb")
    _assert_both_records_kept(records)


THREE_SUBJECTS = SUBJECTS + [
    ("Ecg", "1.2.826.3.1.12345", "1.2.826.3.2.67890"),
]


def test_three_folded_subjects_are_two_renames_in_one_row(
        tmp_path, monkeypatch):
    """Two records renamed in one export: each takes the next suffix the
    volume has not taken, and the one row counts both (ruling Q3)."""
    out = tmp_path / "out"
    monkeypatch.setattr(session_module, "_delivered_file_identity",
                        _folding_seam(out))
    with _session(tmp_path, THREE_SUBJECTS) as session:
        records = session.export(str(out), format="wfdb")
        rows = _warning_rows(session)
    names = sorted(_record_name(p) for p in records)
    assert names == sorted(["ecg_1_1", "ECG_1_1_2", "Ecg_1_1_3"]), names
    assert len(set(records)) == 3, records
    for hea in records:
        assert os.path.exists(hea), hea
    assert len(rows) == 1, rows
    action, entity_uid, details = rows[0]
    assert action == "WARNING"
    assert "2 records were written under another name" in details, details
    assert "their paths" in details, details
    for text in (entity_uid, details):
        assert "ecg" not in text.casefold(), text
        assert "/" not in text and os.sep not in text, text
