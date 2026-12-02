"""A new series of a study `anonymize()` has already de-identified, carrying
the source Patient ID, is linked under the patient holding the study, and
no patient is created beside it (#1072, #1065; owner ruling X9-Q2,
2026-12-02).

Before the fix, the file was linked into the `ANON_` patient's study (#745
reads the source ID and the pseudonym as one patient), and ingest *also*
built a patient under the source Patient ID and name that held no study
and no instance. The report counted it (`Total Patients 2`), grade
condition 9 counted it (`patients 1`), `audit()` raised a Patient's Name
and a Patient ID finding on it, and `lock_identities(<source ID>)` locked
it as `0 instances secured` (measured on `main` at 43f0b887, 3.12.14 and
3.14.7t, `X9/arch/p1/probe_a.*.log`).

`io_handlers._plan_patient_link` read the study's holder only for an
ID-less file or an ID-less holder; for a file with a real ID it fell
through to "the patient with that ID, created if need be". It now links
such a file under the holder. A new *study* under the source ID is still a
patient of its own, and a file of another patient's ID is still declined
by #745 above it.

**The order trap this file pins.** The new arm reads the holder through
the same `_held_under(study_map, sid, secret)` lookup #745's check reads
earlier in the loop. A study `anonymize()` renamed is held under its
replacement UID, and the file carries the source UID; both lookups must
resolve the file to the replaced key, or the arm could link the file under
a holder #745 never compared. The tests assert the study is held under a
`2.25.` UID before the late file arrives, so they stand on that lookup.

**Why this file imports what it does.** It imports nothing from
`isocenter` but `DicomSession` (the `session` row); the link is charged to
`io_handlers` through the `TARGETS` row that names this file.
"""
import pydicom
import pytest

from isocenter.session import DicomSession

from support.ct_small_files import study_uid, write_ct

PID, NAME = "MRN-1072-QX", "Vandermeer^Ottoline"
OTHER_PID = "MRN-1072-ZZ"
SUFFIX = "1072"
ACC_A, ACC_B = "ACC-1072-A", "ACC-1072-B"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("ISOCENTER_FORCE_THREADS", "ISOCENTER_FORCE_PROCESSES",
                 "ISOCENTER_MAX_TASKS_PER_CHILD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")


def _write(path, accession, pid=PID, same_study=True, series=9):
    """CT_small under `pid`; with `same_study`, a new series of study
    `SUFFIX`, otherwise a study of its own."""
    write_ct(path, pid, SUFFIX if same_study else SUFFIX + "9", name=NAME,
             accession=accession)
    if same_study:
        ds = pydicom.dcmread(str(path))
        ds.SeriesInstanceUID = f"{study_uid(SUFFIX)}.{series}"
        ds.SOPInstanceUID = f"{study_uid(SUFFIX)}.{series}.1"
        ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
        ds.save_as(str(path))


def _files(tmp_path, **later):
    write_ct(tmp_path / "a" / "a.dcm", PID, SUFFIX, name=NAME, accession=ACC_A)
    _write(tmp_path / "b" / "b.dcm", ACC_B, **later)


def _instances(patient):
    return [inst for st in patient.studies for se in st.series
            for inst in se.instances]


def _passed(tmp_path, session):
    """Ingest `a/`, de-identify it, save; the study is then held under its
    replacement UID (the order trap's shape)."""
    session.ingest(str(tmp_path / "a"))
    session.anonymize(session.audit())
    session.save(sync=True)
    [holder] = session.store.patients
    [study] = holder.studies
    assert holder.patient_id.startswith("ANON_")
    assert study.study_instance_uid.startswith("2.25."), study.study_instance_uid
    assert study.study_instance_uid != study_uid(SUFFIX)
    return holder, study


def _grade_basis(path):
    text = path.read_text(encoding="utf-8")
    section_5 = text.split("## 5. Validation & Verification", 1)[1]
    basis = section_5.split("*   **Metadata Remediation:**", 1)[0]
    return text, basis


@pytest.mark.parametrize("threads", [False, True], ids=["processes", "threads"])
def test_a_late_series_links_under_the_holder_and_creates_no_patient(
        tmp_path, monkeypatch, threads):
    """The measured shape, once under each pool kind (the link runs in the
    parent either way; the threads run is the path 3.14t takes). One
    patient, holding both instances in its one study. Red before the fix:
    a second patient under the source ID with no study."""
    if threads:
        monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    _files(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        holder, study = _passed(tmp_path, session)
        session.ingest(str(tmp_path / "b"))
        assert [p.patient_id for p in session.store.patients] == [holder.patient_id]
        assert [p is holder for p in session.store.patients] == [True]
        [late] = [i for i in _instances(holder)
                  if i.attributes.get("0008,0050") == ACC_B]
        assert len(_instances(holder)) == 2
        assert holder.studies == [study]
        assert late in [i for se in study.series for i in se.instances]


def test_a_late_series_after_a_reopen_links_under_the_holder(tmp_path):
    """The same, with the store closed and reopened between the pass and
    the late file: the holder then comes from hydration's study owners.
    Red before the fix."""
    _files(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        holder, _ = _passed(tmp_path, session)
        held_id = holder.patient_id
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "b"))
        assert [p.patient_id for p in session.store.patients] == [held_id]
        [patient] = session.store.patients
        assert len(patient.studies) == 1
        assert len(_instances(patient)) == 2
    with DicomSession(str(tmp_path / "s.db")) as session:
        assert [p.patient_id for p in session.store.patients] == [held_id]


def test_the_report_counts_one_patient_and_condition_9_no_patient(tmp_path):
    """`Total Patients | 1 |`, and condition 9's line counts the late
    instance alone (the study holds the pass's status). Red before the
    fix: `2` and `patients 1`."""
    _files(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        _passed(tmp_path, session)
        session.ingest(str(tmp_path / "b"))
        session.generate_report(str(tmp_path / "r.md"))
    text, basis = _grade_basis(tmp_path / "r.md")
    assert "| Total Patients | 1 |" in text
    assert ("`audit()` reads it (patients 0, studies 0, instances 1)") in basis


def test_audit_raises_no_patient_finding_for_the_source_id(tmp_path):
    """The next `audit()` raises no Patient-level finding under the source
    ID: there is no such patient. Red before the fix (a Patient's Name and
    a Patient ID finding on the empty patient)."""
    _files(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        _passed(tmp_path, session)
        session.ingest(str(tmp_path / "b"))
        report = session.audit()
    assert [f.tag for f in report.findings
            if f.entity_type == "Patient" and f.patient_id == PID] == []
    assert not [f for f in report.findings if f.entity_uid == PID]


def test_a_new_study_under_the_source_id_is_still_its_own_patient(tmp_path):
    """#1072's last paragraph, unchanged: a *new study* under the source
    ID has no holder, so it is a patient of its own, holding that study.
    Guards the arm against reaching a file whose study nobody holds."""
    _files(tmp_path, same_study=False)
    with DicomSession(str(tmp_path / "s.db")) as session:
        holder, _ = _passed(tmp_path, session)
        session.ingest(str(tmp_path / "b"))
        patients = session.store.patients
        assert [p.patient_id for p in patients] == [holder.patient_id, PID]
        assert [len(p.studies) for p in patients] == [1, 1]
        assert [len(_instances(p)) for p in patients] == [1, 1]


def test_a_file_of_another_patient_is_still_declined(tmp_path):
    """The late file carries a Patient ID that is not the holder's source:
    #745 declines it above the new arm, and no patient is created."""
    _files(tmp_path, pid=OTHER_PID)
    with DicomSession(str(tmp_path / "s.db")) as session:
        holder, _ = _passed(tmp_path, session)
        summary = session.ingest(str(tmp_path / "b"))
        assert (summary.ingested, summary.declined) == (0, 1)
        assert [p.patient_id for p in session.store.patients] == [holder.patient_id]
        assert len(_instances(holder)) == 1


def test_a_holder_found_under_the_source_uid_is_linked_too(tmp_path):
    """KEEP on Study Instance UID: the pass leaves the study under its
    source UID, so `_held_under` finds it without the replacement, and the
    late file is linked under the `ANON_` holder all the same (c2-3: the
    arm changes only the "new" outcome, whichever key held the study)."""
    _files(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.configuration.set_phi_tag("0020,000d", "KEEP")
        session.ingest(str(tmp_path / "a"))
        session.anonymize(session.audit())
        session.save(sync=True)
        [holder] = session.store.patients
        assert holder.patient_id.startswith("ANON_")
        assert [st.study_instance_uid for st in holder.studies] == [study_uid(SUFFIX)]
        session.ingest(str(tmp_path / "b"))
        assert [p is holder for p in session.store.patients] == [True]
        assert len(holder.studies) == 1
        assert len(_instances(holder)) == 2


def test_the_source_id_now_selects_no_patient(tmp_path, caplog):
    """X9-Q3: a lock by the source ID the late file carries gives the
    documented not-found answer, an empty result, where it used to lock
    the empty patient as `0 instances secured` silently. The log line
    names no Patient ID."""
    _files(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.enable_reversible_anonymization(str(tmp_path / "k.key"))
        _passed(tmp_path, session)
        session.ingest(str(tmp_path / "b"))
        caplog.clear()
        result = session.lock_identities(PID)
    assert len(result) == 0
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors and all(PID not in e for e in errors), errors
