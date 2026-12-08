"""The identity lock's replacement refusal over a patient part of which
`anonymize()` wrote counts what it found, and no longer says "there is no
original identity left to stash" of an instance that holds every original
(#1069; #594's treatment, owner ruling Q5 A of 2026-10-10; the re-lock arm
by owner ruling X9-Q5 "Count, no path", 2026-12-02).

A patient is de-identified, and a new series of its study is ingested
afterwards under the source Patient ID: since #1072 it joins the `ANON_`
patient. `lock_identities(<ANON_ id>)` refuses, as it must: the passed
instance holds `ANONYMIZED` and the pseudonym. But the sentence said the
patient had no original identity left, which is false of the late
instance, and the lock it advised (`tags_to_lock=['0010,0040']`) goes
through while stashing name, ID, birth date and Accession Number for no
instance (measured on `main` at 43f0b887, `X9/arch/p1/probe_a.*.log`).

Now, where some instance still holds an original in a tag the advice
drops, the refusal counts per instance: on how many a pass replaced,
emptied or removed one of those tags (that instance's own record, or a
replacement constant), of how many, and on how many one still holds an
original. The first lock says its advice stashes those tags for no
instance. The re-lock (the patient already carries a token of ours, the
documented order) gives the same counts and advises no path: the only one
that runs (restore, lock, pass) writes the token's group 0010 over the late
instance's own values (`X9/arch/r2/probe_h2.*.log`). A patient no instance
of which holds an original in a dropped tag keeps the sentence it had, byte
for byte (`test_the_replacement_refusal_names_the_lock_that_works.py`,
`test_a_relock_cannot_lose_a_held_identity.py`,
`test_a_lock_refusal_names_no_patient.py` and
`test_a_batch_lock_locks_every_patient_or_none.py` pin it whole, and are
unchanged).

The sentences carry counts and tags only: no name, ID, UID, Accession
Number, date, or `ANON_` hash. "Whether the patient is refused and how
many instances a pass reached are two questions" (review of #1061): the
counts read each instance's own record, never the patient-level vouch.

**Why this file imports what it does.** `isocenter.session` is named, so
its probe row is charged; `isocenter.entities` builds the hand-made
graphs.
"""
import ast
import re
from datetime import date

import numpy as np
import pydicom
import pytest

from isocenter.entities import Instance, Patient, Series, Study
from isocenter.session import DicomSession

from support.ct_small_files import study_uid, write_ct

PID, NAME = "MRN-1069-QV", "Pemberton^Aurelia"
BIRTH = "19580214"
ACC_A, ACC_B, ACC_C = "ACC-1069-A", "ACC-1069-B", "ACC-1069-C"
NAME_TAG, ID_TAG, BIRTH_TAG, SEX, ACC = (
    "0010,0010", "0010,0020", "0010,0030", "0010,0040", "0008,0050")
SEQ = "0400,0500"
SUFFIX = "1069"
TAIL = "; the token this call would have written is unchanged."
DEFAULT_DROPPED = [NAME_TAG, ID_TAG, BIRTH_TAG, ACC]


def counted(tag, shown, dropped, written, total, holding, rest, relock=False):
    """The replacement refusal over a patient some instance of which still
    holds an original in a tag the advice drops."""
    one = len(dropped) == 1
    named = dropped[0] if one else "one or more of " + ", ".join(dropped)
    text = (f"lock_identities: this patient already carries a replacement in "
            f"{tag} ({shown}). anonymize() replaced, emptied or removed {named} "
            f"on {written} of this patient's {total} instances, and "
            f"{'it' if one else 'one or more of them'} still holds an original "
            f"on {holding}, "
            + ("so the lock would stash an original for some instances and none "
               "for others. " if one else
               "so the lock would not stash an original in each of them for "
               "every instance. "))
    if relock:
        return (text + "Lock identities before anonymize(), and do not re-lock "
                "a patient after it" + TAIL)
    if not rest:
        return text + "tags_to_lock names no other tag, so there is nothing else to lock" + TAIL
    return (text + f"To lock this patient now without {'it' if one else 'them'}, "
            f"call lock_identities(<its Patient ID>, tags_to_lock={rest!r}), which "
            f"stashes {'it' if one else 'them'} for no instance: a value "
            f"{'it still holds' if one else 'they still hold'} would be in no "
            "token, and could not be recovered if a later anonymize() replaces, "
            "empties or removes it there too" + TAIL)


def uncounted(tag, shown, dropped, rest):
    """The first-lock sentence as it has been since #593: unchanged."""
    return (f"lock_identities: this patient already carries a replacement in "
            f"{tag} ({shown}), so there is no original identity left to stash. "
            f"Lock identities before anonymize(). To lock this patient now "
            f"without {', '.join(dropped)}, call lock_identities(<its Patient ID>, "
            f"tags_to_lock={rest!r})" + TAIL)


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _session(tmp_path):
    session = DicomSession(str(tmp_path / "s.db"))
    session.enable_reversible_anonymization(str(tmp_path / "k.key"))
    return session


def _instances(patient):
    return [inst for st in patient.studies for se in st.series
            for inst in se.instances]


def _late(path, accession, series=9, sop=1):
    """A new series of study `SUFFIX`, under the source ID, holding every
    original."""
    write_ct(path, PID, SUFFIX, name=NAME, accession=accession)
    ds = pydicom.dcmread(str(path))
    ds.PatientBirthDate = BIRTH
    ds.SeriesInstanceUID = f"{study_uid(SUFFIX)}.{series}"
    ds.SOPInstanceUID = f"{study_uid(SUFFIX)}.{series}.{sop}"
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.save_as(str(path))


def _first(path):
    write_ct(path, PID, SUFFIX, name=NAME, accession=ACC_A)
    ds = pydicom.dcmread(str(path))
    ds.PatientBirthDate = BIRTH
    ds.save_as(str(path))


def _secrets(patient, message):
    """No value of either file, and nothing the pass wrote in their place
    but the quoted replacement constant."""
    secrets = {PID, NAME, "Pemberton", "Aurelia", BIRTH, ACC_A, ACC_B, ACC_C,
               study_uid(SUFFIX), patient.patient_id, patient.patient_id[5:]}
    for inst in _instances(patient):
        secrets |= {inst.sop_instance_uid, inst.attributes.get("0020,000e") or ""}
    secrets.discard("")
    for secret in secrets:
        assert secret not in message, secret


def _advised(message):
    [found] = re.findall(r"tags_to_lock=(\[[^\]]*\])\)", message)
    return ast.literal_eval(found)


# ---------------------------------------------------------------------------
# Through the pipeline
# ---------------------------------------------------------------------------

def test_a_late_series_of_a_passed_patient_is_refused_in_counts(tmp_path):
    """The measured shape, through `ingest -> audit -> anonymize -> ingest`,
    so the records the counts read are a pass's. One patient (#1072), two
    instances: the passed one holds `ANONYMIZED` and the pseudonym, the
    late one every original. Asserted whole: 1 of 2 written, 1 holding,
    the four dropped tags and the advised list. Nothing is written. Red
    before the fix: "so there is no original identity left to stash".

    Then the advised call, made as written: it locks both instances, and
    each token holds the one tag it names, so the late series' name, ID,
    birth date and Accession Number are in no token, as the sentence
    says."""
    _first(tmp_path / "a" / "a.dcm")
    _late(tmp_path / "b" / "b.dcm", ACC_B)
    with _session(tmp_path) as session:
        session.ingest(str(tmp_path / "a"))
        session.anonymize(session.audit())
        session.save(sync=True)
        session.ingest(str(tmp_path / "b"))
        [patient] = session.store.patients
        assert patient.patient_id.startswith("ANON_")
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(patient.patient_id)
        message = str(raised.value)
        assert message == counted(NAME_TAG, "'ANONYMIZED'", DEFAULT_DROPPED,
                                  1, 2, 1, [SEX])
        assert all(SEQ not in inst.sequences for inst in _instances(patient))
        _secrets(patient, message)

        result = session.lock_identities(patient.patient_id,
                                         tags_to_lock=_advised(message))
        assert len(result) == 2
        rs = session.reversibility_service
        for inst in _instances(patient):
            assert sorted(rs.recover_original_data(inst)) == [SEX]


def test_two_late_instances_of_one_value_set_are_both_counted(tmp_path):
    """Two late instances share one record (one value-set): holding is 2,
    of 3. Kills the counts taken per value-set."""
    _first(tmp_path / "a" / "a.dcm")
    _late(tmp_path / "b" / "b1.dcm", ACC_B, sop=1)
    _late(tmp_path / "b" / "b2.dcm", ACC_B, sop=2)
    with _session(tmp_path) as session:
        session.ingest(str(tmp_path / "a"))
        session.anonymize(session.audit())
        session.save(sync=True)
        session.ingest(str(tmp_path / "b"))
        [patient] = session.store.patients
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(patient.patient_id)
        assert str(raised.value) == counted(NAME_TAG, "'ANONYMIZED'",
                                            DEFAULT_DROPPED, 1, 3, 2, [SEX])


def test_the_batch_numbers_the_counted_refusal(tmp_path):
    """`lock_identities_batch` carries the counted sentence under its
    `[1 of 1]` (one patient found: #1072 made no empty patient)."""
    _first(tmp_path / "a" / "a.dcm")
    _late(tmp_path / "b" / "b.dcm", ACC_B)
    with _session(tmp_path) as session:
        session.ingest(str(tmp_path / "a"))
        session.anonymize(session.audit())
        session.save(sync=True)
        session.ingest(str(tmp_path / "b"))
        [patient] = session.store.patients
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities_batch([patient.patient_id])
    message = str(raised.value)
    assert message.startswith("lock_identities: 1 of 1 patients cannot be locked")
    assert message.endswith("\n[1 of 1] " + counted(
        NAME_TAG, "'ANONYMIZED'", DEFAULT_DROPPED, 1, 2, 1, [SEX]))


def test_a_relock_in_the_documented_order_counts_and_advises_no_path(tmp_path):
    """X9-Q5 "Count, no path". Locked before `anonymize()`, then the late
    series: the re-lock refuses with the same counts and today's re-lock
    advice, and names no `recover_patient_identity` path (the restore
    would write the token's group 0010 over the late instance's own
    values). Red before the fix: "so there is no original identity left
    to stash"."""
    _first(tmp_path / "a" / "a.dcm")
    _late(tmp_path / "b" / "b.dcm", ACC_B)
    with _session(tmp_path) as session:
        session.ingest(str(tmp_path / "a"))
        session.lock_identities(PID)
        session.anonymize(session.audit())
        session.save(sync=True)
        session.ingest(str(tmp_path / "b"))
        [patient] = session.store.patients
        tokens = [inst.sequences.get(SEQ) for inst in _instances(patient)]
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(patient.patient_id)
        message = str(raised.value)
        assert message == counted(NAME_TAG, "'ANONYMIZED'", DEFAULT_DROPPED,
                                  1, 2, 1, [SEX], relock=True)
        assert "recover_patient_identity" not in message
        assert [inst.sequences.get(SEQ) for inst in _instances(patient)] == tokens
        _secrets(patient, message)


# ---------------------------------------------------------------------------
# What is counted (hand-built)
# ---------------------------------------------------------------------------

def _hand(session, specs, patient_name=NAME):
    """One patient, one study and series per spec; a spec is the
    instance's attributes, `"pass": {tag: value}` the values a pass wrote
    there (record first, then the write), and `"no": [tags]` the copies
    the instance does not hold."""
    patient = Patient(PID, patient_name)
    made = []
    for n, spec in enumerate(specs, start=1):
        spec = dict(spec)
        wrote = spec.pop("pass", {})
        absent = spec.pop("no", [])
        study = Study(f"ST_1069_{n}", date(2023, 1, n))
        series = Series(f"SE_1069_{n}", "CT", n)
        inst = Instance(f"SOP_1069_{n}", "1.2.840.10008.5.1.4.1.1.2", 1)
        inst.file_path = None
        for tag, value in {NAME_TAG: NAME, ID_TAG: PID, **spec}.items():
            if tag not in absent:
                inst.set_attr(tag, value)
        for tag, value in wrote.items():
            inst.record_remediation(tag, value)
            inst.set_attr(tag, value)
        inst.set_pixel_data(np.zeros((8, 8), dtype=np.uint16))
        series.instances.append(inst)
        study.series.append(series)
        patient.studies.append(study)
        made.append(inst)
    session.store.patients.append(patient)
    return made


def test_an_original_in_a_tag_the_advice_keeps_is_not_counted(tmp_path):
    """One instance: its name a pass's `ANONYMIZED`, its sex as the
    source wrote it. Sex is not dropped, so nothing is left out and the
    sentence is the one it was, byte for byte. Kills the holding count
    read over every tag `tags_to_lock` names."""
    with _session(tmp_path) as session:
        made = _hand(session, [{SEX: "F", "pass": {NAME_TAG: "ANONYMIZED"}}])
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(PID, tags_to_lock=[NAME_TAG, SEX])
        assert str(raised.value) == uncounted(NAME_TAG, "'ANONYMIZED'",
                                              [NAME_TAG], [SEX])
        assert all(SEQ not in inst.sequences for inst in made)


def test_a_name_taken_from_a_patient_a_pass_wrote_is_in_neither_count(tmp_path):
    """The #1061 trap, on this refusal. The patient's name is a rule's
    `value:` output, `Project-X`; instance 1 holds it with its record,
    instance 2 holds no name (the lock would stash the patient's, which
    instance 1's record vouches for), instance 3 holds an original. One
    written (instance 1's own record), one holding (instance 3). Instance
    2 is in neither: its own record says nothing. Kills the written count
    read through the patient-level vouch, which says 2 of 3."""
    with _session(tmp_path) as session:
        _hand(session, [{"pass": {NAME_TAG: "Project-X"}},
                        {"no": [NAME_TAG]},
                        {NAME_TAG: "Other^Original"}],
              patient_name="Project-X")
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(PID, tags_to_lock=[NAME_TAG, ID_TAG])
        assert str(raised.value) == counted(NAME_TAG, "'Project-X'", [NAME_TAG],
                                            1, 3, 1, [ID_TAG])
        assert "Other^Original" not in str(raised.value)


def test_an_instance_a_pass_reached_and_that_holds_an_original_is_in_both(tmp_path):
    """Instance 1: its name `ANONYMIZED` by a pass, its Accession Number
    the source's. Instance 2: its Accession Number emptied by a pass, its
    name the source's. Each is one a pass reached and one that still
    holds an original in a dropped tag: 2 of 2, and 2. The two counts
    need not add up to the total."""
    with _session(tmp_path) as session:
        _hand(session, [{ACC: ACC_A, "pass": {NAME_TAG: "ANONYMIZED"}},
                        {ACC: ACC_B, "pass": {ACC: ""}}])
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(PID, tags_to_lock=[NAME_TAG, ID_TAG, ACC])
        assert str(raised.value) == counted(NAME_TAG, "'ANONYMIZED'",
                                            [NAME_TAG, ACC], 2, 2, 2, [ID_TAG])


def test_with_no_other_tag_the_counted_refusal_says_so(tmp_path):
    """`tags_to_lock` names only the replaced tag: counted, and no list is
    advised because none is left."""
    with _session(tmp_path) as session:
        _hand(session, [{"pass": {NAME_TAG: "ANONYMIZED"}}, {}])
        with pytest.raises(RuntimeError) as raised:
            session.lock_identities(PID, tags_to_lock=[NAME_TAG])
        assert str(raised.value) == counted(NAME_TAG, "'ANONYMIZED'", [NAME_TAG],
                                            1, 2, 1, [])
        assert "tags_to_lock=" not in str(raised.value)
