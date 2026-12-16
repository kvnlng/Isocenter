"""A stored row this library did not write is refused at open (#608).

`instances.attributes_json` is the one place a store holds an instance's
attributes, and the loader trusted it: a row changed by another tool was
part-loaded (the columns only, and the next save wrote that loss back),
loaded silently as something else (`"@@@"` as `b''`), or raised Python's
own exception naming neither the store nor the row. Since #608 a row
whose bookkeeping keys hold a shape this library never writes is refused
with one named `ValueError`: the store's path, the row's SOP Instance UID
and the key, never the value (Q9). A refused open writes no row, the
audit log included (OQ-1), and leaves no thread running.

A database error during the load is no longer an empty store (Q11): it is
the `sqlite3.Error` itself, so no empty session exists to prune the store
at its next save.

The settled shapes stay settled: a root `__locked__` that is not a
non-empty `str` is dropped (Q10), a nested `__phi__` that is not
`{"status": <str>}` reads UNSCANNED, and a root `__phi__` or a nested
`__remediated__`/`__locked__` is ignored (G5).
"""
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import traceback

import pydicom
import pytest
from cryptography.fernet import Fernet
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from isocenter.persistence import (IsocenterJSONEncoder, SqliteStore,
                                   _split_core_and_private)
from isocenter.session import DicomSession
from support.ct_small_files import write_ct

#: The sequence every base store holds one item of, so a shape can be put
#: at depth.
SEQ = "0008,1110"
ITEM_PATH = f"{SEQ}[0]"

#: The integer a shape holds where a value is wanted, so its text can be
#: looked for in every output.
INT = 90817

TABLES = ("patients", "studies", "series", "instances",
          "instance_attributes", "instance_blobs")


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _with_a_nested_item(path):
    ds = pydicom.dcmread(path)
    inner = Dataset()
    inner.StudyDate = "20200101"
    inner.PatientName = "Inner^Name"
    deep = Dataset()
    deep.ContentDate = "20200202"
    inner.ContentSequence = Sequence([deep])
    ds.ReferencedStudySequence = Sequence([inner])
    ds.private_block(0x0009, "X10B", create=True).add_new(
        0x01, "OB", b"\x01\x02\x03")
    ds.save_as(path)


def _env(mp):
    mp.setenv("ISOCENTER_FORCE_THREADS", "1")
    mp.setenv("ISOCENTER_MAX_WORKERS", "2")
    mp.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    mp.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


@pytest.fixture(scope="module")
def plain_store(tmp_path_factory):
    """One patient, one instance with one nested item, ingested and
    saved."""
    work = tmp_path_factory.mktemp("plain")
    with pytest.MonkeyPatch.context() as mp:
        _env(mp)
        mp.chdir(work)
        src = write_ct(str(work / "in" / "PA.dcm"), "PA", 1)
        _with_a_nested_item(src)
        db = work / "plain.db"
        with DicomSession(str(db)) as s:
            s.ingest(str(work / "in"))
            s.save(sync=True)
    return db


@pytest.fixture(scope="module")
def rich_store(tmp_path_factory):
    """Every shape this release writes: nested items with their own
    status and shift records, a recorded private VR, DS and IS values, a
    remediation record, a lock, and (on the second patient) a discard."""
    work = tmp_path_factory.mktemp("rich")
    with pytest.MonkeyPatch.context() as mp:
        _env(mp)
        mp.chdir(work)
        for pid, suffix in (("PA", 1), ("PB", 2)):
            src = write_ct(str(work / "in" / f"{pid}.dcm"), pid, suffix)
            _with_a_nested_item(src)
        db = work / "rich.db"
        k1 = work / "k1.key"
        k2 = work / "k2.key"
        k2.write_bytes(Fernet.generate_key())
        with DicomSession(str(db)) as s:
            s.configuration.remove_private_tags = False
            s.configuration.set_phi_tag(SEQ, "KEEP")
            s.configuration.set_phi_tag("0008,0021", "SHIFT")
            s.configuration.set_phi_tag("0008,0023", "SHIFT")
            s.ingest(str(work / "in"))
            s.audit()
            s.enable_reversible_anonymization(str(k1))
            for pid in ("PA", "PB"):
                s.lock_identities(pid, tags_to_lock=["0010,0010", "0010,0020"],
                                  persist=True)
            s.anonymize()
            s.save(sync=True)
        with DicomSession(str(db)) as s:
            s.enable_reversible_anonymization(str(k2))
            assert s.discard_identity_tokens(
                s.store.patients[1].patient_id) == 1
            s.save(sync=True)
    return db


def _copy(db, dest_dir, name="s.db"):
    dest = dest_dir / name
    shutil.copyfile(db, dest)
    side = str(db)[:-3] + "_pixels.bin"
    if os.path.exists(side):
        shutil.copyfile(side, str(dest)[:-3] + "_pixels.bin")
    return dest


def _rows(db):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        return conn.execute(
            "SELECT sop_instance_uid, attributes_json FROM instances "
            "ORDER BY rowid").fetchall()


def _write(db, uid, text):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute(
            "UPDATE instances SET attributes_json = ? WHERE sop_instance_uid = ?",
            (text, uid))
        conn.commit()


def _edit(db, change, uid=None):
    """Applies `change(row_dict)` to one row (the first, or `uid`'s) and
    returns that row's UID."""
    rows = _rows(db)
    if uid is None:
        uid, raw = rows[0]
    else:
        (raw,) = [r for u, r in rows if u == uid]
    data = json.loads(raw)
    change(data)
    _write(db, uid, json.dumps(data))
    return uid


def _item(data):
    return data["__sequences__"][SEQ][0]


def _dump(db):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        out = {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()
               for t in TABLES}
        out["audit_log"] = conn.execute(
            "SELECT COUNT(*) FROM audit_log").fetchone()
    return out


# -- The refused shapes (§2.1). Each sets `key` in `target`, the root or an
# item; `kind` says where the shape applies. `SENTINEL` text or `INT` is
# the value every output is searched for.

def _set(key, value):
    def change(target):
        target[key] = value
    return change


def _typed(obj):
    return _set("0010,1030", obj)


SHAPES = {
    # A `__type__` object, at any depth: the hook has no row context, so
    # the key named is `__type__` itself, not the tag holding it.
    "type_without_data": (_typed({"__type__": "bytes"}), "__type__", "any"),
    "bytes_data_not_text": (_typed({"__type__": "bytes", "data": INT}),
                            "__type__", "any"),
    # DSfloat and IS build from a number too, so a number here would load
    # as a value never saved; only the text check refuses it.
    "ds_data_not_text": (_typed({"__type__": "DS", "data": INT}),
                         "__type__", "any"),
    "is_data_not_text": (_typed({"__type__": "IS", "data": INT}),
                         "__type__", "any"),
    "bytes_not_strict_base64": (
        _typed({"__type__": "bytes", "data": "SENTINEL@@@"}), "__type__", "any"),
    "ds_not_a_number": (_typed({"__type__": "DS", "data": "SENTINELabc"}),
                        "__type__", "any"),
    "is_not_a_number": (_typed({"__type__": "IS", "data": "SENTINELabc"}),
                        "__type__", "any"),
    "unknown_type": (_typed({"__type__": "SENTINELKIND", "data": "1"}),
                     "__type__", "any"),
    "type_with_an_extra_key": (
        _typed({"__type__": "DS", "data": "1", "SENTINELKEY": 1}),
        "__type__", "any"),
    "vrs_not_an_object": (_set("__vrs__", INT), "__vrs__", "any"),
    "vrs_value_not_text": (_set("__vrs__", {"0009,1001": INT}), "__vrs__", "any"),
    "shifted_not_an_object": (_set("__shifted__", INT), "__shifted__", "any"),
    "shifted_value_not_text": (_set("__shifted__", {"0008,0020": INT}),
                               "__shifted__", "any"),
    "sequences_not_an_object": (_set("__sequences__", INT),
                                "__sequences__", "any"),
    "sequence_not_a_list": (_set("__sequences__", {"0008,1111": INT}),
                            "__sequences__", "any"),
    "sequence_item_not_an_object": (_set("__sequences__", {"0008,1111": [INT]}),
                                    "__sequences__", "any"),
    "remediated_not_an_object": (_set("__remediated__", INT),
                                 "__remediated__", "root"),
    "remediated_values_a_list": (
        _set("__remediated__", {"values": ["SENTINEL-V"], "blank": ""}),
        "__remediated__", "root"),
    "remediated_value_not_text": (
        _set("__remediated__", {"values": {"0010,0010": INT}, "blank": ""}),
        "__remediated__", "root"),
    "remediated_blank_a_list": (
        _set("__remediated__", {"values": {}, "blank": ["SENTINEL-B"]}),
        "__remediated__", "root"),
    # #1044: the held-nothing note is a `str` or absent.
    "remediated_held_nothing_a_number": (
        _set("__remediated__", {"values": {}, "blank": "0008,0023",
                                "held_nothing": INT}),
        "__remediated__", "root"),
    "remediated_held_nothing_a_list": (
        _set("__remediated__", {"values": {}, "blank": "0008,0023",
                                "held_nothing": ["SENTINEL-H"]}),
        "__remediated__", "root"),
    # #1139: the content-item removal log is a list of non-empty paths of
    # `[tag, non-negative int]`, or absent.
    "remediated_removed_items_text": (
        _set("__remediated__", {"values": {}, "blank": "",
                                "removed_items": "SENTINEL-R"}),
        "__remediated__", "root"),
    "remediated_removed_items_a_bad_tag": (
        _set("__remediated__", {"values": {}, "blank": "",
                                "removed_items": [[["SENTINEL-T", 0]]]}),
        "__remediated__", "root"),
    "remediated_removed_items_a_negative_index": (
        _set("__remediated__", {"values": {}, "blank": "",
                                "removed_items": [[["0040,a730", -INT]]]}),
        "__remediated__", "root"),
    "remediated_removed_items_an_empty_path": (
        _set("__remediated__", {"values": {}, "blank": "",
                                "removed_items": [[]]}),
        "__remediated__", "root"),
}

#: The rows that are not an object at all: the whole row is the key.
WHOLE_ROWS = {
    "not_json": "{SENTINEL-NOTJSON",
    "null": "null",
    "a_number": str(INT),
    "a_list": "[]",
}

CASES = ([pytest.param(name, "root", id=f"{name}-root")
          for name in SHAPES]
         + [pytest.param(name, "nested", id=f"{name}-nested")
            for name, (_, _, kind) in SHAPES.items() if kind == "any"])

SENTINELS = ("SENTINEL", str(INT))


def _assert_refused(exc, db, uid, key, path, caplog, capsys):
    message = str(exc)
    assert type(exc) is ValueError
    assert str(db) in message
    assert uid in message
    assert key in message
    if path:
        assert path in message
    assert "did not write" in message
    assert exc.__context__ is None
    assert exc.__cause__ is None
    shown = "".join(traceback.format_exception(exc))
    captured = capsys.readouterr()
    for sentinel in SENTINELS:
        assert sentinel not in message
        assert sentinel not in shown
        assert sentinel not in caplog.text
        assert sentinel not in captured.out
        assert sentinel not in captured.err


def _refused_open(db):
    with pytest.raises(ValueError) as refused:
        # `with`, so a session that opened after all is closed, and the
        # #371 leak detector in test_packaging_contract.py sees it.
        with DicomSession(str(db)):
            pass
    return refused.value


@pytest.mark.parametrize("name,where", CASES)
def test_a_row_holding_a_shape_this_library_never_writes_is_refused(
        plain_store, tmp_path, name, where, caplog, capsys):
    """G1: every refused shape of §2.1, at the root and inside an item
    where the key exists at depth. The message names the store, the row
    and the key (and the item, where the validator knows it), and no
    output carries the value."""
    caplog.set_level(logging.DEBUG)
    db = _copy(plain_store, tmp_path)
    change, key, _ = SHAPES[name]
    if where == "root":
        uid = _edit(db, change)
        path = None
    else:
        uid = _edit(db, lambda d: change(_item(d)))
        # The hook cannot see where it is; the validator can.
        path = None if key == "__type__" else ITEM_PATH
    exc = _refused_open(db)
    _assert_refused(exc, db, uid, key, path, caplog, capsys)


def test_a_shape_two_items_deep_is_named_by_its_whole_path(
        plain_store, tmp_path, caplog, capsys):
    """G1, at depth two: the message names each item on the way down,
    not only the last one, so two items of one tag in different parents
    can be told apart."""
    caplog.set_level(logging.DEBUG)
    db = _copy(plain_store, tmp_path)
    inner = "0040,a730"

    def change(data):
        _item(data)["__sequences__"] = {inner: [{"__vrs__": INT}]}

    uid = _edit(db, change)
    exc = _refused_open(db)
    _assert_refused(exc, db, uid, "__vrs__", f"{ITEM_PATH}.{inner}[0]",
                    caplog, capsys)


#: Sequence keys the writer never writes: it writes a tag as lowercase
#: `gggg,eeee` (`entities._canonical_tag`) and nothing else.
FOREIGN_KEYS = ("SENTINEL-KEY", "0040,a730 SENTINEL", "SENTINEL\n0040,a730",
                "0040,A730")


@pytest.mark.parametrize("foreign", FOREIGN_KEYS)
@pytest.mark.parametrize("depth", ["root", "nested"])
def test_a_sequence_key_that_is_not_a_tag_is_named_as_key_not_quoted(
        plain_store, tmp_path, foreign, depth, caplog, capsys):
    """A sequence key is row text like any value, so the path names it
    only when it is a tag as the writer writes one; any other key is
    `<key>`. The row is still refused for the shape under it, and a tag
    on the way down is still named."""
    caplog.set_level(logging.DEBUG)
    db = _copy(plain_store, tmp_path)

    def change(data):
        target = data if depth == "root" else _item(data)
        target["__sequences__"] = {foreign: [{"__vrs__": INT}]}

    uid = _edit(db, change)
    exc = _refused_open(db)
    path = "<key>[0]" if depth == "root" else f"{ITEM_PATH}.<key>[0]"
    _assert_refused(exc, db, uid, "__vrs__", path, caplog, capsys)
    assert foreign not in str(exc)
    assert "0040,a730" not in str(exc).lower()


@pytest.mark.parametrize("name", sorted(WHOLE_ROWS))
def test_a_row_that_is_not_an_object_is_refused(
        plain_store, tmp_path, name, caplog, capsys):
    """G1, the whole row: not JSON, `null`, a number and a list each
    name the column, not a key inside it."""
    caplog.set_level(logging.DEBUG)
    db = _copy(plain_store, tmp_path)
    ((uid, _),) = _rows(db)
    _write(db, uid, WHOLE_ROWS[name])
    exc = _refused_open(db)
    _assert_refused(exc, db, uid, "attributes_json", None, caplog, capsys)


def test_a_refused_open_writes_nothing_and_leaves_nothing_running(
        plain_store, tmp_path):
    """G2: the refusal is made before any graph exists to save, writes no
    audit row (OQ-1), and stops what the open started."""
    db = _copy(plain_store, tmp_path)
    _edit(db, lambda d: _item(d).__setitem__("__shifted__", INT))
    before = _dump(db)
    threads = set(threading.enumerate())
    _refused_open(db)
    assert _dump(db) == before
    assert set(threading.enumerate()) - threads == set()


def test_a_shift_record_of_the_wrong_shape_on_a_locked_store_is_refused(
        rich_store, tmp_path):
    """G3: the shape that lost the identity token's sequence and let a
    re-audit shift a date twice is refused before either can happen."""
    db = _copy(rich_store, tmp_path)
    rows = _rows(db)
    (uid,) = [u for u, raw in rows if "__locked__" in json.loads(raw)]
    assert "__shifted__" in json.loads(dict(rows)[uid])
    _edit(db, lambda d: d.__setitem__("__shifted__", INT), uid=uid)
    exc = _refused_open(db)
    assert uid in str(exc) and "__shifted__" in str(exc)


def test_a_blank_record_that_is_a_list_is_refused_at_open(
        plain_store, tmp_path):
    """G4: a `blank` list loaded silently and raised `AttributeError` at a
    later lock; it is refused where it is read."""
    db = _copy(plain_store, tmp_path)
    uid = _edit(db, lambda d: d.__setitem__(
        "__remediated__", {"values": {}, "blank": ["0010,0010"]}))
    exc = _refused_open(db)
    assert uid in str(exc) and "__remediated__" in str(exc)


@pytest.mark.parametrize("name", [
    "locked_not_text", "item_phi_not_an_object", "root_phi",
    "item_remediated_and_locked"])
def test_the_settled_shapes_still_load(plain_store, tmp_path, name):
    """G5: what Q10 and #564 settled is not refused. Each loads, and the
    key does not become an attribute."""
    db = _copy(plain_store, tmp_path)
    changes = {
        "locked_not_text": lambda d: d.__setitem__("__locked__", 5),
        "item_phi_not_an_object": lambda d: _item(d).__setitem__(
            "__phi__", "x"),
        "root_phi": lambda d: d.__setitem__("__phi__", {"status": "clean"}),
        "item_remediated_and_locked": lambda d: (
            _item(d).__setitem__("__remediated__", 7),
            _item(d).__setitem__("__locked__", 7)),
    }
    uid = _edit(db, changes[name])
    with DicomSession(str(db)) as s:
        (inst,) = [i for p in s.store.patients for st in p.studies
                   for se in st.series for i in se.instances]
        assert inst.sop_instance_uid == uid
        assert inst._locked_token is None
        (item,) = inst.sequences[SEQ].items
        for target in (inst.attributes, item.attributes):
            assert not any(k.startswith("__") for k in target)


def test_every_shape_this_release_writes_loads_as_written(
        rich_store, tmp_path):
    """G6: a store holding every bookkeeping key this release writes --
    a lock and a discard, shift records at the root and at depth, a
    remediation record, a recorded private VR, DS, IS and bytes values --
    reopens, and re-serialises to the row it was read from."""
    db = _copy(rich_store, tmp_path)
    stored = {uid: json.loads(raw) for uid, raw in _rows(db)}
    seen = set()

    def keys(d, path=""):
        for k, v in d.items():
            if k.startswith("__"):
                seen.add((bool(path), k))
            if isinstance(v, dict) and "__type__" in v:
                seen.add((bool(path), "type:" + v["__type__"]))
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict) and "__type__" in x:
                        seen.add((bool(path), "type:" + x["__type__"]))
        for tag, items in d.get("__sequences__", {}).items():
            for i, item in enumerate(items):
                keys(item, f"{tag}[{i}]")

    for row in stored.values():
        keys(row)
    for wanted in [(False, k) for k in (
            "__locked__", "__remediated__", "__sequences__", "__shifted__",
            "__vrs__", "type:DS", "type:IS", "type:bytes")] + [
            (True, "__phi__"), (True, "__shifted__")]:
        assert wanted in seen, wanted
    assert sum("__locked__" in r for r in stored.values()) == 1

    with DicomSession(str(db)) as s:
        instances = {i.sop_instance_uid: i for p in s.store.patients
                     for st in p.studies for se in st.series
                     for i in se.instances}
        assert set(instances) == set(stored)
        for uid, inst in instances.items():
            core, _ = _split_core_and_private(
                s.store_backend._serialize_item(inst))
            again = json.loads(json.dumps(core, cls=IsocenterJSONEncoder))
            assert again == stored[uid]


class _Cursor:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, *args):
        if sql.lstrip().startswith("SELECT * FROM series"):
            raise sqlite3.OperationalError("injected at the series read")
        return self._cur.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _Connection:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return _Cursor(self._conn.cursor())

    def execute(self, sql, *args):
        return _Cursor(self._conn.cursor()).execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _break_the_series_read(monkeypatch):
    original = SqliteStore._get_connection

    @contextlib.contextmanager
    def broken(self):
        with original(self) as conn:
            yield _Connection(conn)

    monkeypatch.setattr(SqliteStore, "_get_connection", broken)


def _counts(db):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        return [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in TABLES]


def test_a_database_error_during_the_load_is_raised_not_an_empty_store(
        plain_store, tmp_path, monkeypatch):
    """G7 (Q11): `Session()` raises the `sqlite3.Error` itself, so no
    empty session is left to prune the store at its next save."""
    db = _copy(plain_store, tmp_path)
    before = _counts(db)
    _break_the_series_read(monkeypatch)
    with pytest.raises(sqlite3.Error) as raised:
        with DicomSession(str(db)):
            pass
    assert type(raised.value) is sqlite3.OperationalError
    monkeypatch.undo()
    assert _counts(db) == before


def test_load_patient_raises_a_database_error_too(
        plain_store, tmp_path, monkeypatch):
    """G7 (Q11), the other loader."""
    db = _copy(plain_store, tmp_path)
    store = SqliteStore(str(db))
    try:
        _break_the_series_read(monkeypatch)
        with pytest.raises(sqlite3.Error) as raised:
            store.load_patient("PA")
        assert type(raised.value) is sqlite3.OperationalError
    finally:
        monkeypatch.undo()
        store.stop()


def test_load_patient_refuses_a_row_of_the_wrong_shape(
        plain_store, tmp_path, caplog, capsys):
    """G8: `load_patient` has no `Session` around it, and refuses the
    same row with the same named error."""
    caplog.set_level(logging.DEBUG)
    db = _copy(plain_store, tmp_path)
    uid = _edit(db, lambda d: _item(d).__setitem__("__vrs__", INT))
    store = SqliteStore(str(db))
    try:
        with pytest.raises(ValueError) as refused:
            store.load_patient("PA")
    finally:
        store.stop()
    _assert_refused(refused.value, db, uid, "__vrs__", ITEM_PATH,
                    caplog, capsys)


# -- #1044: the held-nothing note in `__remediated__` ------------------------

def _a_store_that_removed_an_empty_date(tmp_path, content_date=""):
    """A source stating `(0028,0303) UNMODIFIED` with a zero-length Content
    Date (or `content_date`), a pass that removes it, saved. Returns
    `(db, config)`."""
    src = write_ct(str(tmp_path / "in" / "PA.dcm"), "PA", 1)
    ds = pydicom.dcmread(src)
    ds.ContentDate = content_date
    ds.LongitudinalTemporalInformationModified = "UNMODIFIED"
    ds.save_as(src)
    config = tmp_path / "c.yaml"
    config.write_text(json.dumps({"privacy_profile": "none", "phi_tags": {
        "0008,0020": {"action": "KEEP"},
        "0008,0023": {"action": "REMOVE"}}}), encoding="utf-8")
    db = tmp_path / "held.db"
    with DicomSession(str(db)) as s:
        s.ingest(str(tmp_path / "in"))
        s.load_config(str(config))
        s.anonymize(s.audit())
        s.save(sync=True)
    return db, config


def _the_instance(session):
    (inst,) = [i for p in session.store.patients for st in p.studies
               for se in st.series for i in se.instances]
    return inst


def _temporal_marker_of_an_export(db, config, out):
    with DicomSession(str(db)) as s:
        s.load_config(str(config))
        s.export(str(out), use_compression=False, show_progress=False)
    (path,) = list(out.rglob("*.dcm"))
    return pydicom.dcmread(str(path)).get("LongitudinalTemporalInformationModified")


def test_held_nothing_survives_a_save_and_reopen(tmp_path):
    """The note is stored in `__remediated__` beside `values` and `blank`,
    and read back at open, so a reopened export keeps the source's
    `UNMODIFIED` too. Kills: the note dropped by the writer or by the
    loader."""
    db, config = _a_store_that_removed_an_empty_date(tmp_path)
    ((_, raw),) = _rows(db)
    assert json.loads(raw)["__remediated__"]["held_nothing"] == "0008,0023"
    with DicomSession(str(db)) as s:
        assert _the_instance(s)._remediated_held_nothing == "0008,0023"
    assert _temporal_marker_of_an_export(db, config, tmp_path / "out") \
        == "UNMODIFIED"


def test_a_store_row_without_held_nothing_opens_as_before(tmp_path):
    """A row written before #1044 has no `held_nothing` key. It opens, and
    nothing is back-filled: a removal of a zero-length date that store
    already recorded still reads as a date taken, and the source's
    `UNMODIFIED` is withdrawn, as before. A store with no such removal
    writes no key, so its rows are the bytes they were. Kills: the key
    made required; a back-fill read from the element."""
    valued, _ = _a_store_that_removed_an_empty_date(
        tmp_path / "valued", content_date="20010101")
    ((_, raw),) = _rows(valued)
    assert "0008,0023" in json.loads(raw)["__remediated__"]["blank"].split()
    assert "held_nothing" not in json.loads(raw)["__remediated__"]
    db, config = _a_store_that_removed_an_empty_date(tmp_path)
    _edit(db, lambda d: d["__remediated__"].pop("held_nothing"))
    with DicomSession(str(db)) as s:
        inst = _the_instance(s)
        assert inst._remediated_held_nothing is None
        assert "0008,0023" in inst._remediated_blank.split()
    assert _temporal_marker_of_an_export(db, config, tmp_path / "out") is None
