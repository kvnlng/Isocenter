"""`ExportSummary.withheld` names each instance the export withheld (#572).

Three gates withhold an instance from a DICOM export on purpose: the
pre-export scan (`check_burned_in=True`), the `burned_in_text` policy (the
record verdict of a plain `export()`, or the read of
`export(check_burned_in=True)`), and the `redact()` skip (#668). Before
1.1 each wrote a `WARNING` row and a clause of the `EXPORT` row, and the
summary `export()` returned held only `written_uids` and `failures`: a
caller had to read the audit log to learn which instances were held back.

`withheld` holds their SOP Instance UIDs in plan order (the store's walk,
which is the output tree's order), across all three gates, disjoint from
`written_uids` and `failures`. Owner rulings Q1/Q2 of 2026-12-15: a list
of UIDs, tier 1 since 1.1.

The policy tests use the redact tests' image writer and OCR stand-in, so
threads only.
"""
import pydicom
import pytest

from isocenter import io_handlers, pixel_analysis
from isocenter.io_handlers import ExportSummary
from isocenter.session import DicomSession as Session

from test_redact_blanks_burned_in_text import (
    INK_BOX, FakeTesseract, _config, write_image)
from test_withheld_instances_are_audited import (
    _two_patients_one_identified, _write_ct)

#: A zone over every series, so the `redact()` skip withholds (#668).
ZONE_RULE = {"serial_number": "*", "redaction_zones": [[0, 8, 0, 8]]}
UID_ROOT = "1.2.826.0.1.3680043.10.572"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


@pytest.fixture
def ocr(monkeypatch):
    fake = FakeTesseract()
    monkeypatch.setattr(pixel_analysis, "HAS_OCR", True)
    monkeypatch.setattr(pixel_analysis, "pytesseract", fake)
    return fake


def _store_order(session):
    """(patient, instance) in the store's walk, which is plan order."""
    return [(p, i) for p in session.store.patients for st in p.studies
            for se in st.series for i in se.instances]


def _images(tmp_path, count):
    """`count` inked 8-bit images, one patient, study and series each."""
    src = tmp_path / "in"
    src.mkdir()
    for n in range(count):
        path = src / f"i{n}.dcm"
        write_image(path, sop_uid=f"{UID_ROOT}.{n}.1.1",
                    ink=[(0, *INK_BOX)], patient_id=f"PID-572-{n}",
                    series_uid=f"{UID_ROOT}.{n}.1")
        # The writer shares one study across its images; one per patient
        # here, so no study links two patients.
        ds = pydicom.dcmread(str(path))
        ds.StudyInstanceUID = f"{UID_ROOT}.{n}"
        ds.save_as(str(path), enforce_file_format=True)
    return str(src)


def _skip(instance):
    """Mark `instance` as `redact()` marks one it could not redact."""
    instance.attributes[io_handlers.REDACTION_NOT_DONE_ATTR] = "never ran"


def _export(session, out, **kwargs):
    return session.export(str(out), use_compression=False,
                          show_progress=False, **kwargs)


def test_the_summary_lists_an_instance_the_pre_export_scan_withheld(tmp_path):
    """Red before: `AttributeError`, the summary had no `withheld`."""
    session, withheld, kept, _value = _two_patients_one_identified(
        tmp_path, "patient")
    try:
        summary = _export(session, tmp_path / "out", check_burned_in=True)
    finally:
        session.close()
    assert summary.withheld == [withheld]
    assert summary.written_uids == [kept]
    assert summary.failures == []


def test_an_export_that_withheld_everything_lists_every_instance(tmp_path):
    """The all-withheld return is a summary that names them, not a bare
    `ExportSummary()`, and nothing raises."""
    src = tmp_path / "src"
    first = _write_ct(str(src), "PAT-572", "21", "Alpha^Test")
    second = _write_ct(str(src), "PAT-572", "22", "Alpha^Test")
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(src))
        planned = [i.sop_instance_uid for _p, i in _store_order(session)]
        summary = _export(session, tmp_path / "out", check_burned_in=True)
    assert sorted(planned) == sorted([first, second])
    assert summary.withheld == planned
    assert summary.written == 0
    assert summary.failures == []


def test_the_burned_in_text_policy_withholds_into_the_summary(tmp_path):
    """A plain `export()` under `withhold`, never `redact()`ed: the record
    verdict withholds every image (no OCR runs at plan time)."""
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(_images(tmp_path, 1))
        session.load_config(_config(tmp_path, "withhold"))
        session.anonymize()
        [(_p, inst)] = _store_order(session)
        summary = _export(session, tmp_path / "out")
    assert summary.withheld == [inst.sop_instance_uid]
    assert summary.written_uids == []


def test_the_redact_skip_withholds_into_the_summary(tmp_path):
    src = tmp_path / "src"
    _write_ct(str(src), "PAT-572", "31", "Alpha^Test")
    _write_ct(str(src), "PAT-572", "32", "Alpha^Test")
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(src))
        session.anonymize()
        session.configuration.rules = [dict(ZONE_RULE)]
        (_p0, first), (_p1, second) = _store_order(session)
        _skip(second)
        summary = _export(session, tmp_path / "out")
    assert summary.withheld == [second.sop_instance_uid]
    assert summary.written_uids == [first.sop_instance_uid]


def test_withheld_is_in_plan_order_across_the_plan_gates(tmp_path):
    """The policy's record verdict and the `redact()` skip, interleaved in
    the store: the summary follows the store, not the gates. Killing
    mutation: the gates' lists concatenated."""
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(_images(tmp_path, 3))
        session.load_config(_config(tmp_path, "withhold"))
        session.anonymize()
        session.configuration.rules = [dict(ZONE_RULE)]
        walk = [i for _p, i in _store_order(session)]
        _skip(walk[1])
        summary = _export(session, tmp_path / "out")
    assert summary.withheld == [i.sop_instance_uid for i in walk]
    assert summary.written_uids == []


def test_withheld_is_in_plan_order_across_the_three_gates(tmp_path, ocr):
    """`check_burned_in=True`: the read gate (after the plan), the
    `redact()` skip and the scan, in that store order, which is not the
    order the gates run in. Killing mutation: the read gate's entries
    appended after the plan's."""
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(_images(tmp_path, 4))
        session.load_config(_config(tmp_path, "withhold"))
        session.anonymize()
        session.configuration.rules = [dict(ZONE_RULE)]
        order = _store_order(session)
        _skip(order[1][1])
        patient = order[2][0]
        patient.patient_name = "Doe^Jane"
        patient.mark_modified()
        summary = _export(session, tmp_path / "out", check_burned_in=True)
        rows = [i.sop_instance_uid for _p, i in order]
    # 0 and 3: the read found the ink; 1: the skip; 2: the scan.
    assert summary.withheld == rows
    assert summary.written_uids == []
    assert ocr.calls


def test_withheld_written_and_failed_are_disjoint(tmp_path):
    src = tmp_path / "src"
    _write_ct(str(src), "PAT-572", "41", "Alpha^Test")
    _write_ct(str(src), "PAT-572", "42", "Alpha^Test")
    _write_ct(str(src), "PAT-572", "43", "Alpha^Test")
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(src))
        session.anonymize()
        session.configuration.rules = [dict(ZONE_RULE)]
        order = [i for _p, i in _store_order(session)]
        _skip(order[0])
        # A UID that cannot name a file fails with its own row (#1019).
        order[2].sop_instance_uid = ".hidden"
        summary = _export(session, tmp_path / "out")
    assert summary.withheld == [order[0].sop_instance_uid]
    assert summary.written_uids == [order[1].sop_instance_uid]
    assert [uid for uid, _d in summary.failures] == [".hidden"]
    assert not set(summary.withheld) & set(summary.written_uids)
    assert not set(summary.withheld) & {u for u, _d in summary.failures}


def test_a_summary_built_with_two_arguments_has_no_withheld():
    """Guard: the field is last, so a positional construction keeps its
    meaning, and an empty summary withholds nothing."""
    summary = ExportSummary(["1.2.3"], [("4.5.6", "disk full")])
    assert summary.written_uids == ["1.2.3"]
    assert summary.failures == [("4.5.6", "disk full")]
    assert summary.withheld == []
    assert ExportSummary().withheld == []


def test_withheld_is_a_dataclass_field_and_a_documented_attribute():
    """It is compared and shown, as its siblings are."""
    assert ExportSummary(withheld=["1"]) != ExportSummary()
    assert "withheld=['1']" in repr(ExportSummary(withheld=["1"]))
    assert "withheld (List[str])" in ExportSummary.__doc__
