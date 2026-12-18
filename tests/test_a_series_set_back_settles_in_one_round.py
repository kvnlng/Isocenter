"""A Series whose UID was set back settles in one `anonymize(audit())` (#777).

Measured at 409b4ad6 on 3.12.14 and 3.14.7t, under the floor and `basic`,
live and across a save and a reopen (X16 brief, section 1): after a pass, a
caller sets a Series' UID back to the source and runs `anonymize(audit())`.
The audit raises the Series finding alone -- the instance's copy holds this
store's minted UID, which every scan skips (#544) -- and records every
instance under the Series IDENTIFIED because of it. The pass replaces the
Series UID, but nothing stamped the instance: `_settle_statuses` only
demoted. The instance stayed IDENTIFIED, the grade was not PASS, no
`(0012,0062)` was written, and a second round was needed.

Owner ruling Q1 A (2026-12-18): a pass-end promotion arm on positive
evidence. An instance is stamped REMEDIATED only when the audit recorded it
IDENTIFIED by its Series alone (the tally's carried-only map, keyed by the
audit-time SOP UID), its Series' pass-start UID settled this pass and reads
closed now, and the instance was IDENTIFIED and current at pass start and
still is. Everything else stays as it was: an instance with its own finding
(Q-C5), a declined Series, a pass with no tally, and a `redact()` between
the audit and the pass (it moves the SOP UID; a re-audit settles it).

This file names `isocenter.session`, `isocenter.remediation` and
`isocenter.entities`, so their probe rows are charged with it.
"""
import pickle
import re

import pydicom
import pytest

from isocenter import Session
from isocenter.entities import PhiStatus
from isocenter.privacy import PhiFinding

from support.ct_small_files import study_uid, write_ct

SUFFIX = "7001"
SOURCE_SERIES = study_uid(SUFFIX) + ".1"
OTHER_SERIES = "1.2.826.0.1.3680043.10.9999.777.3"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _series(s):
    return s.store.patients[0].studies[0].series[0]


def _inst(s):
    return _series(s).instances[0]


def _graded(session, root, name="graded"):
    """`(reasons, passed, the one exported file)`."""
    out = root / f"out-{name}"
    session.export(str(out), use_compression=False)
    session.generate_report(str(root / f"{name}.md"))
    text = (root / f"{name}.md").read_text(encoding="utf-8")
    basis = text.split("## 5. Validation & Verification", 1)[1].split(
        "*   **Metadata Remediation:**", 1)[0]
    reasons = ([] if "**Grade Basis:** PASS" in basis
               else re.findall(r"^    \*   (.*)$", basis, flags=re.M))
    [written] = list(out.rglob("*.dcm"))
    return reasons, ("**PASS**" in text), pydicom.dcmread(str(written))


def _db(root):
    write_ct(root / "in" / "a.dcm", "PID-1", SUFFIX, name="Alpha^One")
    return str(root / "s.db")


def _passed_once(root, profile=None):
    """A session over one CT, audited and passed once, its Series then set
    back to the source UID."""
    session = Session(_db(root))
    if profile is not None:
        config = root / "c.yaml"
        config.write_text(f"privacy_profile: {profile}\n", encoding="utf-8")
        session.load_config(str(config))
    session.ingest(str(root / "in"))
    session.anonymize(session.audit())
    assert _inst(session).phi_status is PhiStatus.REMEDIATED
    _series(session).series_instance_uid = SOURCE_SERIES
    return session


def _series_only(report):
    return [f for f in report.findings if f.entity_type == "Series"]


def _settled(session, root):
    """The instance REMEDIATED, the Series replaced, PASS, and `YES`."""
    assert _inst(session).phi_status is PhiStatus.REMEDIATED
    assert _series(session).series_instance_uid.startswith("2.25.")
    reasons, passed, ds = _graded(session, root)
    assert passed and reasons == [], reasons
    assert ds.PatientIdentityRemoved == "YES"
    assert ds.SeriesInstanceUID == _series(session).series_instance_uid


def _not_lifted(session, root):
    assert _inst(session).phi_status is PhiStatus.IDENTIFIED
    reasons, passed, ds = _graded(session, root)
    assert not passed
    assert any("read IDENTIFIED" in r for r in reasons), reasons
    assert "PatientIdentityRemoved" not in ds
    return reasons


@pytest.mark.parametrize("profile", [None, "basic"], ids=["floor", "basic"])
def test_a_series_set_back_settles_in_one_round(tmp_path, profile):
    """The issue's shape. Before: IDENTIFIED, "1 entity read IDENTIFIED",
    no `(0012,0062)`, until a second round. Kills: the promotion arm
    removed."""
    with _passed_once(tmp_path, profile) as session:
        report = session.audit()
        assert [(f.entity_type, f.tag) for f in report.findings] == [
            ("Series", "0020,000e")]
        assert _inst(session).phi_status is PhiStatus.IDENTIFIED
        session.anonymize(report)
        _settled(session, tmp_path)


def test_a_series_set_to_another_uid_settles_in_one_round(tmp_path):
    """A third UID, neither the source nor a minted one: the same."""
    with _passed_once(tmp_path) as session:
        _series(session).series_instance_uid = OTHER_SERIES
        session.anonymize(session.audit())
        _settled(session, tmp_path)


def test_an_instance_with_its_own_open_finding_is_not_lifted(tmp_path):
    """The instance holds its own finding, and only the Series is handed
    in: it stays IDENTIFIED. Kills: the carried-only gate removed (every
    instance under a settled Series lifted)."""
    with _passed_once(tmp_path) as session:
        _inst(session).set_attr("0008,0080", "General Hospital")
        report = session.audit()
        assert ("Instance", "0008,0080") in {
            (f.entity_type, f.tag) for f in report.findings}
        session.anonymize(_series_only(report))
        _not_lifted(session, tmp_path)


def test_an_instance_whose_uid_moved_with_findings_open_is_not_lifted(
        tmp_path):
    """A fresh store: pass 1 hands only the instance's SOP UID finding, so
    its UID is minted while its other findings stay open; pass 2 hands the
    Series alone. Kills: gate (b) written as "nothing was raised under the
    instance's pass-start UID", which a moved UID satisfies."""
    with Session(_db(tmp_path)) as session:
        session.ingest(str(tmp_path / "in"))
        report = session.audit()
        session.anonymize([f for f in report.findings
                           if f.entity_type == "Instance"
                           and f.tag == "0008,0018"])
        assert _inst(session).sop_instance_uid.startswith("2.25.")
        session.anonymize(_series_only(report))
        _not_lifted(session, tmp_path)


def test_a_redaction_between_the_audit_and_the_pass_lifts_nothing(tmp_path):
    """`redact()` moves the SOP UID after the audit, so the instance the pass
    sees is not the one the audit recorded under that UID: it stays
    IDENTIFIED until a re-audit (owner ruling Q1, fails closed). Kills: a
    map keyed on the instance object rather than its audit-time UID."""
    with _passed_once(tmp_path) as session:
        session.configuration.add_rule("*", redaction_zones=[[0, 4, 0, 4]])
        report = session.audit()
        before = _inst(session).sop_instance_uid
        session.redact(show_progress=False)
        assert _inst(session).sop_instance_uid != before
        assert _inst(session).phi_status is PhiStatus.IDENTIFIED
        session.anonymize(report)
        _not_lifted(session, tmp_path)
        # The re-audit reads the instance as it now stands: nothing left.
        session.anonymize(session.audit())
        assert _inst(session).phi_status is PhiStatus.CLEARED
        reasons, passed, _ds = _graded(session, tmp_path, "reaudited")
        assert passed and reasons == [], reasons


def test_a_kept_report_settles_a_set_back_series_across_a_reopen(tmp_path):
    """Set back, audit, save, close; reopen and hand the kept report in,
    pickled on the way. Kills: the map not carried on the report's tally
    (`audit()`'s copy, the session's working copy, or the pickle)."""
    with _passed_once(tmp_path) as session:
        report = pickle.loads(pickle.dumps(session.audit()))
        session.save(sync=True)
    with Session(str(tmp_path / "s.db")) as session:
        assert _inst(session).phi_status is PhiStatus.IDENTIFIED
        session.anonymize(report)
        _settled(session, tmp_path)


def test_a_series_handed_late_still_lifts_no_instance_with_findings(tmp_path):
    """Q-C5: the instance's own findings in pass 1, the Series alone in
    pass 2. The instance stays IDENTIFIED: a Series handed in late completes
    an instance only when its own findings are handed again or a re-audit
    runs. Kills: the evidence read from the tally's drained raised set (the
    instance's uid is gone from it after pass 1)."""
    with _passed_once(tmp_path) as session:
        _inst(session).set_attr("0008,0080", "General Hospital")
        report = session.audit()
        session.anonymize([f for f in report.findings
                           if f.entity_type != "Series"])
        session.anonymize(_series_only(report))
        _not_lifted(session, tmp_path)


def test_a_declined_series_lifts_nothing(tmp_path):
    """The Series finding carries another store's replacement, so it is
    declined (#644) and its UID stays the source's. Held by the pass end's
    demotion of a finding whose UID settled incomplete: the declined key
    leaves the Series' UID incomplete, so the Series and every instance
    under it are demoted whatever the promotion arm holds. The declined-
    entity demotion, the tally's False-branch demotion, the Series-closed
    gate and the live arm's pending clause each hold it too; a mutant
    removing all four together still passes (X16 mutants-1.log). It pins
    that the promotion arm does not outrank a demotion."""
    with _passed_once(tmp_path) as session:
        report = session.audit()
        for finding in _series_only(report):
            finding.remediation_proposal.new_value = "2.25.1234567890"
        session.anonymize(report)
        assert _series(session).series_instance_uid == SOURCE_SERIES
        reasons = _not_lifted(session, tmp_path)
        assert any("declined remediation" in r for r in reasons), reasons


def test_a_pass_without_a_tally_lifts_nothing(tmp_path):
    """A plain list and no tally, as in a reopened session handed a list
    rather than the report: nothing says the instance was IDENTIFIED by its
    Series alone. Kills: no tally read as "nothing else was raised"."""
    with _passed_once(tmp_path) as session:
        report = session.audit()
        # A reopened session without the report holds no tally; this one
        # forgets its own, so the list below is all the pass has.
        session._scan_tally = None
        session.anonymize(list(_series_only(report)))
        _not_lifted(session, tmp_path)


def test_an_instance_edited_after_the_audit_is_not_lifted(tmp_path):
    """Set back, audit, then an edit to the instance no scan read: its
    status is stale at pass start, and the pass does not vouch for it."""
    with _passed_once(tmp_path) as session:
        report = session.audit()
        _inst(session).set_attr("0008,1030", "Edited After The Audit")
        session.anonymize(report)
        assert _inst(session).phi_status is PhiStatus.UNSCANNED
        assert _inst(session)._phi_status is PhiStatus.IDENTIFIED


def test_a_pickled_report_from_before_the_field_lifts_nothing(tmp_path):
    """A tally pickled before the map existed carries no `_carried_only`.
    Kills: a missing map read as "every instance was carried"."""
    with _passed_once(tmp_path) as session:
        report = session.audit()
        session.save(sync=True)
    del report._scan_tally._carried_only
    with Session(str(tmp_path / "s.db")) as session:
        session.anonymize(report)
        _not_lifted(session, tmp_path)


def test_a_finding_with_no_proposal_keeps_its_instance_out_of_the_map(
        tmp_path):
    """A finding with no proposal is not counted by the tally (`_ScanTally`
    skips it) but it is a finding on the instance: the instance was not
    IDENTIFIED by its Series alone. Kills: the map built from the tally's
    raised set rather than from every finding."""
    with _passed_once(tmp_path) as session:
        report = session.audit()
        inst = _inst(session)
        bare = PhiFinding(entity_uid=inst.sop_instance_uid,
                          entity_type="Instance", field_name="note",
                          value="x", reason="no proposal", tag="0008,0080",
                          entity=inst)
        session._record_scan_results(
            list(report.findings) + [bare],
            session.configuration._scan_policy())
        assert inst.sop_instance_uid not in session._scan_tally._carried_only
        assert not session._scan_tally.raised_under(inst.sop_instance_uid)
        session.anonymize(_series_only(report))
        _not_lifted(session, tmp_path)


def test_the_map_names_each_instance_carried_by_its_series_alone(tmp_path):
    """What the audit puts on the tally: the instance's audit-time SOP UID
    to its Series' audit-time UID, and the report's copy carries it."""
    with _passed_once(tmp_path) as session:
        report = session.audit()
        sop = _inst(session).sop_instance_uid
        assert session._scan_tally._carried_only == {sop: SOURCE_SERIES}
        assert report._scan_tally._carried_only == {sop: SOURCE_SERIES}
        assert report._scan_tally.copy()._carried_only == {sop: SOURCE_SERIES}


def test_a_series_finding_the_tally_does_not_count_completes_nothing(
        tmp_path):
    """A Series finding with no proposal is not counted by the tally, so
    nothing settles its UID (`settle` answers None), even when the Series
    reads closed: the instance it carried stays IDENTIFIED. Kills: the
    promotion run for a Series whose UID settled None as well as True."""
    with Session(_db(tmp_path)) as session:
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        series = _series(session)
        minted = series.series_instance_uid
        assert minted.startswith("2.25.")
        assert _inst(session).phi_status is PhiStatus.REMEDIATED
        bare = PhiFinding(entity_uid=minted, entity_type="Series",
                          field_name="series_instance_uid", value=minted,
                          reason="no proposal", tag="0020,000e",
                          entity=series)
        session._record_scan_results(
            [bare], session.configuration._scan_policy())
        sop = _inst(session).sop_instance_uid
        assert session._scan_tally._carried_only == {sop: minted}
        assert not session._scan_tally.raised_under(minted)
        assert _inst(session).phi_status is PhiStatus.IDENTIFIED
        session.anonymize([bare])
        assert series.series_instance_uid == minted
        assert _inst(session).phi_status is PhiStatus.IDENTIFIED


def test_an_instance_moved_to_another_series_is_not_lifted_by_it(tmp_path):
    """The map names the Series the audit saw the instance under. An
    instance moved by hand from Series A, whose finding is not handed in,
    to Series B, whose finding is, stays IDENTIFIED: B completing is not
    evidence about A. Kills: the map read as a set of SOP UIDs, its Series
    UID not compared."""
    write_ct(tmp_path / "in" / "b.dcm", "PID-1", "7002", name="Alpha^One")
    with _passed_once(tmp_path) as session:
        a = _series(session)
        [b] = [series for study in session.store.patients[0].studies
               for series in study.series if series is not a]
        b.series_instance_uid = study_uid("7002") + ".1"
        report = session.audit()
        moved = a.instances[0]
        assert report._scan_tally._carried_only == {
            moved.sop_instance_uid: SOURCE_SERIES,
            b.instances[0].sop_instance_uid: study_uid("7002") + ".1"}
        a.instances.remove(moved)
        b.instances.append(moved)
        session.anonymize([f for f in _series_only(report) if f.entity is b])
        assert b.instances[0].phi_status is PhiStatus.REMEDIATED
        assert moved.phi_status is PhiStatus.IDENTIFIED


def test_a_second_series_set_to_one_source_uid_stays_identified(tmp_path):
    """Two studies, their two Series both set to one source UID: the audit
    raises one finding on each, under one UID. Only the first is handed
    in, so the tally settles that UID complete while the second Series
    still holds the source UID. The instance under it stays IDENTIFIED.
    Held twice: the promotion's Series-closed gate, and the live arm's
    demotion of a held stamp under a Series still open; either alone keeps
    it (found in the X16 review). Kills: both removed together."""
    write_ct(tmp_path / "in" / "b.dcm", "PID-1", "7002", name="Alpha^One")
    with Session(_db(tmp_path)) as session:
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        both = [series for study in session.store.patients[0].studies
                for series in study.series]
        assert len(both) == 2
        for series in both:
            series.series_instance_uid = SOURCE_SERIES
        report = session.audit()
        first, second = _series_only(report)
        assert first.entity_uid == second.entity_uid == SOURCE_SERIES
        session.anonymize([first])
        [handed] = [s for s in both if s.series_instance_uid != SOURCE_SERIES]
        [left] = [s for s in both if s.series_instance_uid == SOURCE_SERIES]
        assert handed.series_instance_uid.startswith("2.25.")
        assert handed.instances[0].phi_status is PhiStatus.REMEDIATED
        assert left.instances[0].phi_status is PhiStatus.IDENTIFIED


def test_a_kept_report_across_a_reopen_lifts_over_a_later_audits_finding(
        tmp_path):
    """Pins accepted behaviour of #582's class, not a guarantee (owner
    ruling A of 2026-12-18 on the X16 review). Report A, kept and pickled,
    holds the Series finding alone. The instance then gains a value of its
    own, which audit B raises. After a save and a reopen there is no tally
    but A's, so `anonymize(A)` completes the Series, the promotion arm
    stamps the instance REMEDIATED, and the export grades PASS and writes
    `YES` over the value B raised, which is still in the file. Before X16
    the instance stayed IDENTIFIED. The same holds on 1.0 for an
    instance's own finding handed in from a report older than the last
    audit (#582's class: only the last audit's tally counts, Q6 of
    2026-11-21). If this changes, it changes for both paths."""
    with _passed_once(tmp_path) as session:
        kept = pickle.loads(pickle.dumps(session.audit()))
        assert [(f.entity_type, f.tag) for f in kept.findings] == [
            ("Series", "0020,000e")]
        _inst(session).set_attr("0008,0080", "General Hospital")
        later = session.audit()
        assert ("Instance", "0008,0080") in [
            (f.entity_type, f.tag) for f in later.findings]
        session.save(sync=True)
    with Session(str(tmp_path / "s.db")) as session:
        assert _inst(session).phi_status is PhiStatus.IDENTIFIED
        session.anonymize(kept)
        assert _inst(session).phi_status is PhiStatus.REMEDIATED
        reasons, passed, ds = _graded(session, tmp_path)
        assert passed and reasons == [], reasons
        assert ds.PatientIdentityRemoved == "YES"
        assert ds.InstitutionName == "General Hospital"
