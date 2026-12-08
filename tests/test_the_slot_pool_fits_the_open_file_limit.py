"""The recycling pool starts a worker only when the open-file limit leaves
room for it (#1209).

Each worker of `parallel._SlotPool` is a one-worker spawned
`ProcessPoolExecutor`. It holds 13 descriptors in the calling process on
macOS (9 pipes and 5 semaphores, less the one the resource tracker holds
for every pool), so under macOS's default soft limit of 256 a default
`export()` at 18 workers wrote 0 of 60 at 43f0b887 with `OSError: Too many
open files`. The pool now reads the soft limit and the descriptors open
(`parallel._descriptor_room()`, which the tests here replace) before it
opens each worker, keeps room for one run alone, narrows its width with one
WARNING, and, when not even one worker fits before any has started,
raises `OSError(EMFILE)` naming the limit before any spawn (owner rulings
Q1-Q4 on #1209).

A worker that ran alone gives its descriptors back when it leaves, not at
the next garbage collection: its canary future's done callback is a bound
method of its slot, so a slot that kept its canary was a reference cycle
holding an executor (T7).

The unit tests run the pool over fake one-worker executors whose
"descriptors" are counted by a fake `_descriptor_room`: 13 for every fake
executor whose process has not ended, counted when the executor is made
and when its process ends, never only when `_fill` runs. Each test names
the mutation that makes it red.
"""
import concurrent.futures
import errno
import gc
import json
import logging
import multiprocessing
import multiprocessing.connection
import os
import pathlib
import resource
import signal
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures.process import BrokenProcessPool

import pytest

from isocenter import parallel

TESTS = pathlib.Path(__file__).resolve().parent
#: A base the fake room adds to, as a session after `ingest()` holds about
#: 54 descriptors (`v7_lsof.log`).
BASE = 54
SLOT = 13
RESERVE = 16

#: The real functions, read once at import, before any fixture replaces
#: them. `getattr`, so that the file is collected (and each test red on
#: its own) before the functions exist.
_REAL_ROOM = getattr(parallel, "_descriptor_room", None)
_REAL_NARROWED = getattr(parallel, "_narrowed_width", None)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """No test inherits another's tuning variables."""
    for name in ("ISOCENTER_MAX_WORKERS", "ISOCENTER_CHUNKSIZE",
                 "ISOCENTER_MAX_TASKS_PER_CHILD", "ISOCENTER_DISABLE_GC",
                 "ISOCENTER_FORCE_THREADS", "ISOCENTER_FORCE_PROCESSES",
                 "ISOCENTER_WORKER_FAULTHANDLER", "ISOCENTER_TASK_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.setattr(parallel, "_BROKEN_POOL_GRACE_S", 2.0)


# --- fake executors and a fake room ------------------------------------------

class _FakeProcess:
    """A worker whose sentinel is a pipe: it has ended once the write end
    is closed."""

    def __init__(self, pid):
        self.pid = pid
        self.sentinel, self._write = os.pipe()
        self.exitcode = None
        self._lock = threading.Lock()

    def end(self, code):
        with self._lock:
            if self.exitcode is None:
                self.exitcode = code
                os.close(self._write)

    def terminate(self):
        self.end(-signal.SIGTERM)

    def kill(self):
        self.end(-signal.SIGKILL)


class _World:
    """The fake executors made, and the room they leave.

    `soft` is the fake soft limit, `base` what is open besides the fake
    workers. `dies(item, executor)` says whether a chunk holding `item`
    kills its worker; `wedges(item)` whether it never returns.
    `leave_after` is how long a worker told to leave takes to end.
    `on_death` runs after every death (a test moves the room there).
    """

    def __init__(self, soft, base=BASE):
        self.soft = soft
        self.base = base
        self.made = []
        self.peak = 0
        self.leave_after = 0.0
        self.died = set()
        self.dies = lambda item, executor: False
        self.wedges = lambda item: False
        self.on_death = lambda: None
        self.timers = []

    def alive(self):
        return sum(1 for e in self.made if e.process.exitcode is None)

    def room(self):
        return self.soft, self.base + SLOT * self.alive()


class _FakeExecutor:
    """A one-worker executor that settles each future as it is handed
    over. A death fails every future it holds, as a real one does."""

    def __init__(self, world):
        self.world = world
        self.process = _FakeProcess(90000 + len(world.made))
        self._processes = {self.process.pid: self.process}
        self.futures = []
        self.canaries = 0
        self.alone_chunks = 0
        world.made.append(self)
        world.peak = max(world.peak, world.alive())

    def _die(self):
        self.process.end(-signal.SIGKILL)
        for future in self.futures:
            if not future.done():
                future.set_exception(BrokenProcessPool("gone"))
        self.world.on_death()

    def submit(self, fn, *args):
        del fn
        if self.process.exitcode is not None:
            raise BrokenProcessPool("refused")
        future = concurrent.futures.Future()
        future.set_running_or_notify_cancel()
        self.futures.append(future)
        _func, chunk = args
        if not chunk:         # the canary: `_run_chunk(func, [])`
            self.canaries += 1
            future.set_result([])
            return future
        if any(self.world.dies(item, self) for item in chunk):
            self._die()
        elif any(self.world.wedges(item) for item in chunk):
            pass
        else:
            future.set_result(list(chunk))
        return future

    def shutdown(self, wait=True, cancel_futures=False):
        del wait, cancel_futures
        self._processes = None
        if self.world.leave_after:
            timer = threading.Timer(self.world.leave_after, self.process.end,
                                    (0,))
            self.world.timers.append(timer)
            timer.start()
        else:
            self.process.end(0)


@pytest.fixture
def world(monkeypatch):
    """A `_World` whose fake executors `_SlotPool` opens, and whose room
    `_descriptor_room` reports. `_narrowed_width` is left out (identity)
    so the gate, not the width, is what is measured; the tests of the
    width put it back."""
    made = _World(soft=None)
    monkeypatch.setattr(parallel, "new_spawn_process_pool",
                        lambda width, disable_gc=False: _FakeExecutor(made))
    monkeypatch.setattr(parallel, "_descriptor_room", made.room)
    monkeypatch.setattr(parallel, "_narrowed_width",
                        lambda width, *, alone_possible: width)
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.05)
    monkeypatch.setattr(parallel._SlotPool, "_exit_code",
                        staticmethod(lambda process: -9))
    try:
        yield made
    finally:
        for timer in made.timers:
            timer.cancel()
        for executor in made.made:
            executor.process.end(0)
            os.close(executor.process.sentinel)


def _room_for(slots):
    """A fake soft limit that leaves room for `slots` regular slots beside
    the reserve, with nothing else held."""
    return BASE + RESERVE + SLOT * slots


def _values(stream):
    return list(parallel._trailing_exception(stream))


def _bounded(call, seconds):
    """Run `call` on a daemon thread; `{"hung": bool, "value"|"error"}`."""
    outcome = {}

    def run():
        try:
            outcome["value"] = call()
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    outcome["hung"] = worker.is_alive()
    return outcome


def _pool(width, **kwargs):
    kwargs.setdefault("recycle_after", None)
    return parallel._SlotPool(  # pylint: disable=protected-access
        width, disable_gc=False, **kwargs)


# --- T1, T1b, T2: the gate ----------------------------------------------------

def test_no_more_workers_hold_files_at_once_than_the_limit_leaves_room_for(
        world):
    """T1: room for 3, width 8, 40 items, no run alone possible: at most 3
    fake workers hold descriptors at once, and every item comes back.

    Killing mutation: the gate removed from the regular arm (8 open).
    """
    world.soft = _room_for(3)
    values = _values(_pool(8).run(parallel._ExceptionAsResult(abs),
                                  range(40), 1, False))

    assert sorted(values) == list(range(40)), values
    assert world.peak == 3, world.peak


def test_a_pass_that_can_run_alone_keeps_room_for_one(world):
    """T1c: room for 3, width 4, `isolate`: regular workers stop at 2, so
    an item that has to run alone finds room for its worker beside them.

    Killing mutation: the regular gate counting one worker, not two (3
    regular workers, and an alone run then waits for one to be retired).
    """
    world.soft = _room_for(3)
    values = _values(_pool(4, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(20), 1, False))

    assert sorted(values) == list(range(20)), values
    assert world.peak == 2, world.peak


def test_a_refused_worker_sends_the_chunk_to_a_busy_one(world, monkeypatch):
    """T1b: room for one worker, width 4, depth 2: when the gate refuses a
    second worker, the chunk goes to the one held, which then holds two.

    Killing mutation: `_fill` ends when the gate refuses (the one worker
    never holds more than one chunk).
    """
    world.soft = _room_for(1)
    depths = []
    real_submit = parallel._SlotPool._submit

    def watched(self, slot, chunk):
        outcome = real_submit(self, slot, chunk)
        depths.append(len(slot.inflight))
        return outcome

    monkeypatch.setattr(parallel._SlotPool, "_submit", watched)
    values = _values(_pool(4).run(parallel._ExceptionAsResult(abs),
                                  range(10), 1, False))

    assert sorted(values) == list(range(10)), values
    assert world.peak == 1, world.peak
    assert max(depths) == 2, depths


def test_workers_told_to_leave_count_until_they_have_left(world):
    """T2: room for 3, `recycle_after=1`, and a worker told to leave takes
    0.1 s to end: workers on their way out hold their descriptors, so at
    most 3 hold any at once, and every item comes back.

    Killing mutation: the gate counting live slots alone (a gate on
    `len(_live)`), not the descriptors open.
    """
    world.soft = _room_for(3)
    world.leave_after = 0.1
    outcome = _bounded(lambda: _values(_pool(8, recycle_after=1).run(
        parallel._ExceptionAsResult(abs), range(12), 1, False)), 60)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(12)), outcome
    assert world.peak <= 3, world.peak


# --- T3, T3c: the yield rule and the end guard --------------------------------

def _a_death_that_takes_the_room(world):
    """Room for 3 (2 regular beside one alone); item 2 kills its regular
    worker once; after that death 26 more descriptors are open elsewhere,
    so an alone run fits only once both regular workers are gone."""
    world.soft = _room_for(3)

    def dies(item, executor):
        if item == 2 and item not in world.died and executor.canaries == 0:
            world.died.add(item)
            return True
        return False

    def took_the_room():
        world.base = BASE + 2 * SLOT

    world.dies = dies
    world.on_death = took_the_room


def test_a_run_alone_that_waits_for_room_is_run(world):
    """T3: an item to run alone waits while the room is gone: regular
    workers get no new chunk and the idle one is retired, until the alone
    worker fits. Every item comes back, item 2 from a worker alone.

    Killing mutation: the yield rule removed (the stream ends in the
    end guard's `RuntimeError`, or, with that guard removed too, with 5
    results and no exception, as `v8_late.log` measured).
    """
    _a_death_that_takes_the_room(world)
    outcome = _bounded(lambda: _values(_pool(2, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(6), 1, False)), 60)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(6)), outcome
    alone = [e for e in world.made if e.canaries]
    assert len(alone) == 1, [e.canaries for e in world.made]


def test_a_stream_with_work_left_and_nothing_to_run_it_raises(world,
                                                              monkeypatch):
    """T3c: the end guard. With the yield rule patched out, the alone run
    can never fit while the idle regular worker stays; the stream raises a
    `RuntimeError` that names the items not delivered, never a short list.

    Killing mutation: the guard removed (5 results, no exception).
    """
    _a_death_that_takes_the_room(world)
    monkeypatch.setattr(parallel._SlotPool, "_yield_for_alone",
                        lambda self: False)
    outcome = _bounded(lambda: _values(_pool(2, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(6), 1, False)), 60)

    assert not outcome["hung"], outcome
    values = outcome["value"]
    assert isinstance(values[-1], RuntimeError), values
    delivered = values[:-1]
    assert 2 not in delivered, values
    assert f"{6 - len(delivered)} item(s) not delivered" in str(values[-1])


# --- T3b: the v8_late recipe on real workers --------------------------------

def _die_once_on_two(args):
    """Return the value; value 2 SIGKILLs its worker the first time it
    runs, after it writes `flag` (the moment the room goes)."""
    value, flag = args
    if value == 2 and not os.path.exists(flag):
        with open(flag, "w", encoding="utf-8"):
            pass
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(60)
    return value


@pytest.fixture
def recorded_weakly(monkeypatch):
    """`recorded`, holding each worker by a weak reference: a process
    object holds its sentinel's descriptor, so a strong list would hold one
    descriptor per worker and be counted by T7 as a leak."""
    started = []
    monkeypatch.setattr(parallel._SlotPool, "_started",
                        lambda self, process: started.append(
                            weakref.ref(process)))
    try:
        yield started
    finally:
        for ref in started:
            process = ref()
            if process is not None:
                try:
                    process.kill()
                except (OSError, ValueError, AttributeError):
                    pass


@pytest.fixture
def recorded(monkeypatch):
    """Every worker a slot pool spawns here, SIGKILLed on the way out."""
    started = []
    monkeypatch.setattr(parallel._SlotPool, "_started",
                        lambda self, process: started.append(process))
    try:
        yield started
    finally:
        for process in list(started):
            try:
                process.kill()
            except (OSError, ValueError, AttributeError):
                pass
        sentinels = []
        for process in list(started):
            try:
                sentinels.append(process.sentinel)
            except (ValueError, AttributeError):
                pass
        if sentinels:
            multiprocessing.connection.wait(sentinels, timeout=30)


def test_room_gone_after_a_death_still_delivers_every_item(
        tmp_path, monkeypatch, recorded):
    """T3b, on real workers: six items, two workers, item 2 kills its
    worker once. Until it has, the room is unknown (admit); after, it is
    room for one worker without the reserve, so only the "nothing held"
    arm can open one. Every item comes back.

    Red before the yield rule: 5 results and no exception, 3 of 3 runs
    (`v8_late.log`). Killing mutation: the yield rule removed.
    """
    flag = str(tmp_path / "died")
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.2)
    monkeypatch.setattr(
        parallel, "_descriptor_room",
        lambda: (20, 0) if os.path.exists(flag) else (None, None))
    pool = _pool(2, isolate=True)
    items = [(v, flag) for v in range(6)]
    outcome = _bounded(lambda: _values(pool.run(
        parallel._ExceptionAsResult(_die_once_on_two), items, 1, False)),
        120)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(6)), outcome


# --- T3d: nothing held --------------------------------------------------------

def test_a_first_worker_waits_for_room_that_comes_back(world, monkeypatch):
    """T3d: before any worker has started, the room for one is gone for
    0.3 s (a transient: a save, a worker of another pass leaving). The
    pool waits for it, up to `_ROOM_WAIT_S`, and runs.

    Killing mutation: no wait (the refusal raised at once).
    """
    world.soft = _room_for(3)
    monkeypatch.setattr(parallel, "_ROOM_WAIT_S", 2.0)
    until = time.monotonic() + 0.3
    monkeypatch.setattr(
        parallel, "_descriptor_room",
        lambda: ((world.soft, world.soft) if time.monotonic() < until
                 else world.room()))
    outcome = _bounded(lambda: _values(_pool(2).run(
        parallel._ExceptionAsResult(abs), range(4), 1, False)), 60)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(4)), outcome


def test_no_room_for_one_worker_is_refused_before_any_spawn(world,
                                                            monkeypatch):
    """T3d / Q4: nothing held, and one worker does not fit
    (`open + 13 > limit`) for all of `_ROOM_WAIT_S`: the pool raises
    `OSError(EMFILE)` naming the limit and the files open, and no worker
    was made.

    Killing mutation: the refusal removed ("run one anyway").
    """
    world.soft = 64
    monkeypatch.setattr(parallel, "_ROOM_WAIT_S", 0.2)
    monkeypatch.setattr(parallel, "_descriptor_room", lambda: (64, 54))
    values = _values(_pool(4, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(4), 1, False))

    assert values and isinstance(values[-1], OSError), values
    assert values[-1].errno == errno.EMFILE
    assert values[-1].strerror == (
        "The open-file limit (ulimit -n) is 64 and 54 files are open, which "
        "leaves no room for one worker process (about 13 open files). Raise "
        "the limit (for example `ulimit -n 1024`).")
    assert len(values) == 1, values
    assert not world.made


def test_no_room_mid_pass_runs_one_worker_anyway(world, monkeypatch):
    """T3d: once a worker of this pass has started, the refusal is never
    raised: when nothing is held and the room does not come back within
    `_ROOM_WAIT_S`, one worker is opened anyway, and a spawn that really
    does not fit fails as a refused spawn did before (X4's rule). Here it
    fits, and every item comes back.

    Killing mutation: the refusal raised mid-pass too.
    """
    world.soft = _room_for(3)
    monkeypatch.setattr(parallel, "_ROOM_WAIT_S", 0.1)
    monkeypatch.setattr(
        parallel, "_descriptor_room",
        lambda: ((world.soft, world.soft) if world.made
                 else world.room()))
    outcome = _bounded(lambda: _values(_pool(1, recycle_after=1).run(
        parallel._ExceptionAsResult(abs), range(3), 1, False)), 60)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(3)), outcome
    assert len(world.made) == 3


def test_no_items_under_a_full_table_returns_nothing_at_once(world,
                                                             monkeypatch):
    """T3e (review round 1 of #1209): an empty item list, with no room for
    one worker, gives no results at once and raises nothing. No worker is
    needed, so the gate is never asked. `run_parallel` and
    `_run_on_recycling_pool` hand an empty list through unguarded.

    Killing mutation: the regular arm's `if not self._again and not
    self._items_left(): return []` removed. The empty list then asks
    `_may_open(alone=False)`, which waits all of `_ROOM_WAIT_S` (10 s
    here, past the 5 s bound) and then raises `OSError(EMFILE)`.
    """
    world.soft = 64
    monkeypatch.setattr(parallel, "_ROOM_WAIT_S", 10.0)
    monkeypatch.setattr(parallel, "_descriptor_room", lambda: (64, 54))
    outcome = _bounded(lambda: _values(_pool(4, isolate=True).run(
        parallel._ExceptionAsResult(abs), [], 1, False)), 5)

    assert not outcome["hung"], outcome
    assert "error" not in outcome, outcome
    assert outcome["value"] == [], outcome
    assert not world.made


def test_a_run_alone_opens_beside_the_regular_workers_when_it_fits(
        world, monkeypatch):
    """T3f (review round 1 of #1209): room for exactly three slots, width
    2, `isolate`. Item 2 kills its regular worker once, and its room is
    then taken elsewhere, so the one regular worker left plus the room
    taken leave room for exactly one more slot. A run alone needs room for
    its own slot only, so it opens at once beside the regular worker
    still held; it does not wait for that worker to be retired.

    Killing mutation: the alone arm asking `_may_open(alone=False)`, which
    needs room for two slots (R14): the regular worker is retired first
    (the yield rule), and the alone worker opens with none beside it.
    """
    _a_death_that_takes_the_room(world)
    world.on_death = lambda: setattr(world, "base", BASE + SLOT)
    beside = []
    real_open = parallel._SlotPool._open

    def recording(self, alone=False):
        if alone:
            beside.append(world.alive())
        return real_open(self, alone=alone)

    monkeypatch.setattr(parallel._SlotPool, "_open", recording)
    outcome = _bounded(lambda: _values(_pool(2, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(6), 1, False)), 60)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(6)), outcome
    assert beside == [1], beside


# --- T4, T5: the width and its WARNING --------------------------------------

def _width_records(caplog):
    return [r for r in caplog.records
            if "The open-file limit (ulimit -n)" in r.getMessage()]


def test_room_for_one_worker_without_the_reserve_runs_one_at_a_time(
        world, monkeypatch, caplog):
    """T4: nothing held, room for a worker but not the reserve
    (`soft = open + 20`): one worker opens, the pass finishes one worker at
    a time, and the WARNING says room for only one.

    Killing mutation: the "nothing held" admit removed (a hang, bounded
    here, or the refusal).
    """
    world.soft = 44 + 20
    world.base = 44
    monkeypatch.setattr(parallel, "_narrowed_width", _REAL_NARROWED)
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        outcome = _bounded(lambda: _values(_pool(8).run(
            parallel._ExceptionAsResult(abs), range(10), 1, False)), 60)

    assert not outcome["hung"], outcome
    assert sorted(outcome["value"]) == list(range(10)), outcome
    assert world.peak == 1, world.peak
    assert [r.getMessage() for r in _width_records(caplog)] == [
        "The open-file limit (ulimit -n) is 64 and 44 files are open, which "
        "leaves room for only one worker process of this kind at a time "
        "(about 13 open files each), not the 8 asked for. Raise the limit "
        "(for example `ulimit -n 1024`) to run all of them."]


def test_the_width_is_narrowed_to_the_room_with_one_warning(monkeypatch,
                                                            caplog):
    """T5: the brief's case. 256 open files allowed, 54 open, 18 asked
    for, a run alone possible: 13 run, and one WARNING names the limit,
    the files open, both widths and the fix.

    Killing mutation: the alone room not kept (14); the line dropped.
    """
    monkeypatch.setattr(parallel, "_descriptor_room", lambda: (256, 54))
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        width = parallel._narrowed_width(18, alone_possible=True)

    assert width == 13
    messages = [r.getMessage() for r in _width_records(caplog)]
    assert messages == [
        "The open-file limit (ulimit -n) is 256 and 54 files are open, "
        "which leaves room for 13 worker processes of this kind at about 13 "
        "open files each; this pass runs at most 13 at a time, not the 18 "
        "asked for. Raise the limit (for example `ulimit -n 1024`) to run "
        "all of them."]
    for word in ("recycling pool", "SIGKILL", "had finished their tasks",
                 "told to stop", "told to leave"):
        assert word not in messages[0]


@pytest.mark.parametrize("room, asked", [((256, 54), 8), ((None, None), 64),
                                         ((256, None), 64)])
def test_a_width_that_fits_is_not_narrowed_and_says_nothing(
        monkeypatch, caplog, room, asked):
    """T5: a width that fits, or a room that cannot be read, is returned as
    asked, with no line.

    Killing mutation: a line written when the width fits; an unknown room
    read as none.
    """
    monkeypatch.setattr(parallel, "_descriptor_room", lambda: room)
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        assert parallel._narrowed_width(asked, alone_possible=True) == asked
    assert not _width_records(caplog)


def test_one_warning_per_pass_and_an_explicit_width_is_narrowed(
        world, monkeypatch, caplog):
    """T5, Q2, Q3: `ISOCENTER_MAX_WORKERS=18` through `run_parallel` on the
    slot pool, with room for 13 beside the alone run: the width asked for
    is narrowed like a default one, with exactly one WARNING for the pass,
    however many workers it opens.

    Killing mutation: a line per worker opened; an explicit width honoured.
    """
    monkeypatch.setattr(parallel, "_narrowed_width", _REAL_NARROWED)
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "18")
    monkeypatch.setenv("ISOCENTER_FORCE_PROCESSES", "1")
    world.soft = 256
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        values = parallel.run_parallel(abs, range(60), isolate=True,
                                       yield_exceptions=True,
                                       show_progress=False)

    assert sorted(values) == list(range(60)), values
    messages = [r.getMessage() for r in _width_records(caplog)]
    assert len(messages) == 1, messages
    assert "not the 18 asked for" in messages[0]
    assert world.peak <= 13, world.peak


# --- T6, T7, T7b: real descriptors -------------------------------------------

def _open_descriptors():
    return len(os.listdir("/dev/fd")) - 1


def _settled_count(target, seconds=10.0):
    """The descriptor count, read until it is at most `target` or
    `seconds` pass: a worker's pipes close about 20 ms after its sentinel
    (m6). A slot held in a cycle holds its 13 for good.

    `multiprocessing.active_children()` at each look reaps a dead worker
    that no one has joined yet: `concurrent.futures` sometimes leaves one in
    `multiprocessing.process._children` after a death, holding its two
    spawn pipes until the next process start reaps it (measured: one
    process, +2, under pytest). That is not a cycle, a collection does not
    free it, and the next spawn does, so it is not what this measures."""
    deadline = time.monotonic() + seconds
    multiprocessing.active_children()
    count = _open_descriptors()
    while count > target and time.monotonic() < deadline:
        time.sleep(0.02)
        multiprocessing.active_children()
        count = _open_descriptors()
    return count


def _warm():
    """One pass, so the resource tracker every later pool shares is up;
    then a collection, and the count read until it holds still: a worker's
    pipes close about 20 ms after its sentinel (m6), so a count read at
    once can include descriptors that are about to go."""
    assert _bounded(lambda: list(_pool(1).run(abs, [1], 1, False)),
                    60).get("value") == [1]
    gc.collect()
    count, still_since = _open_descriptors(), time.monotonic()
    deadline = time.monotonic() + 5
    while time.monotonic() - still_since < 0.3 and time.monotonic() < deadline:
        time.sleep(0.02)
        now = _open_descriptors()
        if now != count:
            count, still_since = now, time.monotonic()


def test_one_worker_holds_the_descriptors_the_gate_counts(recorded):
    """T6: one slot's parent descriptors, after a warm spawn, are at most
    `_SLOT_DESCRIPTORS`; on Darwin, exactly 13 (9 pipes, 4 semaphores and
    the call queue's). It pins the constant's truth where it was measured.

    Killing mutation: the constant lowered to 12 (Darwin).
    """
    _warm()
    pool = _pool(1)
    pool._func = abs
    before = _open_descriptors()
    slot = pool._open()
    try:
        assert pool._submit(slot, (0, 0, [1]))
        future = next(iter(slot.inflight))
        assert future.result(timeout=60) == [1]
        held = _open_descriptors() - before
    finally:
        pool._finished_exit()
    assert held <= parallel._SLOT_DESCRIPTORS, held
    if sys.platform == "darwin":
        assert held == parallel._SLOT_DESCRIPTORS == 13, held


def _die_always_or_once(args):
    """`(value, kind, folder)`: kind "always" SIGKILLs its worker every
    time, "once" the first time only (across processes, by a file)."""
    value, kind, folder = args
    if kind == "always":
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(60)
    if kind == "once":
        flag = os.path.join(folder, str(value))
        if not os.path.exists(flag):
            with open(flag, "w", encoding="utf-8"):
                pass
            os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(60)
    return value


def _wedge_on(args):
    value, wedge = args
    if value in wedge:
        while True:
            time.sleep(3600)
    return value


def _gc_off(call):
    """Run `call` with the collector off, from before it starts."""
    gc.collect()
    was = gc.isenabled()
    gc.disable()
    try:
        return call()
    finally:
        if was:
            gc.enable()


def test_workers_that_ran_alone_give_their_descriptors_back_without_a_collection(
        tmp_path, monkeypatch, recorded_weakly):
    """T7: an isolating run with the collector disabled before it starts:
    40 items, every fourth ends its worker every time (named after its run
    alone: `_on_death`), every fourth-plus-two once (returns alone: the
    alone worker is retired). Once the stream has ended, the descriptors
    are back to the warm base with no `gc.collect()`.

    Measured before the fix: +100 for 200 items, 50 deaths (`v3.log`).
    Killing mutation: `_let_go` removed from `_on_death` or `_retire`.
    """
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.2)
    _warm()
    gc.collect()
    base = _open_descriptors()
    items = [(v, "always" if v % 4 == 0 else "once" if v % 4 == 2
              else "", str(tmp_path)) for v in range(40)]

    def run():
        values = _values(_pool(8, isolate=True).run(
            parallel._ExceptionAsResult(_die_always_or_once), items, 1,
            False))
        return values, _settled_count(base)

    outcome = _bounded(lambda: _gc_off(run), 240)
    assert not outcome["hung"], outcome
    values, after = outcome["value"]
    named = [v for v in values if type(v) is parallel._TaskEndedItsWorker]
    assert len(named) == 10, values
    assert after == base, (after, base)


def test_a_worker_stopped_alone_gives_its_descriptors_back_without_a_collection(
        monkeypatch, recorded_weakly):
    """T7b: the time bound. Two items never finish: each is stopped in its
    chunk, then alone after its canary (`_stop` on an alone slot), and
    comes back as `_TaskDidNotFinish`. With the collector off from the
    start, the descriptors are back to the warm base once the stream ends.

    Killing mutation: `_let_go` removed from `_stop`.
    """
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.1)
    _warm()
    gc.collect()
    base = _open_descriptors()
    items = [(v, (1, 3)) for v in range(4)]

    def run():
        values = _values(_pool(2, task_timeout=0.5).run(
            parallel._ExceptionAsResult(_wedge_on), items, 1, False))
        return values, _settled_count(base)

    outcome = _bounded(lambda: _gc_off(run), 240)
    assert not outcome["hung"], outcome
    values, after = outcome["value"]
    stopped = [v for v in values if type(v) is parallel._TaskDidNotFinish]
    assert len(stopped) == 2, values
    assert after == base, (after, base)


def test_every_way_a_slot_leaves_lets_go_of_its_executor(world, monkeypatch):
    """R1: the four places a slot leaves the pool (`_retire`, `_on_death`,
    `_stop`, `_unfinished_exit`) each let go of its executor and its canary
    (`_let_go`), and the unfinished exit of its futures too, so no slot
    left in a cycle holds an executor's descriptors.

    Killing mutation: `_let_go` removed at any one of the four.
    """
    opened = []
    real_open = parallel._SlotPool._open

    def recording(self, alone=False):
        slot = real_open(self, alone)
        opened.append(slot)
        return slot

    monkeypatch.setattr(parallel._SlotPool, "_open", recording)
    world.soft = None

    # `_retire`: item 2 dies once on its regular worker, returns alone.
    world.dies = lambda item, executor: (
        item == 2 and executor.canaries == 0)
    assert sorted(_values(_pool(1, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(4), 1, False))) == [0, 1, 2, 3]
    # `_on_death`: item 2 dies alone too.
    world.dies = lambda item, executor: item == 2
    values = _values(_pool(1, isolate=True).run(
        parallel._ExceptionAsResult(abs), range(4), 1, False))
    assert [type(v) for v in values].count(parallel._TaskEndedItsWorker) == 1
    # `_stop`: item 2 never returns, in its chunk or alone.
    world.dies = lambda item, executor: False
    world.wedges = lambda item: item == 2
    values = _values(_pool(1, task_timeout=0.1).run(
        parallel._ExceptionAsResult(abs), range(3), 1, False))
    assert [type(v) for v in values].count(parallel._TaskDidNotFinish) == 1
    alone = [s for s in opened if s.alone]
    assert len(alone) == 3, len(alone)
    # `_unfinished_exit`: an alone worker whose canary is out when the
    # pool is left.
    pool = _pool(1, isolate=True)
    pool._func = abs
    slot = pool._open(alone=True)
    assert pool._submit_canary(slot)
    assert pool._submit(slot, (("piece", 0, 0), 0, [7]))
    pool._unfinished_exit()

    assert [s for s in opened if s.canary is not None] == []
    assert [s for s in opened if s.executor is not None] == []
    assert slot.inflight == {} and slot.submitted == {}


# --- T11: the seam ------------------------------------------------------------

def test_the_room_reads_an_unlimited_limit_as_unknown(monkeypatch):
    """T11: `RLIM_INFINITY` is no budget (None), never a number to compare.

    Killing mutation: `RLIM_INFINITY` compared as a number.
    """
    monkeypatch.setattr(parallel.resource, "getrlimit",
                        lambda which: (resource.RLIM_INFINITY,
                                       resource.RLIM_INFINITY))
    assert _REAL_ROOM()[0] is None


def _held_less_the_listing():
    """The descriptor slots held now, counted from a `/dev/fd` listing with
    the listing's own descriptor named by number, never subtracted.

    Not `os.fstat` over each number: on macOS a run of the gate's files
    leaves a slot that `/dev/fd` lists and `os.fstat` refuses with `EBADF`
    (round 2 of #1209), and a listed slot is one the open-file limit
    counts. The listing opens the lowest free number, which is the number a
    probe opened and closed just before it was given.
    """
    probe = os.open(os.devnull, os.O_RDONLY)
    os.close(probe)
    listed = {int(name) for name in os.listdir("/dev/fd")}
    assert probe in listed
    return len(listed - {probe})


def test_the_room_counts_the_descriptors_open_less_its_own_listing(
        monkeypatch):
    """T11b (review round 1 of #1209): the open count is the descriptor
    slots held, not counting the one the `/dev/fd` listing opens for
    itself. Another thread may open or close one between the counts, so
    one match in a few tries is enough; the mutant is off by one on every
    try.

    Killing mutation: the `- 1` removed from `_descriptor_room`'s count.
    """
    monkeypatch.setattr(parallel.resource, "getrlimit",
                        lambda which: (4096, 4096))
    seen = []
    for _ in range(5):
        before = _held_less_the_listing()
        soft, open_now = _REAL_ROOM()
        after = _held_less_the_listing()
        seen.append((before, open_now, after))
        assert soft == 4096
        if before == open_now == after:
            return
    pytest.fail(f"(held, room, held) never agreed: {seen}")


def test_a_listing_refused_at_the_limit_reads_as_full(world, monkeypatch):
    """T11: `/dev/fd` refused with `EMFILE` is the one moment the process
    is certainly at its limit: the open count is the soft limit, and the
    gate refuses a worker while one is held. Any other `OSError` is no
    count (None), and the gate admits.

    Killing mutation: `EMFILE` read as no count (v1's design: a worker
    admitted at the limit).
    """
    monkeypatch.setattr(parallel.resource, "getrlimit",
                        lambda which: (256, 1024))

    def refused(code):
        def listdir(path):
            raise OSError(code, os.strerror(code))
        return listdir

    with monkeypatch.context() as listing:
        listing.setattr(parallel.os, "listdir", refused(errno.EMFILE))
        full = _REAL_ROOM()
    with monkeypatch.context() as listing:
        listing.setattr(parallel.os, "listdir", refused(errno.ENOENT))
        unknown = _REAL_ROOM()
    assert full == (256, 256)
    assert unknown == (256, None)

    monkeypatch.setattr(parallel, "_descriptor_room", lambda: full)
    pool = _pool(2)
    pool._func = abs
    pool._open()
    assert not pool._room_for(alone=False)
    assert not pool._room_for(alone=True)
    monkeypatch.setattr(parallel, "_descriptor_room", lambda: unknown)
    assert pool._room_for(alone=False)
    pool._unfinished_exit()


# --- T10: redact()'s line ---------------------------------------------------

def test_redact_prints_the_width_it_will_run(tmp_path, monkeypatch, capsys):
    """T10: `ISOCENTER_MAX_WORKERS=8` with room for 3 workers: one is kept
    for a run alone, so `redact()` says it runs 2, read off the strategy
    the pool is built from (#384's one read).

    Killing mutation: `redact()` not narrowing its strategy (prints 8).
    """
    # pylint: disable=import-outside-toplevel
    import isocenter
    from support.ct_small_files import write_ct
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "8")
    monkeypatch.setenv("ISOCENTER_FORCE_PROCESSES", "1")
    for index in range(3):
        write_ct(tmp_path / "in" / f"{index}.dcm", f"P1209{index}",
                 f"1209{index}")
    with isocenter.Session(str(tmp_path / "s.db")) as session:
        assert not session.ingest(str(tmp_path / "in")).failures
        session.configuration.rules = [
            {"serial_number": "*", "redaction_zones": [[0, 10, 0, 10]]}]
        capsys.readouterr()
        monkeypatch.setattr(parallel, "_descriptor_room",
                            lambda: (BASE + RESERVE + SLOT * 3 + 5, BASE))
        assert session.redact(show_progress=False) == 3
    lines = capsys.readouterr().out.splitlines()
    assert "Executing using 2 workers (processes)..." in lines, lines


# --- T8, T9, T13, T13b: a child under a real limit ---------------------------

CHILD = r'''
import functools
import json
import os
import resource
import signal
import sqlite3
import sys


def _kill_on(uids):
    """Pool initializer: the worker handed one of `uids` SIGKILLs itself
    before it writes. Module scope in this script: it pickles into the
    spawned worker by reference."""
    from isocenter import io_handlers
    real = io_handlers._export_instance_worker

    def killed(ctx):
        if getattr(ctx.instance, "sop_instance_uid", None) in uids:
            os.kill(os.getpid(), signal.SIGKILL)
        return real(ctx)

    io_handlers._export_instance_worker = killed


def _rows(db):
    with sqlite3.connect(db) as conn:
        return [list(r) for r in conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "WHERE action_type = 'ERROR'")]


def _uids(session):
    return sorted(i.sop_instance_uid for p in session.store.patients
                  for st in p.studies for se in st.series
                  for i in se.instances)


def main():
    mode, tests, work, count, limit = sys.argv[1:6]
    count = int(count)
    sys.path.insert(0, tests)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if limit != "after-ingest":
        resource.setrlimit(resource.RLIMIT_NOFILE, (int(limit), hard))
    import isocenter
    from isocenter import parallel
    from support.ct_small_files import write_ct
    started = []
    parallel._SlotPool._started = (
        lambda self, process: started.append(process.pid))
    out = {}
    for index in range(count):
        write_ct(os.path.join(work, "in", f"{index}.dcm"), f"P{index}",
                 f"12090{index}")
    db = os.path.join(work, "s.db")
    session = isocenter.Session(db)
    out["ingest_failures"] = len(session.ingest(os.path.join(work, "in"))
                                 .failures)
    session.save(sync=True)
    session.store_backend.flush_audit_queue()
    uids = _uids(session)

    def export(name, **options):
        try:
            summary = session.export(os.path.join(work, name),
                                     use_compression=False,
                                     show_progress=False, **options)
            return {"written": len(summary.written_uids),
                    "failures": len(summary.failures)}
        except Exception as exc:
            return {"raised": type(exc).__name__, "text": str(exc)}

    if mode == "pipeline":
        out["export"] = export("out")
        session.configuration.rules = [
            {"serial_number": "*", "redaction_zones": [[0, 10, 0, 10]]}]
        try:
            out["redacted"] = session.redact(show_progress=False)
        except Exception as exc:
            out["redacted"] = type(exc).__name__
        os.environ["ISOCENTER_MAX_TASKS_PER_CHILD"] = "25"
        try:
            session.audit()
            out["audit"] = "returned"
        except Exception as exc:
            out["audit"] = type(exc).__name__
        del os.environ["ISOCENTER_MAX_TASKS_PER_CHILD"]
        config = os.path.join(work, "c.yaml")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write("privacy_profile: basic\nburned_in_text:\n"
                         "  action: report\n  scope: all\n")
        session.load_config(config)
        # Anonymized first: the pre-export scan withholds an instance that
        # still carries identifiers, which is not what this leg measures.
        session.anonymize(session.audit())
        out["check_burned_in"] = export("out2", check_burned_in=True)
    elif mode == "deaths":
        dying = frozenset(uids[::4])
        out["dying"] = len(dying)
        parallel.resolve_worker_initializer = (
            lambda disable_gc=False: functools.partial(_kill_on, dying))
        out["export"] = export("out")
        out["dying_uids"] = sorted(dying)
    elif mode in ("refuse-export", "refuse-redact"):
        open_now = len(os.listdir("/dev/fd")) - 1
        out["limit"] = open_now + 10
        resource.setrlimit(resource.RLIMIT_NOFILE, (open_now + 10, hard))
        if mode == "refuse-export":
            out["export"] = export("out")
        else:
            session.configuration.rules = [
                {"serial_number": "*", "redaction_zones": [[0, 10, 0, 10]]}]
            try:
                session.redact(show_progress=False)
                out["redact"] = "returned"
            except Exception as exc:
                out["redact"] = type(exc).__name__
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    session.store_backend.flush_audit_queue()
    out["errors"] = _rows(db)
    out["started"] = len(started)
    session.close()
    print("RESULT " + json.dumps(out))


if __name__ == "__main__":
    main()
'''


def _child(tmp_path, mode, count, limit, **env):
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    environment = {**os.environ, "ISOCENTER_SHOW_PROGRESS": "0", **env}
    done = subprocess.run(
        [sys.executable, str(script), mode, str(TESTS), str(work),
         str(count), str(limit)],
        capture_output=True, text=True, env=environment, timeout=600,
        check=False)
    results = [line for line in done.stdout.splitlines()
               if line.startswith("RESULT ")]
    assert results, (done.returncode, done.stdout[-4000:],
                     done.stderr[-4000:])
    return json.loads(results[-1][len("RESULT "):]), done


def _needs_256():
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if hard != resource.RLIM_INFINITY and hard < 256:
        pytest.skip(f"the hard open-file limit is {hard}, below 256")


def test_a_default_pipeline_runs_under_the_macos_default_limit(tmp_path):
    """T8: in a child whose soft limit is 256 before it imports isocenter,
    `ISOCENTER_MAX_WORKERS=18`: 60 instances are ingested; `export()`
    writes 60 of 60 with no `ERROR` row; `redact()` with one zone redacts
    60 (in processes on 3.14t too); `audit()` under
    `ISOCENTER_MAX_TASKS_PER_CHILD=25` returns; and `export(
    check_burned_in=True)` under a `burned_in_text` policy, whose read
    runs on the slot pool, writes 60.

    Measured before: 0 of 60, `ExportError`, `UNKNOWN: Export worker
    failed: OSError: Too many open files` (`v2_*.log`). Killing mutation:
    the gate removed.
    """
    _needs_256()
    out, done = _child(tmp_path, "pipeline", 60, 256,
                       ISOCENTER_MAX_WORKERS="18",
                       ISOCENTER_FORCE_PROCESSES="1")
    assert out["ingest_failures"] == 0, out
    assert out["export"] == {"written": 60, "failures": 0}, (out, done.stderr[-3000:])
    assert out["redacted"] == 60, out
    assert out["audit"] == "returned", out
    assert out["check_burned_in"] == {"written": 60, "failures": 0}, (
        out, done.stdout[-3000:])
    assert out["errors"] == [], out


def test_an_export_whose_workers_die_names_each_under_the_limit(tmp_path):
    """T9: the same child at 256, 120 instances, every fourth kills its
    export worker, on its regular worker and again alone: 90 are written,
    30 are failures, each with one `ERROR` row keyed on its UID.

    Measured before: part way, with instances neither written nor named
    (m8). Killing mutation: the canary drops removed, or the gate.
    """
    _needs_256()
    out, done = _child(tmp_path, "deaths", 120, 256,
                       ISOCENTER_MAX_WORKERS="18")
    assert out["export"] == {"written": 90, "failures": 30}, (
        out["export"], done.stderr[-3000:])
    keyed = sorted(uid for action, uid, _ in out["errors"])
    assert keyed == out["dying_uids"], out["errors"]


def test_no_room_for_one_export_worker_is_refused_with_its_row(tmp_path):
    """T13 (Q4): after ingest the child lowers its soft limit to the files
    open plus 10, so one worker (13) cannot fit. `export()` raises
    `ExportError`; the audit log holds one `ERROR` row keyed `UNKNOWN`
    whose text names the limit; no worker was spawned.

    Measured before: the spawn failed, and in 2 of 3 runs the row was
    dropped (`p2_drop.log`). Killing mutation: the refusal removed.
    """
    out, done = _child(tmp_path, "refuse-export", 3, "after-ingest",
                       ISOCENTER_MAX_WORKERS="4")
    limit = out["limit"]
    assert out["export"].get("raised") == "ExportError", (out, done.stderr[-3000:])
    assert out["started"] == 0, out
    assert [(a, u) for a, u, _ in out["errors"]] == [("ERROR", "UNKNOWN")], out
    details = out["errors"][0][2]
    assert details.startswith(
        f"Export worker failed: OSError: The open-file limit (ulimit -n) is "
        f"{limit} and "), details
    assert ("files are open, which leaves no room for one worker process "
            "(about 13 open files). Raise the limit (for example "
            "`ulimit -n 1024`).") in details, details


def test_no_room_for_one_redaction_worker_is_refused_with_its_row(tmp_path):
    """T13b: the same for `redact()`: it raises `RedactionError`, and its
    row carries the errno prefix `describe_exception` writes for every
    row (`OSError: [Errno 24] …`); no worker was spawned.

    Killing mutation: the refusal removed.
    """
    out, done = _child(tmp_path, "refuse-redact", 3, "after-ingest",
                       ISOCENTER_MAX_WORKERS="4",
                       ISOCENTER_FORCE_PROCESSES="1")
    limit = out["limit"]
    assert out["redact"] == "RedactionError", (out, done.stderr[-3000:])
    assert out["started"] == 0, out
    texts = [d for _, _, d in out["errors"]]
    assert any(f"OSError: [Errno 24] The open-file limit (ulimit -n) is "
               f"{limit} and " in d for d in texts), texts
