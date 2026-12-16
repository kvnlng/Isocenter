"""A lower-case Code String is written as held, with no pydicom warning
(#603).

PS3.5 6.2 allows upper-case letters, digits, space and underscore in a
CS. A source's `Modality` of `ct` or `PatientSex` of `m` is written as the
source held it (owner ruling of 2026-10-10, kept by Q6 of 2026-12-15:
nothing is lost or misread). Until this change pydicom validated the value
when `_merge` built the element, under `reading_validation_mode` (WARN;
`add_new` builds its `DataElement` with that default, and
`writing_validation_mode` is never read on this path), and its `UserWarning` reached the terminal from a process worker and the
caller's `warnings` stream from `write_tree()` under threads (3.14t).

`_merge` builds a CS element with `validation_mode=IGNORE`, as #740 does
for its raw reads, and never with `catch_warnings`, which edits the
process-wide filters while `_merge` runs on threads.
"""
import os
import warnings

import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.dataset import Dataset

from isocenter.entities import DicomItem, DicomSequence
from isocenter.io_handlers import DicomExporter
from isocenter.session import DicomSession as Session

ROOT = "1.2.826.0.1.3680043.10.603"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _cs_warnings(caught):
    return [str(w.message) for w in caught
            if "VR CS" in str(w.message)]


def test_merge_writes_a_lower_case_modality_with_no_warning():
    """Red before: two `UserWarning`s, `Invalid value for VR CS: 'ct'` and
    `'m'`."""
    ds = Dataset()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        DicomExporter._merge(ds, {"0008,0060": "ct", "0010,0040": "m",  # pylint: disable=protected-access
                                  "0008,0008": ["original", "PRIMARY"]})
    assert _cs_warnings(caught) == []
    assert ds.Modality == "ct"
    assert ds.PatientSex == "m"
    assert list(ds.ImageType) == ["original", "PRIMARY"]


def test_merge_writes_a_lower_case_modality_under_reading_raise(monkeypatch):
    """The setting `add_new` read: under `reading_validation_mode = RAISE`
    pydicom refused `ct` and the element was lost (measured in review with
    a `DATA_LOSS` row); built with validation off, it is written as held.
    `writing_validation_mode` is never read on this path."""
    monkeypatch.setattr(pydicom.config.settings, "reading_validation_mode",
                        pydicom.config.RAISE)
    ds = Dataset()
    DicomExporter._merge(ds, {"0008,0060": "ct"})  # pylint: disable=protected-access
    assert ds.Modality == "ct"


def test_a_lower_case_code_string_in_a_sequence_item_is_quiet():
    """The nested arm, which calls `_merge` for each item."""
    item = DicomItem()
    item.set_attr("0008,0060", "ct")
    ds = Dataset()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        DicomExporter._merge_sequences(  # pylint: disable=protected-access
            ds, {"0008,1032": DicomSequence(tag="0008,1032", items=[item])},
            [])
    assert _cs_warnings(caught) == [], [str(w.message) for w in caught]
    assert ds[0x00081032].value[0][0x00080060].value == "ct"


def test_another_vr_still_warns():
    """Guard: only CS is built with validation off. A Date that is not a
    date still draws pydicom's warning, so no other signal is hidden."""
    ds = Dataset()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        DicomExporter._merge(ds, {"0008,0020": "2024-01-02x"})  # pylint: disable=protected-access
    assert [w for w in caught if "VR DA" in str(w.message)], [
        str(w.message) for w in caught]


def _lower_case_source(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds.Modality = "ct"
    ds.PatientSex = "m"
    ds.save_as(str(src / "a.dcm"))
    return str(src)


def _written(out):
    [path] = [os.path.join(r, f) for r, _d, files in os.walk(str(out))
              for f in files if f.endswith(".dcm")]
    return pydicom.dcmread(path)


def test_the_held_text_is_written(tmp_path):
    """Guard: the bytes are the source's."""
    config = tmp_path / "none.yaml"
    config.write_text("privacy_profile: none\n", encoding="utf-8")
    with Session(str(tmp_path / "s.db")) as session:
        session.load_config(str(config))
        session.ingest(_lower_case_source(tmp_path))
        session.export(str(tmp_path / "out"), use_compression=False,
                       show_progress=False)
    written = _written(tmp_path / "out")
    assert written.get_item(0x00080060).value == b"ct"
    assert written.get_item(0x00100040).value == b"m "


def test_write_tree_under_threads_puts_no_cs_warning_on_the_callers_stream(
        tmp_path):
    """Red before (3.14t measured; any build under threads): pydicom's two
    warnings on the caller's stream."""
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(_lower_case_source(tmp_path))
        patients = session.store.patients
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for patient in patients:
                DicomExporter.write_tree(patient, str(tmp_path / "out"),
                                         show_progress=False)
    assert _cs_warnings(caught) == []
    assert _written(tmp_path / "out").Modality == "ct"
