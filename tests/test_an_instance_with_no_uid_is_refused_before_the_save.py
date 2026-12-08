"""An instance whose SOP Instance UID is `None` is refused by the save, by
name, before anything is written (#721).

`instances.sop_instance_uid` is `NOT NULL`, and the save bound the field as
it stood. So `save(sync=True)`, both export formats (each begins with a
save) and `compact()` raised `sqlite3.IntegrityError: NOT NULL constraint
failed: instances.sop_instance_uid`: sqlite's class and sqlite's words,
from a tier-1 door, after the save's pixel frames had already been appended
to the sidecar. `isocenter.persistence` now counts such instances before it
takes the sidecar gate and raises `ValueError` with the count;
`isocenter.session`'s doors let it through (owner ruling Q4 A).

The count is all the message can say: an instance with no UID has no name,
and its path does not go in an exception.
"""
import os
import shutil

import numpy as np
import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.uid import generate_uid

from isocenter.persistence import SqliteStore
from isocenter.session import DicomSession

MESSAGE = ("save: 1 instance(s) hold a SOP Instance UID that is not a str (None, "
           "or a value of another type), and the store keys an instance by "
           "that text, so nothing was saved. Give each one a str "
           "(instance.sop_instance_uid = ...) or remove it from its series.")


def _session(tmp_path):
    """Two CTs, ingested and saved. Returns the session, the instance that
    will lose its UID, and the other, which holds unsaved pixels."""
    src = tmp_path / "in"
    src.mkdir()
    shutil.copy(get_testdata_file("CT_small.dcm"), str(src / "a.dcm"))
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds.SOPInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.save_as(str(src / "b.dcm"))
    session = DicomSession(str(tmp_path / "s.db"))
    assert session.ingest(str(src)).ingested == 2
    session.save(sync=True)
    victim, other = [i for p in session.store.patients for st in p.studies
                     for se in st.series for i in se.instances]
    # Unsaved pixels on the *other* instance: a save that got as far as
    # its frame prepass appends them, and the sidecar grows.
    other.set_pixel_data(other.get_pixel_data() + np.int16(1))
    return session, victim, other


def _sidecar(tmp_path):
    return os.path.getsize(str(tmp_path / "s_pixels.bin"))


DOORS = [
    pytest.param(lambda s, out: s.save(sync=True), id="save"),
    pytest.param(lambda s, out: s.export(out), id="export-dicom"),
    pytest.param(lambda s, out: s.export(out, format="wfdb"), id="export-wfdb"),
    pytest.param(lambda s, out: s.compact(), id="compact"),
]


@pytest.mark.parametrize("door", DOORS)
def test_every_door_that_saves_refuses_by_count_before_anything_is_written(
        tmp_path, door):
    session, victim, other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        before = _sidecar(tmp_path)
        assert before > 0
        victim.sop_instance_uid = None
        # Red on main: `sqlite3.IntegrityError: NOT NULL constraint
        # failed: instances.sop_instance_uid`, with the sidecar grown by
        # the other instance's frame.
        with pytest.raises(ValueError) as refused:
            door(session, out)
        assert str(refused.value) == MESSAGE
        assert not os.path.exists(out)
        assert _sidecar(tmp_path) == before
        assert other.has_unsaved_changes and victim.has_unsaved_changes
    finally:
        session.close()


def test_two_such_instances_are_counted(tmp_path):
    session, victim, other = _session(tmp_path)
    try:
        victim.sop_instance_uid = None
        other.sop_instance_uid = None
        with pytest.raises(ValueError, match=r"^save: 2 instance\(s\) hold a SOP Instance UID that is not a str "):
            session.save(sync=True)
    finally:
        session.close()


def test_the_refusal_ends_when_the_instance_is_given_a_uid(tmp_path):
    session, victim, _other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        victim.sop_instance_uid = None
        with pytest.raises(ValueError):
            session.save(sync=True)
        victim.sop_instance_uid = "1.2.826.721.1"
        session.save(sync=True)
        assert not victim.has_unsaved_changes
        assert session.export(out).written == 2
    finally:
        session.close()


def test_a_uid_of_another_type_is_refused_in_the_same_words(tmp_path):
    """The check is "not a `str`", and the message says so: an `int` is a
    UID of a kind, and "holds no SOP Instance UID" was not true of it
    (review of #947). On main this save *returned* and reported the
    instance saved, and the reopened store held no such instance."""
    session, victim, other = _session(tmp_path)
    try:
        before = _sidecar(tmp_path)
        victim.sop_instance_uid = 12345
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == MESSAGE
        assert _sidecar(tmp_path) == before
        assert other.has_unsaved_changes and victim.has_unsaved_changes
    finally:
        session.close()


@pytest.mark.parametrize("compress", [False, True], ids=["native", "j2k"])
def test_an_export_over_a_uid_of_another_type_writes_no_file_and_no_row(
        tmp_path, compress):
    """What the 1.0.0rc14 `**Output:**` line for #721 left out. At
    v1.0.0rc13, with `sop_instance_uid = 12345` on one of two instances,
    `export()` returned: it wrote the other instance's file and an `ERROR`
    row (`Export failed for instance 12345: TypeError: A UID must be
    created from a string`), and the run graded REVIEW_REQUIRED. Now it
    raises before anything is written: no folder, no file for either
    instance, and no row. With the UID put back the same call writes both
    (the control that this session can export at all)."""
    import sqlite3

    session, victim, _other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        kept = victim.sop_instance_uid
        victim.sop_instance_uid = 12345
        with pytest.raises(ValueError) as refused:
            session.export(out, use_compression=compress)
        assert str(refused.value) == MESSAGE
        assert not os.path.exists(out)
        session.store_backend.flush_audit_queue()
        with sqlite3.connect(str(tmp_path / "s.db")) as conn:
            assert conn.execute(
                "SELECT action_type, details FROM audit_log").fetchall() == []
        victim.sop_instance_uid = kept
        assert session.export(out, use_compression=compress).written == 2
        assert len([f for _r, _d, fs in os.walk(out) for f in fs
                    if f.endswith(".dcm")]) == 2
    finally:
        session.close()


def test_close_still_returns_over_such_an_instance(tmp_path):
    """`close()` warns about unsaved instances and does not save them, so
    it has nothing to refuse."""
    session, victim, _other = _session(tmp_path)
    victim.sop_instance_uid = None
    session.close()


def test_an_empty_uid_is_not_this_refusal(tmp_path):
    """`""` is a `str` and reaches the write door, where #613's refusal of
    a UID-less file lives; this check is for the value sqlite cannot bind
    to a `NOT NULL` key. Kills the check widened to `not uid`."""
    session, victim, _other = _session(tmp_path)
    try:
        victim.sop_instance_uid = ""
        session.save(sync=True)
        assert not victim.has_unsaved_changes
    finally:
        session.close()


def test_the_store_refuses_before_it_takes_the_sidecar_gate(tmp_path, monkeypatch):
    """Placement, directly: the gate is never asked for. A check below the
    gate would have held it across a refusal that needs nothing from it."""
    session, victim, _other = _session(tmp_path)
    try:
        victim.sop_instance_uid = None

        def asked(*_args, **_kwargs):
            raise AssertionError("the sidecar gate was taken")

        monkeypatch.setattr(SqliteStore, "_hold_sidecar_gate", asked)
        with pytest.raises(ValueError, match="hold a SOP Instance UID that is not a str"):
            session.store_backend.save_all(session.store.patients)
    finally:
        monkeypatch.undo()
        session.close()


# ---------------------------------------------------------------------------
# #949: the store's three other keys
# ---------------------------------------------------------------------------
#
# `patients.patient_id`, `studies.study_instance_uid` and
# `series.series_instance_uid` were bound as they stood. Measured on main at
# fd359eb3, on 3.12.14 and 3.14.7t:
#
# - a key of `None`: `save(sync=True)`, `export()` and `compact()` raised
#   `sqlite3.IntegrityError: NOT NULL constraint failed: patients.patient_id`
#   (`studies.study_instance_uid`, `series.series_instance_uid`);
# - **a key of `7`: `save(sync=True)` returned, and the store's rows for
#   that patient, study or series were deleted.** The store reopened without
#   them.
#
# The save now refuses a key that is not a `str` in the place #721's check
# stands: above the sidecar gate, before a frame is appended. #721's
# sentence (`MESSAGE`, above) is unchanged; the owners' refusal is a
# sentence of its own, raised alone when only owners are at fault and after
# #721's when both are.

OWNERS = ("{} patient(s), {} study(ies) and {} series hold a key that is not a "
          "str (None, or a value of another type): a Patient ID, a Study "
          "Instance UID or a Series Instance UID. The store keys each one's "
          "row by that text, so nothing was saved. Give each one a str or "
          "remove it from its parent.")

KEYS = [
    pytest.param("patient", "patient_id", (1, 0, 0), id="patient_id"),
    pytest.param("study", "study_instance_uid", (0, 1, 0), id="study_uid"),
    pytest.param("series", "series_instance_uid", (0, 0, 1), id="series_uid"),
]
OWNER_DOORS = [
    pytest.param(lambda s, out: s.save(sync=True), id="save"),
    pytest.param(lambda s, out: s.export(out), id="export"),
    pytest.param(lambda s, out: s.compact(), id="compact"),
]


def _owner_of(session, instance, level):
    """The patient, study or series holding `instance`."""
    for patient in session.store.patients:
        for study in patient.studies:
            for series in study.series:
                if any(i is instance for i in series.instances):
                    return {"patient": patient, "study": study,
                            "series": series}[level]
    raise AssertionError("setup: the instance is not in the session")


def _stored(tmp_path):
    """Row counts and the three key columns, as the store holds them."""
    import sqlite3

    with sqlite3.connect(str(tmp_path / "s.db")) as conn:
        return [conn.execute(query).fetchall() for query in (
            "SELECT patient_id FROM patients ORDER BY 1",
            "SELECT study_instance_uid FROM studies ORDER BY 1",
            "SELECT series_instance_uid FROM series ORDER BY 1",
            "SELECT sop_instance_uid FROM instances ORDER BY 1",
            "SELECT COUNT(*) FROM instance_blobs")]


@pytest.mark.parametrize("value", [None, 7], ids=["none", "int"])
@pytest.mark.parametrize("level, attr, counts", KEYS)
@pytest.mark.parametrize("door", OWNER_DOORS)
def test_a_key_that_is_not_a_str_is_refused_by_count_before_anything_is_written(
        tmp_path, door, level, attr, counts, value):
    """Red on main: `IntegrityError` for `None`, after the other instance's
    frame was appended; for `7` the save returned and the rows were gone
    (an export raised `ExportError` or a bare `TypeError`). Now nothing is
    appended, nothing is stored, no folder is made, and the same call
    returns once the key is given back."""
    session, victim, other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        owner = _owner_of(session, victim, level)
        kept = getattr(owner, attr)
        sidecar, stored = _sidecar(tmp_path), _stored(tmp_path)
        assert [len(rows) for rows in stored[:4]] == [1, 1, 2, 2]
        setattr(owner, attr, value)
        with pytest.raises(ValueError) as refused:
            door(session, out)
        assert str(refused.value) == "save: " + OWNERS.format(*counts)
        assert not os.path.exists(out)
        assert _sidecar(tmp_path) == sidecar
        assert _stored(tmp_path) == stored
        assert other.has_unsaved_changes
        setattr(owner, attr, kept)
        session.save(sync=True)
        assert not other.has_unsaved_changes
        assert _stored(tmp_path)[:4] == stored[:4]
    finally:
        session.close()


def test_every_owner_without_a_key_is_counted_at_its_level(tmp_path):
    session, victim, other = _session(tmp_path)
    try:
        _owner_of(session, victim, "patient").patient_id = None
        _owner_of(session, victim, "series").series_instance_uid = None
        _owner_of(session, other, "series").series_instance_uid = 7
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == "save: " + OWNERS.format(1, 0, 2)
    finally:
        session.close()


def test_an_instance_and_an_owner_at_fault_are_both_said(tmp_path):
    """#721's sentence first, byte for byte, then the owners'."""
    session, victim, _other = _session(tmp_path)
    try:
        victim.sop_instance_uid = None
        _owner_of(session, victim, "study").study_instance_uid = None
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == MESSAGE + " " + OWNERS.format(0, 1, 0)
    finally:
        session.close()


@pytest.mark.parametrize("level, attr, _counts", KEYS)
def test_an_empty_key_is_not_this_refusal(tmp_path, level, attr, _counts):
    """`""` is a `str`, so it is not #949's "not a str" sentence. Until
    #994 this test said the save stored it; since #994 it is refused by a
    sentence of its own (`BLANK`, below), and #949's words stay out of the
    message. Kills #949's check widened to `not key`."""
    session, victim, _other = _session(tmp_path)
    try:
        setattr(_owner_of(session, victim, level), attr, "")
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert "not a str" not in str(refused.value)
        assert str(refused.value) == "save: " + BLANK.format(*_counts)
    finally:
        session.close()


def test_the_store_refuses_a_key_before_it_takes_the_sidecar_gate(
        tmp_path, monkeypatch):
    """Placement, directly, as for #721 above."""
    session, victim, _other = _session(tmp_path)
    try:
        _owner_of(session, victim, "patient").patient_id = None

        def asked(*_args, **_kwargs):
            raise AssertionError("the sidecar gate was taken")

        monkeypatch.setattr(SqliteStore, "_hold_sidecar_gate", asked)
        with pytest.raises(ValueError, match="hold a key that is not a str"):
            session.store_backend.save_all(session.store.patients)
    finally:
        monkeypatch.undo()
        session.close()


# ---------------------------------------------------------------------------
# #993: two instances that hold one SOP Instance UID
# ---------------------------------------------------------------------------
#
# The store keys an instance's row by its SOP Instance UID
# (`UNIQUE(sop_instance_uid)`, upserted by it), and so is its blob row.
# Measured on 43f0b887, on 3.12.14 and 3.14.7t: two instances given one UID
# were saved as one `instances` row and one blob row, with no word; the row
# of the instance the walk met last survived, under its own series and with
# its pixels, and the other instance was gone after a reopen. Ingest
# declines a duplicate (#431), so only a caller's assignment reaches this.
# The save now counts every instance (clean ones too: a clean and a dirty
# instance with one UID merge as surely) and refuses above the gate.

SHARED = ("{} instance(s) hold {} SOP Instance UID(s) between them, each "
          "held by more than one instance, and the store keys an instance "
          "by that text, so their rows would be saved as one; nothing was "
          "saved. Give each instance a UID of its own "
          "(instance.sop_instance_uid = ...) or remove one from its series.")


def _more(folder, patient_id=None):
    """A folder holding one more CT, of its own series (and its own patient
    and study, when `patient_id` is given), for the ingest door."""
    more = folder / "more"
    more.mkdir(parents=True, exist_ok=True)
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds.SOPInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    if patient_id is not None:
        ds.PatientID = patient_id
        ds.StudyInstanceUID = generate_uid()
    ds.save_as(str(more / f"{ds.SOPInstanceUID}.dcm"))
    return str(more)


def _every(session):
    return [i for p in session.store.patients for st in p.studies
            for se in st.series for i in se.instances]


SAVE_DOORS = [
    pytest.param(lambda s, out, tmp: s.save(sync=True), id="save"),
    pytest.param(lambda s, out, tmp: s.export(out), id="export"),
    pytest.param(lambda s, out, tmp: s.compact(), id="compact"),
    pytest.param(lambda s, out, tmp: s.ingest(_more(tmp)), id="ingest"),
]


@pytest.mark.parametrize("door", SAVE_DOORS)
def test_two_instances_holding_one_uid_are_refused_by_count(
        tmp_path, door, request):
    """A1. Red on main: the save returned and the store held one row for
    the two. The other instance holds unsaved pixels, so a check placed
    below the frame prepass would have grown the sidecar first. `ingest()`
    ends with `save(sync=True)`; its worker appends the new file's frame
    before that save, so only the entity rows are compared there."""
    ingest = "ingest" in request.node.callspec.id
    session, victim, other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        sidecar, stored = _sidecar(tmp_path), _stored(tmp_path)
        victim.sop_instance_uid = other.sop_instance_uid
        with pytest.raises(ValueError) as refused:
            door(session, out, tmp_path)
        assert str(refused.value) == "save: " + SHARED.format(2, 1)
        assert not os.path.exists(out)
        assert _stored(tmp_path)[:4] == stored[:4]
        if not ingest:
            assert _sidecar(tmp_path) == sidecar
            assert _stored(tmp_path) == stored
        assert other.has_unsaved_changes and victim.has_unsaved_changes
    finally:
        session.close()


def test_two_patients_instances_holding_one_uid_are_refused(tmp_path):
    """A2. Across two patients, one series each. Red on main: the save
    returned, and `export()` wrote two files with one SOP Instance UID in
    two subject folders and no row (the export's own row fires only within
    one folder). A count kept per series or per patient misses it."""
    session, victim, _other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        assert session.ingest(
            _more(tmp_path, patient_id="X10A-B")).ingested == 1
        [stranger] = [i for p in session.store.patients
                      if p.patient_id == "X10A-B"
                      for st in p.studies for se in st.series
                      for i in se.instances]
        stored = _stored(tmp_path)
        stranger.sop_instance_uid = victim.sop_instance_uid
        with pytest.raises(ValueError) as refused:
            session.export(out)
        assert str(refused.value) == "save: " + SHARED.format(2, 1)
        assert not os.path.exists(out)
        assert _stored(tmp_path) == stored
    finally:
        session.close()


def test_a_dirty_instance_given_a_clean_ones_uid_is_refused(tmp_path):
    """A3. The clean instance was saved and not edited since; a count over
    instances with unsaved changes only (#721's predicate) sees one."""
    session, victim, other = _session(tmp_path)
    try:
        session.save(sync=True)
        assert not other.has_unsaved_changes
        victim.sop_instance_uid = other.sop_instance_uid
        assert victim.has_unsaved_changes and not other.has_unsaved_changes
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == "save: " + SHARED.format(2, 1)
    finally:
        session.close()


def test_every_shared_uid_is_counted(tmp_path):
    """Three instances on one UID and two on another: 5 instances, 2 UIDs."""
    session, _victim, _other = _session(tmp_path)
    try:
        for n in range(3):
            assert session.ingest(_more(tmp_path / f"m{n}")).ingested == 1
        every = _every(session)
        assert len(every) == 5
        every[1].sop_instance_uid = every[0].sop_instance_uid
        every[2].sop_instance_uid = every[0].sop_instance_uid
        every[4].sop_instance_uid = every[3].sop_instance_uid
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == "save: " + SHARED.format(5, 2)
    finally:
        session.close()


def test_one_instance_met_twice_by_the_walk_is_not_shared(tmp_path):
    """The count is of instance objects, not of visits: an object the walk
    reaches twice is one row and merges with nothing. Kills a bare count
    of the UIDs."""
    session, victim, _other = _session(tmp_path)
    try:
        series = _owner_of(session, victim, "series")
        series.instances.append(victim)
        try:
            session.store_backend.save_all(session.store.patients)
        finally:
            series.instances.pop()
    finally:
        session.close()


def test_the_refusal_ends_when_each_instance_has_its_own_uid(tmp_path):
    """A4. The same save returns once the UID is given back, and the store
    then holds both instances."""
    session, victim, other = _session(tmp_path)
    try:
        kept = victim.sop_instance_uid
        victim.sop_instance_uid = other.sop_instance_uid
        with pytest.raises(ValueError):
            session.save(sync=True)
        victim.sop_instance_uid = kept
        session.save(sync=True)
        assert len(_stored(tmp_path)[3]) == 2
    finally:
        session.close()


def test_a_background_save_of_a_shared_uid_is_heard_at_the_next_audit(
        tmp_path):
    """A5. #941's door: the background save fails, and the next draining
    call runs it again and raises its `ValueError`."""
    session, victim, other = _session(tmp_path)
    try:
        victim.sop_instance_uid = other.sop_instance_uid
        session.save()
        with pytest.raises(ValueError) as refused:
            session.audit()
        assert str(refused.value) == "save: " + SHARED.format(2, 1)
    finally:
        session.close()


def test_the_store_refuses_a_shared_uid_before_it_takes_the_sidecar_gate(
        tmp_path, monkeypatch):
    """Placement, directly, as for #721 above."""
    session, victim, other = _session(tmp_path)
    try:
        victim.sop_instance_uid = other.sop_instance_uid

        def asked(*_args, **_kwargs):
            raise AssertionError("the sidecar gate was taken")

        monkeypatch.setattr(SqliteStore, "_hold_sidecar_gate", asked)
        with pytest.raises(ValueError, match=r"SOP Instance UID\(s\) between them"):
            session.store_backend.save_all(session.store.patients)
    finally:
        monkeypatch.undo()
        session.close()


# ---------------------------------------------------------------------------
# #994: a key that is a str holding nothing
# ---------------------------------------------------------------------------
#
# Measured on 43f0b887, on 3.12.14 and 3.14.7t: `''`, `' '` and `'\t'` on
# each owner key were stored as given; two studies of one patient both given
# `''` were saved as one `studies` row holding both series, and two patients
# both given `''` as one patient; the export wrote `Subject_UnknownPatient/`
# for `''`, `Subject_/` for `' '`, an empty Type 1 Study Instance UID with no
# row, or a failed file for the Series UID. "Holds nothing" is ingest's own
# rule (`not str(value).strip()`, #584). The save refuses it beside #949,
# counts per level, never a value (owner rulings X10-Q3, X10-Q4).

BLANK = ("{} patient(s), {} study(ies) and {} series hold a key that is "
         "empty or blank (a str that strip() empties): a Patient ID, a "
         "Study Instance UID or a Series Instance UID. The store keys each "
         "one's row by that text, and owners that hold nothing are saved as "
         "one row, so nothing was saved. Give each one a key of its own or "
         "remove it from its parent. For a store that a release before 1.0 "
         "grouped under an empty Patient ID, re-ingest its source files into "
         "a new store.")


@pytest.mark.parametrize("value", ["", " ", "\t"], ids=["empty", "space", "tab"])
@pytest.mark.parametrize("level, attr, counts", KEYS)
@pytest.mark.parametrize("door", SAVE_DOORS)
def test_a_key_that_holds_nothing_is_refused_by_count(
        tmp_path, door, level, attr, counts, value, request):
    """B1. Red on main: the save returned and stored the key as given (the
    ingest door: the same, at its closing save)."""
    ingest = "ingest" in request.node.callspec.id
    session, victim, other = _session(tmp_path)
    out = str(tmp_path / "out")
    try:
        owner = _owner_of(session, victim, level)
        kept = getattr(owner, attr)
        sidecar, stored = _sidecar(tmp_path), _stored(tmp_path)
        setattr(owner, attr, value)
        with pytest.raises(ValueError) as refused:
            door(session, out, tmp_path)
        assert str(refused.value) == "save: " + BLANK.format(*counts)
        assert not os.path.exists(out)
        assert _stored(tmp_path)[:4] == stored[:4]
        if not ingest:
            assert _sidecar(tmp_path) == sidecar
            assert _stored(tmp_path) == stored
        assert other.has_unsaved_changes
        setattr(owner, attr, kept)
        session.save(sync=True)
        assert not other.has_unsaved_changes
    finally:
        session.close()


@pytest.mark.parametrize("value", [
    "X", " X ", "\\no-patient-id\\1.2.3", "UnknownPatient"],
    ids=["text", "padded", "synthetic", "pre-1.0-placeholder"])
def test_a_key_that_holds_text_is_not_refused(tmp_path, value):
    """B2. A synthetic ID-less key (#584) starts with a backslash and holds
    text; a pre-1.0 `UnknownPatient` group holds text too. Neither is
    blank. Kills a predicate that reads a leading backslash or padding."""
    session, victim, _other = _session(tmp_path)
    try:
        _owner_of(session, victim, "patient").patient_id = value
        session.save(sync=True)
    finally:
        session.close()


def test_two_studies_given_an_empty_uid_are_not_merged(tmp_path):
    """B3. Red on main: one `studies` row held both series. Refused, and a
    reopened store still holds two studies."""
    session, victim, _other = _session(tmp_path)
    try:
        patient = _owner_of(session, victim, "patient")
        assert session.ingest(
            _more(tmp_path, patient_id=patient.patient_id)).ingested == 1
        studies = [st for p in session.store.patients for st in p.studies]
        assert len(studies) == 2
        for study in studies:
            study.study_instance_uid = ""
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == "save: " + BLANK.format(0, 2, 0)
    finally:
        session.close()
    with DicomSession(str(tmp_path / "s.db")) as reopened:
        assert len([st for p in reopened.store.patients
                    for st in p.studies]) == 2


def test_the_four_sentences_come_in_their_order(tmp_path):
    """B4. #721's first and byte for byte (`MESSAGE`), then #949's, then
    #993's, then #994's; `save: ` once, at the front."""
    session, _victim, _other = _session(tmp_path)
    try:
        for n in range(2):
            assert session.ingest(_more(tmp_path / f"m{n}")).ingested == 1
        every = _every(session)
        assert len(every) == 4
        every[0].sop_instance_uid = None
        every[1].sop_instance_uid = every[2].sop_instance_uid
        series = [se for p in session.store.patients for st in p.studies
                  for se in st.series]
        series[0].series_instance_uid = 7
        series[1].series_instance_uid = " "
        with pytest.raises(ValueError) as refused:
            session.save(sync=True)
        assert str(refused.value) == " ".join((
            MESSAGE, OWNERS.format(0, 0, 1), SHARED.format(2, 1),
            BLANK.format(0, 0, 1)))
    finally:
        session.close()


def test_a_pre_1_0_store_grouped_under_an_empty_id_opens_and_is_not_saved(
        tmp_path):
    """B5 (X10-Q4). A store whose `patients` row holds `''`, written by
    sqlite as a release before 1.0 left it: `Session()` opens and writes
    its one count-only WARNING row as before (#584 Q5), and `audit()`
    runs; the save now refuses, naming the re-ingest remedy. Red on main:
    the save returned."""
    import sqlite3

    session, _victim, _other = _session(tmp_path)
    session.save(sync=True)
    session.close()
    with sqlite3.connect(str(tmp_path / "s.db")) as conn:
        conn.execute("UPDATE patients SET patient_id = ''")
    with DicomSession(str(tmp_path / "s.db")) as reopened:
        [patient] = reopened.store.patients
        assert patient.patient_id == ""
        reopened.store_backend.flush_audit_queue()
        with sqlite3.connect(str(tmp_path / "s.db")) as conn:
            rows = conn.execute(
                "SELECT details FROM audit_log WHERE action_type='WARNING' "
                "AND details LIKE '%grouped by a release before 1.0%'"
            ).fetchall()
        assert len(rows) == 1
        reopened.audit()
        with pytest.raises(ValueError) as refused:
            reopened.save(sync=True)
        assert str(refused.value) == "save: " + BLANK.format(1, 0, 0)


def _a_pre_1_0_store(tmp_path):
    """B5's store: saved, closed, and its `patients` row set to `''` as a
    release before 1.0 left it. Returns the store's path."""
    import sqlite3

    session, _victim, _other = _session(tmp_path)
    session.save(sync=True)
    session.close()
    with sqlite3.connect(str(tmp_path / "s.db")) as conn:
        conn.execute("UPDATE patients SET patient_id = ''")
    return str(tmp_path / "s.db")


def test_a_pre_1_0_store_saved_in_the_background_refuses_every_later_audit(
        tmp_path):
    """B6 (review of #1235). The quickstart order: `save()` in the
    background, then `audit()`. The background save is refused, and
    `audit()` drains with `flush()` (#941), which runs the save again on
    the calling thread and raises its refusal. So does every later
    `audit()` and a blind `anonymize()`: the save is never healed until
    the patient is re-keyed. Pins the corrected #994 text, which said such
    a store "still audits and anonymizes"."""
    expected = "save: " + BLANK.format(1, 0, 0)
    with DicomSession(_a_pre_1_0_store(tmp_path)) as reopened:
        reopened.save()
        for door in (reopened.audit, reopened.audit, reopened.anonymize):
            with pytest.raises(ValueError) as refused:
                door()
            assert str(refused.value) == expected


def test_a_pre_1_0_store_audits_until_a_save_is_attempted(tmp_path):
    """B7 (review of #1235). Audit, save in the background, audit: the
    first `audit()` runs, because no save has been attempted; the second
    raises the refusal through `flush()`, and so does each one after it."""
    expected = "save: " + BLANK.format(1, 0, 0)
    with DicomSession(_a_pre_1_0_store(tmp_path)) as reopened:
        reopened.audit()
        reopened.save()
        for door in (reopened.audit, reopened.audit):
            with pytest.raises(ValueError) as refused:
                door()
            assert str(refused.value) == expected
