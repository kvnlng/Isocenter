"""A lead name is compared as a lead name in the clash rule (#974).

#832's rule writes a table-named signal as its Code Value when another
signal of the record carries the same name. It compared the descriptions
with `casefold()` alone, so a kept Channel Label `Lead II` beside a signal
coded `MDC 2:2` (written `II`) was no clash: the record named two signals
Lead II, a reader matching lead names took either for the other, and the
run graded PASS with no row. Measured on main at 52f74724 (the X12
probe, case C): `.hea` names `['II', 'Lead II']`, no row, grade PASS.

The comparison is now the one `_is_known_lead_name` makes of a label: case
folded, runs of whitespace collapsed, one leading `Lead ` dropped. Only a
table-named signal falls back, as before; a kept label has no other
spelling and stays as written.
"""
import sqlite3

import pydicom

from isocenter import Session
from isocenter.exporters.wfdb import (_lead_name_clash_detail,
                                      _signal_descriptions)
from isocenter.waveform import Waveform, WaveformChannel

WARNED = ("WARNING", "ERROR", "DATA_LOSS")

ONE_CHANNEL_II = (
    "WFDB record: channel 1 resolves to the lead name II, which another "
    "signal of the record carries without a lead code, so it is written as "
    "its Channel Source Code Value. A name shared by more than one signal "
    "cannot say which lead each of them is.")


def _waveform(channels):
    # (scheme, Code Value, Code Meaning, Channel Label) per channel, as in
    # tests/test_two_signals_of_one_record_do_not_share_a_lead_name.py.
    return Waveform(
        sampling_frequency=500, num_channels=len(channels), num_samples=4,
        channels=[WaveformChannel(label=label, source_code=code,
                                  source_scheme=scheme, source_meaning=meaning)
                  for scheme, code, meaning, label in channels])


def test_a_kept_lead_ii_label_beside_a_coded_ii_is_a_clash():
    descriptions, clashes = _signal_descriptions(_waveform(
        [("MDC", "2:2", "Lead II", ""), ("", "", "", "Lead II")]))
    # Measured at 52f74724: (['II', 'Lead II'], {}).
    assert (descriptions, clashes) == (["2:2", "Lead II"], {"II": [1]})
    assert _lead_name_clash_detail(clashes, descriptions) == ONE_CHANNEL_II


def test_a_kept_label_in_another_spacing_is_a_clash():
    descriptions, clashes = _signal_descriptions(_waveform(
        [("MDC", "2:2", "Lead II", ""), ("", "", "", "lead  ii")]))
    # The kept label is written as held (sanitized only).
    assert (descriptions, clashes) == (["2:2", "lead  ii"], {"II": [1]})
    assert _lead_name_clash_detail(clashes, descriptions) == ONE_CHANNEL_II


def _rows(session):
    session.store_backend.flush_audit_queue()
    with sqlite3.connect(session.store_backend.db_path) as conn:
        return conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "ORDER BY id").fetchall()


def _grade(session, tmp_path):
    path = tmp_path / "report.md"
    session.generate_report(str(path))
    line = next(line for line in path.read_text(encoding="utf-8").splitlines()
                if "Validation Status" in line)
    return line.split("**")[3]


def _header_names(hea, n_signals):
    with open(hea, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    return [line.split(None, 8)[8] for line in lines[1:1 + n_signals]]


def test_an_export_with_a_kept_lead_ii_label_is_reviewed(tmp_path):
    """Case C end to end, with no `anonymize()`: `basic` REMOVEs Channel
    Label (003a,0203), so a pass under it leaves no label to clash."""
    from scripts.generate_waveform_test_data import build_ecg_dataset

    ds = build_ecg_dataset(num_samples=64, patient_id="P-C",
                           channels=[("2:2", "Lead II"), ("", "")])
    defs = ds.WaveformSequence[0].ChannelDefinitionSequence
    defs[0].ChannelSourceSequence[0].CodingSchemeDesignator = "MDC"
    del defs[0].ChannelLabel
    defs[1].ChannelSourceSequence[0].CodingSchemeDesignator = ""
    defs[1].ChannelLabel = "Lead II"
    source = tmp_path / "src"
    source.mkdir()
    pydicom.dcmwrite(str(source / "x.dcm"), ds, enforce_file_format=True)
    session = Session(str(tmp_path / "c.db"))
    try:
        session.ingest(str(source))
        records = session.export(str(tmp_path / "out"), format="wfdb")
        assert len(records) == 1
        assert _header_names(records[0], 2) == ["2:2", "Lead II"]
        uid = session.store.patients[0].studies[0].series[0] \
            .instances[0].sop_instance_uid
        warned = [row for row in _rows(session) if row[0] in WARNED]
        assert warned == [("WARNING", uid, ONE_CHANNEL_II)]
        # The lead name only: no label text and no Code Value.
        assert "Lead II" not in ONE_CHANNEL_II and "2:2" not in ONE_CHANNEL_II
        # Measured at 52f74724: no row, PASS.
        assert _grade(session, tmp_path) == "REVIEW_REQUIRED"
    finally:
        session.close()


def test_two_uncoded_labels_ii_and_lead_ii_are_left_as_written():
    """The documented limit: no signal was named by the table, so nothing
    has another spelling to fall back to, and nothing is claimed."""
    assert _signal_descriptions(_waveform(
        [("", "", "", "II"), ("", "", "", "Lead II")])) == (
            ["II", "Lead II"], {})


def test_the_two_signal_sentence_reads_the_normalized_name():
    """Two coded II fell back, and a third signal still carries `Lead II`:
    three signals shared the name, so "two signals" would be false."""
    detail = _lead_name_clash_detail({"II": [1, 2]}, ["2:2", "2:2", "Lead II"])
    assert detail.endswith(
        "A name shared by more than one signal cannot say which lead each "
        "of them is.")
    # The control: nothing else carries it.
    assert _lead_name_clash_detail({"II": [1, 2]}, ["2:2", "2:2"]).endswith(
        "A name shared by two signals cannot say which lead either is.")
