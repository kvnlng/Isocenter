"""A configuration may name the root a project's replacement UIDs are
minted under (`uid_root`, #858, CONFIG_VERSION 2.1).

Measured at `main` 52f74724 on 3.12.14 and 3.14.7t (the X13 brief,
premises 858-1 to 858-5): there was no root; every replacement was
`2.25.` and a 128-bit version-8 UUID, recognised by that shape alone; the
lost-secret refusal counted `2.25.` UIDs only.

The owner's rulings of 2026-12-14 (the X13 brief's questions):

- **Q1 A.** Recognition is root-agnostic: a keyed 40-bit check over the
  last component, whatever the prefix. A store whose root changes leaves
  its earlier replacements alone, and `uid_root` is not in the v1 policy
  fingerprint.
- **Q2 A.** A UID generated for a missing value (`uids.generated_uid`)
  stays `2.25.` and unkeyed; under `basic` the scan then replaces it.
- **Q3 A.** The root is at most 31 characters: it leaves at least 33
  digits, which hold at least 64 digest bits beside the 40-bit check.
- **Q4 A.** One trailing period is stripped at every door, and `save()`
  writes the root without it.
"""
import sqlite3

import pydicom
import pytest
import yaml

from isocenter import privacy
from isocenter.configuration import IsocenterConfiguration
from isocenter.privacy import (_redaction_uid_for, _replacement_uid_for,
                               _uid_is_minted)
from isocenter.session import DicomSession

from support.project_secret import FIXED_A, FIXED_B, load_fixed_secret
from test_uids_are_replaced_by_the_project_secret import (
    CT_SMALL_SOP, _ct, _exported, _ui_elements, _values)

#: 30 characters, as the requester's own root (858-4), invented under the
#: 2.999 example arc (owner ruling R3 on X13a: no example names a real
#: organisation's arc).
ROOT = "2.999.858000000000000000000001"
#: 31 characters: the longest root accepted.
LONGEST = "2.999.8580000000000000000000001"
OTHER_ROOT = "2.999.8888"
UI_GRAMMAR = r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*"
#: A machine rule covering `_ct`'s serial, so `redact()` has work.
MACHINES = ("machines:\n- serial_number: L10-SN\n"
            "  redaction_zones: [{roi: [0, 4, 0, 4]}]\n")
SOURCES = ("1.2.3.99.80", "1.2.3.99.81", "1.2.3.99.82", "1.2.3.99.83",
           "1.2.3.99.84")


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")


def _config(tmp_path, root=ROOT, name="c.yaml", extra=""):
    path = tmp_path / name
    line = f'uid_root: "{root}"\n' if root is not None else ""
    path.write_text(f"privacy_profile: basic\n{line}{extra}", encoding="utf-8")
    return str(path)


@pytest.fixture
def src(tmp_path):
    folder = tmp_path / "src"
    folder.mkdir()
    _ct(folder / "a.dcm", SOURCES[1], study=SOURCES[0], series=SOURCES[2],
        frame=SOURCES[3], refs=(SOURCES[4],))
    return folder


def _anonymized(session, src, config, secret=FIXED_A):
    load_fixed_secret(session, secret=secret)
    session.ingest(str(src))
    session.load_config(config)
    session.audit()
    session.anonymize()


def _the_file(out):
    (ds,) = _exported(out).values()
    return ds


def _uids(ds):
    return (ds.StudyInstanceUID, ds.SOPInstanceUID, ds.SeriesInstanceUID,
            ds.FrameOfReferenceUID,
            ds.ReferencedImageSequence[0].ReferencedSOPInstanceUID)


# -- minting --------------------------------------------------------------

def test_no_root_mints_as_before():
    """A pin: the literal `test_uids_are_replaced_by_the_project_secret`
    pins at 52f74724, with and without the keyword."""
    before = "2.25.72143901791669322985000875885226733249"
    assert _replacement_uid_for(CT_SMALL_SOP, FIXED_A) == before
    assert _replacement_uid_for(CT_SMALL_SOP, FIXED_A, root=None) == before


def test_a_root_mint_is_pinned():
    """Computed once from the implementation and pasted: a change to the
    digest width, the check or the order is red here."""
    minted = _replacement_uid_for(CT_SMALL_SOP, FIXED_A, root=ROOT)
    assert minted == PINNED_ROOT_UID
    assert _redaction_uid_for(CT_SMALL_SOP, "0" * 32, FIXED_A,
                              root=ROOT) == PINNED_REDACTED_ROOT_UID


#: `_replacement_uid_for(CT_SMALL_SOP, FIXED_A, root=ROOT)` and the
#: redacted kind under zones hash `"0" * 32`.
PINNED_ROOT_UID = "2.999.858000000000000000000001.137603572448098599467349141197147"
PINNED_REDACTED_ROOT_UID = "2.999.858000000000000000000001.255760461211130393973033355512124"
#: Under a short root the digest is capped at 128 bits with the check
#: (`privacy._root_bits`' `min(128, ...)`), as a `2.25.` UUID is.
PINNED_SHORT_ROOT_UID = "2.999.72143901791668718517479382539592768569"


def test_a_short_root_mints_a_128_bit_number():
    """Kills the clamp in `_root_bits` removed (M3): uncapped, "2.999"
    leaves 58 digits, and the number would carry 192 bits."""
    minted = _replacement_uid_for(CT_SMALL_SOP, FIXED_A, root="2.999")
    assert minted == PINNED_SHORT_ROOT_UID
    assert 120 < int(minted.rsplit(".", 1)[1]).bit_length() <= 128
    assert _uid_is_minted(minted, FIXED_A)


def test_the_2_25_arc_is_not_read_as_a_root():
    """Kills the 2.25 exclusion in `_root_uid_parts` dropped (M2): a
    root number moved under `2.25.` would verify as a root UID there.
    The short root's number fits a 2.25 UUID's width, so only the
    exclusion keeps it out."""
    number = PINNED_SHORT_ROOT_UID.rsplit(".", 1)[1]
    assert privacy._root_uid_parts(PINNED_SHORT_ROOT_UID) is not None
    assert privacy._root_uid_parts(f"2.25.{number}") is None
    assert not _uid_is_minted(f"2.25.{number}", FIXED_A)


@pytest.mark.parametrize("root", ["1.2", "2.999.123",
                                  ROOT, LONGEST])
def test_a_root_uid_is_ui_grammar_within_sixty_four(root):
    for text in ("1.2.3", CT_SMALL_SOP, "x" * 200):
        minted = _replacement_uid_for(text, FIXED_A, root=root)
        assert minted.startswith(root + ".")
        assert len(minted) <= 64
        assert pydicom.uid.UID(minted).is_valid, minted
        import re
        assert re.fullmatch(UI_GRAMMAR, minted), minted
        assert _uid_is_minted(minted, FIXED_A)
        assert not _uid_is_minted(minted, FIXED_B)


def test_a_root_mint_is_keyed_on_the_value_alone():
    one = _replacement_uid_for("1.2.3", FIXED_A, root=ROOT)
    assert one == _replacement_uid_for("1.2.3", FIXED_A, root=ROOT)
    assert one != _replacement_uid_for("1.2.4", FIXED_A, root=ROOT)
    assert one != _replacement_uid_for("1.2.3", FIXED_B, root=ROOT)
    assert _redaction_uid_for("1.2.3", "h", FIXED_A, root=ROOT) != one


def test_recognition_does_not_depend_on_the_root():
    """Q1 A: a UID minted under any root verifies under its secret, and
    the check is over the last component: a flipped bit does not."""
    minted = _replacement_uid_for("1.2.3", FIXED_A, root=ROOT)
    assert _uid_is_minted(minted, FIXED_A)
    head, last = minted.rsplit(".", 1)
    assert not _uid_is_minted(f"{head}.{int(last) ^ 1}", FIXED_A)
    assert not _uid_is_minted(f"{head}.0{last}", FIXED_A), "leading zero"
    assert not _uid_is_minted(minted + " ", FIXED_A)
    # The same number under the 2.25 arc is not a version-8 UUID.
    assert not _uid_is_minted(f"2.25.{last}", FIXED_A)
    # A source UID is not minted.
    assert not _uid_is_minted(CT_SMALL_SOP, FIXED_A)


# -- the key ------------------------------------------------------------------

@pytest.mark.parametrize("given, held", [
    (ROOT, ROOT), (ROOT + ".", ROOT), (LONGEST + ".", LONGEST), ("1.2", "1.2"),
    (None, None)])
def test_a_root_loads(tmp_path, given, held):
    """Q4 A: one trailing period is stripped."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.load_config(_config(tmp_path, root=given))
        assert session.configuration.uid_root == held


@pytest.mark.parametrize("root, words", [
    (LONGEST + "1", "32 characters; a uid_root is 31 at most"),
    ("2.25", "the 2.25 arc"), ("2.25.1", "the 2.25 arc"),
    ("1.02.3", "is not a UID root"), ("1..2", "is not a UID root"),
    ("1.2..", "is not a UID root"), ("1.2 ", "is not a UID root"),
    ("1.a", "is not a UID root"), ("", "is not a UID root"),
    (".", "is not a UID root"), ("１.２", "is not a UID root"),
    ("1.2.826.0.1.3680043.8.498", "pydicom's arc"),
    ("1.2.826.0.1.3680043.8.498.7.", "pydicom's arc")],
    ids=["too-long", "2.25", "in-2.25", "leading-zero", "empty-component",
         "two-periods", "space", "letter", "empty", "period", "fullwidth",
         "pydicom", "in-pydicom"])
def test_a_root_this_library_cannot_mint_under_is_refused(tmp_path, root, words):
    with DicomSession(str(tmp_path / "s.db")) as session:
        with pytest.raises(ValueError) as caught:
            session.load_config(_config(tmp_path, root=root))
        assert session.configuration.uid_root is None
    assert words in str(caught.value), str(caught.value)


def test_a_root_that_is_not_text_is_refused(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("uid_root: 1.2\n", encoding="utf-8")
    with DicomSession(str(tmp_path / "s.db")) as session:
        with pytest.raises(ValueError, match="'uid_root' must be a string"):
            session.load_config(str(path))


def test_save_writes_the_root_without_its_period(tmp_path):
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.load_config(_config(tmp_path, root=ROOT + "."))
        session.configuration.config_path = str(tmp_path / "saved.yaml")
        session.configuration.save()
    saved = yaml.safe_load((tmp_path / "saved.yaml").read_text(encoding="utf-8"))
    assert saved["uid_root"] == ROOT
    bare = IsocenterConfiguration(config_path=str(tmp_path / "bare.yaml"))
    bare.save()
    assert "uid_root" not in yaml.safe_load(
        (tmp_path / "bare.yaml").read_text(encoding="utf-8"))


def test_a_root_assigned_by_hand_is_judged_where_it_is_used(tmp_path, src):
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(str(src))
        session.load_config(_config(tmp_path, root=None))
        session.configuration.uid_root = "2.25.7"
        with pytest.raises(ValueError, match="the 2.25 arc"):
            session.audit()
        session.configuration.config_path = str(tmp_path / "saved.yaml")
        with pytest.raises(ValueError, match="the 2.25 arc"):
            session.configuration.save()


def test_the_root_is_not_in_the_policy_fingerprint(tmp_path):
    """Q1 A: recognition does not read the root, so a re-audit under
    another root judges every status as it was."""
    prints = set()
    for root in (None, ROOT, OTHER_ROOT):
        with DicomSession(str(tmp_path / f"{root}.db")) as session:
            session.load_config(_config(tmp_path, root=root, name=f"{root}.yaml"))
            prints.add(session.configuration._scan_policy())
    assert len(prints) == 1


# -- the pipeline -------------------------------------------------------------

def test_a_root_prefixes_every_replacement(tmp_path, src):
    """Red before: the key was unknown."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, src, _config(tmp_path, root=ROOT + "."))
        session.export(str(tmp_path / "out"), use_compression=False)
    ds = _the_file(tmp_path / "out")
    assert _uids(ds) == tuple(
        _replacement_uid_for(u, FIXED_A, root=ROOT) for u in SOURCES)
    assert ds.file_meta.MediaStorageSOPInstanceUID == ds.SOPInstanceUID
    kept = {"1.2.840.10008.5.1.4.1.1.2", "1.2.840.10008.1.2.1",
            str(ds.file_meta.ImplementationClassUID)}
    for (_path, tag), value in _ui_elements(ds).items():
        for uid in _values(value):
            assert uid in kept or uid.startswith(ROOT + "."), (tag, uid)
            assert len(uid) <= 64


def test_one_uid_gets_one_replacement_across_files_under_a_root(tmp_path):
    folder = tmp_path / "src"
    folder.mkdir()
    _ct(folder / "a.dcm", "1.2.3.99.11", refs=("1.2.3.99.12",))
    _ct(folder / "b.dcm", "1.2.3.99.12", refs=("1.2.3.99.11",))
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, folder, _config(tmp_path))
        session.export(str(tmp_path / "out"), use_compression=False)
    files = list(_exported(tmp_path / "out").values())
    sops = {ds.SOPInstanceUID for ds in files}
    refs = {ds.ReferencedImageSequence[0].ReferencedSOPInstanceUID for ds in files}
    assert sops == refs and len(sops) == 2
    assert all(uid.startswith(ROOT + ".") for uid in sops)


def test_a_root_uid_is_recognised_as_minted(tmp_path, src):
    """A second pass, and a reopen, replace nothing."""
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        _anonymized(session, src, _config(tmp_path))
        session.export(str(tmp_path / "one"), use_compression=False)
        session.audit()
        session.anonymize()
        session.export(str(tmp_path / "two"), use_compression=False)
    with DicomSession(db) as session:
        session.load_config(_config(tmp_path))
        session.audit()
        session.anonymize()
        session.export(str(tmp_path / "three"), use_compression=False)
    first = _uids(_the_file(tmp_path / "one"))
    assert first == _uids(_the_file(tmp_path / "two"))
    assert first == _uids(_the_file(tmp_path / "three"))


def test_changing_the_root_leaves_earlier_replacements(tmp_path, src):
    """Q1 A."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, src, _config(tmp_path))
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="d.yaml"))
        session.audit()
        session.anonymize()
        session.export(str(tmp_path / "out"), use_compression=False)
    assert _uids(_the_file(tmp_path / "out")) == tuple(
        _replacement_uid_for(u, FIXED_A, root=ROOT) for u in SOURCES)


def test_a_root_uid_under_another_secret_is_replaced(tmp_path, src):
    """This project's export, ingested into a store with another secret
    and the same root, is replaced again: the check is keyed."""
    with DicomSession(str(tmp_path / "a.db")) as session:
        _anonymized(session, src, _config(tmp_path))
        session.export(str(tmp_path / "a-out"), use_compression=False)
    first = _uids(_the_file(tmp_path / "a-out"))
    with DicomSession(str(tmp_path / "b.db")) as session:
        _anonymized(session, tmp_path / "a-out", _config(tmp_path), secret=FIXED_B)
        session.export(str(tmp_path / "b-out"), use_compression=False)
    second = _uids(_the_file(tmp_path / "b-out"))
    assert second == tuple(_replacement_uid_for(u, FIXED_B, root=ROOT)
                           for u in first)


def _declined(db):
    with sqlite3.connect(str(db)) as conn:
        return [d for (d,) in conn.execute(
            "SELECT details FROM audit_log WHERE "
            "action_type='REMEDIATION_DECLINED'")]


def test_a_foreign_root_report_is_declined(tmp_path, src):
    """A report another store raised under the same root carries that
    store's replacements; written, they would link the two exports."""
    with DicomSession(str(tmp_path / "a.db")) as store_a:
        load_fixed_secret(store_a, secret=FIXED_A)
        store_a.ingest(str(src))
        store_a.load_config(_config(tmp_path))
        report = store_a.audit()
    db = tmp_path / "b.db"
    with DicomSession(str(db)) as store_b:
        load_fixed_secret(store_b, secret=FIXED_B)
        store_b.ingest(str(src))
        store_b.load_config(_config(tmp_path))
        store_b.anonymize(report)
        store_b.export(str(tmp_path / "out"), use_compression=False)
    minted_by_a = {_replacement_uid_for(u, FIXED_A, root=ROOT) for u in SOURCES}
    ds = _the_file(tmp_path / "out")
    assert not [el for el in ds.iterall() if str(el.value) in minted_by_a]
    assert [d for d in _declined(db)
            if "is not this store's replacement for the UID" in d]


def test_a_report_kept_across_a_root_change_is_declined(tmp_path, src):
    """The export uses one root: a report raised under the old one is
    declined, and a fresh audit mints under the new one."""
    db = tmp_path / "s.db"
    with DicomSession(str(db)) as session:
        load_fixed_secret(session)
        session.ingest(str(src))
        session.load_config(_config(tmp_path))
        report = session.audit()
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="d.yaml"))
        session.anonymize(report)
        assert [d for d in _declined(db)
                if "is not this store's replacement for the UID" in d]
        session.anonymize(session.audit())
        session.export(str(tmp_path / "out"), use_compression=False)
    assert _uids(_the_file(tmp_path / "out")) == tuple(
        _replacement_uid_for(u, FIXED_A, root=OTHER_ROOT) for u in SOURCES)


def test_the_lost_secret_refusal_sees_root_uids(tmp_path, src):
    """Red before: the evidence counted `2.25.` UIDs only (858-5), so a
    store using a root lost #544's protection with its secret."""
    db = tmp_path / "s.db"
    with DicomSession(str(db)) as session:
        _anonymized(session, src, _config(tmp_path))
        session.save(sync=True)
    with sqlite3.connect(str(db)) as conn:
        conn.execute("DELETE FROM project_secret")
    with DicomSession(str(db)) as session:
        session.load_config(_config(tmp_path, extra=MACHINES, name="m.yaml"))
        for step in ("audit", "anonymize", "redact"):
            with pytest.raises(RuntimeError,
                               match=r"replaced UIDs .*\(1 instance\)"):
                getattr(session, step)(**({"show_progress": False}
                                          if step == "redact" else {}))
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM project_secret").fetchone()[0] == 0


def test_the_lost_secret_refusal_needs_no_configuration(tmp_path, src):
    """Owner ruling R1 on X13a: the evidence is every SOP UID that differs
    from the source it replaced, whatever the configuration in force. Red
    under the X13a draft, which counted a root UID only under the root the
    configuration named, so a store reopened with no configuration (or
    another root) generated a new secret and replaced every root UID a
    second time."""
    db = tmp_path / "s.db"
    with DicomSession(str(db)) as session:
        _anonymized(session, src, _config(tmp_path))
        session.save(sync=True)
    with sqlite3.connect(str(db)) as conn:
        conn.execute("DELETE FROM project_secret")
    with DicomSession(str(db)) as session:
        for step in ("audit", "anonymize"):
            with pytest.raises(RuntimeError,
                               match=r"replaced UIDs .*\(1 instance\)"):
                getattr(session, step)()
    with DicomSession(str(db)) as session:
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="o.yaml"))
        with pytest.raises(RuntimeError, match=r"replaced UIDs"):
            session.audit()
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM project_secret").fetchone()[0] == 0


def test_a_redacted_instance_uid_takes_the_root(tmp_path, src):
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, src, _config(tmp_path, extra=MACHINES))
        session.redact(show_progress=False)
        inst = session.store.patients[0].studies[0].series[0].instances[0]
        sop = inst.sop_instance_uid
        session.export(str(tmp_path / "out"), use_compression=False)
    assert sop.startswith(ROOT + ".")
    assert sop != _replacement_uid_for(SOURCES[1], FIXED_A, root=ROOT)
    assert _uid_is_minted(sop, FIXED_A)
    assert _the_file(tmp_path / "out").SOPInstanceUID == sop


def test_a_re_ingested_source_file_joins_the_study_renamed_under_a_root(
        tmp_path, src):
    """Ingest finds a renamed study by its replacement under the root, as
    it does under `2.25.`: a second study would collide on the next pass."""
    other = tmp_path / "src2"
    other.mkdir()
    _ct(other / "b.dcm", "1.2.3.99.85", study=SOURCES[0], series=SOURCES[2],
        frame=SOURCES[3])
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, src, _config(tmp_path))
        session.ingest(str(other))
        (patient,) = session.store.patients
        assert len(patient.studies) == 1
        assert len(patient.studies[0].series) == 1
        session.audit()
        session.anonymize()
        session.export(str(tmp_path / "out"), use_compression=False)
    studies = {ds.StudyInstanceUID for ds in _exported(tmp_path / "out").values()}
    assert studies == {_replacement_uid_for(SOURCES[0], FIXED_A, root=ROOT)}


def test_a_root_change_before_a_re_ingest_keeps_one_study(tmp_path, src):
    """Owner ruling R2 on X13a: ingest looks a renamed study up under every
    root the store minted under, not only the root in force. Red under the
    X13a draft: the file made a second study under its source UID, which
    the next pass renamed under the new root, and the export carried two
    Study Instance UIDs for one source study."""
    other = tmp_path / "src2"
    other.mkdir()
    _ct(other / "b.dcm", "1.2.3.99.85", study=SOURCES[0], series=SOURCES[2],
        frame=SOURCES[3])
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, src, _config(tmp_path))
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="o.yaml"))
        session.ingest(str(other))
        (patient,) = session.store.patients
        assert len(patient.studies) == 1
        assert len(patient.studies[0].series) == 1
        session.audit()
        session.anonymize()
        session.export(str(tmp_path / "out"), use_compression=False)
    files = _exported(tmp_path / "out").values()
    assert len(files) == 2
    assert {ds.StudyInstanceUID for ds in files} == {
        _replacement_uid_for(SOURCES[0], FIXED_A, root=ROOT)}
    assert {ds.SeriesInstanceUID for ds in files} == {
        _replacement_uid_for(SOURCES[2], FIXED_A, root=ROOT)}


def test_a_root_change_before_a_re_ingest_still_refuses_another_patient(
        tmp_path, src):
    """Kills the #745 check's lookup (`shared_sid`) left on the root in
    force (M14): a file of the renamed study naming another Patient ID is
    declined, whichever root the configuration names now."""
    other = tmp_path / "src2"
    other.mkdir()
    _ct(other / "b.dcm", "1.2.3.99.86", study=SOURCES[0], series="1.2.3.99.87",
        patient_id="SOMEONE-ELSE")
    db = tmp_path / "s.db"
    with DicomSession(str(db)) as session:
        _anonymized(session, src, _config(tmp_path))
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="o.yaml"))
        session.ingest(str(other))
        assert len(session.store.patients) == 1
        assert sum(len(p.studies) for p in session.store.patients) == 1
    with sqlite3.connect(str(db)) as conn:
        rows = [d for (d,) in conn.execute(
            "SELECT details FROM audit_log WHERE action_type='WARNING'")]
    assert [d for d in rows if "held by a patient with a different "
            "Patient ID" in d]


def test_a_subset_taken_before_redact_selects_after_a_root_change(
        tmp_path, src):
    """Kills `_subset_names` reading the root in force alone (M12): a
    subset naming the SOP UID `anonymize()` minted under ROOT, taken
    before `redact()` moved the instance again, still selects it after
    the configuration names another root. (A subset of the source UID
    selects through the recorded source, whatever the root.)"""
    with DicomSession(str(tmp_path / "s.db")) as session:
        _anonymized(session, src, _config(tmp_path, extra=MACHINES))
        minted = _replacement_uid_for(SOURCES[1], FIXED_A, root=ROOT)
        assert session.redact(show_progress=False) == 1
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="o.yaml",
                                    extra=MACHINES))
        (inst,) = session.store.patients[0].studies[0].series[0].instances
        assert inst.sop_instance_uid != minted
        _, names_of = session._subset_names()
        assert inst.sop_instance_uid in names_of(minted)
        assert inst.sop_instance_uid in names_of(SOURCES[1])
        session.export(str(tmp_path / "out"), use_compression=False,
                       subset=[minted])
    assert _the_file(tmp_path / "out").SOPInstanceUID == inst.sop_instance_uid


def test_privacy_keeps_its_2_25_shape_for_the_shape_reader():
    """The 2.25 arm's shape reader is unchanged: a root UID has no
    version-8 shape (the lost-secret evidence reads a root UID by its
    differing from its source, owner ruling R1)."""
    assert not privacy._has_minted_uid_shape(
        _replacement_uid_for("1.2.3", FIXED_A, root=ROOT))


# --- the call sites the review of X13a found untested (S1) ---------------

def _study_finding(session):
    """The pre-pass report's Study UID finding, and the live study."""
    finding = next(f for f in session.audit().findings
                   if f.entity_type == "Study" and f.tag == "0020,000d")
    return finding, session.store.patients[0].studies[0]


def test_a_kept_owner_finding_finds_its_study_under_the_root_it_was_minted(
        tmp_path, src):
    """Kills `_live_findings` handing `_owner_candidates` no root (M11a):
    a Study finding from before the pass, its entity a dead copy, names
    the source UID; the live study is held under its replacement under
    ROOT, and a configuration naming another root since does not hide it
    (R2)."""
    import copy  # pylint: disable=import-outside-toplevel
    import dataclasses  # pylint: disable=import-outside-toplevel
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(str(src))
        session.load_config(_config(tmp_path))
        finding, study = _study_finding(session)
        session.anonymize()
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="o.yaml"))
        dead = dataclasses.replace(finding, entity=copy.deepcopy(study))
        resolved, _ = session._live_findings([dead], FIXED_A,
                                             session._instances_by_uid())
        assert resolved[0].entity is study


def test_a_kept_owner_removal_reads_its_study_under_the_root_it_was_minted(
        tmp_path, src):
    """Kills `_removal_targets` handing `_owner_candidates` no root
    (M11b): a REMOVE on a Study from before the pass resolves to the live
    study held under the replacement under ROOT."""
    import copy  # pylint: disable=import-outside-toplevel
    import dataclasses  # pylint: disable=import-outside-toplevel
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(str(src))
        session.load_config(_config(tmp_path))
        finding, study = _study_finding(session)
        session.anonymize()
        session.load_config(_config(tmp_path, root=OTHER_ROOT, name="o.yaml"))
        removal = dataclasses.replace(
            finding, entity=copy.deepcopy(study),
            remediation_proposal=dataclasses.replace(
                finding.remediation_proposal, action_type="REMOVE_TAG"))
        targets = session._removal_targets([removal],
                                           session._instances_by_uid(), FIXED_A)
        assert targets[id(removal)] is study


def test_a_private_copy_of_a_uid_takes_the_roots_replacement(tmp_path):
    """Kills `_private_uid_copy` minting without the root (M13): a private
    UI copy of the Study UID (#765) equals the exported Study UID under a
    root."""
    from support.ct_small_files import write_ct  # pylint: disable=import-outside-toplevel
    from pydicom.uid import ExplicitVRLittleEndian  # pylint: disable=import-outside-toplevel
    path = write_ct(tmp_path / "in" / "a.dcm", "PA", 765)
    ds = pydicom.dcmread(path)
    block = ds.private_block(0x0009, "GEMS_IDEN_01", create=True)
    block.add_new(0x1E, "UI", ds.StudyInstanceUID)
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.save_as(path, enforce_file_format=True)
    config = _config(tmp_path, extra="remove_private_tags: false\n")
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(str(tmp_path / "in"))
        session.load_config(config)
        session.anonymize(session.audit())
        session.export(str(tmp_path / "out"), use_compression=False)
    out = _the_file(tmp_path / "out")
    assert out.StudyInstanceUID == _replacement_uid_for(
        ds.StudyInstanceUID, FIXED_A, root=ROOT)
    assert out[0x0009101E].value == out.StudyInstanceUID


def test_a_burned_in_text_redaction_mints_under_the_root(tmp_path, monkeypatch):
    """Kills the burned-in-text task minting its SOP UID without the root
    (M9b): an OCR-only redaction under a root gives the instance a root
    UID derived from its source and the boxes' hash."""
    from isocenter import pixel_analysis, services  # pylint: disable=import-outside-toplevel
    from test_redact_blanks_burned_in_text import (  # pylint: disable=import-outside-toplevel
        INK_BOX, FakeTesseract, write_image)
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setattr(pixel_analysis, "HAS_OCR", True)
    monkeypatch.setattr(pixel_analysis, "pytesseract", FakeTesseract())
    source = "1.2.3.99.858.9"
    folder = tmp_path / "in"
    folder.mkdir()
    write_image(folder / "i.dcm", sop_uid=source, ink=[(0, *INK_BOX)])
    config = _config(tmp_path, extra="burned_in_text:\n  action: redact\n"
                                     "  scope: all\n")
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(str(folder))
        session.load_config(config)
        assert session.redact(show_progress=False) == 1
        inst = session.store.patients[0].studies[0].series[0].instances[0]
        expected = _redaction_uid_for(
            source, inst.attributes["_ISOCENTER_REDACTION_HASH"], FIXED_A,
            root=ROOT)
        assert inst.sop_instance_uid == expected
        assert services.BURNED_IN_TEXT_ATTR in inst.attributes
