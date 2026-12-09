# Architecture

Isocenter is an indexing layer over your DICOM files. It never modifies them. It reads them into a session store (a SQLite index plus a pixel sidecar) and changes an in-memory object graph. When you call `export()`, it writes de-identified copies to a new directory.

## 1. The Session facade

The `Session` object is your single entry point. It manages:

- **The store**: `<name>.db` and `<name>_pixels.bin`, created by `Session("<name>.db")`. `ingest()` saves when it finishes. An `ingest()` that raises (Ctrl-C, or a failure of its worker pool) first saves the files it linked, logs one `WARNING` line, and then raises the same exception; a second `ingest()` of the folder skips those files (#666). `export()` (either built-in format) saves before it writes. Otherwise, call `save()` yourself. `close()` does not save: it warns, naming the instances whose edits would be lost.
- **Inventory**: the patients, studies, series and instances the store holds.
- **Workers**: a process pool and two background threads. If you use neither `with Session(...) as session:` nor `close()`, the worker processes outlive your script.

## 2. Object model

Isocenter presents DICOM as a hierarchy, so you do not iterate over tags by hand.

```{mermaid}
graph LR
    Patient --> Study
    Study --> Series
    Series --> Instance
    Instance --> Pixels((Pixel Data))
```

- **Patient**: the root entity (Patient ID, name).
- **Study**: one visit or exam.
- **Series**: one acquisition or reconstruction (for example "ct_soft_kernel").
- **Instance**: one DICOM file: a single image, a multi-frame image, or a waveform. Pixel and waveform data are moved to the sidecar at ingest and loaded into memory only when needed.

## 3. The pipeline

Ten steps, in the order the code expects them. Your source files are never written to. The session store is written from step 1 and holds the original identifiers and pixels, so treat `<name>.db` and `<name>_pixels.bin` as PHI. The de-identified copies reach disk only at step 9. The report comes last because export is where the final data-loss rows are written. A report generated before any export says so in its own text.

1. **Ingest**: read the source files into the session store.
2. **Examine**: inventory the cohort and its equipment.
3. **Configure**: write and load a configuration (`create_config()`, `load_config()`).
4. **Audit**: find PHI against the configuration.
5. **Lock identities** (optional): encrypt each patient's original identifiers under a key, so they can be recovered later.
6. **Anonymize**: apply the configuration to the metadata, in memory.
7. **Redact**: remove burned-in text from pixel data for the machines you configured, in memory.
8. **Check**: call `audit()` again to confirm nothing is left.
9. **Export**: write de-identified files to a new directory.
10. **Report**: generate the compliance report (cohort summary, audit trail, exceptions, grade basis, and a signature block for the reviewer) from the audit log, including what export recorded.

## 4. Storage

The store is a SQLite index plus an append-only sidecar file. Keep `<name>.db` and `<name>_pixels.bin` together: a copy of both, under the same base name, is the same project, and either alone is incomplete.

The index runs in SQLite's WAL mode, and the sidecar's locks are `flock`. For this reason, the store belongs on a local disk, opened from one host at a time. `Session()` logs a `WARNING` when it recognises the store's filesystem as a network type, and opens it anyway ([Keep the store on local disk](quickstart.md#1-initialize-a-session)).

- **Standard tags** (even groups), and every binary value small enough to keep, are stored as one JSON document per instance and read back whole. Reopening a session loads the cohort's metadata in one pass, not one file at a time.
- **Private tags** (odd groups) other than binary values go in a separate table, because they are sparse and vendor-specific.
- **Pixel and waveform data** go in the sidecar, referenced by offset and length, so the index stays small. `compact()` rewrites the sidecar to reclaim the space of frames no instance references any more. That includes the frame of a file `ingest()` refused after reading its pixels or waveform samples (`Linkage Failed`). The frame stays in the sidecar until `compact()`. `compact()` removes the frame and any blob row naming it, also in a store that holds no instance, or none with a frame (#996).

Binary values other than pixel and waveform data are kept only up to 65534 bytes, or 393216 bytes for the pixel lookup tables (LUT Data and the palette data). Larger ones are dropped at ingest with a `DATA_LOSS` row. [Private Tags](configuration.md#private-tags) explains the limit and what it means for `remove_private_tags: false`.

The store records its format number in its SQLite header (`PRAGMA user_version`). This release writes format 1 when it opens a store that holds a lower number, after it adds any column an older store lacks. It never lowers the number, and it does not write it again when the store already holds 1. A store from 1.0.x holds 0 and is stamped 1 when this release opens it; 1.0.x ignores the number. The number moves only for a change that an older 1.x release would read wrongly. `Session()` raises `RuntimeError` for a store with a number above the one this release writes, and writes nothing to that store.

`Session()` raises `ValueError` when an instance row holds a shape this library does not write, for example a row changed with another tool. The message names the store, the instance and the key, never the value.

The table layout is described for contributors in [Contributing](developer_guide.md#storage-schema). It is not part of the frozen API.

## 5. When a worker process dies

`ingest()` reads files in worker processes. A file that ends the worker reading it (the out-of-memory killer, a decoder crash, `SIGKILL`) does not end the call. A crashing file is retried alone, and it is rejected only if it also crashes a fresh worker:

- Results already returned are kept. The files not yet returned are read again one at a time on a fresh one-worker process pool.
- A file is rejected only when a fresh worker ends on it as the first file it was given. Its `ERROR` audit row gives the reason "An ingest worker process ended before this file was returned, and a fresh worker process given this file alone, as its first file, ended while reading it".
- A worker that ends on a later file had read others first, so that file is not blamed. Reading starts again from it on another fresh worker.
- Once the fatal file is found, the rest are read at full width (`ISOCENTER_MAX_WORKERS`), the call saves as usual, and the session's pool is replaced.
- A death that does not recur costs no file and writes no audit row. A `WARNING` log line records it.
- If two fresh workers in a row cannot run a trivial task, every file left is rejected as "Not read", and the call returns. The rejection's reason names the causes that do this (a script without the `if __name__ == "__main__":` guard among them).
- When a worker ends, the other workers in its pool are sent `SIGTERM`. Once `ingest()` or `close()` finds the pool broken, a worker still running 10 s later is ended with `SIGKILL`. A `WARNING` log line names it. Neither `ingest()` nor `close()` therefore waits on it for good. A worker keeps running after `SIGTERM` when something in it handles the signal. A handler your script installs at module level runs again in every spawned worker. `export()`'s pool (and every pool under `ISOCENTER_MAX_TASKS_PER_CHILD`) is a set of one-worker process pools. In `export()`, and in every pool under that variable, each worker runs at most 25 files and is then replaced (#885). `redact()` and the `burned_in_text` read of `export(check_burned_in=True)` run on the same kind of pool, whose workers are not replaced unless that variable is set. A worker that has run its files is told to leave. If it is still running 10 s later, it is sent `SIGKILL`, and a `WARNING` log line names it. While a replaced worker exits beside its replacement, the number of worker processes can briefly be about twice `ISOCENTER_MAX_WORKERS`. When the call is left early, each worker is sent `SIGTERM`. A worker still running 10 s later is sent `SIGKILL`, and one `WARNING` log line names it (#860).
- Any other failure of the worker pool raises.

`redact()` and `export()` isolate a worker that dies in the same way, inside that pool (#668), with one difference: every run alone starts with a trivial task, so a worker that cannot start dies on the trivial task and not on the item, and the item's time limit starts when the trivial task returns.

- Results already returned are kept, and the other workers go on.
- Each item of the task the dead worker was running is run again alone on a fresh worker. The tasks it held behind that one are run again as they were.
- An item is named only when a fresh worker, given it alone after the trivial task, ends on it. `export()` then writes one `ERROR` row keyed on its SOP Instance UID with the exit code, and writes every other instance. `redact()` skips it, with one `ERROR` row and a mark that `export()` reads: [What the export writes](export-output.md) says when that instance is withheld. A `burned_in_text` read reads it as "could not be read".
- A death that does not recur costs nothing and writes no row. A `WARNING` log line records it.
- If two fresh workers in a row cannot run the trivial task, every item left is reported as not run, and the call returns.
- Each run alone costs about 0.5 s (a spawn, the trivial task, the item and the exit). A series in which every image ends its worker therefore costs about 1 s an image.
- In threads (a free-threaded build, or `redact()` on a `:memory:` store) nothing is isolated: a thread that crashes ends the process. `ISOCENTER_FORCE_PROCESSES=1` runs `redact()` in processes on a free-threaded build. `audit()` is not isolated: a worker that dies in it raises `BrokenProcessPool`, and nothing is recorded.
- Each worker of this pool holds about 13 open files in the calling process. The pool starts a worker only when the soft open-file limit leaves room for it and for one run alone. So under a low limit (macOS's default of 256, which an application started from the Dock or Finder inherits) it runs fewer workers at once, and logs one `WARNING` per pass that names the limit. Raise the limit (`ulimit -n`) to run them all. When not even one worker fits before a pass has started one, the pass raises `OSError` that names the limit, before it starts any worker (#1209).

Each worker death costs a fresh pool, a few tenths of a second, so a run whose deaths do not recur can pay for several. A fatal file costs two or three pools, and up to 2 x `ISOCENTER_MAX_WORKERS` + 1 files read one at a time. The retry rounds send one file per task whatever `ISOCENTER_CHUNKSIZE` says.

## 6. Compaction and concurrent passes

`compact()` rewrites the sidecar and points every instance at the new offsets. It starts with `save(sync=True)`, so it waits for a background save that is running. Two behaviours are contract, observable from any thread of the session:

1. It **raises `RuntimeError`** while a `redact()` or `ingest()` pass is open on the same store. The check comes before the leading save, so a refused call has done nothing.
2. A `redact()` or `ingest()` that starts while it is saving or rewriting **waits**, up to 180 s, and then proceeds.

Every frame write holds a cross-process file lock beside the sidecar, and `compact()` holds it for the whole rewrite. As a result, a frame written while compaction runs lands in the compacted file. A writer that cannot take the lock within 180 s raises `RuntimeError` naming the lock file.

A background save that times out this way is logged as `Background save failed`, and its instances stay unsaved for the next save. The next `audit()`, `redact()` or identity lock runs a failed background save again, whatever caused the failure. So does the next call that begins with one of them (`anonymize()` with no findings, `redact_by_machine()`, `export(check_burned_in=True)`). If the save still fails, the call that ran it raises what the save raises. A session closed while a failed save is unhealed writes an `ERROR` audit row. During `ingest()`, a result whose frame write times out is rejected like any other failed file, with an `ERROR` audit row.

The rewrite holds the lock for its whole length, about 0.2 s per GB on a local SSD. A `close()` whose persistence worker is queued behind a compaction longer than 30 s reports that worker as wedged.
