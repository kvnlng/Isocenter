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
"""
import glob
import os
import re
import shutil
import sqlite3

import pytest
from pydicom.data import get_testdata_file

from isocenter.io_handlers import ExportError, _export_failure_reason
from isocenter.session import DicomSession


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
