"""`Session.ingest()` holds text under pydicom's `datetime_conversion` (#1051).

Switched on, `pydicom.config.datetime_conversion` makes pydicom hand every
DA, DT and TM value over as a date or time object, and a SOP Instance UID
stated `DA` with it. The private bare importer, run in threads (3.14t, or
`ISOCENTER_FORCE_THREADS=1` on 3.12), then holds pydicom's objects for the
key and for every date and time in the graph.

`Session.ingest()` reads in its own spawned processes, which a switch set
in the caller's process does not reach, so it holds `str` on every build.
The owner left #1051 as documented on that ground (ruling 2026-11-25,
X8-Q10). This test is the guard for the claim: it fails the day
`Session.ingest()` reads in threads, or in any process the switch reaches.
"""
import pydicom
import pytest
from pydicom.data import get_testdata_file

from isocenter.session import DicomSession


@pytest.fixture
def datetime_conversion():
    before = pydicom.config.datetime_conversion
    pydicom.config.datetime_conversion = True
    try:
        yield
    finally:
        pydicom.config.datetime_conversion = before


def _key_stated_da(path):
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds[0x00080018] = pydicom.DataElement(0x00080018, "DA", "20230101")
    ds.file_meta.MediaStorageSOPInstanceUID = "20230101"
    ds.save_as(path)


def test_the_key_and_the_dates_are_held_as_text(tmp_path, datetime_conversion):
    src = tmp_path / "in"
    src.mkdir()
    _key_stated_da(str(src / "key_da.dcm"))
    # The switch is on in this process: pydicom's own read says so.
    assert not isinstance(
        pydicom.dcmread(str(src / "key_da.dcm")).SOPInstanceUID, str)

    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        summary = session.ingest(str(src))
        assert summary.failures == [] and summary.ingested == 1
        instances = [i for p in session.store.patients for st in p.studies
                     for se in st.series for i in se.instances]
        assert len(instances) == 1
        inst = instances[0]
        assert type(inst.sop_instance_uid) is str
        assert inst.sop_instance_uid == "20230101"
        assert type(inst.attributes["0008,0020"]) is str
        assert type(inst.attributes["0008,0030"]) is str
        session.save(sync=True)

    with DicomSession(persistence_file=db) as session:
        sops = [i.sop_instance_uid for p in session.store.patients
                for st in p.studies for se in st.series for i in se.instances]
    assert sops == ["20230101"]
