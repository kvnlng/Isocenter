"""A pass refuses an instance whose SOP Instance UID is not a `str`, by
count, before it scans or changes anything (#1038, owner ruling X10-Q5,
"Refuse the pass").

`Instance.sop_instance_uid` is a plain slot: a caller can assign a
`PersonName`, `bytes`, an `int` or `None`. #721 refuses such an instance at
the save, but a pass ran over it first. Measured on `main` at 43f0b887:
`audit()` and `anonymize()` (or `redact()`) moved the instance to a minted
`str` UID and recorded the old value under `_ISOCENTER_SOURCE_SOP_UID`, a
key the caller never set. A `PersonName` there made every later save raise
#775's `TypeError` naming that key; `bytes` and `int` were stored silently
and reopened as values that every reader of the key compares with a `str`,
so the record matched nothing.

Now `audit()`, `anonymize()` and `redact()` count such instances and raise
`ValueError` with the count, before any scan, status, UID or row. A `str`
subclass (pydicom's `UID`) is a `str` and runs as before. Where each check
sits is pinned below: `audit()` after its drain, so a standing failed save
is heard first (#941); `anonymize(findings)` before the project secret;
`redact()` before its no-rules return and before its drain.
"""
import json
import sqlite3

import numpy as np
import pydicom
import pytest
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import UID

from isocenter.entities import SOURCE_SOP_UID_ATTR
from isocenter.session import DicomSession

SERIAL = "X10-1038"
CT_CLASS = "1.2.840.10008.5.1.4.1.1.2"


def _message(call, count, done):
    return (f"{call}: {count} instance(s) hold a SOP Instance UID that is not "
            "a str (None, or a value of another type), and a pass finds, "
            "replaces and records an instance by that text, so nothing was "
            f"{done}. Give each one a str (instance.sop_instance_uid = ...) "
            "or remove it from its series.")


def _write_ct(path, sop):
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CT_CLASS
    meta.MediaStorageSOPInstanceUID = sop
    meta.TransferSyntaxUID = "1.2.840.10008.1.2.1"
    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = CT_CLASS
    ds.SOPInstanceUID = sop
    ds.StudyInstanceUID = "1.2.3.1038.1"
    ds.SeriesInstanceUID = "1.2.3.1038.2"
    ds.PatientID = "X10-1038"
    ds.PatientName = "Doe^Q"
    ds.Modality = "CT"
    ds.StudyDate = "20200101"
    ds.DeviceSerialNumber = SERIAL
    ds.Manufacturer = "X10"
    ds.ManufacturerModelName = "Probe"
    ds.Rows = ds.Columns = 32
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PixelData = (np.arange(1024, dtype=np.uint16) % 200 + 50).tobytes()
    ds.save_as(str(path), enforce_file_format=True)


def _config(tmp_path, machines=True):
    path = tmp_path / "c.yaml"
    text = "privacy_profile: basic\n"
    if machines:
        text += (f"machines:\n- serial_number: {SERIAL}\n"
                 "  redaction_zones: [{roi: [0, 4, 0, 4]}]\n")
    path.write_text(text, encoding="utf-8")
    return str(path)


def _session(tmp_path, machines=True):
    """Two CTs of one series, ingested and saved, under `basic` with a zone
    rule on their machine. Returns the session and its two instances."""
    src = tmp_path / "in"
    src.mkdir()
    _write_ct(src / "a.dcm", "1.2.3.1038.10")
    _write_ct(src / "b.dcm", "1.2.3.1038.11")
    session = DicomSession(str(tmp_path / "s.db"))
    assert session.ingest(str(src)).ingested == 2
    session.load_config(_config(tmp_path, machines))
    session.save(sync=True)
    return (session, *_instances(session))


def _instances(session):
    return [i for p in session.store.patients for st in p.studies
            for se in st.series for i in se.instances]


def _entities(session):
    for p in session.store.patients:
        yield p
        for st in p.studies:
            yield st
            for se in st.series:
                yield se
                yield from se.instances


def _state(session):
    """Every entity's revision and raw status, and every instance's UID."""
    return ([(e._revision, getattr(e, "_phi_status", None))
             for e in _entities(session)],
            [i.sop_instance_uid for i in _instances(session)])


VALUES = [
    pytest.param(lambda uid: pydicom.valuerep.PersonName(uid), id="PersonName"),
    pytest.param(lambda uid: uid.encode("ascii"), id="bytes"),
    pytest.param(lambda uid: 7, id="int"),
    pytest.param(lambda uid: None, id="None"),
]

PASSES = [
    pytest.param("audit", id="audit"),
    pytest.param("anonymize", id="anonymize-blind"),
    pytest.param("anonymize-findings", id="anonymize-findings"),
    pytest.param("anonymize-empty", id="anonymize-empty"),
    pytest.param("redact", id="redact"),
]

#: The call each pass is refused under, and what the message says nothing was.
#: A blind `anonymize()` is refused by the `audit()` it starts with.
SPOKEN = {
    "audit": ("audit()", "scanned"),
    "anonymize": ("audit()", "scanned"),
    "anonymize-findings": ("anonymize()", "changed"),
    "anonymize-empty": ("anonymize()", "changed"),
    "redact": ("redact()", "redacted"),
}


def _run(session, step, findings=None):
    if step == "audit":
        return session.audit()
    if step == "anonymize":
        return session.anonymize()
    if step == "anonymize-findings":
        return session.anonymize(findings)
    if step == "anonymize-empty":
        return session.anonymize([])
    return session.redact(show_progress=False)


@pytest.mark.parametrize("make", VALUES)
@pytest.mark.parametrize("step", PASSES)
def test_a_pass_refuses_by_count_before_it_changes_anything(tmp_path, make, step):
    session, victim, other = _session(tmp_path)
    try:
        findings = session.audit() if step == "anonymize-findings" else None
        source = victim.sop_instance_uid
        value = make(source)
        victim.sop_instance_uid = value
        before = _state(session)
        # Red on 43f0b887: no exception; the pass moved the instance to a
        # minted UID and recorded `value` under _ISOCENTER_SOURCE_SOP_UID
        # (audit alone ran the scan and recorded statuses).
        with pytest.raises(ValueError) as refused:
            _run(session, step, findings)
        call, done = SPOKEN[step]
        assert str(refused.value) == _message(call, 1, done)
        assert victim.sop_instance_uid is value
        assert SOURCE_SOP_UID_ATTR not in victim.attributes
        assert SOURCE_SOP_UID_ATTR not in other.attributes
        assert _state(session) == before
    finally:
        victim.sop_instance_uid = source
        session.close()


def test_the_count_is_every_instance_and_names_no_value(tmp_path):
    session, victim, other = _session(tmp_path)
    try:
        sources = victim.sop_instance_uid, other.sop_instance_uid
        victim.sop_instance_uid = b"1.2.3.1038.10"
        other.sop_instance_uid = pydicom.valuerep.PersonName("Doe^Q")
        with pytest.raises(ValueError) as refused:
            session.audit()
        text = str(refused.value)
        assert text == _message("audit()", 2, "scanned")
        assert "1038.10" not in text and "Doe" not in text
    finally:
        victim.sop_instance_uid, other.sop_instance_uid = sources
        session.close()


@pytest.mark.parametrize("step", ["audit", "anonymize", "redact"])
def test_the_pass_runs_once_a_str_is_given_back(tmp_path, step):
    session, victim, _ = _session(tmp_path)
    try:
        source = victim.sop_instance_uid
        victim.sop_instance_uid = 7
        with pytest.raises(ValueError):
            _run(session, step)
        victim.sop_instance_uid = source
        _run(session, step)
        session.save(sync=True)
    finally:
        session.close()


def test_a_pydicom_uid_is_a_str_and_is_recorded_as_before(tmp_path):
    """Control (C3): a `str` subclass passes the refusal and is recorded as
    the source UID, as any `str` is. Kills `type(x) is str`."""
    session, victim, _ = _session(tmp_path)
    try:
        source = victim.sop_instance_uid
        victim.sop_instance_uid = UID(source)
        session.anonymize()
        assert victim.sop_instance_uid != source
        assert victim.attributes[SOURCE_SOP_UID_ATTR] == source
        session.save(sync=True)
    finally:
        session.close()


class _Heard(Exception):
    """What a patched step raises, to show it ran before the refusal."""


def test_audit_hears_a_failed_background_save_before_it_refuses(tmp_path, monkeypatch):
    """After the drain: a standing failed save (#941) is heard first, as it
    is for every other refusal `audit()` makes."""
    session, victim, _ = _session(tmp_path)
    try:
        source = victim.sop_instance_uid
        victim.sop_instance_uid = 7

        def failed():
            raise _Heard

        monkeypatch.setattr(session.persistence_manager, "flush", failed)
        with pytest.raises(_Heard):
            session.audit()
        monkeypatch.undo()
    finally:
        victim.sop_instance_uid = source
        session.close()


def test_anonymize_with_findings_refuses_before_the_secret(tmp_path, monkeypatch):
    """Before the project secret is read: that read can mint a secret into a
    store that never had one, which is a write."""
    session, victim, _ = _session(tmp_path)
    try:
        findings = session.audit()
        source = victim.sop_instance_uid
        victim.sop_instance_uid = 7

        def secret(*args, **kwargs):
            raise _Heard

        monkeypatch.setattr(session.store_backend, "_project_secret_for_use", secret)
        with pytest.raises(ValueError):
            session.anonymize(findings)
        monkeypatch.undo()
    finally:
        victim.sop_instance_uid = source
        session.close()


def test_redact_refuses_before_its_drain(tmp_path, monkeypatch):
    session, victim, _ = _session(tmp_path)
    try:
        source = victim.sop_instance_uid
        victim.sop_instance_uid = 7

        def drained():
            raise _Heard

        monkeypatch.setattr(session.persistence_manager, "flush", drained)
        with pytest.raises(ValueError):
            session.redact(show_progress=False)
        monkeypatch.undo()
    finally:
        victim.sop_instance_uid = source
        session.close()


def test_redact_with_no_rules_refuses_too(tmp_path):
    """Before the no-rules return: a pass that redacts nothing is still a
    pass, and says so the same way."""
    session, victim, _ = _session(tmp_path, machines=False)
    try:
        source = victim.sop_instance_uid
        victim.sop_instance_uid = 7
        with pytest.raises(ValueError) as refused:
            session.redact(show_progress=False)
        assert str(refused.value) == _message("redact()", 1, "redacted")
    finally:
        victim.sop_instance_uid = source
        session.close()


def test_a_stored_record_that_is_not_text_still_loads(tmp_path):
    """Control (C4): a store that already holds an `int` under the source
    key (as a 1.0.x pass could write) opens, and the record is kept as it is
    held. The refusal is on the way in; nothing is migrated."""
    session, victim, _ = _session(tmp_path)
    uid = victim.sop_instance_uid
    session.close()
    with sqlite3.connect(str(tmp_path / "s.db")) as conn:
        (raw,) = conn.execute(
            "SELECT attributes_json FROM instances WHERE sop_instance_uid = ?",
            (uid,)).fetchone()
        held = json.loads(raw)
        held[SOURCE_SOP_UID_ATTR] = 7
        conn.execute(
            "UPDATE instances SET attributes_json = ? WHERE sop_instance_uid = ?",
            (json.dumps(held), uid))
    with DicomSession(str(tmp_path / "s.db")) as session:
        (inst,) = [i for i in _instances(session) if i.sop_instance_uid == uid]
        assert inst.attributes[SOURCE_SOP_UID_ATTR] == 7
