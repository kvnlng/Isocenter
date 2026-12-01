"""A worker that dies names the task it was running, and costs nothing else
(#668).

Before #668 a worker process that died on the recycling pool (`export()`, or
any pass under `ISOCENTER_MAX_TASKS_PER_CHILD`) failed the whole stream with
`BrokenProcessPool`, after the results already delivered: the instances
queued behind it were in neither the results nor anything that named them
(measured at 9646b338: of 8 instances at 2 workers, 4 written, 3 in neither
`written_uids` nor `failures`).

`run_parallel(isolate=True)` keeps the stream going. The chunk the dead
worker was running is run again, one item at a time, each alone on a fresh
worker process after a trivial task (the canary); its later chunks are run
again as they were. An item whose alone worker dies after the canary
returned is named as `_TaskEndedItsWorker`, in its place. Two fresh workers
in a row that die before their canary returns end the stream: every item
taken and not delivered is `_TaskNotRun`.

Every call that can hang runs under `_run_bounded`, and `recorded_pools`
SIGKILLs every worker a slot pool spawned on the way out. Each test names
the mutation that makes it red.
"""
import concurrent.futures
import functools
import logging
import multiprocessing
import os
import signal
import time
from concurrent.futures.process import BrokenProcessPool

import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.uid import generate_uid

import isocenter.io_handlers as io_handlers
from isocenter import parallel
from isocenter.store import DicomStore

# pylint: disable=wrong-import-order
from test_parallel_contract import (_gone, _no_child_left, _run_bounded,
                                    recorded_pools)  # pylint: disable=unused-import


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """No test inherits another's tuning variables."""
    for name in ("ISOCENTER_MAX_WORKERS", "ISOCENTER_CHUNKSIZE",
                 "ISOCENTER_MAX_TASKS_PER_CHILD", "ISOCENTER_DISABLE_GC",
                 "ISOCENTER_FORCE_THREADS", "ISOCENTER_FORCE_PROCESSES",
                 "ISOCENTER_WORKER_FAULTHANDLER", "ISOCENTER_TASK_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    # The whole run in processes on 3.14t too: isolation is a property of
    # a process, and a thread runs no initializer and cannot be killed.
    monkeypatch.setenv("ISOCENTER_FORCE_PROCESSES", "1")
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.2)
    monkeypatch.setattr(parallel, "_BROKEN_POOL_GRACE_S", 2.0)


# --- worker functions (module scope: they pickle into spawned workers) ------

def _die_on(args):
    """Return the value; a value in `die` SIGKILLs its own worker."""
    value, die = args
    if value in die:
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(60)
    return value


def _pid_or_die(args):
    """`(pid, value)`; a value in `die` SIGKILLs its own worker."""
    value, die = args
    if value in die:
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(60)
    return os.getpid(), value


#: Tasks this worker process has run: a spawned worker imports this module
#: afresh, so it starts at 0 in every worker.
_RUN_HERE = []


def _die_on_the_third_task(value):
    """Every worker dies on the third task it is handed, whatever it is.
    The canary is `os.getpid`, not this, so an item run alone is its
    worker's first task and returns."""
    _RUN_HERE.append(value)
    if len(_RUN_HERE) == 3:
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(60)
    return value


def _wedge_once_or_die(args):
    """`value == wedge` never returns the first time it runs (across
    processes, by `marker`); its next run writes `<marker>-alone`, holds
    1.5 s and returns. A value in `die` waits (at most 60 s) for that
    second file, so it dies while the wedged item's run alone is in flight,
    and then SIGKILLs its worker."""
    value, wedge, die, marker = args
    alone = marker + "-alone"
    if value in die:
        deadline = time.monotonic() + 60
        while not os.path.exists(alone) and time.monotonic() < deadline:
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(60)
    if value == wedge:
        if not os.path.exists(marker):
            with open(marker, "w", encoding="utf-8"):
                pass
            while True:
                time.sleep(3600)
        with open(alone, "w", encoding="utf-8"):
            pass
        time.sleep(1.5)
    return value


def _wedge(_value):
    while True:
        time.sleep(3600)


def _wedge_at(args):
    """Return the value, except that `wedge` never returns."""
    value, wedge = args
    if value == wedge:
        while True:
            time.sleep(3600)
    return value


def _initializer_that_raises():
    """Under `concurrent.futures` the worker logs it and exits with code 0."""
    raise RuntimeError("this worker cannot start")


def _marker_items(values):
    return [v for v in values if isinstance(v, parallel._TaskNotDone)]


def _death_records(caplog):
    return [r for r in caplog.records
            if "while it held" in r.getMessage()]


def _terminal_records(caplog):
    return [r for r in caplog.records
            if "before they could run a trivial task" in r.getMessage()]


# --- the culprit -------------------------------------------------------------

@pytest.mark.parametrize("ordered", [False, True])
def test_the_task_that_kills_its_worker_is_named_and_every_other_delivered(
        recorded_pools, caplog, ordered):
    """T1: eight items at two workers; item 4 SIGKILLs every worker it runs
    on. Every item comes back exactly once: seven results, and item 4 as
    `_TaskEndedItsWorker` with exit code -9. Ordered, the marker is in
    its place.

    Killing mutation: a death that ends the stream (`BrokenProcessPool`
    after at most three results), or a culprit named without its run alone.
    """
    items = [(v, (4,)) for v in range(1, 9)]
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        outcome = _run_bounded(lambda: parallel.run_parallel(
            _die_on, items, max_workers=2, isolate=True, ordered=ordered,
            yield_exceptions=True, show_progress=False), 120)

    assert not outcome["hung"], outcome
    assert "error" not in outcome, outcome
    values = outcome["value"]
    markers = _marker_items(values)
    assert len(markers) == 1, values
    marker = markers[0]
    assert type(marker) is parallel._TaskEndedItsWorker, values
    assert marker.item == items[3]
    assert marker.exit_code == -signal.SIGKILL
    assert sorted(v for v in values if not isinstance(v, Exception)) == [
        1, 2, 3, 5, 6, 7, 8]
    if ordered:
        assert values[3] is marker and values[:3] == [1, 2, 3], values
    assert not [v for v in values if isinstance(v, BrokenProcessPool)]
    assert _death_records(caplog), [r.getMessage() for r in caplog.records]
    assert not _terminal_records(caplog)
    assert _gone(recorded_pools), "a worker of the pool is still running"
    assert _no_child_left(), multiprocessing.active_children()


def test_two_adjacent_culprits_are_each_named_and_nothing_is_not_run(
        recorded_pools, caplog):
    """T1b: items 4 and 5 each SIGKILL their worker, as two instances of one
    corrupt series would. Both regular workers may die before anything has
    returned; a regular worker's death is not a canary's, so it never
    counts toward the terminal stop. Each culprit is named, every other item
    is delivered, and nothing is `_TaskNotRun`.

    Killing mutation: a regular worker's first-chunk death counted as a
    canary death (the terminal stop then calls every item not run).
    """
    items = [(v, (4, 5)) for v in range(1, 9)]
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        outcome = _run_bounded(lambda: parallel.run_parallel(
            _die_on, items, max_workers=2, isolate=True,
            yield_exceptions=True, show_progress=False), 120)

    assert not outcome["hung"], outcome
    values = outcome["value"]
    named = sorted(m.item[0] for m in _marker_items(values))
    assert named == [4, 5], values
    assert all(type(m) is parallel._TaskEndedItsWorker
               for m in _marker_items(values))
    assert sorted(v for v in values if not isinstance(v, Exception)) == [
        1, 2, 3, 6, 7, 8]
    assert not _terminal_records(caplog)
    assert _gone(recorded_pools)
    assert _no_child_left(), multiprocessing.active_children()


def test_every_item_taken_is_delivered_or_named_exactly_once(
        tmp_path, recorded_pools):
    """T2, carry-over (a): item 3 never finishes the first time it runs and
    returns on its run alone, under the bound; item 7 kills every worker it
    runs on, the first time while item 3's run alone is in flight and
    chunks wait behind the stopped worker. Items are read through a counting generator: every item taken
    is either delivered or named, once.

    Measured at 9646b338 with `exc.lost`: items 3 and 5 were taken and
    neither delivered nor named. Killing mutation: a death that discards
    `_confirm`, `_again` or a live slot's chunks.
    """
    marker = str(tmp_path / "wedged-once")
    taken = []

    def counted():
        for value in range(12):
            taken.append(value)
            yield (value, 3, (7,), marker)

    outcome = _run_bounded(lambda: parallel.run_parallel(
        _wedge_once_or_die, counted(), max_workers=2, isolate=True,
        yield_exceptions=True, show_progress=False, task_timeout=6), 240)

    assert not outcome["hung"], outcome
    values = outcome["value"]
    delivered = [v for v in values if not isinstance(v, Exception)]
    named = [m.item[0] for m in _marker_items(values)]
    assert not [v for v in values if isinstance(v, Exception)
                and not isinstance(v, parallel._TaskNotDone)], values
    assert sorted(delivered + named) == sorted(taken) == list(range(12))
    assert named == [7], values
    assert _gone(recorded_pools)
    assert _no_child_left(), multiprocessing.active_children()


def test_a_worker_that_cannot_start_ends_the_stream_with_every_item_not_run(
        monkeypatch, recorded_pools, caplog):
    """T3: a raising initializer (exit code 0). Every regular worker dies on
    its first chunk, and so does each alone canary: two canary deaths in a
    row are the terminal stop. Every item is `_TaskNotRun`, once, with one
    terminal WARNING, well inside 30 s.

    Killing mutation: no canary-death count (the pool respawns until the
    test's bound).
    """
    monkeypatch.setattr(parallel, "resolve_worker_initializer",
                        lambda disable_gc=False: _initializer_that_raises)
    items = list(range(6))
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        outcome = _run_bounded(lambda: parallel.run_parallel(
            abs, items, max_workers=2, isolate=True,
            yield_exceptions=True, show_progress=False), 120)

    assert not outcome["hung"], outcome
    assert time.monotonic() - started < 30
    values = outcome["value"]
    assert all(type(v) is parallel._TaskNotRun for v in values), values
    assert sorted(v.item for v in values) == items
    assert len(_terminal_records(caplog)) == 1, [
        r.getMessage() for r in caplog.records]
    assert _gone(recorded_pools)
    assert _no_child_left(), multiprocessing.active_children()


def test_a_death_that_does_not_recur_names_nothing(recorded_pools, caplog):
    """T4: every worker dies on the third task it is handed, whatever it
    holds. Run alone, each item is its worker's first task and returns:
    every item is delivered, with no marker, and one WARNING per death.

    Killing mutation: an item named at its first death in a regular worker.
    """
    items = list(range(10))
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        outcome = _run_bounded(lambda: parallel.run_parallel(
            _die_on_the_third_task, items, max_workers=2, isolate=True,
            yield_exceptions=True, show_progress=False), 180)

    assert not outcome["hung"], outcome
    values = outcome["value"]
    assert sorted(values) == items, values
    assert _death_records(caplog)
    assert _gone(recorded_pools)
    assert _no_child_left(), multiprocessing.active_children()


def test_each_item_of_a_dead_chunk_runs_alone_and_the_chunk_behind_it_whole(
        monkeypatch, recorded_pools):
    """T5: chunks of three, item 4 kills its worker. Items 3, 4 and 5 each
    run alone on a worker of their own, and only 4 is a marker; the chunk
    behind it (6-8) comes back whole.

    Killing mutation: the dead chunk run again whole (4 then takes 3 and 5
    with it), or its later chunk run item by item.
    """
    monkeypatch.setenv("ISOCENTER_CHUNKSIZE", "3")
    items = [(v, (4,)) for v in range(9)]
    outcome = _run_bounded(lambda: parallel.run_parallel(
        _pid_or_die, items, max_workers=1, isolate=True, ordered=True,
        yield_exceptions=True, show_progress=False), 120)

    assert not outcome["hung"], outcome
    values = outcome["value"]
    assert type(values[4]) is parallel._TaskEndedItsWorker, values
    pids = {value: pid for pid, value in
            (v for v in values if not isinstance(v, Exception))}
    assert sorted(pids) == [0, 1, 2, 3, 5, 6, 7, 8]
    assert pids[3] != pids[5]
    assert {pids[3], pids[5]}.isdisjoint({pids[0], pids[6]})
    assert pids[6] == pids[7] == pids[8]
    assert _gone(recorded_pools)
    assert _no_child_left(), multiprocessing.active_children()


def test_isolation_is_refused_beside_a_callers_executor():
    """`isolate=True` with `executor=`: the pool is the caller's, and it
    cannot be isolated, so the call is refused rather than run without it.

    Killing mutation: the check removed (the call runs, unisolated).
    """
    with pytest.raises(ValueError, match="isolate"):
        parallel.run_parallel(abs, [1], executor=object(), isolate=True,
                              show_progress=False)


def test_without_isolation_a_death_still_fails_the_stream(recorded_pools):
    """T20's control: isolate off, the recycling pool fails the stream with
    a plain `BrokenProcessPool` as before, and it carries no `lost`
    (owner ruling Q9 on X4: nothing reads it).

    Killing mutation: isolation made the default.
    """
    items = [(v, (2,)) for v in range(5)]
    outcome = _run_bounded(lambda: parallel.run_parallel(
        _die_on, items, max_workers=1, maxtasksperchild=25,
        yield_exceptions=True, show_progress=False), 120)

    assert not outcome["hung"], outcome
    values = outcome["value"]
    assert type(values[-1]) is BrokenProcessPool, values
    assert not hasattr(values[-1], "lost")
    assert _gone(recorded_pools)
    assert _no_child_left(), multiprocessing.active_children()


# --- the canary, with executors the test settles -----------------------------

class _FakeProcess:
    """A worker whose sentinel is a pipe: it has ended once the write end
    is closed."""

    def __init__(self, pid):
        self.pid = pid
        self.sentinel, self._write = os.pipe()
        self.exitcode = None

    def end(self, code):
        if self.exitcode is None:
            self.exitcode = code
            os.close(self._write)

    def terminate(self):
        self.end(-signal.SIGTERM)

    def kill(self):
        self.end(-signal.SIGKILL)


class _FakeExecutor:
    """A one-worker executor. `script` is a list, one entry per executor
    opened, each a dict: `"canary"` (a submit of an empty chunk) is
    `"returns"` or `"dies"`, and an item
    maps to `"returns"`, `"dies"` or `"wedges"` (default `"returns"`). A
    death fails every future of the executor with `BrokenProcessPool`, as a
    real one does; a wedged item's future is never settled."""

    def __init__(self, script, made):
        self.plan = script.pop(0) if script else {}
        self.process = _FakeProcess(90000 + len(made))
        self._processes = {self.process.pid: self.process}
        self.futures = []
        self.canaries = 0
        made.append(self)

    def _die(self):
        self.process.end(-signal.SIGKILL)
        for future in self.futures:
            if not future.done():
                future.set_exception(BrokenProcessPool("gone"))

    def submit(self, fn, *args):
        if self.process.exitcode is not None:
            raise BrokenProcessPool("refused")
        future = concurrent.futures.Future()
        future.set_running_or_notify_cancel()
        self.futures.append(future)
        _func, chunk = args
        if not chunk:         # the canary: `_run_chunk(func, [])`
            self.canaries += 1
            if self.plan.get("canary", "returns") == "dies":
                self._die()
            else:
                future.set_result([])
            return future
        if any(self.plan.get(item) == "dies" for item in chunk):
            self._die()
        elif any(self.plan.get(item) == "wedges" for item in chunk):
            pass
        else:
            future.set_result(list(chunk))
        return future

    def shutdown(self, wait=True, cancel_futures=False):
        del wait, cancel_futures
        self._processes = None


@pytest.fixture
def fake_slots(monkeypatch):
    """`_SlotPool` over `_FakeExecutor`s: yields `(made, script)`."""
    made = []
    script = []
    monkeypatch.setattr(
        parallel, "new_spawn_process_pool",
        lambda width, disable_gc=False: _FakeExecutor(script, made))
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.05)
    monkeypatch.setattr(parallel._SlotPool, "_exit_code",
                        staticmethod(lambda process: -9))
    try:
        yield made, script
    finally:
        for executor in made:
            executor.process.end(0)
            os.close(executor.process.sentinel)


def _isolating_pool():
    return parallel._SlotPool(  # pylint: disable=protected-access
        1, recycle_after=None, disable_gc=False, depth=1, isolate=True)


def _values(stream):
    return list(parallel._trailing_exception(stream))


def test_a_canary_that_dies_sends_its_item_back_unnamed(fake_slots):
    """T5b: item 20 kills its regular worker; the first alone worker's
    canary dies, so 20 goes back with no marker; the second alone worker's
    canary returns and 20 then kills it, so it is named. Every alone run
    starts with a canary.

    Killing mutation: a canary death read as the item's (20 named at the
    first alone worker); no canary (the item is its alone worker's first
    task, and a worker that cannot start would name every item).
    """
    made, script = fake_slots
    script.extend([{20: "dies"}, {"canary": "dies"}, {20: "dies"}])
    values = _values(_isolating_pool().run(
        parallel._ExceptionAsResult(abs), [10, 20, 30], 1, True))

    assert values[0] == 10 and values[2] == 30, values
    assert type(values[1]) is parallel._TaskEndedItsWorker, values
    assert values[1].item == 20
    assert [e.canaries for e in made[1:3]] == [1, 1], [
        e.canaries for e in made]


def test_two_canaries_that_die_in_a_row_are_the_terminal_stop(fake_slots):
    """T5b: item 20's alone canaries both die: the terminal stop. Every
    item taken and not delivered, the iterator's rest included, is
    `_TaskNotRun` in its place, and nothing raises.

    Killing mutation: the iterator not drained (30 and 40 vanish).
    """
    _, script = fake_slots
    script.extend([{20: "dies"}, {"canary": "dies"}, {"canary": "dies"}])
    values = _values(_isolating_pool().run(
        parallel._ExceptionAsResult(abs), [10, 20, 30, 40], 1, True))

    assert values[0] == 10, values
    assert [type(v) for v in values[1:]] == [parallel._TaskNotRun] * 3
    assert [v.item for v in values[1:]] == [20, 30, 40]


def test_a_result_between_two_canary_deaths_resets_the_count(fake_slots):
    """A canary that returns resets the count, so two canary deaths that
    are not in a row are not the terminal stop.

    Killing mutation: the count never reset (the second canary death ends
    the stream).
    """
    _, script = fake_slots
    script.extend([{20: "dies"}, {"canary": "dies"}, {20: "dies"},
                   {30: "dies"}, {"canary": "dies"}, {}])
    values = _values(_isolating_pool().run(
        parallel._ExceptionAsResult(abs), [10, 20, 30], 1, True))

    assert values[0] == 10, values
    assert type(values[1]) is parallel._TaskEndedItsWorker, values
    assert values[2] == 30, values


def test_a_canary_that_returns_before_a_stop_resets_the_count(fake_slots):
    """A fresh worker whose canary returned shows that workers can start,
    even when the item it then runs is stopped at the bound rather than
    ending its worker. Item 20 kills its regular worker; its first alone
    canary dies (one canary death); its second alone canary returns and 20
    then wedges and is stopped (no death, no delivery); its third alone
    canary dies. That is not two canary deaths in a row, so 20 runs a
    fourth time alone and returns.

    Nothing is delivered between the two canary deaths (10 is delivered
    before them, and no item is behind 20, so no regular worker can deliver
    one in between), so the only reset on the path is the one `_settle`
    makes for an alone slot whose canary returned.

    Killing mutation: that reset removed from `_settle` (the third canary
    death is read as the second in a row, the terminal stop, and 20 is
    `_TaskNotRun`). Review round 3 of X4, survivor E.
    """
    made, script = fake_slots
    script.extend([{20: "dies"}, {"canary": "dies"}, {20: "wedges"},
                   {"canary": "dies"}, {}])
    pool = parallel._SlotPool(  # pylint: disable=protected-access
        1, recycle_after=None, disable_gc=False, depth=1, isolate=True,
        task_timeout=0.3)
    outcome = _run_bounded(lambda: _values(pool.run(
        parallel._ExceptionAsResult(abs), [10, 20], 1, True)), 60)
    assert not outcome["hung"], [e.plan for e in made]
    values = outcome.get("value")
    assert values == [10, 20], (values, [e.plan for e in made])
    assert [e.canaries for e in made[1:5]] == [1, 1, 1, 1], [
        (e.plan, e.canaries) for e in made]


def test_a_refused_spawn_is_a_pool_failure_not_a_death(fake_slots,
                                                       monkeypatch):
    """Any exception but `BrokenProcessPool` from `submit()` (the
    `OSError: Too many open files` of a spawn at the descriptor limit) ends
    the stream once, as before: it is not a death, never retried, and never
    reported as an item not run.

    Killing mutation: the `OSError` caught as a death (the pool spawns into
    the same limit and calls every item not run).
    """
    _, script = fake_slots
    script.extend([{}, {}])
    real = _FakeExecutor.submit

    def submit(self, fn, *args):
        if args and args[1] == [20]:
            raise OSError(24, "Too many open files")
        return real(self, fn, *args)

    monkeypatch.setattr(_FakeExecutor, "submit", submit)
    values = _values(_isolating_pool().run(
        parallel._ExceptionAsResult(abs), [10, 20, 30], 1, True))

    assert isinstance(values[-1], OSError), values
    assert not _marker_items(values), values


# --- run_parallel's own process pool: the bound and the exit ----------------

def test_run_parallels_own_pool_is_bounded_and_ends_its_workers(
        recorded_pools):
    """T6: on the per-call process pool (no `maxtasksperchild`), a task
    that never finishes fails the stream with `_RanPastTheBound` within the
    bound plus the grace, and no child is left.

    Measured at 9646b338: still running at 60 s with a bound of 5 s.
    Killing mutation: `task_timeout` not handed to `_run_on_new_executor`.
    """
    started = time.monotonic()
    outcome = _run_bounded(lambda: parallel.run_parallel(
        _wedge, [1, 2], max_workers=2, yield_exceptions=True,
        show_progress=False, task_timeout=2), 90)

    assert not outcome["hung"], "the per-call pool waited for good (#673)"
    assert isinstance(outcome["value"][-1], parallel._RanPastTheBound), \
        outcome
    assert time.monotonic() - started < 2 + 2 + 20
    assert _no_child_left(), multiprocessing.active_children()


def test_run_parallels_own_pool_returns_when_its_reader_stops_on_a_wedge(
        recorded_pools):
    """T6: a stream of the per-call process pool closed while a task never
    finishes returns within the grace, because its exit no longer waits
    with `shutdown(wait=True)`.

    Killing mutation: the `with executor:` exit put back.
    """
    stream = parallel.run_parallel(
        _wedge_at, [(1, 2), (2, 2)], max_workers=2, show_progress=False,
        return_generator=True)
    assert next(stream) == 1
    started = time.monotonic()
    closed = _run_bounded(stream.close, 60)
    assert not closed["hung"], "the exit waited on a task that never ends"
    assert time.monotonic() - started < 2 + 10
    assert _no_child_left(), multiprocessing.active_children()


def _wedge_reading(marker):
    """Pool initializer: reading a path containing `marker` never returns."""
    real = pydicom.dcmread

    def dcmread(fp, *args, **kwargs):
        if marker in str(fp):
            while True:
                time.sleep(3600)
        return real(fp, *args, **kwargs)
    pydicom.dcmread = dcmread


def test_a_direct_import_rejects_a_file_that_never_finishes_in_round_zero(
        tmp_path, monkeypatch):
    """T6b: `import_files(executor=None)`, so round 0 runs on
    `run_parallel`'s own pool, which is now bounded; the wedged file is
    rejected with #673's reason and the rest are read.

    Killing mutation: round 0's pool given no bound (the import waits for
    good).
    """
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", "6")
    monkeypatch.setattr(parallel, "resolve_worker_initializer",
                        lambda disable_gc=False: functools.partial(
                            _wedge_reading, "WEDGE"))
    src = tmp_path / "src"
    src.mkdir()
    base = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    paths = []
    for i in range(4):
        ds = base.copy()
        ds.SOPInstanceUID = generate_uid()
        ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
        path = str(src / f"{i:02d}_{'WEDGE' if i == 2 else 'ok'}.dcm")
        ds.save_as(path, enforce_file_format=True)
        paths.append(path)

    outcome = _run_bounded(lambda: io_handlers.DicomImporter.import_files(
        [str(src)], DicomStore()), 240)

    assert not outcome["hung"], "round 0 waited for good"
    assert "error" not in outcome, outcome.get("error")
    summary = outcome["value"]
    assert summary.ingested == 3
    assert [p for p, _ in summary.failures] == [paths[2]], summary.failures
    assert summary.failures[0][1].startswith(
        io_handlers._RAN_PAST_THE_BOUND.format(bound=6)), summary.failures
    assert _no_child_left(), multiprocessing.active_children()
