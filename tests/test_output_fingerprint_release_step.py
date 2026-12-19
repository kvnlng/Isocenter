"""The output fingerprint's wiring: the run, the committed cohort, the release step (#717).

The recorder and comparer are pinned in `test_output_fingerprint.py`.
Here: that a real run is deterministic under the fixed secret (and would
not be without it), that the tracked recording describes the committed
cohort, and that RELEASING.md runs the check. Only the first three tests
open sessions (the two-member mini cohort, or one member of it; a few
seconds per take).

As in the sibling file, no package module is named by its dotted name:
the pipeline is reached through `scripts.output_fingerprint` alone, so
the mutation probe's target scan does not pull these slow tests into a
module's row.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pydicom
import pytest
from pydicom.errors import BytesLengthException

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import output_fingerprint as fp  # noqa: E402

COHORT = ROOT / "fingerprint" / "cohort"
RELEASING = ROOT / "RELEASING.md"
PYDICOM_GENERATED_ROOT = "1.2.826.0.1.3680043.8.498."


@pytest.fixture(scope="module")
def mini_cohort(tmp_path_factory):
    """Two committed members: a CT carrying '1.000000' DS values, and the ECG."""
    root = tmp_path_factory.mktemp("cohort")
    for name in ("private_nested", "ecg"):
        shutil.copytree(COHORT / name, root / name)
    return root


@pytest.fixture(scope="module")
def two_takes(mini_cohort, tmp_path_factory):
    for name in fp.REFUSED_ENV:
        assert name not in os.environ, name
    out = tmp_path_factory.mktemp("takes")
    takes = {}
    for label, jobs in (("first", 1), ("second", 4)):
        path = out / f"{label}.json"
        fp.take(path, cohort_root=mini_cohort, pydicom_sets=False, jobs=jobs,
                log=lambda line: None)
        takes[label] = json.loads(path.read_text(encoding="utf-8"))
    return takes


def test_two_takes_of_a_small_cohort_are_identical(two_takes, mini_cohort, tmp_path):
    first, second = two_takes["first"], two_takes["second"]
    assert sorted(first["members"]) == ["synthetic:ecg", "synthetic:private_nested"]
    # Two runs, in one process and in four: the same recording. A store
    # that minted its own secret would still be self-consistent within a
    # run, so only the second run can tell the fixed secret was loaded.
    assert first["members"] == second["members"]
    assert first["measure"] == second["measure"] == fp.measure()
    assert fp.compare(first, second).exit_code == 0

    other = tmp_path / "other.json"
    fp.take(other, cohort_root=mini_cohort, pydicom_sets=False,
            secret=bytes(range(1, 33)), log=lambda line: None)
    moved = json.loads(other.read_text(encoding="utf-8"))
    paths = lambda fpr: sorted(  # noqa: E731
        p for m in fpr["members"].values() for c in m["configs"].values()
        for a in c["arms"].values() for p in a["files"])
    assert paths(first) and not set(paths(first)) & set(paths(moved))


def test_the_reopened_arm_exports_what_the_live_arm_exports(two_takes):
    """#662, fixed: a reopened store keeps a DS value's text.

    Until L6 this test pinned the defect (`'1.000000'` live, `'1.0'`
    reopened), and that difference was also what proved the reopened arm
    exported from a reopened store. With the two now equal it proves
    nothing of the kind, so that half moved to
    `test_the_reopened_arm_runs_on_a_second_session_over_the_same_store`.
    """
    arms = two_takes["first"]["members"]["synthetic:private_nested"]["configs"]["A"]["arms"]
    (live,) = arms["A.dicom"]["files"].values()
    (reopened,) = arms["A.reopened.dicom"]["files"].values()
    # `DS`, not `DS/implicit`, since #1107: the uncompressed arm is
    # Explicit VR Little Endian and states the VR.
    assert live["elements"]["0018,0050"] == "DS '1.000000'"
    assert reopened["elements"]["0018,0050"] == "DS '1.000000'"


def test_the_reopened_arm_runs_on_a_second_session_over_the_same_store(
        mini_cohort, tmp_path, monkeypatch):
    """The reopened arm's export runs on a session opened after configuration
    A's session was closed, over the same store file. Killing mutation: the
    arm quietly re-using the live session -- which, since #662's fix, no
    exported byte of this member tells apart.

    In-process (`jobs=1`), so the spy reaches `_run_config`, which imports
    `Session` from `isocenter` at call time.
    """
    import itertools

    import isocenter

    events = []
    # A counter, not `id(self)`: CPython can hand the reopened session the
    # freed live session's id, and the two would read as one (review of #739).
    serial = itertools.count(1)

    class Spy(isocenter.Session):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._spy_serial = next(serial)
            events.append(("open", self._spy_serial, kwargs.get("persistence_file")))

        def __exit__(self, *exc):
            events.append(("close", self._spy_serial, None))
            return super().__exit__(*exc)

        def export(self, folder, *args, **kwargs):
            events.append(("export", self._spy_serial, Path(folder).name))
            return super().export(folder, *args, **kwargs)

    monkeypatch.setattr(isocenter, "Session", Spy)
    fp.take(tmp_path / "one.json", members="synthetic:private_nested",
            cohort_root=mini_cohort, pydicom_sets=False, jobs=1,
            log=lambda line: None)

    def session_of(arm):
        (sid,) = [s for kind, s, name in events if kind == "export" and name == arm]
        return sid

    live, reopened = session_of("A.dicom"), session_of("A.reopened.dicom")
    assert live != reopened
    opened = {s: (i, path) for i, (kind, s, path) in enumerate(events) if kind == "open"}
    closed = {s: i for i, (kind, s, _) in enumerate(events) if kind == "close"}
    assert opened[reopened][0] > closed[live]
    assert opened[reopened][1] == opened[live][1]
    assert Path(opened[live][1]).name == "store.db"


def test_the_no_pass_arm_records_the_refusal_every_configuration_prevents(tmp_path):
    """Configuration N (#1023): ingest, then export, with no configuration
    and no pass. Over the committed `sop_uid_cannot_name_a_file` member it
    reaches rc16's file-name refusal (GHSA-2rc2-r9r5-x7hm): one file
    written, one failure naming `FileNameRefused`, one `ERROR` row. And the
    premise, pinned: configuration B replaces the UID first and writes
    both files with no failure, which is why the member is marked.

    B and N only, through `_run_config`, to keep the sessions few.

    Kills: N taking a pass step; N's arm missing; the premise gone (a
    member whose N equals its B carries a mark it no longer needs)."""
    (member,) = [m for m in fp.synthetic_members(COHORT)
                 if m.key == "synthetic:sop_uid_cannot_name_a_file"]
    assert member.no_pass
    src = tmp_path / "src"
    src.mkdir()
    for rel in member.files:
        shutil.copyfile(Path(member.base) / rel, src / rel)

    unpassed, extra = fp._run_config("N", src, tmp_path / "N", fp.SECRET, None,
                                     fp.N_ARMS, False, None)
    assert set(unpassed["steps"]) == {"ingest"}
    assert unpassed["steps"]["ingest"]["ingested"] == 2
    (arm,) = unpassed["arms"].values()
    assert len(arm["files"]) == 1
    assert arm["result"]["written"] == 1
    (failure,) = arm["result"]["failures"]
    assert failure[0] == "has space and <angle>"
    assert "FileNameRefused" in failure[1]
    rows = fp.read_accounting(extra["db"], [])
    action = rows["columns"].index("action_type")
    errors = [r for r in rows["rows"] if r[action] == "ERROR"]
    assert len(errors) == 1 and "FileNameRefused" in json.dumps(errors)

    passed, _extra = fp._run_config("B", src, tmp_path / "B", fp.SECRET,
                                    fp.CONFIGS["B"], fp.B_ARMS[:1], False, None)
    (arm,) = passed["arms"].values()
    assert arm["result"] == {"written": 2, "failures": []}
    assert len(arm["files"]) == 2


#: The committed cohort, file by file. A member is never removed and its
#: bytes never rebuilt to make a difference go away; adding one updates
#: this list, the cohort and the fingerprint in one change.
COMMITTED = {
    "big_endian_words": ["big_endian_words-1.dcm"],
    "big_lut": ["big_lut-1.dcm"],
    "binary_number_vr_on_a_text_tag": ["binary_number_vr_on_a_text_tag-1.dcm"],
    "control_character_in_a_refusal": ["control_character_in_a_refusal-esc.dcm",
                                       "control_character_in_a_refusal-good.dcm"],
    "curve_overlay": ["curve_overlay-1.dcm"],
    "declared_planar_configuration": [
        "declared_planar_configuration-icon.dcm",
        "declared_planar_configuration-j2k.dcm",
        "declared_planar_configuration-jpeg-baseline-2.dcm",
        "declared_planar_configuration-jpeg-baseline.dcm",
        "declared_planar_configuration-jpegls.dcm",
        "declared_planar_configuration-native.dcm",
        "declared_planar_configuration-rle.dcm"],
    "decode_refusal_words": ["decode_refusal_words-dropped-over-basic.dcm",
                             "decode_refusal_words-good.dcm",
                             "decode_refusal_words-lengths-absent.dcm",
                             "decode_refusal_words-lengths-empty.dcm",
                             "decode_refusal_words-one-offset.dcm",
                             "decode_refusal_words-zeros.dcm"],
    "ecg": ["ecg-1.dcm"],
    "ecg_lead_codes": ["ecg_lead_codes-2008-12lead.dcm",
                       "ecg_lead_codes-2008-limb.dcm",
                       "ecg_lead_codes-coded-twice.dcm",
                       "ecg_lead_codes-padded.dcm",
                       "ecg_lead_codes-short.dcm"],
    "encapsulated_pdf": ["encapsulated_pdf-1.dcm"],
    "fewer_fragments_than_frames": ["fewer_fragments_than_frames-good.dcm",
                                    "fewer_fragments_than_frames-short.dcm"],
    "float_pixels": ["float_pixels-1.dcm"],
    "graphic_annotation": ["graphic_annotation-1.dcm"],
    "icon_label_samples": ["icon_label_samples.dcm"],
    "icon_without_pixels": ["icon_without_pixels.dcm"],
    "implicit": ["implicit-1.dcm"],
    "label_spelling": ["label_spelling-icon-whitespace.dcm",
                       "label_spelling-icon.dcm",
                       "label_spelling-no-pixels.dcm",
                       "label_spelling-whitespace.dcm"],
    "linkage_key_not_text": ["linkage_key_not_text-good.dcm",
                             "linkage_key_not_text-patient-id-sq.dcm",
                             "linkage_key_not_text-patient-id-us.dcm",
                             "linkage_key_not_text-series-uid-is.dcm",
                             "linkage_key_not_text-sop-uid-ob.dcm",
                             "linkage_key_not_text-study-uid-ob.dcm"],
    "longitudinal": ["longitudinal-s1-1.dcm", "longitudinal-s1-2.dcm",
                     "longitudinal-s1-3.dcm", "longitudinal-s2-1.dcm",
                     "longitudinal-s2-2.dcm", "longitudinal-s2-3.dcm"],
    "lossless_jpeg_cut_short": ["lossless_jpeg_cut_short-cut.dcm",
                                "lossless_jpeg_cut_short-whole.dcm"],
    "lossless_jpeg_restart_and_point_transform": [
        "lossless_jpeg_restart_and_point_transform-plain.dcm",
        "lossless_jpeg_restart_and_point_transform-point-transform.dcm",
        "lossless_jpeg_restart_and_point_transform-restart.dcm"],
    "lossless_jpeg_scan_per_component": [
        "lossless_jpeg_scan_per_component-each-point-transform.dcm",
        "lossless_jpeg_scan_per_component-each.dcm",
        "lossless_jpeg_scan_per_component-one-scan.dcm"],
    "lut_ambiguous": ["lut_ambiguous-1.dcm"],
    "lut_unusable_descriptor": ["lut_unusable_descriptor-empty-explicit.dcm",
                                "lut_unusable_descriptor-empty-implicit.dcm",
                                "lut_unusable_descriptor-one-value-explicit.dcm"],
    "multi_valued_keys": ["multi_valued_keys-patient-id.dcm",
                          "multi_valued_keys-series-uid.dcm",
                          "multi_valued_keys-sop-uid.dcm",
                          "multi_valued_keys-study-uid.dcm"],
    "multi_valued_pn": ["NO_PASS", "multi_valued_pn-1.dcm"],
    "multi_valued_series_fields": [
        "NO_PASS",
        "multi_valued_series_fields-manufacturer.dcm",
        "multi_valued_series_fields-modality.dcm",
        "multi_valued_series_fields-model.dcm",
        "multi_valued_series_fields-serial.dcm",
        "multi_valued_series_fields-series-number.dcm"],
    "no_patient_id": ["no_patient_id-s1-1.dcm", "no_patient_id-s2-1.dcm",
                      "no_patient_id-s3-1.dcm"],
    "no_pixels_under_an_undecodable_syntax": [
        "no_pixels_under_an_undecodable_syntax-good.dcm",
        "no_pixels_under_an_undecodable_syntax-jpip.dcm",
        "no_pixels_under_an_undecodable_syntax-mpeg2.dcm",
        "no_pixels_under_an_undecodable_syntax-private.dcm"],
    "no_planar_configuration": [
        "no_planar_configuration-icon.dcm",
        "no_planar_configuration-jpeg-baseline.dcm",
        "no_planar_configuration-jpegls.dcm",
        "no_planar_configuration-native-absent.dcm",
        "no_planar_configuration-native-empty.dcm",
        "no_planar_configuration-rle.dcm"],
    "no_study_date": ["no_study_date-1.dcm"],
    "number_vr_on_a_date_or_time": ["number_vr_on_a_date_or_time-1.dcm"],
    "number_vr_on_a_text_tag": ["number_vr_on_a_text_tag-1.dcm"],
    "offset_table_edges": ["offset_table_edges-agreeing-rle.dcm",
                           "offset_table_edges-agreeing.dcm",
                           "offset_table_edges-clause.dcm",
                           "offset_table_edges-dropped.dcm",
                           "offset_table_edges-fewer-excess.dcm",
                           "offset_table_edges-good.dcm",
                           "offset_table_edges-ragged-bad-header.dcm",
                           "offset_table_edges-ragged.dcm"],
    "one_bit_excess": ["one_bit_excess-beyond.dcm",
                       "one_bit_excess-good.dcm",
                       "one_bit_excess-no-frames-value.dcm",
                       "one_bit_excess-padded.dcm"],
    "pixel_description_not_one_value": [
        "pixel_description_not_one_value-frames-1a-no-pixels.dcm",
        "pixel_description_not_one_value-frames-1a.dcm",
        "pixel_description_not_one_value-frames-blank.dcm",
        "pixel_description_not_one_value-frames-inf.dcm",
        "pixel_description_not_one_value-frames-one-and-a-half-jpegls.dcm",
        "pixel_description_not_one_value-good.dcm",
        "pixel_description_not_one_value-high-bit-two.dcm",
        "pixel_description_not_one_value-pi-two-no-pixels.dcm",
        "pixel_description_not_one_value-pi-two.dcm",
        "pixel_description_not_one_value-rows-two.dcm",
        "pixel_description_not_one_value-samples-two.dcm"],
    "pixels_elsewhere": ["pixels_elsewhere-good.dcm",
                         "pixels_elsewhere-url.dcm"],
    "prior_markers": ["prior_markers-1.dcm"],
    "private_creators": ["private_creators-1.dcm", "private_creators-2.dcm",
                         "private_creators-3.dcm"],
    "private_nested": ["private_nested-1.dcm"],
    "private_vr_unlike_the_dictionary": [
        "private_vr_unlike_the_dictionary-sl.dcm",
        "private_vr_unlike_the_dictionary-ss.dcm"],
    "redacted": ["redacted-1.dcm"],
    "signed_bad_header": ["signed_bad_header-bits-stored-17.dcm",
                          "signed_bad_header-good.dcm"],
    "sop_classes_in_the_file_meta": ["sop_classes_in_the_file_meta-1.dcm"],
    "sop_uid_cannot_name_a_file": ["NO_PASS",
                                   "sop_uid_cannot_name_a_file-good.dcm",
                                   "sop_uid_cannot_name_a_file-refused.dcm"],
    "source_says_unmodified": ["source_says_unmodified-1.dcm"],
    "structured_report": ["structured_report-1.dcm"],
    "text_or_number_vr_on_a_binary_or_numeric_tag": [
        "text_or_number_vr_on_a_binary_or_numeric_tag-1.dcm"],
    "text_the_file_cannot_encode": [
        "text_the_file_cannot_encode-age.dcm",
        "text_the_file_cannot_encode-body_part.dcm"],
    "trailing_bytes": ["trailing_bytes.dcm"],
    "unstated_private_vr": ["unstated_private_vr-explicit-un.dcm",
                            "unstated_private_vr-implicit.dcm",
                            "unstated_private_vr-mismatch.dcm"],
    "whole_codestreams": ["whole_codestreams-good.dcm",
                          "whole_codestreams-no-frames.dcm",
                          "whole_codestreams-one-frame.dcm"],
    "withheld": ["withheld-1.dcm"],
    "ybr_ict_source": ["ybr_ict_source.dcm"],
}


def test_the_committed_cohort_is_the_listed_one():
    found = {m.name: sorted(p.name for p in m.iterdir())
             for m in COHORT.iterdir() if m.is_dir()}
    assert found == {k: sorted(v) for k, v in COMMITTED.items()}


def test_the_generator_builds_what_is_listed_and_never_overwrites_a_member(tmp_path):
    from scripts import golden_cohort
    assert sorted(golden_cohort.MEMBERS) == sorted(COMMITTED)
    assert golden_cohort.uid("x", 1) == golden_cohort.uid("x", 1)
    assert golden_cohort.uid("x", 1).startswith("2.25.")

    written = golden_cohort.build(tmp_path, only={"implicit", "redacted"})
    assert sorted(written) == ["implicit", "redacted"]
    assert sorted(p.name for p in (tmp_path / "redacted").iterdir()) == \
        sorted(COMMITTED["redacted"])
    marker = tmp_path / "implicit" / "implicit-1.dcm"
    marker.write_bytes(b"committed bytes are the authority")
    assert golden_cohort.build(tmp_path, only={"implicit"}) == []
    assert marker.read_bytes() == b"committed bytes are the authority"


def test_configuration_a_redacts_only_the_redacted_member_and_b_keeps_private_tags():
    import yaml
    assert fp.CONFIGS == {"A": ROOT / "fingerprint" / "config-a.yaml",
                          "B": ROOT / "fingerprint" / "config-b.yaml",
                          "C": ROOT / "fingerprint" / "config-c.yaml",
                          "D": ROOT / "fingerprint" / "config-d.yaml"}
    a = yaml.safe_load(fp.CONFIGS["A"].read_text(encoding="utf-8"))
    b = yaml.safe_load(fp.CONFIGS["B"].read_text(encoding="utf-8"))
    serials = {str(pydicom.dcmread(str(p)).get("DeviceSerialNumber", ""))
               for p in COHORT.rglob("*.dcm")}
    ruled = {rule["serial_number"] for rule in a["machines"]}
    assert ruled == {"GOLD-SN-REDACT"}
    assert ruled & serials == ruled
    assert str(pydicom.dcmread(str(COHORT / "redacted" / "redacted-1.dcm"))
               .DeviceSerialNumber) == "GOLD-SN-REDACT"
    assert a["remove_private_tags"] is True and b["remove_private_tags"] is False
    assert "machines" not in b
    assert {k: v for k, v in a.items() if k not in ("machines", "remove_private_tags")} \
        == {k: v for k, v in b.items() if k != "remove_private_tags"}


#: What configuration C adds to B (owner ruling Q9 (b) on the batch of
#: #1130, #1131 and #1132), and nothing else: A and B do not move.
C_OVER_B = {
    '0009,"GEMS_IDEN_01",27': {"action": "REMOVE", "name": "GE Image actual date"},
    "0008,1030": {"action": "SCRUB", "target": ["names", "dates", "ids"],
                  "name": "Study Description"},
    "0008,103e": {"action": "SCRUB", "target": ["names", "dates", "ids"],
                  "name": "Series Description"},
    "0040,a730": {"action": "KEEP", "name": "Content Sequence"},
    "0040,a160": {"action": "SCRUB", "target": ["names", "dates", "ids"],
                  "name": "Text Value"},
}


def test_configuration_c_is_b_with_the_opt_in_rules_and_no_model():
    """C is B plus the rules above; no SCRUB target names `orgs`, which
    needs a model that 3.14t cannot install and that is not pinned. Kills
    C drifting from B, and `orgs` added to it."""
    import yaml
    b = yaml.safe_load(fp.CONFIGS["B"].read_text(encoding="utf-8"))
    c = yaml.safe_load(fp.CONFIGS["C"].read_text(encoding="utf-8"))
    assert {k: v for k, v in c.items() if k != "phi_tags"} == \
        {k: v for k, v in b.items() if k != "phi_tags"}
    assert c["phi_tags"] == {**b["phi_tags"], **C_OVER_B}
    assert not any("orgs" in (rule.get("target") or [])
                   for rule in c["phi_tags"].values())
    assert fp.C_ARMS == (("C.dicom", "dicom", {"use_compression": False}),)


def test_configuration_d_is_a_with_a_uid_root():
    """D is A plus `uid_root` (#858, owner ruling Q17 A on X13), declared
    2.1, written with the trailing period the loader drops; the root is not
    in the `2.25` arc nor pydicom's, and sits in the 2.999 example arc
    (owner ruling R3 on X13a). D also names four profile options (#1135,
    X13b-1; #1139, X13b-2): every one offered but Full Dates, whose KEEP
    on Study Date departs from D's JITTER and would be withdrawn. Kills D drifting
    from A, a root the loader would refuse, and an option dropped from D."""
    # No `isocenter.<module>` is named here: a test of the tool that names
    # one is pulled into that module's TARGETS row (CLAUDE.md). The loader's
    # acceptance of the root is what the retake itself exercises.
    import re
    import yaml
    a = yaml.safe_load(fp.CONFIGS["A"].read_text(encoding="utf-8"))
    d = yaml.safe_load(fp.CONFIGS["D"].read_text(encoding="utf-8"))
    assert {k: v for k, v in d.items()
            if k not in ("uid_root", "version", "profile_options")} == \
        {k: v for k, v in a.items() if k != "version"}
    assert d["profile_options"] == ["clean_structured_content",
                                    "retain_patient_characteristics",
                                    "retain_device_identity",
                                    "clean_descriptors"]
    assert d["version"] == "2.1"
    assert d["uid_root"].endswith(".")
    root = d["uid_root"][:-1]
    assert re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*", root), root
    assert len(root) <= 31 and root != "2.25" and not root.startswith("2.25.")
    assert not (root + ".").startswith("1.2.826.0.1.3680043.8.498.")
    assert root.startswith("2.999.")
    assert fp.D_ARMS == (("D.dicom", "dicom", {"use_compression": False}),)


def _uids(ds):
    # Over the tags, never `ds.iterall()`: one committed input
    # (`unstated_private_vr-mismatch.dcm`, #740) holds a private element
    # whose bytes do not fit the VR pydicom's private dictionary names, and
    # pydicom raises on reading it, which ended the walk. An element
    # pydicom cannot read is not a UID it generated.
    #
    # And LUT Data is not read at all: reading it makes pydicom resolve
    # its `US or OW` from the LUT Descriptor beside it, and it raises
    # `TypeError` for the descriptor `lut_unusable_descriptor` exists to
    # hold (#703). LUT Data is never a UI. Skipped by tag rather than by
    # catching `TypeError`, which would hide a bug in this walk.
    #
    # Nor is Number of Frames: `pixel_description_not_one_value-frames-inf`
    # (#942, #1056) holds `IS 'inf'`, and pydicom raises `OverflowError`
    # converting it. Number of Frames is an IS, never a UI; skipped by tag
    # for the same reason as LUT Data.
    for tag in list(ds.keys()):
        if tag in (0x00283006, 0x00280008):
            continue
        try:
            elem = ds[tag]
        except BytesLengthException:
            continue
        if elem.VR == "SQ":
            for item in elem.value:
                yield from _uids(item)
        elif elem.VR == "UI" and elem.value:
            yield from (elem.value if isinstance(elem.value, list) else [elem.value])


def test_the_committed_cohort_uses_no_random_uids():
    files = sorted(p for p in COHORT.rglob("*.dcm"))
    assert files
    offenders = []
    for path in files:
        ds = pydicom.dcmread(str(path))
        for uid in list(_uids(ds.file_meta)) + list(_uids(ds)):
            if str(uid).startswith(PYDICOM_GENERATED_ROOT):
                offenders.append(f"{path.relative_to(ROOT)}: {uid}")
    assert not offenders, offenders


def test_the_tracked_fingerprint_covers_the_committed_cohort():
    tracked = json.loads((ROOT / "fingerprint" / "output.json").read_text(encoding="utf-8"))
    assert tracked["schema"] == fp.SCHEMA
    # Taken with these configurations and this recorder.
    assert tracked["measure"] == fp.measure()
    # A whole-cohort take, not a narrowed one.
    assert "members" not in tracked["provenance"]
    keys = set(tracked["members"])
    assert any(k.startswith("pydicom:") for k in keys)
    assert any(k.startswith("pydicom-data:") for k in keys)

    for member in fp.synthetic_members(COHORT):
        entry = tracked["members"].get(member.key)
        assert entry is not None, f"{member.key} is committed but not in the fingerprint"
        assert entry["inputs"] == member.inputs, f"{member.key}: inputs changed, retake"
        assert bool(entry.get("varies")) == (member.varies is not None), member.key
        assert bool(entry.get("no_pass")) == (member.no_pass is not None), member.key
        # Configuration N is recorded for a marked member and only there.
        assert ("N" in entry["configs"]) == (member.no_pass is not None), member.key
    committed = {m.key for m in fp.synthetic_members(COHORT)}
    recorded = {k for k in keys if k.startswith("synthetic:")}
    assert recorded == committed


def test_an_l10_shaped_move_of_the_tracked_longitudinal_member_invents_nothing():
    """Every UID re-derived, nothing else touched: only UIDs and paths differ.

    The six `longitudinal` files are named by their SOP UIDs, and the new
    names sort in another order; paired by sorted path, instance 1 met
    instance 3 and the report listed pixel and position changes in 20
    files that never happened (#717 review, finding 1).
    """
    import hashlib
    tracked = json.loads((ROOT / "fingerprint" / "output.json").read_text(encoding="utf-8"))
    member = tracked["members"]["synthetic:longitudinal"]

    def remap(match):
        return "2.25." + str(int(hashlib.sha256(match.group(0).encode()).hexdigest()[:30], 16))

    moved = json.loads(re.sub(r"2\.25\.\d+", remap, json.dumps(member)))
    old = {"schema": fp.SCHEMA, "provenance": {}, "toolchain": {},
           "members": {"synthetic:longitudinal": member}}
    new = dict(old, members={"synthetic:longitudinal": moved})
    report = fp.compare(old, new)
    assert {g.kind for g in report.groups if g.section == "Paths"} == {"moved"}
    invented = [f"{g.key} {g.vr} {g.kind} x{g.count}" for g in report.groups
                if g.section in ("Elements", "Outcomes") and g.vr != "UI"]
    assert not invented, report.text()


def _section(text, heading):
    start = text.index(heading)
    following = text.find(" ## ", start + len(heading))
    return text[start:following if following != -1 else len(text)]


def test_the_release_procedure_runs_the_fingerprint_check():
    # Whitespace collapsed: a reflowed paragraph is the same procedure.
    text = re.sub(r"[ \t]*\n[ \t]*", " ", RELEASING.read_text(encoding="utf-8"))
    cutting = _section(text, "## Cutting a release")
    step1 = cutting[cutting.index("1. **Choose the commit**"):cutting.index("2. **Cut the branch:**")]
    assert "python -m scripts.output_fingerprint check" in step1
    assert "3.12 and 3.14t" in step1
    assert "compare --base" in step1
    assert "previous-tag" in step1
    assert "git fetch --tags origin" in step1
    assert "does not apply only when vP.Q.R is below `v1.0.0rc1`" in step1
    assert "pre-release" in step1
    assert "fetch_data_files" in step1
    step3 = cutting[cutting.index("3. **Make the release commit"):cutting.index("4. **Rehearse")]
    assert "output_fingerprint" in step3 and "--line" in step3

    landing = _section(text, "## Changes land on `main`")
    assert "take --out fingerprint/output.json" in landing
    assert "**Output:**" in landing
    assert "Never resolve a conflict in it by hand" in landing


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                        "PATH": os.environ["PATH"],
                        "HOME": str(repo)})


def test_the_previous_release_is_found_by_version_not_reachability(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "tag", "v0.9.7")
    # A release branch, as RELEASING.md cuts one: its tags are not
    # reachable from main, and main's newest reachable tag is older.
    _git(repo, "switch", "-q", "-c", "release/1.0")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "rc")
    _git(repo, "tag", "v1.0.0rc1")
    assert fp.newest_release_tag(repo) == "v1.0.0rc1"
    _git(repo, "commit", "-q", "--allow-empty", "-m", "final")
    _git(repo, "tag", "v1.0.0")
    _git(repo, "tag", "not-a-release")
    _git(repo, "switch", "-q", "main")
    assert fp.newest_release_tag(repo) == "v1.0.0"
    _git(repo, "tag", "v0.9.10")
    assert fp.newest_release_tag(repo, line="0.9") == "v0.9.10"
    assert fp.newest_release_tag(repo, line="1.0") == "v1.0.0"
    assert fp.newest_release_tag(repo, line="2.0") is None


def test_a_missing_base_is_never_a_comparison_that_does_not_apply(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "tag", "v0.9.8")
    _git(repo, "tag", "v1.0.0")  # a fingerprinted-era tag without the file
    with pytest.raises(fp.ToolError, match="does not apply"):
        fp.fingerprint_at("v0.9.8", repo)
    with pytest.raises(fp.ToolError, match="release record is broken"):
        fp.fingerprint_at("v1.0.0", repo)
    with pytest.raises(fp.ToolError, match="no tag v9.9.9 in this clone"):
        fp.fingerprint_at("v9.9.9", repo)

    # A clone that has not fetched origin's newest tag is refused, not
    # answered with an older one.
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    _git(repo, "tag", "v1.0.1")
    assert fp.newest_release_tag(clone) == "v1.0.0"
    with pytest.raises(fp.ToolError, match="origin has v1.0.1"):
        fp.remote_tag_check("v1.0.0", clone)
    _git(clone, "fetch", "-q", "--tags", "origin")
    fp.remote_tag_check(fp.newest_release_tag(clone), clone)
