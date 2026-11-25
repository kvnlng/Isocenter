r"""An ingest refusal's text holds printable characters only (#1076).

A file whose Photometric Interpretation is `MO<ESC>NO` is refused by
pydicom in a sentence that quotes the label. Until #1076 the raw ESC
byte (0x1b) went into the stored `ERROR` row, the
`IngestSummary.failures` reason, the console `ERROR` line and report
section 4: a terminal that prints the row runs the escape sequence.

Now `logger.printable` writes each character that is not printable as
its escape, the way `repr()` writes it (`\x1b`), and keeps printable
non-ASCII letters (`é`). The row's key and the summary's path stay the
path as walked, byte for byte: they are the handle the caller opens the
file with (owner ruling 2026-11-25, X8-Q4 and X8-Q5).

The summary's reason is also flattened to one line, as the row's always
was, which makes `IngestSummary.failures`' docstring ("the same pair that
its `ERROR` audit row carries") true of the reason.
"""
import logging
import os
import sqlite3

import pydicom
import pytest
from pydicom.data import get_testdata_file

from isocenter import io_handlers
from isocenter.logger import printable
from isocenter.session import DicomSession

ESC = "\x1b"


@pytest.mark.parametrize("raw, escaped", [
    ("\x1b", "\\x1b"),
    ("\x00", "\\x00"),
    ("\x7f", "\\x7f"),
    ("\n", "\\n"),
    ("\t", "\\t"),
    ("\r", "\\r"),
    ("\u202e", "\\u202e"),
    ("\u2028", "\\u2028"),
    ("\u00a0", "\\xa0"),
    ("\ud800", "\\ud800"),
])
def test_a_character_that_is_not_printable_is_written_as_its_escape(
        raw, escaped):
    """T2a. Each is escaped as `repr()` writes it, and none raises."""
    assert printable(f"a{raw}b") == f"a{escaped}b"


@pytest.mark.parametrize("kept", [
    "é", "ß", "\\", " ", "|", "plain ASCII text 0-9", "<script>", "日本",
])
def test_a_printable_character_is_kept_as_it_is(kept):
    """T2a. Printable non-ASCII letters, a backslash, a space and `|`."""
    assert printable(kept) == kept


def test_printable_text_comes_back_as_the_same_string():
    """T2a. Nothing to escape, nothing changed."""
    text = "Ingest failed for in/c.dcm: ValueError: x"
    assert printable(text) == text


def _write_esc_label(folder, name="c.dcm"):
    """CT_small with Photometric Interpretation `MO<ESC>NO`, unvalidated."""
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds[0x00280004] = pydicom.DataElement(
        0x00280004, "CS", f"MO{ESC}NO",
        validation_mode=pydicom.config.IGNORE)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with pydicom.config.disable_value_validation():
        ds.save_as(path)
    return path


def _error_rows(db):
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT entity_uid, details FROM audit_log "
            "WHERE action_type='ERROR'").fetchall()


def _ingest(src, db, caplog=None):
    session = DicomSession(persistence_file=db)
    try:
        if caplog is not None:
            with caplog.at_level(logging.ERROR, logger="isocenter"):
                summary = session.ingest(src)
        else:
            summary = session.ingest(src)
        session.save(sync=True)
    finally:
        session.close()
    return summary


def test_a_label_holding_esc_is_written_as_its_escape_everywhere(
        tmp_path, caplog):
    """T2b. Row, summary reason and console line hold `\\x1b`, never ESC;
    the key and the summary's path are the walked path, ESC included."""
    src = str(tmp_path / f"in{ESC}dir")
    path = _write_esc_label(src)
    db = str(tmp_path / "s.db")

    summary = _ingest(src, db, caplog)

    assert len(summary.failures) == 1, summary.failures
    walked, reason = summary.failures[0]
    assert walked == path
    assert ESC not in reason and "MO\\x1bNO" in reason, reason

    rows = _error_rows(db)
    assert len(rows) == 1, rows
    key, detail = rows[0]
    assert key == path
    assert ESC not in detail, detail
    assert "MO\\x1bNO" in detail and f"in\\x1bdir" in detail, detail

    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.ERROR and "Ingest failed" in r.getMessage()]
    assert len(lines) == 1, lines
    assert ESC not in lines[0] and "MO\\x1bNO" in lines[0], lines


def test_a_reason_with_a_newline_reaches_the_summary_on_one_line(
        tmp_path, monkeypatch):
    """T2c. The summary's reason is flattened as the row's is."""
    src = tmp_path / "in"
    path = _write_esc_label(str(src))
    monkeypatch.setattr(
        io_handlers, "run_parallel",
        lambda fn, items, *args, **kwargs: [
            ({"path": p}, None, None, None, None, None, None,
             "ValueError: first line\n  second   line")
            for p in items])
    db = str(tmp_path / "s.db")

    summary = _ingest(str(src), db)

    assert summary.failures == [
        (path, "ValueError: first line second line")]
    rows = _error_rows(db)
    assert rows == [(path, f"Ingest failed for {path}: "
                           "ValueError: first line second line")]


def test_a_relative_folder_gives_a_relative_key_and_detail(
        tmp_path, monkeypatch):
    """T2d (X8-Q5, "keep"). The path as walked, in the key and the text."""
    monkeypatch.chdir(tmp_path)
    _write_esc_label("in")
    rel = os.path.join("in", "c.dcm")

    summary = _ingest("in", "s.db")

    assert [p for p, _r in summary.failures] == [rel]
    rows = _error_rows("s.db")
    assert [k for k, _d in rows] == [rel]
    assert rows[0][1].startswith(f"Ingest failed for {rel}: "), rows
