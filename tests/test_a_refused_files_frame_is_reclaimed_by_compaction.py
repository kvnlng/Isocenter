"""A file refused after its pixels were read may leave them in the sidecar
until `compact()` (#943). These tests pin what `compact()` does about it;
they change nothing and are green on `main`.

`ingest()` appends a file's pixel or waveform frame to the sidecar in the
parent and then links the instance into the graph. A failure between the
two refuses the file -- an `ERROR` row, an entry in
`IngestSummary.failures`, a grade that is not `PASS` -- with its frame
already appended. Measured on `main` at fd359eb3 (twelve source files with
no injection): **no property of a file reaches that arm** since #747 moved
the multi-valued-key refusal into the worker; what can still raise there
is a sidecar or sqlite failure. So the failure here is injected, as
`tests/test_ingest_failure_audit.py` injects it: `isocenter.io_handlers`'s
`Patient` is made to raise for one Patient ID.

What is pinned, each by a mutant rather than by a red-then-green run:

1. the refused file's frame is dead space, and `compact()` reclaims it
   while the good file's pixels read back as they were;
2. a refused *waveform* file also leaves an `instance_blobs` row naming an
   instance the store does not hold (the waveform sites commit the row
   before the linkage), and `compact()` deletes the row with the bytes;
3. the refusal does not hold the file's UID: the same file ingested again
   is kept.

A store with **nothing** live is pinned too (#996, owner ruling X10-Q8,
"Reclaim them"). Until 1.1 `compact()` returned early when no blob row
named a live instance, so the refused file alone, or an image whose
instance or patient was removed, kept its 22273 bytes; the rule now runs
whatever is live, and returns early only with no live row and either no
file, or no orphan row and an empty file. Reordering ingest to link before it appends is not done
here (it belongs with an interrupted ingest).
"""
import os
import sqlite3

import numpy as np
import pydicom
import pytest
from pydicom.data import get_testdata_file

from isocenter import Session
from isocenter import io_handlers

from support.ct_small_files import ROOT, write_ct

BAD = "BAD-943"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _refuse_the_linkage_of(monkeypatch, patient_id):
    """Make the parent's linkage raise for one Patient ID, after the
    file's frame has been appended. The worker is not touched."""
    real = io_handlers.Patient

    def patient(*args, **kwargs):
        if args and args[0] == patient_id:
            raise KeyError("injected")
        return real(*args, **kwargs)

    monkeypatch.setattr(io_handlers, "Patient", patient)


def _sidecar(tmp_path):
    return os.path.getsize(str(tmp_path / "s_pixels.bin"))


def _blobs(tmp_path):
    """`(kind, length, whether the store holds its instance)` per blob row."""
    with sqlite3.connect(str(tmp_path / "s.db")) as conn:
        return conn.execute(
            "SELECT b.kind, b.length, EXISTS (SELECT 1 FROM instances i "
            "WHERE i.sop_instance_uid = b.instance_uid) "
            "FROM instance_blobs b ORDER BY b.offset").fetchall()


def _good_instance(session):
    [instance] = [i for p in session.store.patients for st in p.studies
                  for se in st.series for i in se.instances]
    return instance


def test_a_refused_pixel_files_frame_is_reclaimed_and_the_good_file_reads_back(
        tmp_path, monkeypatch):
    write_ct(tmp_path / "in" / "a.dcm", BAD, 943)
    good = write_ct(tmp_path / "in" / "b.dcm", "GOOD-943", 944)
    pixels = pydicom.dcmread(good).pixel_array
    _refuse_the_linkage_of(monkeypatch, BAD)
    with Session(str(tmp_path / "s.db")) as session:
        summary = session.ingest(str(tmp_path / "in"))
        assert summary.ingested == 1
        [(path, reason)] = summary.failures
        assert os.path.basename(path) == "a.dcm"
        assert reason.startswith("Linkage Failed")
        session.save(sync=True)
        [(kind, frame, held)] = _blobs(tmp_path)
        assert (kind, held) == ("pixels", 1)
        # Two frames of the same pixels: the good file's, which the one
        # blob row names, and the refused file's, which nothing names.
        assert _sidecar(tmp_path) == 2 * frame
        session.compact()
        assert _sidecar(tmp_path) == frame
        assert _blobs(tmp_path) == [("pixels", frame, 1)]
        instance = _good_instance(session)
        instance.unload_pixel_data()
        assert np.array_equal(instance.get_pixel_data(), pixels)
    with Session(str(tmp_path / "s.db")) as reopened:
        assert np.array_equal(_good_instance(reopened).get_pixel_data(), pixels)


def test_a_refused_waveform_files_blob_row_goes_with_its_bytes(
        tmp_path, monkeypatch):
    os.makedirs(tmp_path / "in")
    ds = pydicom.dcmread(get_testdata_file("waveform_ecg.dcm"))
    ds.PatientID = BAD
    ds.save_as(str(tmp_path / "in" / "w.dcm"))
    write_ct(tmp_path / "in" / "b.dcm", "GOOD-943", 944)
    _refuse_the_linkage_of(monkeypatch, BAD)
    with Session(str(tmp_path / "s.db")) as session:
        summary = session.ingest(str(tmp_path / "in"))
        assert summary.ingested == 1
        assert [os.path.basename(path) for path, _ in summary.failures] == ["w.dcm"]
        session.save(sync=True)
        blobs = _blobs(tmp_path)
        [(_, frame, _)] = [row for row in blobs if row[0] == "pixels"]
        [(_, waveform, held)] = [row for row in blobs if row[0] != "pixels"]
        assert held == 0, "setup: the row names an instance the store does not hold"
        assert _sidecar(tmp_path) == frame + waveform
        session.compact()
        assert _blobs(tmp_path) == [("pixels", frame, 1)]
        assert _sidecar(tmp_path) == frame


def test_the_refused_file_ingested_again_is_kept(tmp_path, monkeypatch):
    write_ct(tmp_path / "in" / "a.dcm", BAD, 943)
    write_ct(tmp_path / "in" / "b.dcm", "GOOD-943", 944)
    with Session(str(tmp_path / "s.db")) as session:
        # A context of its own: `monkeypatch.undo()` would also undo the
        # autouse thread setting, and the second ingest would run under
        # the default pool.
        with monkeypatch.context() as patch:
            _refuse_the_linkage_of(patch, BAD)
            assert session.ingest(str(tmp_path / "in")).ingested == 1
        assert os.environ["ISOCENTER_FORCE_THREADS"] == "1"
        again = session.ingest(str(tmp_path / "in"))
        assert again.failures == []
        assert again.ingested == 1, "the refused file, and not the one already held"
        assert sorted(p.patient_id for p in session.store.patients) == \
            sorted([BAD, "GOOD-943"])
        session.save(sync=True)
        [frame] = {length for _, length, _ in _blobs(tmp_path)}
        assert _sidecar(tmp_path) == 3 * frame
        session.compact()
        assert _sidecar(tmp_path) == 2 * frame
        assert _blobs(tmp_path) == [("pixels", frame, 1)] * 2


def test_a_refused_file_does_not_hold_its_uid_within_the_same_call(
        tmp_path, monkeypatch):
    """Two files of one SOP Instance UID in **one** `ingest()` call, the
    first refused at linkage: the second is kept, not declined as a
    duplicate, because the refusal comes before the UID is recorded as
    held.

    The test above cannot see that: `held` is rebuilt from the graph at
    every call, so a second call never sees what the first call's refusal
    did to it. With `held[inst.sop_instance_uid] = inst` moved above the
    linkage, the test above stays green and this one is red (the second
    file is declined, `ingested == 0`)."""
    write_ct(tmp_path / "in" / "a.dcm", BAD, 943)
    write_ct(tmp_path / "in" / "b.dcm", "GOOD-943", 943)
    _refuse_the_linkage_of(monkeypatch, BAD)
    with Session(str(tmp_path / "s.db")) as session:
        summary = session.ingest(str(tmp_path / "in"))
        assert [os.path.basename(path) for path, _ in summary.failures] == ["a.dcm"]
        assert (summary.ingested, summary.declined) == (1, 0)
        assert [p.patient_id for p in session.store.patients] == ["GOOD-943"]


# -- #996: nothing live ------------------------------------------------------


def test_the_refused_file_alone_is_reclaimed(tmp_path, monkeypatch):
    """F1: the refused file is the only file. No blob row names a live
    instance, and the frame nothing names is still reclaimed."""
    write_ct(tmp_path / "in" / "a.dcm", BAD, 943)
    _refuse_the_linkage_of(monkeypatch, BAD)
    with Session(str(tmp_path / "s.db")) as session:
        summary = session.ingest(str(tmp_path / "in"))
        assert (summary.ingested, len(summary.failures)) == (0, 1)
        session.save(sync=True)
        assert _sidecar(tmp_path) > 0, "setup: the refused frame is in the file"
        # Red before #996: the early return on "no live row" left it.
        session.compact()
        assert _sidecar(tmp_path) == 0
        assert _blobs(tmp_path) == []


#: What `write_ct(..., "GOOD-996", 996)` names its one image.
IMAGE = f"{ROOT}.996.1.1"


def _pixel_less_beside(tmp_path):
    """A second instance of that image's series, with no pixels."""
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds.PatientID = "GOOD-996"
    ds.StudyInstanceUID = f"{ROOT}.996"
    ds.SeriesInstanceUID = f"{ROOT}.996.1"
    ds.SOPInstanceUID = f"{ROOT}.996.1.2"
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    del ds.PixelData
    ds.save_as(str(tmp_path / "in" / "x.dcm"))


@pytest.mark.parametrize("variant", ["instance", "patient", "beside-a-pixel-less"])
def test_an_image_removed_with_nothing_live_is_reclaimed(tmp_path, variant):
    """F2: the only image removed (its instance, or its whole patient), or
    removed beside an instance that holds no pixels. The third is why the
    early return is on "nothing to reclaim", not on "no instance"."""
    write_ct(tmp_path / "in" / "a.dcm", "GOOD-996", 996)
    if variant == "beside-a-pixel-less":
        _pixel_less_beside(tmp_path)
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "in"))
        session.save(sync=True)
        [(kind, frame, held)] = _blobs(tmp_path)
        assert (kind, held, _sidecar(tmp_path)) == ("pixels", 1, frame)
        if variant == "patient":
            session.store.patients.clear()
        else:
            [series] = session.store.patients[0].studies[0].series
            series.instances[:] = [i for i in series.instances
                                   if i.sop_instance_uid != IMAGE]
            assert len(series.instances) == (variant != "instance")
        session.save(sync=True)
        # The save drops the row with its instance; the bytes stay until a
        # compaction, and no row names them.
        assert (_blobs(tmp_path), _sidecar(tmp_path)) == ([], frame), "setup"
        # Red before #996: the frame stayed, `frame` bytes.
        session.compact()
        assert _sidecar(tmp_path) == 0
        assert _blobs(tmp_path) == []


def test_a_store_that_never_held_a_frame_is_left_as_it_is(tmp_path):
    """F3: nothing live, nothing orphaned, an empty file. The one case the
    early return is still for; the compaction has nothing to rewrite."""
    with Session(str(tmp_path / "s.db")) as session:
        session.save(sync=True)
        before = os.stat(str(tmp_path / "s_pixels.bin"))
        session.compact()
        after = os.stat(str(tmp_path / "s_pixels.bin"))
        assert (after.st_size, after.st_ino) == (0, before.st_ino)
        assert _blobs(tmp_path) == []


def test_a_file_ingested_after_the_reclaim_reads_back(tmp_path, monkeypatch):
    """F4: after a reclaim that left the file empty, the store appends and
    reads at the right offsets. A loader or offset left over from the
    reclaimed frame would read the wrong bytes or none."""
    write_ct(tmp_path / "in" / "a.dcm", BAD, 943)
    real = io_handlers.Patient
    _refuse_the_linkage_of(monkeypatch, BAD)
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "in"))
        session.save(sync=True)
        session.compact()
        assert _sidecar(tmp_path) == 0
        monkeypatch.setattr(io_handlers, "Patient", real)
        good = write_ct(tmp_path / "in2" / "b.dcm", "GOOD-996", 996)
        assert session.ingest(str(tmp_path / "in2")).ingested == 1
        session.save(sync=True)
        session.compact()
        [(kind, frame, held)] = _blobs(tmp_path)
        assert (kind, held, _sidecar(tmp_path)) == ("pixels", 1, frame)
        instance = _good_instance(session)
        instance.unload_pixel_data()
        np.testing.assert_array_equal(instance.get_pixel_data(),
                                      pydicom.dcmread(good).pixel_array)


def test_a_missing_sidecar_beside_orphan_rows_is_left_as_it_is(tmp_path):
    """F5 (review of #1235). No live row, an orphan row, and no sidecar
    file. Before #996 the early return on "no live row" answered `{}`
    here; #996's rule asked the file's size outside its guard and raised
    `FileNotFoundError`. A missing file holds nothing to reclaim, so the
    answer is `{}` again, the row is kept and no file is made."""
    write_ct(tmp_path / "in" / "a.dcm", "GOOD-996", 996)
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "in"))
        session.save(sync=True)
        with sqlite3.connect(str(tmp_path / "s.db")) as conn:
            conn.execute("DELETE FROM instances")
        conn.close()
        assert [held for _kind, _length, held in _blobs(tmp_path)] == [0], (
            "setup: one orphan row")
        os.remove(str(tmp_path / "s_pixels.bin"))
        assert session.store_backend.compact_sidecar() == {}
        assert not os.path.exists(str(tmp_path / "s_pixels.bin"))
        assert [held for _kind, _length, held in _blobs(tmp_path)] == [0]
