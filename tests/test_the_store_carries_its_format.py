"""A store carries the number of its format, and a newer one is refused (#743).

A store is stamped with `PRAGMA user_version` = `persistence._STORE_FORMAT`
after the migrations of the open have run (Q14), and a store stamped with
a higher number is refused before anything is written (Q12): no sidecar,
no lock file, no WAL frame, no thread. Only SQLite's own `-shm` may appear
(OQ-3), because a reader of a WAL database needs it.

The number moves only for a change an older 1.x would misread (Q13). A
change to `SqliteStore.SCHEMA` is answered by a decision on it: H4 holds
the schema as a literal beside the number, so the change and the decision
are made in one place.
"""
import contextlib
import os
import shutil
import sqlite3
import threading

import pytest

from isocenter import persistence
from isocenter.persistence import SqliteStore


def _version(db):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def _set_version(db, number):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute(f"PRAGMA user_version = {int(number)}")
        conn.commit()


def _fresh(path):
    store = SqliteStore(str(path))
    store.stop()
    return path


def _sidecar(db):
    return str(db)[:-3] + "_pixels.bin"


def test_a_new_store_carries_the_format_number(tmp_path):
    """H1."""
    db = _fresh(tmp_path / "s.db")
    assert _version(db) == persistence._STORE_FORMAT == 1


def test_an_unstamped_store_is_migrated_then_stamped(tmp_path, monkeypatch):
    """H2: a store from 1.0.x (format 0, a column missing) opens, keeps
    its rows, gains the column, and is stamped only after the migration
    has run (Q14)."""
    db = _fresh(tmp_path / "s.db")
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("INSERT INTO patients (patient_id, patient_name, "
                     "jitter_scheme) VALUES ('P1', 'A^B', 'keyed-hmac-v1')")
        conn.execute("ALTER TABLE patients DROP COLUMN phi_status_edited")
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
    seen = []
    original = SqliteStore._add_missing_columns

    def spy(conn):
        seen.append(conn.execute("PRAGMA user_version").fetchone()[0])
        return original(conn)

    monkeypatch.setattr(SqliteStore, "_add_missing_columns",
                        staticmethod(spy))
    store = SqliteStore(str(db))
    store.stop()
    assert seen == [0]
    assert _version(db) == 1
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(patients)")}
        rows = conn.execute("SELECT patient_id, patient_name FROM patients"
                            ).fetchall()
    assert "phi_status_edited" in columns
    assert rows == [("P1", "A^B")]


def test_a_store_copied_without_its_write_ahead_log_opens(tmp_path):
    """H7: a `.db` copied alone (no `-wal`, no `-shm`) opens. SQLite
    cannot open a WAL database `mode=ro` when it would have to create the
    `-wal`, so the format read must not ask it to."""
    (tmp_path / "src").mkdir()
    source = _fresh(tmp_path / "src" / "s.db")
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    db = copy_dir / "s.db"
    shutil.copyfile(source, db)
    assert not os.path.exists(str(db) + "-wal")
    store = SqliteStore(str(db))
    store.stop()
    assert _version(db) == 1


def test_a_newer_store_copied_without_its_write_ahead_log_is_refused(
        tmp_path):
    """H3 (e): the same copy, stamped 2, is refused."""
    (tmp_path / "src").mkdir()
    source = _fresh(tmp_path / "src" / "s.db")
    _set_version(source, 2)
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    db = copy_dir / "s.db"
    shutil.copyfile(source, db)
    assert not os.path.exists(str(db) + "-wal")
    _assert_refused_and_untouched(db)


def _snapshot(directory):
    out = {}
    for name in sorted(os.listdir(directory)):
        with open(os.path.join(directory, name), "rb") as fh:
            out[name] = fh.read()
    return out


def _assert_refused_and_untouched(db, holder=None):
    directory = os.path.dirname(str(db))
    before = _snapshot(directory)
    threads = set(threading.enumerate())
    with pytest.raises(RuntimeError) as refused:
        SqliteStore(str(db))
    message = str(refused.value)
    assert str(db) in message
    assert "format 2" in message
    assert "format 1" in message
    assert "newer Isocenter" in message
    after = _snapshot(directory)
    new = set(after) - set(before)
    assert new <= {os.path.basename(str(db)) + "-shm"}, new
    for name, content in before.items():
        if name.endswith("-shm"):
            continue
        assert after.get(name) == content, name
    assert set(threading.enumerate()) - threads == set()
    if holder is not None:
        assert holder.execute("PRAGMA user_version").fetchone()[0] == 2


def test_a_store_of_a_newer_format_is_refused_and_left_as_it_was(tmp_path):
    """H3 (b): stamped 2, nothing open, no `-shm` beside it."""
    db = _fresh(tmp_path / "s.db")
    _set_version(db, 2)
    # Apple's SQLite keeps the `-wal` and `-shm` after the last close
    # (persistent WAL); with every connection closed the `-shm` holds
    # nothing, so it is removed to give the refusal a store with none.
    with contextlib.suppress(FileNotFoundError):
        os.remove(str(db) + "-shm")
    _assert_refused_and_untouched(db)


def test_a_newer_stamp_still_in_the_write_ahead_log_is_refused(tmp_path):
    """H3 (a): the stamp is in the `-wal`, not yet in the database file;
    the refusal reads it there and writes no frame of its own.

    The sidecar files are removed first: `_init_db` asks again on its own
    connection, so a first read that missed the `-wal` would still refuse,
    but only after the sidecar was created. Its absence is what shows the
    first read saw the stamp."""
    db = _fresh(tmp_path / "s.db")
    for name in os.listdir(tmp_path):
        if name.startswith("s_pixels.bin"):
            os.remove(tmp_path / name)
    with contextlib.closing(sqlite3.connect(str(db))) as holder:
        assert holder.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        holder.execute("PRAGMA wal_autocheckpoint = 0")
        holder.execute("PRAGMA user_version = 2")
        holder.commit()
        assert os.path.getsize(str(db) + "-wal") > 0
        with open(str(db), "rb") as fh:
            header = fh.read(64)
        assert int.from_bytes(header[60:64], "big") != 2
        _assert_refused_and_untouched(db, holder)
    assert not os.path.exists(_sidecar(db))


def test_a_stamp_that_lands_after_the_first_read_is_refused_by_the_second(
        tmp_path, monkeypatch):
    """H3 (f): `_init_db` asks again on the connection that writes. The
    first read is made to miss the stamp, as it would if a newer release
    stamped the store between the two; the open is still refused, before
    the schema runs on the store."""
    db = _fresh(tmp_path / "s.db")
    _set_version(db, 2)
    monkeypatch.setattr(persistence, "_read_store_format", lambda path: 0)
    ran = []
    monkeypatch.setattr(SqliteStore, "_add_missing_columns",
                        staticmethod(lambda conn: ran.append(conn)))
    with pytest.raises(RuntimeError) as refused:
        SqliteStore(str(db))
    assert "format 2" in str(refused.value)
    assert ran == []
    assert _version(db) == 2


def test_a_newer_store_with_no_sidecar_is_refused_without_creating_one(
        tmp_path):
    """H3 (c)."""
    db = _fresh(tmp_path / "s.db")
    _set_version(db, 2)
    for name in os.listdir(tmp_path):
        if name.startswith("s_pixels.bin"):
            os.remove(tmp_path / name)
    _assert_refused_and_untouched(db)
    assert not os.path.exists(_sidecar(db))


def test_a_newer_store_at_a_path_with_a_space_and_a_hash_is_refused(
        tmp_path):
    """H3 (d): the read-only open is a URI, so the path is quoted.

    Unquoted, the `#` ends the URI's path, so the pre-read opens (and
    creates) `a dir ` in the parent directory, read-write, and reads
    format 0 there; `_init_db`'s re-check would still refuse the store.
    So the parent's listing is compared too, and the pre-read is asked
    for the stamped number directly.
    """
    directory = tmp_path / "a dir #1"
    directory.mkdir()
    db = _fresh(directory / "s #2.db")
    _set_version(db, 2)
    parent_before = sorted(os.listdir(tmp_path))
    _assert_refused_and_untouched(db)
    assert sorted(os.listdir(tmp_path)) == parent_before
    assert persistence._read_store_format(str(db)) == 2
    assert sorted(os.listdir(tmp_path)) == parent_before


#: Every table of a fresh store, as `PRAGMA table_info` gives it:
#: (name, type, notnull, default, pk), in column order. Transcribed by
#: hand from `SqliteStore.SCHEMA` and `_add_missing_columns`. A change
#: here is a change to the store's format: decide `_STORE_FORMAT` with it
#: (Q13).
SCHEMA = {
    "patients": [
        ("id", "INTEGER", 0, None, 1),
        ("patient_id", "TEXT", 1, None, 0),
        ("patient_name", "TEXT", 0, None, 0),
        ("phi_status", "TEXT", 0, None, 0),
        ("phi_policy", "TEXT", 0, None, 0),
        ("phi_policy_base", "TEXT", 0, None, 0),
        ("phi_status_edited", "TEXT", 0, None, 0),
        ("jitter_scheme", "TEXT", 0, None, 0),
    ],
    "project_secret": [
        ("id", "INTEGER", 0, None, 1),
        ("secret_hex", "TEXT", 1, None, 0),
        ("origin", "TEXT", 1, None, 0),
        ("created_at", "TEXT", 1, None, 0),
    ],
    "studies": [
        ("id", "INTEGER", 0, None, 1),
        ("patient_id_fk", "INTEGER", 0, None, 0),
        ("study_instance_uid", "TEXT", 1, None, 0),
        ("study_date", "TEXT", 0, None, 0),
        ("date_shifted", "INTEGER", 0, None, 0),
        ("shifted_study_date", "TEXT", 0, None, 0),
        ("phi_status", "TEXT", 0, None, 0),
        ("phi_policy", "TEXT", 0, None, 0),
        ("phi_policy_base", "TEXT", 0, None, 0),
        ("phi_status_edited", "TEXT", 0, None, 0),
    ],
    "series": [
        ("id", "INTEGER", 0, None, 1),
        ("study_id_fk", "INTEGER", 0, None, 0),
        ("series_instance_uid", "TEXT", 1, None, 0),
        ("modality", "TEXT", 0, None, 0),
        ("series_number", "INTEGER", 0, None, 0),
        ("manufacturer", "TEXT", 0, None, 0),
        ("model_name", "TEXT", 0, None, 0),
        ("device_serial_number", "TEXT", 0, None, 0),
    ],
    "instances": [
        ("id", "INTEGER", 0, None, 1),
        ("series_id_fk", "INTEGER", 0, None, 0),
        ("sop_instance_uid", "TEXT", 1, None, 0),
        ("sop_class_uid", "TEXT", 0, None, 0),
        ("instance_number", "INTEGER", 0, None, 0),
        ("file_path", "TEXT", 0, None, 0),
        ("source_path", "TEXT", 0, None, 0),
        ("pixel_file_id", "INTEGER", 0, "0", 0),
        ("pixel_offset", "INTEGER", 0, None, 0),
        ("pixel_length", "INTEGER", 0, None, 0),
        ("pixel_hash", "TEXT", 0, None, 0),
        ("compress_alg", "TEXT", 0, None, 0),
        ("attributes_json", "TEXT", 0, None, 0),
        ("phi_status", "TEXT", 0, None, 0),
        ("shift_provenance", "TEXT", 0, None, 0),
        ("phi_policy", "TEXT", 0, None, 0),
        ("phi_policy_base", "TEXT", 0, None, 0),
        ("phi_status_edited", "TEXT", 0, None, 0),
    ],
    "instance_attributes": [
        ("id", "INTEGER", 0, None, 1),
        ("instance_uid", "TEXT", 1, None, 0),
        ("group_id", "TEXT", 1, None, 0),
        ("element_id", "TEXT", 1, None, 0),
        ("atom_index", "INTEGER", 0, "0", 0),
        ("value_rep", "TEXT", 0, None, 0),
        ("value_text", "TEXT", 0, None, 0),
        ("value_count", "INTEGER", 0, None, 0),
    ],
    "instance_blobs": [
        ("id", "INTEGER", 0, None, 1),
        ("instance_uid", "TEXT", 1, None, 0),
        ("kind", "TEXT", 1, None, 0),
        ("file_id", "INTEGER", 0, "0", 0),
        ("offset", "INTEGER", 0, None, 0),
        ("length", "INTEGER", 0, None, 0),
        ("hash", "TEXT", 0, None, 0),
        ("compress_alg", "TEXT", 0, None, 0),
    ],
    "audit_log": [
        ("id", "INTEGER", 0, None, 1),
        ("timestamp", "TEXT", 0, None, 0),
        ("action_type", "TEXT", 0, None, 0),
        ("entity_uid", "TEXT", 0, None, 0),
        ("details", "TEXT", 0, None, 0),
        ("loss_scope", "TEXT", 0, None, 0),
        ("element_tag", "TEXT", 0, None, 0),
    ],
    "phi_findings": [
        ("id", "INTEGER", 0, None, 1),
        ("timestamp", "TEXT", 0, None, 0),
        ("entity_uid", "TEXT", 0, None, 0),
        ("entity_type", "TEXT", 0, None, 0),
        ("field_name", "TEXT", 0, None, 0),
        ("value", "TEXT", 0, None, 0),
        ("reason", "TEXT", 0, None, 0),
        ("patient_id", "TEXT", 0, None, 0),
        ("remediation_action", "TEXT", 0, None, 0),
        ("remediation_value", "TEXT", 0, None, 0),
        ("details_json", "TEXT", 0, None, 0),
    ],
    # SQLite's own, created by the first AUTOINCREMENT table.
    "sqlite_sequence": [
        ("name", "", 0, None, 0),
        ("seq", "", 0, None, 0),
    ],
}


def test_the_schema_and_the_format_number_are_decided_together(tmp_path):
    """H4."""
    db = _fresh(tmp_path / "s.db")
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")]
        held = {t: [tuple(r[1:]) for r in conn.execute(
            f"PRAGMA table_info({t})")] for t in tables}
    assert held == SCHEMA
    assert persistence._STORE_FORMAT == 1


def test_a_memory_store_is_stamped_too():
    """H5."""
    store = SqliteStore(":memory:")
    try:
        with store._get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        store.stop()


def test_a_store_already_stamped_is_not_written_again(tmp_path):
    """H6: an equal stamp is not rewritten, because even an equal write
    appends a frame to the WAL."""
    db = _fresh(tmp_path / "s.db")
    with contextlib.closing(sqlite3.connect(str(db))) as watcher:
        first = watcher.execute("PRAGMA data_version").fetchone()[0]
        wal = str(db) + "-wal"
        size = os.path.getsize(wal) if os.path.exists(wal) else 0
        _fresh(db)
        assert watcher.execute("PRAGMA data_version").fetchone()[0] == first
        assert (os.path.getsize(wal) if os.path.exists(wal) else 0) == size
    assert _version(db) == 1
