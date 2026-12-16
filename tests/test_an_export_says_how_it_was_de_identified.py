"""An exported DICOM file says how it was de-identified (#554).

Measured on 82e82386, and again on f54deaa1 (L10's head, the base of this
change), on 3.12 and 3.14t: `export()` wrote none of Patient Identity
Removed `(0012,0062)`, De-identification Method `(0012,0063)` or
Longitudinal Temporal Information Modified `(0028,0303)`, under the floor,
`basic` or `none`, so an archive that gates on `(0012,0062) = YES` refused
every Isocenter export. A source already carrying another tool's `YES`
and a `113100` code exported them unchanged under every policy, `none`
included. `RemediationService.add_global_deid_tags`, which would have
written `"Isocenter Privacy Profile"` and `113100`, was called by nothing.

What the owner ruled (L12, 2026-09-23, recorded on #554), and what each
test here pins:

- **Q1 (A):** `(0012,0062) YES` wherever the instance, its study and its
  patient read REMEDIATED or CLEARED under one policy the export accepts:
  the policy in force, or one this session audited under -- the set the
  #555 notice accepts, read from one helper. Anything else writes nothing:
  never audited, a finding left open, an edit after the pass, a reopen
  under another policy.
- **Q2 (A):** no CID 7050 code. `113100` asserts the Basic Profile, from
  which `basic@2026c` documents departures. Since #1135 (X13b-1) a
  configuration naming `profile_options` writes the codes of the options
  it applies whole, and `113106` writes `(0028,0303) UNMODIFIED`;
  `tests/test_profile_options.py` holds those. Every configuration here
  names none, so the asserts below that no code is written, and that
  `UNMODIFIED` is never written, stand for that case.
- **Q3 (a):** `(0028,0303)` from the file's own dates: `REMOVED` when every
  DA and DT in it is gone or a dummy, `MODIFIED` when the rest are shifts
  this store wrote, and nothing when any date is as found. **Amended by
  #978 (owner ruling Q-D1-6 C, 2026-10-08):** `MODIFIED` whenever any date
  is a shift this store wrote, whatever the rest are; a date as found
  withholds only `REMOVED`.
- **Q4:** `(0012,0063)` gains one value, `isocenter/<version>; <label>;
  v1:<8 hex>`, after any the source carried, unless the last already is it.
  An external profile's label is `external profile`, never its path.

The markers are written at export, in the worker, from the plan: never in
the graph, and never by `write_tree()`, which is the serializer without
the pipeline.

**Literals.** The labels and fingerprint prefixes were measured at
f54deaa1, after L10's U rows moved `basic@2026c`'s canonical form, and
re-measured for #762, which put `CONFIG_VERSION` ("2.0") in it, and
again when Content Sequence and Graphic Annotation Sequence gained their
rules in `basic@2026c` (1.0.0rc4), and when those rules became REMOVE
(#848, 1.0.0rc5), and when Referenced File ID gained a rule (#1133),
and for X13 (CONFIG_VERSION 2.1: #858, #1217, #920).
A minor bump, or a change to a profile's rules, moves them, and each is
re-measured then:
`floor over basic@2026c` is `v1:06c81b4c`, `basic@2026c` is
`v1:76ddf28d`, `none` is `v1:8618dc0e`. The version is read from
`isocenter/_version.py` as text, never from `isocenter`, so a release bump
moves nothing here and a formatter that spelled the tool differently (the
fingerprint's N2 substitution reads exactly `isocenter/<version>`) is red.

**Why this file imports what it does.** `isocenter.session` is named, so
its probe row is charged; `isocenter.configuration` for the formatter
(M12); `isocenter.remediation` and `isocenter.services` for M11.
"""
import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path

import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from isocenter import configuration, remediation, services
from isocenter.entities import PhiStatus, ScanPolicy
from isocenter.io_handlers import DicomExporter
from isocenter.session import DicomSession

from support.project_secret import load_fixed_secret

REPO = Path(__file__).resolve().parents[1]
VERSION = re.search(r'__version__ = "([^"]+)"',
                    (REPO / "isocenter" / "_version.py").read_text()).group(1)

#: Measured at f54deaa1, re-measured for #762, at 1.0.0rc4, for #848, for #1133 and for X13 (2.1) (see the module docstring).
FLOOR = ("floor over basic@2026c", "v1:06c81b4c")
BASIC = ("basic@2026c", "v1:76ddf28d")
NONE = ("none", "v1:8618dc0e")

REMOVED_TAG, METHOD, CODES, TEMPORAL = (0x00120062, 0x00120063, 0x00120064,
                                        0x00280303)
NOTICE = "recorded under a policy other than the one in force"


def ours(label, hexed):
    return f"isocenter/{VERSION}; {label}; {hexed}"


@pytest.fixture(autouse=True)
def _threads_by_default(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _source(folder, prior=False, identity_removed=None, edit=None):
    """CT_small in `folder`. `prior`: another tool's markers, as m1 wrote
    them. `identity_removed`: a source `(0012,0062)` value alone."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    if prior:
        ds.PatientIdentityRemoved = "YES"
        ds.DeidentificationMethod = ["OtherTool 3.2", "site profile 7"]
        item = Dataset()
        item.CodeValue, item.CodingSchemeDesignator = "113100", "DCM"
        item.CodeMeaning = "Basic Application Confidentiality Profile"
        ds.DeidentificationMethodCodeSequence = Sequence([item])
        ds.LongitudinalTemporalInformationModified = "MODIFIED"
    if identity_removed is not None:
        ds.PatientIdentityRemoved = identity_removed
    if edit is not None:
        edit(ds)
    ds.save_as(str(folder / "ct.dcm"), enforce_file_format=True)
    return str(folder)


def _config(tmp_path, name, **body):
    path = tmp_path / name   # JSON is YAML; the loader wants the suffix
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def _profile_config(tmp_path, profile, name, **extra):
    """None for the floor (a bare session), else a config naming it, at
    `<name>.yaml`. A file with no `privacy_profile` line is the floor."""
    if profile == "floor" and not extra:
        return None
    body = dict(extra)
    if profile != "floor":
        body["privacy_profile"] = profile
    return _config(tmp_path, f"{name}.yaml", **body)


def _written(folder):
    [path] = list(Path(folder).rglob("*.dcm"))
    return pydicom.dcmread(str(path))


def _markers(ds):
    """The three marker elements and the code sequence, as plain values."""
    def value(tag):
        el = ds.get(tag)
        if el is None:
            return None
        if el.VR == "SQ":
            return [(i.CodeValue, i.CodingSchemeDesignator) for i in el.value]
        v = el.value
        return list(v) if isinstance(v, pydicom.multival.MultiValue) else v
    return {name: value(tag) for name, tag in (
        ("removed", REMOVED_TAG), ("method", METHOD), ("codes", CODES),
        ("temporal", TEMPORAL))}


def _pipeline(tmp_path, profile="floor", source=None, name="s", **extra):
    """ingest, (load_config), audit, anonymize, export: the written file."""
    source = source or _source(tmp_path / f"{name}_in")
    out = tmp_path / f"{name}_out"
    with DicomSession(str(tmp_path / f"{name}.db")) as session:
        session.ingest(source)
        config = _profile_config(tmp_path, profile, name, **extra)
        if config:
            session.load_config(config)
        session.anonymize(session.audit())
        session.export(str(out), use_compression=False, show_progress=False)
    return _written(out)


# --- M1 ---------------------------------------------------------------------

@pytest.mark.parametrize("profile, expected", [("floor", FLOOR), ("basic", BASIC),
                                               ("none", NONE)])
def test_a_remediated_export_says_yes_and_names_its_policy(tmp_path, profile, expected):
    """M1. Kills: no stamp; the tool spelled other than `isocenter/<v>`
    (the fingerprint's N2 reads exactly that); the fingerprint recomputed
    or cut to another width; a CID 7050 code written (Q2)."""
    ds = _pipeline(tmp_path, profile)
    assert _markers(ds)["removed"] == "YES"
    assert _markers(ds)["method"] == ours(*expected)
    assert _markers(ds)["codes"] is None, "no CID 7050 code (Q2)"
    assert ds[METHOD].VR == "LO" and ds[REMOVED_TAG].VR == "CS"


def test_the_label_is_the_policy_the_scan_ran_under(tmp_path):
    """A policy this session audited under (`audit(config_path=)`) is
    accepted, and its label and fingerprint are written, not the policy in
    force's. Kills: the in-force label written in place of the recorded
    one; the accepted set missing the session's scanned policies (reviewer
    attack 2: the marker would be withheld)."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in"))
        report = session.audit(config_path=_config(tmp_path, "b.yaml",
                                                   privacy_profile="basic"))
        session.anonymize(report)
        assert session.configuration._scan_policy().base == FLOOR[0], \
            "setup: the floor is in force"
        session.export(str(out), use_compression=False, show_progress=False)
    assert _markers(_written(out))["method"] == ours(*BASIC)
    assert _markers(_written(out))["removed"] == "YES"


def test_a_cleared_status_is_applied_in_full_too(tmp_path):
    """A re-audit after the pass finds nothing and records CLEARED: the
    policy was applied in full all the same, so the file says so. Kills:
    the predicate accepting REMEDIATED only."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in"))
        session.anonymize(session.audit())
        session.audit()
        patient = session.store.patients[0]
        assert {e.phi_status for e in (patient, patient.studies[0],
                                       *_instances(session))} == {PhiStatus.CLEARED}, \
            "setup"
        session.export(str(out), use_compression=False, show_progress=False)
    assert _markers(_written(out))["removed"] == "YES"
    assert _markers(_written(out))["method"] == ours(*FLOOR)


# --- M2 ---------------------------------------------------------------------

def _no_audit(session, tmp_path):
    pass


def _declined(session, tmp_path):
    """One instance finding not handed in (#553): the instance reads
    IDENTIFIED."""
    report = session.audit()
    left = next(f for f in report.findings
                if f.entity_type == "Instance" and f.tag == "0008,0080")
    session.anonymize([f for f in report.findings if f is not left])
    [inst] = _instances(session)
    assert inst.phi_status is PhiStatus.IDENTIFIED, "setup"


def _instance_edited(session, tmp_path):
    session.anonymize(session.audit())
    _instances(session)[0].set_attr("0008,1030", "Edited after the pass")


def _patient_edited(session, tmp_path):
    """#767's shape: an owner field set after the pass. The assignment
    makes the patient's status stale (#767); the instance still reads
    REMEDIATED, so this is the predicate reading the patient."""
    session.anonymize(session.audit())
    patient = session.store.patients[0]
    patient.patient_name = "Doe^Real"
    [inst] = _instances(session)
    assert patient.phi_status is PhiStatus.UNSCANNED, "setup: the edit is seen"
    assert inst.phi_status is PhiStatus.REMEDIATED, "setup: only the patient moved"


def _series_edited(session, tmp_path):
    """Review of L12, F2: a Series field set back after the pass. The
    marker reads no Series; since #767 the edit marks each instance of the
    series changed, so the instance reads UNSCANNED and the file, carrying
    the source Series Instance UID, says nothing."""
    session.anonymize(session.audit())
    [inst] = _instances(session)
    inst_series = session.store.patients[0].studies[0].series[0]
    inst_series.series_instance_uid = pydicom.dcmread(
        get_testdata_file("CT_small.dcm")).SeriesInstanceUID
    assert inst.phi_status is PhiStatus.UNSCANNED, "setup: the edit is seen"


def _with_a_referenced_image(ds):
    item = Dataset()
    item.ReferencedSOPClassUID = ds.SOPClassUID
    item.ReferencedSOPInstanceUID = "1.2.3.4"
    ds.ReferencedImageSequence = Sequence([item])


def _nested_edited(session, tmp_path):
    """Review of L12, F3: a name written into a nested item after the pass.
    Since #767 the item's change reaches its instance, which reads
    UNSCANNED."""
    session.anonymize(session.audit())
    [inst] = _instances(session)
    inst.sequences["0008,1140"].items[0].set_attr("0010,0010", "Doe^Nested")
    assert inst.phi_status is PhiStatus.UNSCANNED, "setup: the edit is seen"


_nested_edited.source_edit = _with_a_referenced_image


def _owner_status_moved(level):
    """The patient's, or the study's, status alone off REMEDIATED, the
    instance's left as the pass recorded it. No pipeline gives that today
    (a finding on an owner not handed in demotes its instances too, #624),
    so it is recorded directly: the predicate must read each of the three.
    Kills: the predicate reading the instance only, or skipping one owner."""
    def step(session, tmp_path):
        session.anonymize(session.audit())
        patient = session.store.patients[0]
        owner = patient if level == "patient" else patient.studies[0]
        owner.record_phi_status(PhiStatus.IDENTIFIED)
        [inst] = _instances(session)
        assert inst.phi_status is PhiStatus.REMEDIATED, "setup"
    step.__name__ = f"_{level}_status_moved"
    return step


def _mixed_policies(session, tmp_path):
    """The patient's status recorded under one policy this session audited
    under, its instance's under another: both accepted, and still no
    single policy the file can name. Kills: the one-fingerprint check."""
    basic = session.audit(config_path=_config(tmp_path, "b.yaml",
                                              privacy_profile="basic"))._scan_policy
    session.anonymize(session.audit())
    session.store.patients[0].record_phi_status(PhiStatus.REMEDIATED, basic)
    [inst] = _instances(session)
    assert inst.phi_status is PhiStatus.REMEDIATED, "setup"
    assert inst.phi_status_policy.fingerprint != basic.fingerprint, "setup"


def _series_finding_left(session, tmp_path):
    """After L10: a report with its Series findings filtered out leaves the
    Series' instances IDENTIFIED (f54deaa1's pass-end demotion), and the
    file would carry the source Series Instance UID."""
    report = session.audit()
    assert any(f.entity_type == "Series" for f in report.findings), "setup"
    session.anonymize([f for f in report.findings if f.entity_type != "Series"])
    [inst] = _instances(session)
    assert inst.phi_status is PhiStatus.IDENTIFIED, "setup"


def _instances(session):
    return [i for p in session.store.patients for st in p.studies
            for se in st.series for i in se.instances]


@pytest.mark.parametrize("step", [_no_audit, _declined, _instance_edited,
                                  _patient_edited, _series_edited, _nested_edited,
                                  _owner_status_moved("patient"),
                                  _owner_status_moved("study"),
                                  _mixed_policies, _series_finding_left],
                         ids=["never_audited", "a_finding_left_open",
                              "the_instance_edited_after", "the_patient_edited_after",
                              "the_series_edited_after", "a_nested_item_edited_after",
                              "the_patient_not_remediated", "the_study_not_remediated",
                              "two_policies_in_one_file", "a_series_finding_left_open"])
def test_no_marker_where_the_policy_was_not_applied_in_full(tmp_path, step):
    """M2 (a)-(d), (f). Kills: the predicate reading the instance only
    (the patient and study cases); reading a status without its revision;
    the Series seam (a marker beside a source Series Instance UID)."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in",
                               edit=getattr(step, "source_edit", None)))
        step(session, tmp_path)
        session.export(str(out), use_compression=False, show_progress=False)
    markers = _markers(_written(out))
    assert markers == {"removed": None, "method": None, "codes": None,
                       "temporal": None}


def test_no_marker_on_a_status_recorded_under_another_policy(tmp_path):
    """M2 (e): remediated under a narrow policy, reopened bare under the
    floor, not re-audited. The #555 notice fires and the file says
    nothing. Kills: the predicate reading `phi_status` without its policy."""
    db = str(tmp_path / "s.db")
    narrow = _config(tmp_path, "narrow.yaml", privacy_profile="none",
                     phi_tags={"0008,1010": {"action": "REMOVE"}})
    with DicomSession(db) as session:
        session.ingest(_source(tmp_path / "in"))
        session.load_config(narrow)
        session.anonymize(session.audit())
        session.save(sync=True)
    out = tmp_path / "out"
    with DicomSession(db) as session:
        session.export(str(out), use_compression=False, show_progress=False)
        notices = [d for _, _, d in session.store_backend.get_audit_errors()
                   if NOTICE in d]
    assert len(notices) == 1
    assert _markers(_written(out))["removed"] is None
    assert _markers(_written(out))["method"] is None


def test_no_marker_on_a_status_with_no_policy(tmp_path):
    """A status with no recorded policy -- remediated from a findings list
    that is not a whole `audit()` report, in a session that did not scan
    (#555's legacy row) -- names no policy the file could name. Kills: the
    predicate accepting a status whose policy is None."""
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_source(tmp_path / "in"))
        session.save(sync=True)
        report = session.audit()
    out = tmp_path / "out"
    with DicomSession(db) as session:
        session.anonymize(list(report.findings))
        [inst] = _instances(session)
        assert inst.phi_status is PhiStatus.REMEDIATED, "setup"
        assert inst.phi_status_policy is None, "setup"
        session.export(str(out), use_compression=False, show_progress=False)
    assert _markers(_written(out))["removed"] is None
    assert _markers(_written(out))["method"] is None


# --- M3, M4 -----------------------------------------------------------------

def test_another_tools_markers_are_kept_and_ours_appended(tmp_path):
    """M3. Kills: ours replacing theirs; theirs dropped; a code item
    written or the source's dropped."""
    ds = _pipeline(tmp_path, "floor", source=_source(tmp_path / "in", prior=True))
    markers = _markers(ds)
    assert markers["removed"] == "YES"
    assert markers["method"] == ["OtherTool 3.2", "site profile 7", ours(*FLOOR)]
    assert markers["codes"] == [("113100", "DCM")]

    ds = _pipeline(tmp_path, "floor", name="no",
                   source=_source(tmp_path / "no_in", identity_removed="NO"))
    assert _markers(ds)["removed"] == "YES", "a source NO is replaced"

    def empty_method(dataset):
        dataset.DeidentificationMethod = ""
    ds = _pipeline(tmp_path, "floor", name="empty",
                   source=_source(tmp_path / "empty_in", edit=empty_method))
    assert _markers(ds)["method"] == ours(*FLOOR), \
        "a zero-length source value is no step to keep"


def test_re_exporting_our_own_export_adds_no_second_value(tmp_path):
    """M4. Our export re-ingested and passed again under the same policy
    and release: one value of ours, not two. Under another policy: both,
    in order. Kills: the append without the last-value check; the check
    reading the first value."""
    first = tmp_path / "first_out"
    with DicomSession(str(tmp_path / "first.db")) as session:
        session.ingest(_source(tmp_path / "in"))
        session.anonymize(session.audit())
        session.export(str(first), use_compression=False, show_progress=False)
    assert _markers(_written(first))["method"] == ours(*FLOOR)

    same = _pipeline(tmp_path, "floor", source=str(first), name="same")
    assert _markers(same)["method"] == ours(*FLOOR)

    other = _pipeline(tmp_path, "basic", source=str(first), name="other")
    assert _markers(other)["method"] == [ours(*FLOOR), ours(*BASIC)]

    # Back under the floor: the last value is basic's, so the floor is a
    # step again, although it is also the first value.
    other_folder = tmp_path / "other_out"
    back = _pipeline(tmp_path, "floor", source=str(other_folder), name="back")
    assert _markers(back)["method"] == [ours(*FLOOR), ours(*BASIC), ours(*FLOOR)]


# --- M5, M6, M7 -------------------------------------------------------------

def test_write_tree_writes_no_marker(tmp_path):
    """M5. The same graph after the pass: `export()` writes the markers,
    `write_tree()` none, and the store holds none after the export (they
    never enter the graph). Kills: the stamp placed in
    `export_stamp_attributes` or `_create_ds`, which both doors share, or
    set on the instance."""
    via_session, via_tree = tmp_path / "session", tmp_path / "tree"
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_source(tmp_path / "in"))
        session.anonymize(session.audit())
        session.export(str(via_session), use_compression=False,
                       show_progress=False)
        for patient in session.store.patients:
            DicomExporter.write_tree(patient, str(via_tree), show_progress=False)
        [inst] = _instances(session)
        assert not {"0012,0062", "0012,0063", "0028,0303"} & set(inst.attributes)
        session.save(sync=True)
    assert _markers(_written(via_session))["removed"] == "YES"
    assert _markers(_written(via_tree)) == {"removed": None, "method": None,
                                            "codes": None, "temporal": None}
    with sqlite3.connect(db) as conn:
        [(blob,)] = conn.execute("SELECT attributes_json FROM instances").fetchall()
    assert "0012,0062" not in blob and "0012,0063" not in blob


def test_an_external_profile_is_named_not_located(tmp_path):
    """M6. An external profile's base is a filesystem path, and a path in
    exported data is the operator's directory layout (#655). Kills: the
    path, or the file's name, written."""
    profile = tmp_path / "private_site" / "site-profile-7.yaml"
    profile.parent.mkdir()
    profile.write_text(json.dumps({"phi_tags": {
        "0010,0010": {"action": "REMOVE"},
        "0008,0080": {"action": "EMPTY"}}}), encoding="utf-8")
    ds = _pipeline(tmp_path, str(profile))
    method = _markers(ds)["method"]
    assert re.fullmatch(rf"isocenter/{re.escape(VERSION)}; external profile; "
                        r"v1:[0-9a-f]{8}", method), method

    def texts(dataset):
        for el in dataset:
            if el.VR == "SQ":
                for item in el.value:
                    yield from texts(item)
            else:
                yield str(el.value)
    found = [t for t in texts(ds) if str(tmp_path) in t or "site-profile-7" in t
             or "private_site" in t]
    assert found == []


#: The floor with one override is its own policy. Each prefix measured at
#: f54deaa1 and re-measured for #762, at 1.0.0rc4, for #848, for #1133 and for X13 (2.1) (see the module docstring); the label is the floor's, since the file names no profile.
@pytest.mark.parametrize("rule, expected", [
    ({"0012,0063": {"action": "REMOVE"}},
     {"removed": "YES", "method": None}),
    ({"0012,0062": {"action": "EMPTY"}},
     {"removed": "", "method": "v1:57e5771c"}),
    ({"0012,0062": {"action": "KEEP"}},
     {"removed": "NO", "method": "v1:2bba2fdb"}),
    ({"0028,0303": {"action": "KEEP"}},
     {"removed": "YES", "method": "v1:10954d18", "temporal": None}),
], ids=["remove_method", "empty_removed", "keep_a_source_no", "keep_temporal"])
def test_a_rule_on_a_marker_tag_decides(tmp_path, rule, expected):
    """M7. The user's configuration decides: any rule on a marker tag, KEEP
    included, and Isocenter does not stamp that tag; the others are still
    stamped. The source carries `(0012,0062) NO`, which EMPTY leaves
    zero-length, and KEEP leaves `NO`. Kills: stamping over the
    user's rule; one rule suppressing every marker."""
    source = _source(tmp_path / "in", identity_removed="NO")
    ds = _pipeline(tmp_path, "floor", source=source, phi_tags=rule)
    markers = _markers(ds)
    want = {k: (ours(FLOOR[0], v) if k == "method" and v else v)
            for k, v in expected.items()}
    assert {k: markers[k] for k in want} == want
    if "temporal" not in expected:
        assert markers["temporal"] == "MODIFIED"


# --- M8 ---------------------------------------------------------------------

@pytest.mark.parametrize("executor", ["threads", "processes"])
def test_the_worker_writes_the_same_markers_under_both_executors(
        tmp_path, monkeypatch, executor):
    """M8. The markers are decided in the parent and carried to the worker:
    a process worker's lightweight copy holds no status to decide from.
    Kills: the marker computed from worker-side state."""
    if executor == "processes":
        monkeypatch.setenv("ISOCENTER_FORCE_PROCESSES", "1")
        monkeypatch.delenv("ISOCENTER_FORCE_THREADS", raising=False)
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(_source(tmp_path / "in", prior=True))
        session.anonymize(session.audit())
        session.export(str(out), use_compression=False, show_progress=False)
    assert _markers(_written(out)) == {
        "removed": "YES",
        "method": ["OtherTool 3.2", "site profile 7", ours(*FLOOR)],
        "codes": [("113100", "DCM")], "temporal": "MODIFIED"}


# --- M9 ---------------------------------------------------------------------

#: The WFDB files the ECG cohort member exports under the floor and
#: `FIXED_A`, with `isocenter/<version>` read as `isocenter/<V>`: (bytes,
#: sha256), measured at f54deaa1, before this change. `.hea` re-measured
#: for #828, which moved its start-date comment below the signal lines
#: (same bytes, reordered; the length is unchanged), and again for #810,
#: which names the record by the file's Instance Number, 1: `_1_1` where
#: it was `_1_0`, in the record line and each signal line's `.dat` name
#: (the fingerprint's `synthetic:ecg` member shows only those lines move;
#: the length is unchanged).
WFDB_AT_BASE = {
    ".annotations.json": (445, "beb221a1f838d8412861b49a5bf8ee94439f23374b1e769f55aa61d8f1de7551"),
    ".dat": (16000, "d645e12558109f881b09380b5284a9736a30179a7ceb7e074f873350882f9017"),
    ".hea": (745, "afd56a69b1ac68e223e49a5d6c31066b47a5446fb7dd97b27ee0359cfa16850f"),
}


def test_wfdb_output_is_unchanged(tmp_path):
    """M9. A WFDB header has no such field, and the Murmur bridge already
    says `source: isocenter/<version>`. Kills: the stamp leaking into the
    WFDB arm."""
    (tmp_path / "in").mkdir()
    shutil.copy(REPO / "fingerprint" / "cohort" / "ecg" / "ecg-1.dcm",
                tmp_path / "in" / "ecg-1.dcm")
    with DicomSession(str(tmp_path / "s.db")) as session:
        load_fixed_secret(session)
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        session.export(str(tmp_path / "wfdb"), format="wfdb")
    found = {}
    for path in (tmp_path / "wfdb").rglob("*"):
        if path.is_file():
            data = path.read_bytes().replace(f"isocenter/{VERSION}".encode(),
                                             b"isocenter/<V>")
            suffix = ".annotations.json" if path.name.endswith(
                ".annotations.json") else path.suffix
            found[suffix] = (len(data), hashlib.sha256(data).hexdigest())
    assert found == WFDB_AT_BASE


# --- M10 --------------------------------------------------------------------

#: A DA the floor has no rule for (Expiry Date), so a nested copy of it is
#: left as found.
UNRULED_DA = 0x00141020


def _nested_unruled_date(ds):
    item = Dataset()
    item.ReferencedSOPClassUID = ds.SOPClassUID
    item.ReferencedSOPInstanceUID = "1.2.826.0.1.3680043.554.1"
    item.add_new(UNRULED_DA, "DA", "20040119")
    ds.ReferencedImageSequence = Sequence([item])


def _private_date(ds):
    ds.add_new(0x00330010, "LO", "L12 PRIVATE")
    ds.add_new(0x00331001, "DA", "20040119")


def _unruled_datetime(ds):
    """Study Update DateTime `(0008,041f)`: a DT the floor has no rule for."""
    ds.add_new(0x0008041F, "DT", "20040119120000")


def test_the_study_date_read_is_the_one_the_file_carries(tmp_path):
    """The file's Study Date is stamped from the `Study` (#566, #624), so
    the walk reads the stamps too, not only the instance's own elements.
    Here the Study Date is kept (as found) and the instance's own copy is
    taken out of its dict behind the graph's back: the export still writes
    the owner's date, so the file holds a date as found. Kills: the walk
    reading the instance's attributes without the stamps over them."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in"))
        session.load_config(_config(tmp_path, "keep.yaml", phi_tags={
            "0008,0020": {"action": "KEEP"}}))
        session.anonymize(session.audit())
        [inst] = _instances(session)
        del inst.attributes["0008,0020"]
        assert inst.phi_status is PhiStatus.REMEDIATED, "setup: no revision moved"
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert ds.StudyDate == "20040119", "setup: the owner's date is written"
    assert _markers(ds)["removed"] == "YES"
    assert _markers(ds)["temporal"] is None


KEEP_SERIES_DATE = {"phi_tags": {"0008,0021": {"action": "KEEP"}}}
KEEP_STUDY_DATE = {"phi_tags": {"0008,0020": {"action": "KEEP"}}}


def _says(value, then=None):
    """A source that says `(0028,0303) value`, then `then(ds)`."""
    def edit(ds):
        ds.LongitudinalTemporalInformationModified = value
        if then is not None:
            then(ds)
    return edit


@pytest.mark.parametrize("profile, extra, edit, prior, expected", [
    # Nothing as found: unchanged by #978.
    ("floor", {}, None, False, "MODIFIED"),
    ("basic", {}, None, False, "REMOVED"),
    ("basic", {}, _says("UNMODIFIED"), False, "REMOVED"),
    # A date this store shifted beside a date as found: `MODIFIED` since
    # #978 (each was None, the source's value kept, until then).
    ("floor", KEEP_SERIES_DATE, None, False, "MODIFIED"),
    ("floor", KEEP_SERIES_DATE, None, True, "MODIFIED"),
    ("floor", KEEP_SERIES_DATE, _says("UNMODIFIED"), False, "MODIFIED"),
    ("floor", {}, _nested_unruled_date, False, "MODIFIED"),
    ("floor", {"remove_private_tags": False}, _private_date, False, "MODIFIED"),
    ("floor", {}, _unruled_datetime, False, "MODIFIED"),
    ("none", {}, None, False, "MODIFIED"),
    ("none", {}, _says("UNMODIFIED"), False, "MODIFIED"),
    # A date as found and nothing shifted: nothing is written and the
    # source's value stays, unchanged by #978. `basic` empties Study Date,
    # so the one date as found is the only thing that withholds `REMOVED`.
    ("basic", KEEP_SERIES_DATE, None, False, None),
    # Since #1011 a source's `UNMODIFIED` is withdrawn here: `basic`
    # emptied or dummied the other dates, and this store's record says so.
    ("basic", KEEP_SERIES_DATE, _says("UNMODIFIED"), False, None),
    ("basic", KEEP_SERIES_DATE, None, True, "MODIFIED"),
    ("basic", {}, _nested_unruled_date, False, None),
    ("basic", {"remove_private_tags": False}, _private_date, False, None),
    ("basic", {}, _unruled_datetime, False, None),
    ("none", KEEP_STUDY_DATE, None, False, None),
    ("none", KEEP_STUDY_DATE, _says("UNMODIFIED"), False, "UNMODIFIED"),
], ids=["floor_shifts", "basic_removes", "basic_removes_over_a_source_unmodified",
        "a_shift_beside_a_kept_series_date",
        "a_shift_beside_a_kept_date_under_a_source_modified",
        "a_shift_beside_a_kept_date_replaces_a_source_unmodified",
        "a_shift_beside_a_nested_date_as_found",
        "a_shift_beside_a_private_date_as_found",
        "a_shift_beside_a_datetime_as_found",
        "none_shifts_study_date_alone",
        "none_replaces_a_source_unmodified",
        "no_shift_a_kept_series_date",
        "no_shift_a_source_unmodified_goes_beside_dates_this_store_took",
        "no_shift_a_source_modified_stays",
        "no_shift_a_nested_date_as_found",
        "no_shift_a_private_date_as_found",
        "no_shift_a_datetime_as_found",
        "none_with_study_date_kept",
        "none_with_study_date_kept_keeps_a_source_unmodified"])
def test_the_temporal_marker_follows_the_files_dates(
        tmp_path, profile, extra, edit, prior, expected):
    """M10 (Q3 arm a), as #978 rules it (owner ruling Q-D1-6 C: a shift
    this store wrote is always marked). CT_small's six DA elements under
    the floor: Study Date shifted, Instance Creation, Series and Content
    Date the dummy, Acquisition Date and Birth Date empty -- `MODIFIED`.
    Under `basic` the Study Date is emptied too -- `REMOVED`.

    **A shifted date beside a date as found is `MODIFIED`**, whatever the
    source said: `privacy_profile: none` shifts Study Date alone and
    leaves four dates as found, and a source's own `UNMODIFIED` does not
    survive beside the shift. Until #978 each of those wrote nothing and
    kept the source's value.

    **With no shift, a date as found still writes nothing**, at the top
    level, nested, private with its VR recorded, or a DT, and the
    source's value stays (a date kept on purpose cannot be told from one
    no rule named, so `UNMODIFIED` is never written, and never taken away
    on no evidence). Since #1011 this store's own record of a date it
    emptied, removed or wrote the dummy to is that evidence, for a
    source's `UNMODIFIED` alone: `basic` plus a kept Series Date exports
    no `(0028,0303)` where it exported the source's `UNMODIFIED`; `none`
    with Study Date kept touches no date and the source's value stays.

    Kills: the walk skipping nested items or private tags; the dummy read
    as found; `UNMODIFIED` written; the source value overwritten when
    nothing is determined; `MODIFIED` withheld by a date as found; a date
    as found read as a shift."""
    source = _source(tmp_path / "in", prior=prior, edit=edit)
    ds = _pipeline(tmp_path, profile, source=source, **extra)
    assert _markers(ds)["removed"] == "YES", "setup: the pass was whole"
    assert _markers(ds)["temporal"] == expected


# --- #1011: a source's UNMODIFIED beside a date this store took -------------

def _rules(**by_tag):
    """`privacy_profile: none` plus one rule per `t<gggg>_<eeee>=ACTION`
    (or a whole rule dict)."""
    return {"phi_tags": {
        key[1:].replace("_", ","): (rule if isinstance(rule, dict)
                                    else {"action": rule})
        for key, rule in by_tag.items()}}


def _a_birth_date(ds):
    ds.PatientBirthDate = "19500101"


def _an_empty_content_date(ds):
    ds.ContentDate = ""


def _an_empty_study_date(ds):
    ds.StudyDate = ""


def _an_empty_birth_date(ds):
    ds.PatientBirthDate = ""


def _an_empty_datetime(ds):
    ds.add_new(0x0008002A, "DT", "")


def _an_empty_content_date_and_a_birth_date(ds):
    _an_empty_content_date(ds)
    _a_birth_date(ds)


#: What a value-less REPLACE writes to a DT (`config_manager.VR_DUMMY`).
DT_DUMMY = "19000101"


def _an_acquisition_datetime(ds):
    """A top-level DT, `(0008,002a)`: the other VR Q5 A names."""
    ds.add_new(0x0008002A, "DT", "20040119072730")


def _a_nested_date(ds):
    """Scheduled-step item holding a date `(0040,0244)`."""
    item = Dataset()
    item.add_new(0x00400244, "DA", "20040119")
    ds.add_new(0x00400275, "SQ", Sequence([item]))


def _two_exports(tmp_path, source, extra, profile="none"):
    """The pass, then the file exported twice: by the session that ran the
    pass, and by a session reopened on the saved store under the same
    configuration. Returns `(live, reopened, rows, grade)`: the two
    written datasets, the store's ERROR/WARNING/DATA_LOSS rows, and the
    grade the live session's report states."""
    db = str(tmp_path / "s.db")
    config = _profile_config(tmp_path, profile, "c", **extra)
    with DicomSession(db) as session:
        session.ingest(source)
        if config:
            session.load_config(config)
        session.anonymize(session.audit())
        session.export(str(tmp_path / "live"), use_compression=False,
                       show_progress=False)
        report = tmp_path / "report.md"
        session.generate_report(str(report))
        session.save(sync=True)
    with DicomSession(db) as session:
        if config:
            session.load_config(config)
        session.export(str(tmp_path / "reopened"), use_compression=False,
                       show_progress=False)
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT action_type, details FROM audit_log WHERE action_type "
            "IN ('ERROR', 'WARNING', 'DATA_LOSS') ORDER BY rowid").fetchall()
    text = report.read_text(encoding="utf-8")
    grade = [g for g in ("PASS", "REVIEW_REQUIRED", "FAIL") if f"**{g}**" in text]
    return (_written(tmp_path / "live"), _written(tmp_path / "reopened"),
            rows, grade)


def _source_says(tmp_path, value, then=None):
    """A source stating `(0028,0303) value`, asserted to hold it: a source
    without the element would pass "absent afterwards" for nothing."""
    source = _source(tmp_path / "in", edit=_says(value, then))
    held = pydicom.dcmread(str(Path(source) / "ct.dcm"))[TEMPORAL].value
    assert held == value, "setup: the source states it"
    return source


@pytest.mark.parametrize("extra, edit, taken", [
    (_rules(t0008_0020="REMOVE"), None, ("0008,0020", "")),
    (_rules(t0008_0020="EMPTY"), None, ("0008,0020", "")),
    (_rules(t0008_0020="KEEP", t0008_0023="REMOVE"), None, ("0008,0023", None)),
    (_rules(t0008_0020="KEEP", t0008_0023="EMPTY"), None, ("0008,0023", "")),
    (_rules(t0008_0020="KEEP", t0008_0023="REPLACE"), None,
     ("0008,0023", "19000101")),
    (_rules(t0008_0020="KEEP", t0010_0030="REMOVE"), _a_birth_date,
     ("0010,0030", None)),
    (_rules(t0008_0020="KEEP", t0008_002a="REMOVE"), _an_acquisition_datetime,
     ("0008,002a", None)),
    (_rules(t0008_0020="KEEP", t0008_002a="EMPTY"), _an_acquisition_datetime,
     ("0008,002a", "")),
    (_rules(t0008_0020="KEEP", t0008_002a="REPLACE"), _an_acquisition_datetime,
     ("0008,002a", DT_DUMMY)),
    # #1044(a): a value of the configuration's that is not the dummy.
    (_rules(t0008_0020="KEEP",
            t0008_0023={"action": "REPLACE", "value": "20000101"}), None,
     ("0008,0023", "20000101")),
    (_rules(t0008_0020={"action": "REPLACE", "value": "20000101"}), None,
     ("0008,0020", "20000101")),
    (_rules(t0008_0020="KEEP",
            t0010_0030={"action": "REPLACE", "value": "20000101"}),
     _a_birth_date, ("0010,0030", "20000101")),
    (_rules(t0008_0020="KEEP",
            t0008_002a={"action": "REPLACE", "value": "20000101120000"}),
     _an_acquisition_datetime, ("0008,002a", "20000101120000")),
    # #1044(c): a date that held nothing, removed, does not hide one that
    # held a value.
    (_rules(t0008_0020="KEEP", t0008_0023="REMOVE", t0010_0030="REMOVE"),
     _an_empty_content_date_and_a_birth_date, ("0010,0030", None)),
], ids=["study_date_removed", "study_date_emptied", "content_date_removed",
        "content_date_emptied", "content_date_dummied", "birth_date_removed",
        "datetime_removed", "datetime_emptied", "datetime_dummied",
        "content_date_replaced_by_a_date", "study_date_replaced_by_a_date",
        "birth_date_replaced_by_a_date", "datetime_replaced_by_a_datetime",
        "an_empty_date_removed_beside_a_birth_date_removed"])
def test_a_sources_unmodified_is_withdrawn_beside_a_date_this_store_took(
        tmp_path, extra, edit, taken):
    """#1011 (owner ruling Q4 A, 2026-10-09). The source says `(0028,0303)
    UNMODIFIED`; the pass shifts no date, leaves others as ingested, and
    empties, removes or writes the dummy to one top-level date. Until
    #1011 the file was stamped `(0012,0062) YES` beside the source's
    `UNMODIFIED`, which was false of it. Now `(0028,0303)` is absent:
    nothing is written in its place, since no enumerated value says "some
    removed, none shifted, some kept". No row, and the grade stays PASS.

    Asserted live **and** from a reopened store: the evidence is the
    instance's stored record (`__remediated__`), not session state.

    Since #1044 (owner ruling Q2 A, 2026-12-15) a date this store replaced
    with a value of the configuration's that is not the dummy is a date
    taken too: the record vouches for the value the file carries, so the
    source's claim about that date is false. Nothing is written in its
    place either; a replacement is not a longitudinal shift. And a date
    whose element held nothing, removed beside one that held a value
    (the last case), does not hide the one that did.

    Kills: the source's value left; `REMOVED` or `MODIFIED` written in its
    place; the record read from the live session only; the dummy arm
    (`_remediated_values`) not read; the owner-stamped Study Date not
    read; a DT not counted (Q5 A names DA **and** DT: the three
    `datetime_` cases take `(0008,002a)` by each action); the vouch arm
    for a non-dummy replacement deleted (`*_replaced_by_a_date*`); the
    held-nothing skip ending the walk rather than skipping one tag."""
    source = _source_says(tmp_path, "UNMODIFIED", edit)
    live, reopened, rows, grade = _two_exports(tmp_path, source, extra)
    tag, expected = taken
    key = int(tag.replace(",", ""), 16)
    for ds in (live, reopened):
        assert (ds[key].value if key in ds else None) == expected, \
            "setup: the date this store took"
        assert ds.SeriesDate == "19970430", "setup: a date as ingested"
        assert _markers(ds)["removed"] == "YES"
        assert _markers(ds)["temporal"] is None
    assert rows == []
    assert grade == ["PASS"]


@pytest.mark.parametrize("extra, edit", [
    (_rules(t0008_0020="KEEP"), None),
    (_rules(t0008_0020="KEEP"), _an_empty_content_date),
    (_rules(t0008_0020="KEEP", t0010_0010="REMOVE", t0008_0080="EMPTY",
            t0008_0090="REPLACE"), None),
    # #1044(c): a REMOVE on a date whose element the source left
    # zero-length, by each arm that reaches one.
    (_rules(t0008_0020="REMOVE"), _an_empty_study_date),
    (_rules(t0008_0020="KEEP", t0008_0023="REMOVE"), _an_empty_content_date),
    (_rules(t0008_0020="KEEP", t0010_0030="REMOVE"), _an_empty_birth_date),
    (_rules(t0008_0020="KEEP", t0008_002a="REMOVE"), _an_empty_datetime),
    (_rules(t0008_0020="KEEP", t0008_0023="EMPTY"), _an_empty_content_date),
    (_rules(t0008_0020="KEEP", t0008_0023="REPLACE"), _an_empty_content_date),
], ids=["no_date_touched", "a_date_the_source_left_empty",
        "only_elements_that_are_not_dates_taken",
        "an_empty_study_date_removed", "an_empty_content_date_removed",
        "an_empty_birth_date_removed", "an_empty_datetime_removed",
        "an_empty_content_date_emptied", "an_empty_content_date_replaced"])
def test_a_sources_unmodified_stays_where_this_store_took_no_date(
        tmp_path, extra, edit):
    """The other side of Q4 A (B would have dropped these): with no date
    touched by this store, the source's `UNMODIFIED` is the source's claim
    and stays. A date the source itself left empty is not one this store
    took. A name removed, an institution emptied and a physician replaced
    are in the record and are not dates.

    A `REMOVE` on a date the source left zero-length takes no date either
    (#1044, owner ruling Q4 A, 2026-12-15). Until then the record named
    the tag and could not say the element held nothing, so the source's
    `UNMODIFIED` was withdrawn from a file none of whose date values
    changed, while `EMPTY` and a value-less `REPLACE` on the same element
    found nothing to write and left it. The record now notes "held
    nothing" (`_remediated_held_nothing`), stored, so the reopened export
    says the same.

    Kills: a blanket withdrawal whenever nothing is determined; the
    record read without its VR filter (any removal withdrawing it); an
    empty date read as taken on no record; the held-nothing skip deleted
    (`an_empty_*_removed`), or the mark not stored (the reopened side)."""
    source = _source_says(tmp_path, "UNMODIFIED", edit)
    live, reopened, rows, grade = _two_exports(tmp_path, source, extra)
    for ds in (live, reopened):
        assert _markers(ds)["removed"] == "YES"
        assert ds.SeriesDate == "19970430", "setup: a date as ingested"
        assert _markers(ds)["temporal"] == "UNMODIFIED"
    assert rows == [] and grade == ["PASS"]


@pytest.mark.parametrize("stated, expected", [
    ("MODIFIED", "MODIFIED"), ("REMOVED", "REMOVED"),
    ("unmodified", None), (" UNMODIFIED", None),
    (["UNMODIFIED", "UNMODIFIED"], ["UNMODIFIED", "UNMODIFIED"]),
    (None, None)],
    ids=["modified", "removed", "lower_case", "padded", "two_values", "absent"])
def test_only_a_sources_unmodified_is_withdrawn(tmp_path, stated, expected):
    """Beside a Study Date this store removed. A source's `MODIFIED` or
    `REMOVED` is its claim about an earlier step and stays. `unmodified`
    is no valid CS and is read as its writer meant it, as Burned In
    Annotation `yes` is. Two values are not the enumerated value and are
    left as written. A source that states nothing gains nothing.

    Kills: the element deleted whatever it says; a case-sensitive
    comparison; an element written where the source had none."""
    def edit(ds):
        if stated is not None:
            with pydicom.config.disable_value_validation():
                ds.add_new(TEMPORAL, "CS", stated)
    source = _source(tmp_path / "in", edit=edit)
    ds = _pipeline(tmp_path, "none", source=source,
                   **_rules(t0008_0020="REMOVE"))
    assert _markers(ds)["removed"] == "YES", "setup: the pass was whole"
    assert ds.StudyDate == "", "setup: the date this store took"
    assert _markers(ds)["temporal"] == expected


def test_a_rule_on_the_marker_keeps_a_sources_unmodified(tmp_path):
    """A rule on `(0028,0303)`, KEEP included, means the configuration
    decides that element (M7): the export neither stamps nor withdraws
    it. Kills: the withdrawal placed outside the `ruled` check."""
    source = _source_says(tmp_path, "UNMODIFIED")
    ds = _pipeline(tmp_path, "none", source=source, **_rules(
        t0008_0020="KEEP", t0008_0023="REMOVE", t0028_0303="KEEP"))
    assert _markers(ds)["removed"] == "YES"
    assert "ContentDate" not in ds, "setup: the date this store took"
    assert _markers(ds)["temporal"] == "UNMODIFIED"


def test_a_date_written_back_since_does_not_withdraw_it(tmp_path):
    """The record says where this store wrote; the file says whether the
    date is still gone. A Content Date this store removed and a caller
    then wrote back, under a re-audit that keeps it, is a date in the file
    again: nothing of this store's doing is left in it, and the source's
    `UNMODIFIED` stays. Kills: the record's word read without asking what
    the file will carry at that tag."""
    source = _source_says(tmp_path, "UNMODIFIED")
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(source)
        session.load_config(_config(
            tmp_path, "first.yaml", privacy_profile="none",
            **_rules(t0008_0020="KEEP", t0008_0023="REMOVE")))
        session.anonymize(session.audit())
        [inst] = _instances(session)
        assert "0008,0023" in (inst._remediated_blank or "").split(), "setup"
        inst.set_attr("0008,0023", "19970430")
        session.load_config(_config(
            tmp_path, "second.yaml", privacy_profile="none",
            **_rules(t0008_0020="KEEP", t0008_0023="KEEP")))
        session.anonymize(session.audit())
        assert "0008,0023" in (inst._remediated_blank or "").split(), \
            "setup: the record still names the tag"
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert _markers(ds)["removed"] == "YES", "setup: the re-audit was whole"
    assert ds.ContentDate == "19970430", "setup: the date is back"
    assert _markers(ds)["temporal"] == "UNMODIFIED"


def test_a_study_date_set_back_on_the_study_does_not_withdraw_it(tmp_path):
    """The Study Date a file carries is the `Study`'s (#566, #624), so that
    is the value asked about, not the instance's copy, which the removal
    took out of the graph and nothing puts back. Kills: the instance's own
    attributes read without the owner stamps over them."""
    source = _source_says(tmp_path, "UNMODIFIED")
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, "first.yaml", privacy_profile="none",
                                    **_rules(t0008_0020="REMOVE")))
        session.anonymize(session.audit())
        [inst] = _instances(session)
        assert "0008,0020" in (inst._remediated_blank or "").split(), "setup"
        session.store.patients[0].studies[0].study_date = "20040119"
        session.load_config(_config(tmp_path, "second.yaml", privacy_profile="none",
                                    **_rules(t0008_0020="KEEP")))
        session.anonymize(session.audit())
        assert not inst.attributes.get("0008,0020"), \
            "setup: the instance's own copy is still gone"
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert _markers(ds)["removed"] == "YES", "setup: the re-audit was whole"
    assert ds.StudyDate == "20040119", "setup: the owner's date is written"
    assert _markers(ds)["temporal"] == "UNMODIFIED"


def test_an_instances_own_study_date_does_not_stand_for_the_studys(tmp_path):
    """The other direction of the test above: the `Study` holds no date
    (this store removed it) and the instance's own copy holds one a caller
    wrote back. The file carries the `Study`'s, empty, so the date this
    store took is still gone from the file and the source's `UNMODIFIED`
    is withdrawn. Kills: the instance's copy laid over the owner stamp
    (`{**stamps, **instance.attributes}`), which reads a date the file
    will not carry."""
    source = _source_says(tmp_path, "UNMODIFIED")
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, "first.yaml", privacy_profile="none",
                                    **_rules(t0008_0020="REMOVE")))
        session.anonymize(session.audit())
        [inst] = _instances(session)
        assert "0008,0020" in (inst._remediated_blank or "").split(), "setup"
        inst.set_attr("0008,0020", "20040119")
        session.load_config(_config(tmp_path, "second.yaml", privacy_profile="none",
                                    **_rules(t0008_0020="KEEP")))
        session.anonymize(session.audit())
        assert inst.attributes.get("0008,0020") == "20040119", \
            "setup: the instance's own copy holds a date"
        assert not session.store.patients[0].studies[0].study_date, \
            "setup: the Study holds none"
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert _markers(ds)["removed"] == "YES", "setup: the re-audit was whole"
    assert ds.StudyDate == "", "setup: the file carries the Study's, empty"
    assert _markers(ds)["temporal"] is None


def _keep_the_identity_marker(extra):
    return {"phi_tags": {**extra["phi_tags"], "0012,0062": {"action": "KEEP"}}}


@pytest.mark.parametrize("extra, edit", [
    (_rules(t0008_0020="REMOVE"), _says("UNMODIFIED", lambda ds: setattr(
        ds, "BurnedInAnnotation", "YES"))),
    (_keep_the_identity_marker(_rules(t0008_0020="REMOVE")),
     _says("UNMODIFIED")),
], ids=["burned_in_annotation_yes", "a_rule_on_0012_0062"])
def test_the_withdrawal_does_not_wait_on_yes(tmp_path, extra, edit):
    """The withdrawal goes with the markers this export writes, not with
    `(0012,0062) YES` alone. A file whose YES is held back (it declares
    Burned In Annotation `YES`), or whose `(0012,0062)` a rule decides, is
    still a file this export stamps: the method value is written, and the
    source's `UNMODIFIED` beside the Study Date this store removed is
    withdrawn. Kills: the withdrawal tied to YES being written."""
    source = _source(tmp_path / "in", edit=edit)
    assert pydicom.dcmread(str(Path(source) / "ct.dcm"))[TEMPORAL].value \
        == "UNMODIFIED", "setup: the source states it"
    live, reopened, _, _ = _two_exports(tmp_path, source, extra)
    for ds in (live, reopened):
        assert ds.StudyDate == "", "setup: the date this store took"
        markers = _markers(ds)
        assert markers["removed"] is None, "setup: no YES in this file"
        assert str(markers["method"]).startswith(
            f"isocenter/{VERSION}; none; v1:"), "setup: the export stamped it"
        assert markers["temporal"] is None


def _a_private_date(ds):
    ds.add_new(0x00330010, "LO", "E2 PRIVATE")
    ds.add_new(0x00331001, "DA", "20040119")


@pytest.mark.parametrize("extra, edit, gone", [
    (_rules(t0008_0020="KEEP", t0008_0030="REMOVE"), None,
     lambda ds: "StudyTime" not in ds or ds.StudyTime in ("", None)),
    (_rules(t0008_0020="KEEP", t0040_0244="REMOVE"), _a_nested_date,
     lambda ds: 0x00400244 not in ds[0x00400275][0]),
    (_rules(t0008_0020="KEEP"), _a_private_date,
     lambda ds: 0x00331001 not in ds),
], ids=["a_time", "a_nested_date", "a_private_date"])
def test_the_limits_of_what_withdraws_a_sources_unmodified(
        tmp_path, extra, edit, gone):
    """Pinned limits of #1011, not behaviour to rely on: each of these
    exports the source's `UNMODIFIED` beside something this store took.

    - **A time** (owner ruling Q5 A): DA and DT only, as the stamp reads;
      an emptied or removed TM does not count.
    - **A date inside a sequence** (#991): a nested item has no record of
      what a pass left in it, so there is nothing to read.
    - **A private date** removed by `remove_private_tags`: the record
      holds the one word `private` for every odd-group tag, which names
      no element and no VR. Accepted as stated (owner ruling Q2 A on the
      review of #1043, and again Q3 A on #1044, 2026-12-15).

    A date replaced by a value that is not the VR's dummy was the fourth
    limit here until #1044; it is a date taken now, in the test above.

    A test here going red means one of them changed: move it to the test
    above, with an `**Output:**` line."""
    source = _source_says(tmp_path, "UNMODIFIED", edit)
    live, reopened, _, _ = _two_exports(tmp_path, source, extra)
    for ds in (live, reopened):
        assert gone(ds), "setup: what this store took"
        assert _markers(ds)["removed"] == "YES"
        assert _markers(ds)["temporal"] == "UNMODIFIED"


def _no_study_date(ds):
    del ds.StudyDate


def test_an_absent_study_date_under_remove_is_the_same_in_both_generations(
        tmp_path):
    """The source has no Study Date and the rule is `0008,0020: REMOVE`:
    nothing is removed, nothing recorded, and the first export keeps the
    source's `UNMODIFIED` while stamping the Type 2 Study Date empty.
    Re-ingested, that empty element is one the second pass removes. Until
    #1044 that removal read as a date taken and the second export withdrew
    the `UNMODIFIED` from a file with the same dates; now the record notes
    the element held nothing, and both generations say the same. Kills:
    the held-nothing mark not set on the owner (Study Date) arm."""
    source = _source_says(tmp_path, "UNMODIFIED", _no_study_date)
    extra = _rules(t0008_0020="REMOVE")
    first = _pipeline(tmp_path, "none", source=source, name="one", **extra)
    assert first.StudyDate == "", "setup: the export stamps it empty"
    assert _markers(first)["temporal"] == "UNMODIFIED"
    second = _pipeline(tmp_path, "none", source=str(tmp_path / "one_out"),
                       name="two", **extra)
    assert second.StudyDate == "" and second.SeriesDate == first.SeriesDate
    assert _markers(second)["temporal"] == "UNMODIFIED"


def _two_passes(tmp_path, source, first, second, between=None):
    """ingest, pass under `first`, `between(session)`, pass under `second`,
    export live, then reopen and export again. Returns `(live, reopened)`."""
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, "first.yaml",
                                    privacy_profile="none", **first))
        session.anonymize(session.audit())
        if between is not None:
            between(session)
        session.load_config(_config(tmp_path, "second.yaml",
                                    privacy_profile="none", **second))
        session.anonymize(session.audit())
        session.export(str(tmp_path / "live"), use_compression=False,
                       show_progress=False)
        session.save(sync=True)
    with DicomSession(db) as session:
        session.load_config(str(tmp_path / "second.yaml"))
        session.export(str(tmp_path / "reopened"), use_compression=False,
                       show_progress=False)
    return _written(tmp_path / "live"), _written(tmp_path / "reopened")


def test_a_held_nothing_mark_is_cleared_by_a_later_removal_of_a_value(
        tmp_path):
    """The P5 shape of #1044's brief. Pass 1 removes a Content Date the
    source left empty: held nothing, no date taken. A caller then writes a
    date there, and pass 2 removes that value: a date this store took, so
    the source's `UNMODIFIED` is withdrawn. Kills: a mark that, once set,
    is never cleared by a later write that takes a value."""
    source = _source_says(tmp_path, "UNMODIFIED", _an_empty_content_date)
    rules = _rules(t0008_0020="KEEP", t0008_0023="REMOVE")

    def write_a_date_back(session):
        [inst] = _instances(session)
        assert (inst._remediated_held_nothing or "").split() == ["0008,0023"], \
            "setup: pass 1 removed an element that held nothing"
        inst.set_attr("0008,0023", "20010101")

    live, reopened = _two_passes(tmp_path, source, rules, rules,
                                 write_a_date_back)
    for ds in (live, reopened):
        assert "ContentDate" not in ds, "setup: pass 2 removed the value"
        assert _markers(ds)["removed"] == "YES"
        assert _markers(ds)["temporal"] is None


@pytest.mark.parametrize("tag, keep", [
    ("0008,0023", {"0008,0020": {"action": "KEEP"}}),
    ("0008,0020", {}),
], ids=["content_date_item_arm", "study_date_owner_arm"])
def test_a_date_emptied_then_removed_still_withdraws(tmp_path, tag, keep):
    """The P8 shape of #1044's brief. Pass 1 empties a date that held a
    value: a date taken. Pass 2 removes the `''` pass 1 left. The element
    held nothing just before pass 2's write, but this store had already
    taken the date, so the mark is not set and the source's `UNMODIFIED`
    stays withdrawn, live and after a reopen. Kills: a rule that sets the
    mark from the element alone, on the item arm and on the owner arm."""
    source = _source_says(tmp_path, "UNMODIFIED")
    first = {"phi_tags": {**keep, tag: {"action": "EMPTY"}}}
    second = {"phi_tags": {**keep, tag: {"action": "REMOVE"}}}

    def emptied(session):
        [inst] = _instances(session)
        assert inst.attributes.get(tag) == "", "setup: pass 1 emptied it"

    live, reopened = _two_passes(tmp_path, source, first, second, emptied)
    key = int(tag.replace(",", ""), 16)
    for ds in (live, reopened):
        assert key not in ds or ds[key].value in ("", None), \
            "setup: the date is gone"
        assert _markers(ds)["removed"] == "YES"
        assert _markers(ds)["temporal"] is None


def test_the_record_notes_an_element_that_held_nothing():
    """The writer, at the remediation's one recording site
    (`RemediationService._record_what_is_left`). A removal of an even-group
    element holding `''` is noted; the blank record is the same as it was
    before #1044, so the #594 lock reads the same. A later write of a
    value at the tag clears the note, and a removal after that one is a
    date taken, so it is not noted again. A dummy is a value. Kills: the
    note written for an element that held a value; the note left over
    after a value is written; the blank record changed by the note."""
    from isocenter.entities import Instance
    record = remediation.RemediationService._record_what_is_left
    inst = Instance(sop_instance_uid="1.2.3")
    inst.attributes["0008,0023"] = ""
    record(inst, "0008,0023", None)
    assert inst._remediated_held_nothing == "0008,0023"
    assert inst._remediated_blank == "0008,0023"
    assert inst.remediation_vouches_for("0008,0023", None)

    inst.attributes["0008,0023"] = "20010101"
    record(inst, "0008,0023", None)
    assert inst._remediated_held_nothing is None
    assert inst._remediated_blank == "0008,0023"

    inst.attributes["0008,0023"] = ""
    record(inst, "0008,0023", None)
    assert inst._remediated_held_nothing is None, \
        "a date this store took is not noted again"

    other = Instance(sop_instance_uid="1.2.4")
    other.attributes["0008,0021"] = "19000101"
    record(other, "0008,0021", None)
    assert other._remediated_held_nothing is None, "a dummy is a value"

    for held in (None, " ", b"", ["", " "]):
        item = Instance(sop_instance_uid="1.2.5")
        if held is not None:
            item.attributes["0008,0022"] = held
        record(item, "0008,0022", "")
        assert item._remediated_held_nothing == "0008,0022", held
        record(item, "0008,0022", "20010101")
        assert item._remediated_held_nothing is None, held


def test_a_removed_empty_private_element_records_no_held_nothing_word():
    """The note holds even-group tags only: the word `private` stands for
    every odd-group tag in the blank record and never in the note, so a
    reader of the note never meets it. Kills: the even-group rule
    dropped."""
    from isocenter.entities import Instance
    inst = Instance(sop_instance_uid="1.2.3")
    inst.attributes["0033,1001"] = ""
    remediation.RemediationService._record_what_is_left(inst, "0033,1001", None)
    assert inst._remediated_blank == "private"
    assert inst._remediated_held_nothing is None


def test_write_tree_writes_a_sources_unmodified_as_the_graph_holds_it(tmp_path):
    """`write_tree()` is the serializer without the pipeline: it stamps
    nothing and withdraws nothing, so the graph's `(0028,0303)` is written
    beside the removed Study Date. Kills: the withdrawal placed where both
    doors pass (`_create_ds`, `export_stamp_attributes`).

    The same holds beside a Study Date this store shifted (#1040, owner
    ruling Q1 A, 2026-12-15): `write_tree()` writes no marker and keeps a
    source `(0028,0303)` as written, and `session.export()` is the door
    whose file says how it was de-identified."""
    source = _source_says(tmp_path, "UNMODIFIED")
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, "c.yaml", privacy_profile="none",
                                    **_rules(t0008_0020="REMOVE")))
        session.anonymize(session.audit())
        session.export(str(tmp_path / "session"), use_compression=False,
                       show_progress=False)
        for patient in session.store.patients:
            DicomExporter.write_tree(patient, str(tmp_path / "tree"),
                                     show_progress=False)
        [inst] = _instances(session)
        assert inst.attributes["0028,0303"] == "UNMODIFIED", \
            "the withdrawal never enters the graph"
    assert _markers(_written(tmp_path / "session"))["temporal"] is None
    assert _markers(_written(tmp_path / "tree"))["temporal"] == "UNMODIFIED"


def test_write_tree_keeps_a_sources_unmodified_beside_a_shifted_date(tmp_path):
    """#1040, owner ruling Q1 A (2026-12-15): `write_tree()` applies no
    de-identification, the markers included, so a source's `UNMODIFIED`
    is written as the graph holds it even beside a Study Date this store
    shifted. The pipeline's file says `MODIFIED`. Pinned so that a change
    to the serializer is a decision, not a side effect."""
    source = _source_says(tmp_path, "UNMODIFIED")
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(source)
        session.anonymize(session.audit())
        session.export(str(tmp_path / "session"), use_compression=False,
                       show_progress=False)
        for patient in session.store.patients:
            DicomExporter.write_tree(patient, str(tmp_path / "tree"),
                                     show_progress=False)
    live, tree = _written(tmp_path / "session"), _written(tmp_path / "tree")
    assert tree.StudyDate == live.StudyDate != "20040119", \
        "setup: the Study Date is shifted in both files"
    assert _markers(live)["temporal"] == "MODIFIED"
    assert _markers(tree) == {"removed": None, "method": None, "codes": None,
                              "temporal": "UNMODIFIED"}


# --- M13: a declared burned-in annotation (review of L12, F1) ---------------

def _burned_in(value):
    def edit(ds):
        ds.BurnedInAnnotation = value
    return edit


@pytest.mark.parametrize("value", ["YES", "yes"])
def test_a_declared_burned_in_annotation_holds_back_yes(tmp_path, value):
    """Owner ruling on the review of L12 (F1). PS3.3 C.7.1.1 defines
    `(0012,0062) YES` as identity removed from the Attributes *and the Pixel
    Data*, and Isocenter does not read the pixels: a file that itself says
    `(0028,0301) YES` (text drawn into the pixels, by the scanner's own
    account) cannot also say the identity is gone. YES is held back; the
    method value, which only names what ran, and the temporal marker are
    written as ever. `yes` is not a valid CS, and is read as the scanner
    meant it. Kills: the check dropped; a case-sensitive comparison;
    everything held back, not YES alone."""
    ds = _pipeline(tmp_path, source=_source(tmp_path / "in",
                                            edit=_burned_in(value)))
    assert ds.BurnedInAnnotation == value, "setup: the flag reaches the file"
    assert _markers(ds) == {"removed": None, "method": ours(*FLOOR),
                            "codes": None, "temporal": "MODIFIED"}


def test_a_burned_in_annotation_of_no_leaves_yes(tmp_path):
    """The other direction: `(0028,0301) NO`, the flag `redact()` writes on
    the pixels it cleared, is no declaration of burned-in text, so the file
    says YES. Kills: holding back on the element's presence, not its
    value."""
    ds = _pipeline(tmp_path, source=_source(tmp_path / "in",
                                            edit=_burned_in("NO")))
    assert ds.BurnedInAnnotation == "NO", "setup"
    assert _markers(ds)["removed"] == "YES"


def test_held_back_yes_leaves_a_source_no_as_it_was(tmp_path):
    """Held back means not written: a source `(0012,0062) NO` stays `NO`,
    and nothing else is put in its place. Kills: YES held back by writing
    `NO`, or by deleting the source's value."""
    ds = _pipeline(tmp_path, source=_source(tmp_path / "in", identity_removed="NO",
                                            edit=_burned_in("YES")))
    assert _markers(ds)["removed"] == "NO"


# --- M11, M12 ---------------------------------------------------------------

def test_the_dead_deid_stamper_is_gone():
    """M11. Deleted, not deprecated (one spelling per behaviour): it wrote
    `113100`, the claim Q2 declines, and nothing called it."""
    assert not hasattr(remediation.RemediationService, "add_global_deid_tags")
    assert not hasattr(services, "CODE_BASIC_PROFILE")
    assert not hasattr(services, "CODE_CLEAN_PIXEL")


def test_every_method_value_fits_an_lo():
    """M12. LO holds 64 characters. The longest built-in label under a
    17-character version is exactly 64; a wider hex prefix, or any label
    longer than the floor's, overflows, and pydicom refuses or truncates
    at write. Kills: a format or label that overflows LO."""
    from pydicom.config import RAISE
    from pydicom.valuerep import validate_value
    version = "10.10.10rc10.dev1"
    assert len(version) == 17
    lengths = {}
    for base in (*configuration.profiles.PRIVACY_PROFILES, "none",
                 "floor over basic@2026c", "/Users/someone/secret/profile.yaml"):
        value = configuration._deid_method_value(
            ScanPolicy("v1:" + "f" * 64, base), version)
        validate_value("LO", value, RAISE)
        lengths[base] = len(value)
    assert lengths == {"basic@2026c": 53, "none": 46,
                       "floor over basic@2026c": 64,
                       "/Users/someone/secret/profile.yaml": 58}
