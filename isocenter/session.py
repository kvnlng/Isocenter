"""The session facade: ingest, audit, anonymize, redact, export, report.

`DicomSession`, exported as `isocenter.Session`, is the library's entry
point. It owns the in-memory object graph, the SQLite store and pixel
sidecar behind it, and the worker pools the heavy passes run on.
"""
import copy
import gc
import bisect
import os
import pickle
import re
import json
import contextlib
import dataclasses
import threading
import datetime
import functools
import numbers
import weakref
from collections import Counter
from typing import (List, Union, Dict, Any, Optional, Set, Tuple,
                    NamedTuple)

import numpy as np
import pydicom
import yaml
from pydicom.datadict import dictionary_VR
from pydicom.multival import MultiValue

from .io_handlers import (DicomImporter, DicomExporter, DeidMarkers, ExportContext,
                          ENCAPSULATED_DOCUMENT_CLASSES,
                          ExportError, ExportSummary, REDACTION_HASH_ATTR,
                          REDACTION_NOT_DONE_ATTR, REDACTION_NOT_DONE_WHY,
                          SidecarPixelLoader,
                          SidecarWaveformLoader, export_output_path,
                          export_folder_names, export_stamp_attributes, GRADED_LOSS_SCOPES,
                          normalize_id_filter, redaction_in_effect, select_patient_ids,
                          unmatched_patient_ids_sentence, unmatched_subset_uids_sentence)
from .store import DicomStore
from .services import (RedactionService, RedactionOutcome, RedactionError,
                       capture_phi_status_for_redaction,
                       carry_phi_status_across_redaction,
                       _report_redaction_failures, rule_selector,
                       rules_matching, selector_label, series_serial,
                       zone_rois,
                       _burned_in_text_policy_hash, _redaction_config_hash,
                       _redacted_uid_for, burned_in_text_record,
                       write_burned_in_text_record)
from . import config_manager
from .config_manager import (ConfigLoader, _is_tag_key,
                             require_package_resource, validate_phi_policy)
from .privacy import (PhiInspector, PhiFinding, PhiReport,
                      _is_replacement_id, _is_replacement_name, _owned_rule)
from .logger import configure_logger, describe_exception, get_logger, printable
from .reporting import (ComplianceReport, PixelScanSummary, BurnedInTextSummary,
                        get_renderer, GAP_REMOVED,
                        GAP_RETAINED, GAP_UNRESOLVED)
from .manifest import Manifest, ManifestItem, get_manifest_renderer
from .blob_kind import serialize_blob_kind
from .persistence import SqliteStore, _network_filesystem_type
from .crypto import KeyManager
from .reversibility import (ReversibilityService, _TokenHoldsNoRecord,
                            _TokenOfALaterScheme, _TokenOfAnEarlierLayout)
from .persistence_manager import PersistenceManager
from .parallel import (run_parallel, _env_int, _resolve_strategy,
                       resolve_max_workers, new_spawn_process_pool,
                       progress_bar, _end_broken_pool_stragglers,
                       resolve_task_timeout, _RanPastTheBound, _TaskNotDone,
                       _TaskEndedItsWorker, _TaskDidNotFinish,
                       _narrowed_width)
from .configuration import (IsocenterConfiguration, FlowList, _policy_base_label,
                            _scan_policy_for, _deid_method_value)
from ._version import __version__
from .entities import (Patient, PhiStatus, ScanPolicy, SOURCE_SOP_UID_ATTR, clone_sequences,
                       resolve_item_path, iter_item_tree,
                       exported_patient_id, is_synthetic_patient_id, PASS_WRITING)
from .pixel_geometry import PLANAR_INFERRED_ATTR, PLANAR_OVERRIDDEN_ATTR
from .profiles import FLOOR_POLICY
# The module, read at call time: `create_config` names `profiles.FLOOR_BASE`
# and diffs against its table, and the two must be one read.
from . import profiles
from . import annex_e_options
from . import entities
from . import pixel_analysis
from . import text_kinds
from . import text_detection
from .automation import ConfigAutomator

def scan_worker(args):
    """Scan one patient for PHI in a worker process or thread.

    Args:
        args (tuple): Exactly `(patient, config_source, remove_private,
            project_secret, uid_root)`: the `Patient` to scan, the PHI
            policy as a mapping of tag to rule, whether private tags are
            swept, the store's project secret, which has no default, and
            the configuration's `uid_root` (#858), None when absent.

    Returns:
        List[PhiFinding]: The findings, each with `entity` set to None so
        it can cross a process boundary; the caller rehydrates them.

    Raises:
        TypeError: If the first element is not a `Patient`, or
            `config_source` is not a dict.
    """
    # The project secret travels **by value**, in the tuple. A worker
    # cannot read it back out of the store: a spawned process cannot reach
    # a `:memory:` database at all, and a second place the worker could
    # get a secret from is a second answer to "which secret keys this
    # patient". There is no default for the same reason -- a worker handed
    # no secret raises at the first pseudonym it has to mint rather than
    # falling back to an unkeyed one.
    # The root (#858) is the fifth element, None for `2.25.`. It is no
    # secret, so it rides the task; exactly five, so a caller that forgot
    # it fails here rather than scanning under another root.
    patient, config_source, remove_private, project_secret, uid_root = args
    if not isinstance(patient, Patient):
        raise TypeError(
            f"scan_worker expects (Patient, config_source, remove_private, "
            f"project_secret, uid_root); got a {type(patient).__name__} first")

    # The policy itself, never a path: `audit()` resolves it in the
    # parent, and a worker reading a file would read it a second, weaker
    # way.
    if not isinstance(config_source, dict):
        raise TypeError(f"scan_worker expects the PHI policy as a mapping of tag "
                        f"to rule; got a {type(config_source).__name__}")
    inspector = PhiInspector(config_tags=config_source,
                             remove_private_tags=remove_private,
                             project_secret=project_secret,
                             uid_root=uid_root)

    findings = inspector.scan_patient(patient)

    # Strip heavy entity objects before returning across process boundary
    for f in findings:
        f.entity = None

    return findings




class _ScanOutcome(NamedTuple):
    """What `_verify_worker` sends back for one instance.

    Attributes:
        entity_uid: The instance's SOP Instance UID.
        findings: The instance's findings, without entities.
        read: Whether at least one frame was read through OCR.
        failure: Why the instance could not be read in full, or None.
    """
    # Module scope, so it pickles across the process pool. It carries its
    # own UID because the recycling pool is `imap_unordered`: outcomes
    # arrive in completion order, and zipping them back onto the items that
    # were dispatched would pin each failure on the wrong instance.
    entity_uid: Optional[str]
    findings: List[PhiFinding]
    read: bool
    failure: Optional[str]


def _caller_tesseract_cmd() -> Optional[str]:
    """The `tesseract_cmd` this process's pytesseract runs.

    Call it in the caller, after `_require_ocr` has probed the binary, and
    send the value with each work item for `_adopt_tesseract_cmd`.

    Returns:
        Optional[str]: The command, or None when pytesseract (or a stand-in
        for it) carries no `pytesseract.tesseract_cmd`; None means
        "adopt nothing".
    """
    # A spawned worker imports a fresh pytesseract whose `tesseract_cmd` is
    # the bare `"tesseract"`, looked up on `PATH`, so without this a caller
    # who configured the binary rather than installing it on `PATH` would
    # pass the probe and then have every worker fail. `getattr` all the way
    # down because pytesseract is optional and a stand-in for it need not
    # carry the submodule.
    inner = getattr(pixel_analysis.pytesseract, "pytesseract", None)
    return getattr(inner, "tesseract_cmd", None)


def _adopt_tesseract_cmd(cmd: Optional[str]) -> None:
    """Point this process's pytesseract at the caller's binary.

    A process whose `pytesseract` is None, or a stand-in without the
    submodule, adopts nothing.

    Args:
        cmd (Optional[str]): The caller's `tesseract_cmd`, from
            `_caller_tesseract_cmd`; None adopts nothing.
    """
    if cmd is None:
        return
    inner = getattr(pixel_analysis.pytesseract, "pytesseract", None)
    # **Writes only when the value differs**, and that is what keeps the
    # threads path untouched rather than an optimisation. A worker thread
    # shares the caller's module, so it already reads the caller's value
    # and the comparison is equal; it must not write module state the
    # caller owns. In a spawned child the module is the child's own, and
    # the write is what points it at the caller's binary.
    if inner is not None and getattr(inner, "tesseract_cmd", None) != cmd:
        inner.tesseract_cmd = cmd


def _verify_worker(args):
    """OCR one instance and report the burned-in text no zone covers.

    Any exception is caught and returned as the outcome's `failure`, so
    one instance cannot end the pass.

    Args:
        args (tuple): `(instance, equipment, rules, tesseract_cmd)`: the
            `Instance`, its series' equipment, the redaction rules, and
            the caller's `tesseract_cmd` (see `_caller_tesseract_cmd`).

    Returns:
        _ScanOutcome: The instance's findings (without entities), whether
        any frame was read, and why it could not be read in full.
    """
    from .verification import RedactionVerifier
    instance, equipment, rules, tesseract_cmd = args
    if not instance:
        return _ScanOutcome(None, [], False, None)
    uid = instance.sop_instance_uid
    _adopt_tesseract_cmd(tesseract_cmd)

    # A boundary catch, and it must return an outcome rather than
    # re-raise: `run_parallel` re-raises a worker's exception by default,
    # so one instance that fails in a way `_ocr_instance` does not catch
    # would lose the whole pass, every other instance's findings with it.
    #
    # `_ocr_instance` is reached through the module, never a `from`
    # binding, so a patch on `pixel_analysis` reaches it -- in a thread
    # and in a child that patches its own import alike.
    try:
        ocr = pixel_analysis._ocr_instance(instance)  # pylint: disable=protected-access
        findings = RedactionVerifier(rules)._findings_for(  # pylint: disable=protected-access
            instance, ocr.regions, equipment)
    except Exception as e:  # pylint: disable=broad-exception-caught
        return _ScanOutcome(
            uid, [], False,
            describe_exception(e))

    # Strip the instance before the findings cross back, as `scan_worker`
    # does; `scan_pixel_content` puts the live one back. The strip
    # is not tidiness. `_findings_for` attaches the instance to every
    # finding, so without it the result would carry the instance, and
    # any frame resident on it, back to the parent across the pipe.
    # Rehydration alone would hide this: it overwrites the copy, so the
    # entity the caller sees is right while the frame still crosses the
    # pipe. `_ocr_instance` frees a loader-backed frame before this
    # result is built, so what the strip guards is the entity's identity
    # (one meaning for `finding.entity`, which `_rehydrate_findings`
    # restores) and an in-memory instance whose frame was resident
    # before the scan.
    for f in findings:
        f.entity = None
    return _ScanOutcome(uid, findings, ocr.read, ocr.failure)


def _discover_worker(args):
    """OCR one instance for zone discovery.

    Any exception is caught and returned as the result's failure, so one
    instance cannot end the pass.

    Args:
        args (tuple): `(instance, tesseract_cmd)`: the `Instance`, and the
            caller's `tesseract_cmd` (see `_caller_tesseract_cmd`).

    Returns:
        tuple: `(entity_uid, _InstanceOcr)` for the instance.
    """
    # `tesseract_cmd` is needed because discovery runs in spawned
    # processes on a file store (#1210), and on a `:memory:` store too
    # under `ISOCENTER_MAX_TASKS_PER_CHILD`, which outranks its
    # `force_threads=True` (`parallel._resolve_execution_choice`). There
    # every instance would otherwise fail.
    instance, tesseract_cmd = args
    uid = instance.sop_instance_uid
    _adopt_tesseract_cmd(tesseract_cmd)
    # Not through `pixel_analysis.analyze_pixels`, which logs a failed load
    # or frame and returns `[]`: an instance nobody read would count as a
    # source with no text and dilute every zone's occurrence rate.
    # `_ocr_instance` is reached through the module, and the catch is a
    # boundary catch, for the reasons `_verify_worker` gives.
    try:
        return uid, pixel_analysis._ocr_instance(instance)  # pylint: disable=protected-access
    except Exception as e:  # pylint: disable=broad-exception-caught
        return uid, pixel_analysis._InstanceOcr(  # pylint: disable=protected-access
            [], False, describe_exception(e))


class _BurnedInTextRead(NamedTuple):
    """What `_burned_in_text_worker` hands back for one instance (#1108).

    Coordinates only. There is deliberately no field for the text OCR
    read: the text never leaves the worker, so no row, log line, report
    or store downstream can be handed it by mistake.

    Attributes:
        entity_uid: The instance's SOP Instance UID when it was read.
        read: Whether at least one frame was read through OCR.
        failure: Why the instance could not be read in full, or None.
        boxes: `(frame, y1, y2, x1, x2)` per region at or above the
            threshold, padded and clipped.
        pixels: `pixel_analysis._read_digest` of what the read saw, the
            zones zeroed, or None when nothing was loaded.
        unchanged: True when the pixels still match the digest the
            caller handed in, so nothing was read by OCR.
        counts: Under a narrowed target (#1121), `(kind, n)` pairs of
            how many regions were read as each named kind, and `("left",
            k)`; `()` under `any`. Counts only, never which word.
        left: The frame of each region left in place under a narrowed
            target.
        oversized: Under `detector: db`, boxes the box-size rule dropped
            (#1121); a count only.
    """
    entity_uid: Optional[str]
    read: bool
    failure: Optional[str]
    boxes: Tuple[Tuple[int, int, int, int, int], ...]
    pixels: Optional[str] = None
    unchanged: bool = False
    counts: Tuple[Tuple[str, int], ...] = ()
    left: Tuple[int, ...] = ()
    oversized: int = 0


def _read_of(reads, instances):
    """The `burned_in_text` reads, with the pool's reports mapped (#668).

    Each `_TaskNotDone` (a read that ended its worker alone, ran past the
    bound twice, or never ran) becomes an unread `_BurnedInTextRead` for
    the instance in its place, so the zip against the entries stays
    aligned and the existing "could not be read" path takes it. Any other
    exception value is the pool's own failure, which `yield_exceptions`
    hands back as the last value (an `OSError` at a spawn, for one): it is
    raised, never paired with the next instance, which would read its
    `.unchanged` as an `AttributeError` or end the zip early, leaving the
    instances after it unread and uncounted. `_burned_in_text_worker`
    catches its own errors, so no task's error is one of those.

    Args:
        reads (Iterable): What `run_parallel(..., ordered=True,
            yield_exceptions=True)` returned.
        instances (Iterable): The instance each read is for, in order.

    Yields:
        _BurnedInTextRead: One per instance.
    """
    instances = iter(instances)
    for outcome in reads:
        if isinstance(outcome, _TaskNotDone):
            instance = next(instances)
            yield _BurnedInTextRead(
                entity_uid=getattr(instance, "sop_instance_uid", None),
                read=False, failure=str(outcome), boxes=())
            continue
        if isinstance(outcome, BaseException):
            raise outcome
        next(instances, None)
        yield outcome


def _burned_in_text_worker(args):
    """OCR one instance for the `burned_in_text` pass, and return boxes.

    Any exception is caught and returned as the outcome's `failure`, so
    one instance cannot end the pass.

    Args:
        args (tuple): `(instance, zones, min_confidence, tesseract_cmd,
            expected, target, detector)`: the `Instance`, the zones its
            series' rules hold (zeroed on a copy before the read), the
            threshold, the caller's `tesseract_cmd` (see
            `_caller_tesseract_cmd`), the pixel digest of the instance's
            current record, or None, the policy's target (`"any"` or a
            list of kinds, #1121), and its detector (`tesseract` or
            `db`, #1121; under `db` with `target: any` no tesseract is asked
            anything).
            When the pixels still match `expected`, nothing is read by OCR
            and the outcome says `unchanged`.

    Returns:
        _BurnedInTextRead: The boxes, whether any frame was read, and why
        the instance could not be read in full.
    """
    # Module scope, so it pickles; its own name, so the dispatch finder
    # tells it from the scan's and discovery's workers. It is handed no
    # project secret and derives no UID: the redacted UID depends on the
    # boxes and is derived in the parent, under the secret, after this
    # returns (#1108).
    (instance, zones, min_confidence, tesseract_cmd, expected, target,
     detector) = args
    uid = instance.sop_instance_uid
    _adopt_tesseract_cmd(tesseract_cmd)
    # pylint: disable=protected-access
    # The record is current only for the pixels it read: an instance
    # whose pixels were replaced since is read again, whatever its record
    # says (owner ruling on the review of #1108). Taken here, in the
    # worker, so the load is spread over the pool as the read is.
    if expected is not None:
        now = pixel_analysis._pixels_digest(instance, zones)
        if now == expected:
            return _BurnedInTextRead(uid, False, None, (), now, True)
    # `_text_boxes` through the module, so a patch on `pixel_analysis`
    # reaches it; a boundary catch, for the reasons `_verify_worker` gives.
    # Its class only, never its message: an exception raised while the
    # kinds were read may quote the line it was reading (#1121).
    try:
        found = pixel_analysis._text_boxes(instance, min_confidence, zones,
                                           target, detector)
    except Exception as e:  # pylint: disable=broad-exception-caught
        return _BurnedInTextRead(
            uid, False, f"the read raised {type(e).__name__}", ())
    return _BurnedInTextRead(uid, found.read, found.failure,
                             tuple(tuple(box) for box in found.boxes),
                             found.pixels, False,
                             tuple(sorted((found.counts or {}).items())),
                             tuple(found.left_frames),
                             oversized=found.oversized)


def _refuse_a_sop_uid_that_is_not_text(patients, call: str, done: str) -> None:
    """Refuse a pass over any instance whose SOP Instance UID is not a `str`
    (#1038, owner ruling X10-Q5).

    `sop_instance_uid` is a plain slot, so a caller can assign a
    `PersonName`, `bytes`, an `int` or `None`. #721 refuses such an
    instance at the save, but a pass runs before any save: the scan keys
    findings by the value, and `anonymize()` or `redact()` moved the
    instance to a minted `str` UID and recorded the old value under
    `SOURCE_SOP_UID_ATTR`. A `PersonName` there made every later save
    raise #775's `TypeError` naming a key the caller never set; `bytes`
    and an `int` were stored silently and matched nothing, because every
    reader of that key compares it with a `str`. Refusing here, before
    anything is scanned or written, keeps the record `str` by
    construction, so neither writer of it needs a guard of its own.

    `isinstance`, not `type(...) is str`: pydicom's `UID` is a `str`
    subclass and is what a caller copying a dataset's value assigns.
    Counted by identity, every instance once, and never quoted: the value
    is the caller's, and may be a name.

    Args:
        patients: The store's patients, as the pass will walk them.
        call (str): The door, as the message names it (`"audit()"`).
        done (str): What nothing was, in the message (`"scanned"`).

    Raises:
        ValueError: With the count, when any instance holds one.
    """
    count = sum(1 for patient in patients for study in patient.studies
                for series in study.series for instance in series.instances
                if not isinstance(instance.sop_instance_uid, str))
    if count:
        raise ValueError(
            f"{call}: {count} instance(s) hold a SOP Instance UID that is not "
            "a str (None, or a value of another type), and a pass finds, "
            "replaces and records an instance by that text, so nothing was "
            f"{done}. Give each one a str (instance.sop_instance_uid = ...) "
            "or remove it from its series.")


def _require_burned_in_text_reader(policy, operation: str) -> None:
    """Refuse `operation` unless every reader the policy needs can run.

    Under `detector: tesseract`, tesseract (`_require_ocr`). Under
    `detector: db`, the text detector, which needs no tesseract under
    `target: any` (#1121, owner ruling Q-C6 (a)); under a narrowed target
    each detected region is read by tesseract too (owner ruling (b) of
    2026-10-15), so tesseract is required as well. Then the kinds'
    readers (`_require_target_readers`: the names model, when the target
    names `names`).

    Raises:
        OcrUnavailableError: Tesseract cannot run.
        TextDetectorUnavailableError: An `OcrUnavailableError`, when the
            detector cannot run (always on the free-threaded build).
        NlpUnavailableError: An `OcrUnavailableError`, when `names` is
            named and the names model cannot load.
    """
    # pylint: disable=protected-access
    if policy["detector"] == "db":
        text_detection._require_detector(operation)
        if policy["target"] != "any":
            pixel_analysis._require_ocr(operation)
    else:
        pixel_analysis._require_ocr(operation)
    # And the names model, when the target names `names` (#1121, owner
    # ruling Q-B11 (b)): here, not at load, so a policy stays portable
    # to a machine without it.
    pixel_analysis._require_target_readers(operation, policy)


def _reads_with_tesseract(policy) -> bool:
    """Whether tesseract reads anything under the policy: always under
    `detector: tesseract`; under `db` only with a narrowed target, which
    reads each detected region (#1121)."""
    return policy["detector"] == "tesseract" or policy["target"] != "any"


def _burned_in_text_reader(policy) -> dict:
    """What reads under the policy, as a record holds it: `{"tesseract":
    version}`; under `detector: db` `{"detector": "db", "model":
    sha256[:16], "opencv": version}`, with `"tesseract"` beside them under
    a narrowed target, which reads each region with it (#1121).

    Asked in the parent after `_require_burned_in_text_reader`. Never in
    the policy hash: only `redact()` compares it, so a plain `export()`
    trusts a current record whatever is installed.
    """
    reader = {}
    if policy["detector"] == "db":
        reader = {"detector": "db", **text_detection.detector_identity()}
    if _reads_with_tesseract(policy):
        reader["tesseract"] = str(
            pixel_analysis.pytesseract.get_tesseract_version())
    return reader


def _read_by(reader: dict) -> str:
    """The pass row's words for what read: `OCR by tesseract V`, or
    `detection by PP-OCRv3 (sha256 03f550c6...) on OpenCV V`, with
    `, regions read by tesseract V` under a narrowed target."""
    if reader.get("detector") == "db":
        crops = (f", regions read by tesseract {reader['tesseract']}"
                 if "tesseract" in reader else "")
        return (f"detection by PP-OCRv3 (sha256 {reader['model']}) on OpenCV "
                f"{reader['opencv']}{crops}")
    return f"OCR by tesseract {reader['tesseract']}"


def _read_by_this_build(record, reader: dict) -> bool:
    """Whether a record was read by the reader that would read now: under
    `detector: db`, the same model and OpenCV (#1121). Tesseract's
    version has never decided this, and does not now."""
    if reader.get("detector") != "db":
        return True
    return all(record.get(key) == reader[key]
               for key in ("detector", "model", "opencv"))


@contextlib.contextmanager
def _one_tesseract_thread():
    """Hold `OMP_THREAD_LIMIT=1` for the processes this pass starts.

    Tesseract may run OpenMP threads, and several tesseract processes at
    once, each with its own threads, is where a box could move between
    runs. pytesseract hands its subprocess the process environment, so
    the environment is the one lever: set only when the caller has not
    set it, and put back as found on every exit (#1108). Process workers
    started inside the `with` inherit it.
    """
    if "OMP_THREAD_LIMIT" in os.environ:
        yield
        return
    os.environ["OMP_THREAD_LIMIT"] = "1"
    try:
        yield
    finally:
        os.environ.pop("OMP_THREAD_LIMIT", None)


def _holds_pixels(instance) -> bool:
    """Whether the instance holds pixels: the half of
    `_in_burned_in_text_scope` that every scope asks.

    A resident frame or a pixel loader: every image `ingest()` stores has
    a sidecar loader, and an SR, RT object or waveform has none. Asked
    without loading anything, so the export can ask it of every instance.
    Not seen: a hand-built `Instance(file_path=...)` that was never
    ingested or loaded, which this reads as holding no pixels.

    Args:
        instance (Instance): The instance.

    Returns:
        bool: True when the instance holds pixels.
    """
    # pylint: disable=protected-access
    return instance.pixel_array is not None or instance._pixel_loader is not None


def _scope_named(policy) -> str:
    """The policy's scope as rows and section 5 name it: `flagged`, `all`,
    or `modalities [CR, DX]`. Modality values are not PHI."""
    if policy["scope"] == "modalities":
        return f"modalities [{', '.join(policy['modalities'])}]"
    return policy["scope"]


def _target_kinds(target) -> List[str]:
    """A narrowed target's kinds in the order rows name them (names,
    dates, ids), whatever order the normalised policy holds them in."""
    return [kind for kind in config_manager.BURNED_IN_TEXT_KINDS
            if kind in target]


def _target_named(target) -> str:
    """The policy's target as rows and section 5 name it: `any`, or
    `[names, dates]` (#1121)."""
    if target == "any":
        return "any"
    return f"[{', '.join(_target_kinds(target))}]"


def _kinds_read(target, counts, detector: str = "tesseract") -> str:
    """What a narrowed target read, as rows and section 5 say it: `N
    region(s) read as names, D as dates, K left in place`, and under
    `detector: db` `, U unreadable redacted`; "" under `any`. A region
    read as two kinds is counted under each. Counts only."""
    if target == "any":
        return ""
    parts = [f"{counts.get(kind, 0)} as {kind}" for kind in _target_kinds(target)]
    parts[0] = parts[0].replace(" as ", " region(s) read as ", 1)
    said = ", ".join(parts) + f", {counts.get('left', 0)} left in place"
    if detector == "db":
        # Under `detector: db` only (#1121): regions whose reading could
        # not be classified, redacted (Q-B10 (a)).
        said += f", {counts.get('unread', 0)} unreadable redacted"
    return said


def _says_burned_in_yes(value) -> bool:
    """Whether a Burned In Annotation value says `YES`: a `str` stripped and
    upper-cased, then compared with `YES`, or a list, tuple or `MultiValue` any
    `str` value of which does. Not seen: a value held as `bytes`, which
    reads as not YES.

    Not the rule the library's other readers of the flag use, and not
    meant to be one with them. `scan_burned_in_annotations` (services)
    and the scaffold's per-machine warning (`_burned_in_warning`, read by
    `create_config()`'s machine rules) both test a substring,
    `"YES" in value.upper()`, so `YESNO` is YES to them and not here. The
    report's `COMPLIANCE_CHECK` row comes from a SQL `LIKE` on the stored
    JSON (`"0028,0301": "YES"`), case-insensitive for ASCII and blind to
    padding and to a multi-valued value. Equality is used here because
    this answer chooses what OCR reads; a `NO` must not read as `YES`.
    """
    values = value if isinstance(value, (list, tuple, MultiValue)) else [value]
    return any(isinstance(v, str) and v.strip().upper() == "YES" for v in values)


def _in_burned_in_text_scope(instance, modality, policy) -> bool:
    """Whether the `burned_in_text` policy reads and gates this instance
    (#1121): the one answer the `redact()` pass, the plain-export gate
    and `export(check_burned_in=True)`'s read all ask, so the three
    cannot disagree.

    The instance must hold pixels (`_holds_pixels`). Then, by `scope`:

    - `all`: every such instance (rc19's reading).
    - `flagged`: one whose Burned In Annotation `(0028,0301)` says `YES`
      (`_says_burned_in_yes`); **or** that carries this store's redaction
      attestation; **or** whose `burned_in_text` record, under any policy,
      holds a box (owner ruling Q-A1 (a)).
    - `modalities`: what `flagged` reads, and every instance of a series
      one of whose Modality values, stripped and upper-cased, is in
      `policy["modalities"]`. The list is refused in lower case at load;
      the source's value is upper-cased here, so a source writing `cr`
      falls in `[CR]` rather than silently leaving the scope.

    **Why the two extra** `flagged` **arms.** A zone redaction writes `(0028,
    0301) NO` beside the attestation, in the same `redact()` that runs the
    pass. Under `action: withhold` the pass reads a `YES` image and records
    text the zone missed; the zone then writes `NO`. Read by the flag
    alone, the next `export()` would find the image out of scope, not gate
    it, and write the text `withhold` promised to keep out. The same holds
    for an image a zone redacted before the policy was loaded, whose source
    `YES` can no longer be read. The attestation closes both; the record
    arm keeps text once found gated whatever rewrites the flag later. A
    record with no box does not keep an image in scope: a text-free image
    read under `all` would otherwise be read under a narrower scope forever.

    Args:
        instance (Instance): The instance.
        modality (Optional[str]): Its series' Modality as held: one value,
            or several backslash-joined (#985); None or empty is in no
            list. A string rather than the series, so the export's read
            can ask it of an `ExportContext`, which carries the source's
            Modality and must not carry a `Series` to its worker.
        policy (dict): The normalised policy.

    Returns:
        bool: True when the policy reads and gates the instance.
    """
    if not _holds_pixels(instance):
        return False
    scope = policy["scope"]
    if scope == "all":
        return True
    if (_says_burned_in_yes(instance.attributes.get("0028,0301"))
            or REDACTION_HASH_ATTR in instance.attributes
            or (burned_in_text_record(instance) or {}).get("boxes")):
        return True
    if scope != "modalities" or not isinstance(modality, str):
        return False
    listed = set(policy["modalities"])
    return any(part.strip().upper() in listed for part in modality.split("\\"))


def _warn_unread_instances(operation, failures, attempted, where):
    """Log one WARNING counting the instances an OCR pass could not read.

    Silent when nothing failed.

    Args:
        operation (str): The call's name, for the message.
        failures (list): `(entity_uid, reason)` per unread instance; the
            first is quoted.
        attempted (int): How many instances the pass tried to read.
        where (str): Where the caller can find the full list.
    """
    # The warning is what reaches a caller who reads neither the report's
    # `failures` nor the log file: the `isocenter` logger's console
    # handler prints WARNING and above.
    if not failures:
        return
    uid, reason = failures[0]
    get_logger().warning(
        f"{operation}: {len(failures)} of {attempted} instance(s) could not "
        f"be read in full, so their text was not (or not all) scanned; see "
        f"{where}. First: {uid}: {reason}")


def _holds_nothing(value) -> bool:
    """Whether an element value is no content: None, `b''` or `''`.

    What #946's row reads as "no document". Exact emptiness only: a
    `bytes` dummy (`basic@2026c` writes two zero bytes) is a value.

    Args:
        value: The value the graph holds, or None when it holds none.

    Returns:
        bool: True for None and for an empty `bytes` or `str`.
    """
    return value is None or (isinstance(value, (bytes, str))
                             and len(value) == 0)


def _audit_unread_instances(store_backend, operation, failures):
    """Write one `WARNING` audit row per instance an OCR pass could not read.

    Each row costs the run its PASS. Call it before the warning and before any
    raise, so a caller who catches `PixelScanError` has an audit log that
    already holds every row.

    Args:
        store_backend (SqliteStore): The store whose audit log receives the
            rows.
        operation (str): The call's name, for the row text.
        failures (list): `(entity_uid, reason)` per unread instance.
    """
    # The mirror of `DicomExporter._report_export_failures`: a failure the
    # caller is told about must reach the audit log too, or the compliance
    # report would grade `PASS` a run whose verification never looked at
    # some of its pixels. `WARNING` rather than export's `ERROR`: a pass
    # that read some instances returns a result, and nothing was written
    # wrong. The two grade alike, and both are in the frozen audit
    # vocabulary, so this adds no word.
    #
    # The UID is in `details` as well as `entity_uid` because the report
    # renders `(timestamp, action_type, details)` and nothing else.
    # Flattened and pipe-escaped for the markdown table row it goes into.
    for uid, reason in failures:
        detail = (f"{operation} could not read {uid} in full, so its "
                  f"burned-in text was not (or not all) checked: {reason}")
        detail = " ".join(detail.split()).replace("|", "\\|")
        store_backend.log_audit(action_type="WARNING",
                                entity_uid=uid or "UNKNOWN", details=detail)


def _audit_withheld_instances(store_backend, folder, withheld,
                              label="DICOM"):
    """Write one `WARNING` audit row per instance the pre-export scan withheld.

    Each row names the instance and the level of the hierarchy that carried the
    identifier (patient, study or instance), never the value, and costs the run
    its PASS.

    Args:
        store_backend (SqliteStore): The store whose audit log receives the
            rows.
        folder (str): The export's folder, for the row text.
        withheld (list): `(sop_instance_uid, level)` per withheld instance.
        label (str): The format's word the row begins with.
    """
    # Without these rows `export(check_burned_in=True)` would simply plan
    # fewer entries, and a never-anonymized cohort could export to an empty
    # folder under a PASS grade. `WARNING`, because nothing was written
    # wrong, and a word `get_audit_errors()` already selects, so the rows
    # grade with no new grade rule.
    #
    # The level, never the value: the value is PHI, and the Patient ID is
    # the cohort's key; neither belongs in a trail that renders into a
    # report a recipient reads. The UID is in `details` as well as
    # `entity_uid` because section 4 renders details and nothing else.
    #
    # `log_audit`, one call per row, and the action word spelled at the
    # call: the frozen-vocabulary pin reads the keyword at the site, and a
    # batch write swallows contention into a log line (see
    # `DicomExporter._report_export_losses`).
    if store_backend is None:
        return
    for uid, level in withheld:
        detail = (f"{label} export to {folder} withheld instance {uid}: its "
                  f"{level} still carries an identifier the pre-export scan "
                  f"raised (check_burned_in=True).")
        detail = " ".join(detail.split()).replace("|", "\\|")
        store_backend.log_audit(action_type="WARNING",
                                entity_uid=uid or "UNKNOWN", details=detail)


def _burned_in_text_verdict(instance, policy, policy_hash, zones, folder,
                            label="DICOM"):
    """What the `burned_in_text` policy says about exporting one instance
    that holds pixels (#1108), from its record and the pixels it holds.

    Never runs OCR and never writes anything: export does not mutate the
    graph, and `redact()` is where text is read. It does load the frame
    once, to take the digest the record must name, and releases it again
    (`pixel_analysis._pixels_digest`), holding no lock while it does.

    Args:
        instance (Instance): The instance.
        policy (dict): The normalised policy.
        policy_hash (str): What a current record carries for its series.
        zones (list): The zones the export applies to its series, which
            the digest is taken after, as the read took it.
        folder (str): The export's folder, for the row text.
        label (str): The format's name in the row text: `DICOM`, or a
            plugin's registered name (#783).

    Returns:
        Optional[tuple]: None to write it with no row; otherwise
        `(withhold, detail)`, the row text for a `WARNING`.
    """
    record = burned_in_text_record(instance)
    uid = instance.sop_instance_uid
    action = policy["action"]
    # The record speaks for the pixels its read saw and no others: pixels
    # set after the read (`set_pixel_data()`, a redaction since, another
    # tool's write) are pixels no read saw. A digest is checked last and
    # only for a record that is otherwise current, so a stale record costs
    # no load.
    if (record is None or record.get("policy") != policy_hash
            or record.get("pixels") is None
            or pixel_analysis._pixels_digest(instance, zones) != record["pixels"]):  # pylint: disable=protected-access
        # Fail closed for the two actions that promise something about
        # pixels; `report` promises rows, and this is its row. "did not
        # withhold", not "wrote": the row is written before the worker
        # writes the file, and a write can still fail (review O10).
        hold = action != "report"
        verb = "withheld" if hold else "did not withhold"
        return hold, (f"{label} export to {folder} {verb} instance {uid}: its "
                      f"pixels were not checked for burned-in text under this "
                      f"configuration's burned_in_text policy; run redact().")
    boxes = record.get("boxes") or []
    if not boxes:
        return None
    found = (f"burned_in_text found {len(boxes)} text region(s) on frame(s) "
             f"{_frames_named(boxes)}")
    if action == "withhold":
        return True, (f"{label} export to {folder} withheld instance {uid}: "
                      f"{found} (action: withhold).")
    blanked = (record.get("redaction") is not None
               and record.get("redaction") == instance.attributes.get(
                   "_ISOCENTER_REDACTION_HASH"))
    if blanked:
        return None
    if action == "report":
        # A row per export that writes the text: the pass's row says what
        # was found, this one says a recipient holds it.
        return False, (f"{label} export to {folder} did not withhold instance {uid}: "
                       f"{found}, not redacted (action: report).")
    # `redact`, found and not blanked: the redaction carrying these boxes
    # did not land, another has replaced it since, or the boxes were read
    # under another action and `redact()` has not run since.
    return True, (f"{label} export to {folder} withheld instance {uid}: "
                  f"{found} that no redaction has blanked; run redact().")


RESOURCES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "resources")

# The fixed columns of `get_cohort_report`, in order. Named here rather
# than left implicit in the row dict so that an empty cohort still
# produces a frame with a schema -- see the comment at the return.
# `expand_metadata` adds to these; it does not replace them.
COHORT_REPORT_COLUMNS = [
    "PatientID",
    "PatientName",
    "StudyInstanceUID",
    "StudyDate",
    "SeriesInstanceUID",
    "Modality",
    "SOPInstanceUID",
    "Manufacturer",
    "Model",
    "DeviceSerial",
]

# The header above every scaffold; `<CONFIG_VERSION>` is filled at render (#782).
_CONFIG_HEADER = """# Isocenter Privacy Configuration (v<CONFIG_VERSION>)
# ==========================================
#
#
# privacy_profile: "basic@2026c"
#   - The DICOM PS3.15 Annex E Basic Profile, Table E.1-1 of edition 2026c.
#   - The name is pinned to its edition: "basic" means "basic@2026c" in
#     every 1.x, and a later edition arrives as a new name.
#   - Omit the line to apply the floor policy beneath your phi_tags.
#   - Set to "none" for manual control: phi_tags is the whole policy.
#
# phi_tags:
#   - Define custom overrides here.
#   - Actions: KEEP, REMOVE, EMPTY, REPLACE, JITTER (SHIFT)
#
# date_jitter:
#   - Range of days to shift dates by (negative = into past).
#
# remove_private_tags:
#   - If true, removes all odd-group tags except Isocenter Metadata.
#
#
"""


def _profile_source(pinned: str) -> str:
    """Where a built-in profile's rules come from, for the report.

    Args:
        pinned (str): A pinned profile name, such as `basic@2026c`.

    Returns:
        str: The table, and the edition from the part of the name after `@`.
    """
    return f"(PS3.15 Annex E Table E.1-1, edition {pinned.partition('@')[2]})"


def _load_redaction_knowledge_base() -> List[Dict[str, Any]]:
    """Machine redaction rules shipped with the package, keyed by serial.

    Returns:
        List[Dict[str, Any]]: One rule per machine.
    """
    # Before the `try`, and that placement is load-bearing: the handler
    # below catches `OSError`, and `FileNotFoundError` is one -- a
    # refusal that drifted inside would be caught and turned into a
    # silent `return []`. `require_package_resource` raises `RuntimeError`
    # partly so that cannot happen even if it does drift.
    path = require_package_resource(
        RESOURCES_DIR, "redaction_rules.json",
        "scanned every frame with no machine redaction rules")
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f).get("machines", [])
    except (OSError, json.JSONDecodeError) as exc:
        get_logger().warning(
            "Could not read the redaction knowledge base at %s: %s", path, describe_exception(exc))
        return []


def _load_ctp_rules() -> List[Dict[str, Any]]:
    """CTP-derived rules, matched by manufacturer and model rather than serial.

    YAML is preferred when present; the shipped copy is JSON.

    Returns:
        List[Dict[str, Any]]: The rules.
    """
    # The YAML keeps its `os.path.exists`, deliberately: `ctp_rules.yaml`
    # is *not* shipped, so its absence is the ordinary case and routing it
    # through the helper would make every correct installation a broken
    # one. Only the JSON fallback -- which `setup.py` does package and
    # `publish.yml` does gate on -- is required.
    yaml_path = os.path.join(RESOURCES_DIR, "ctp_rules.yaml")
    path = yaml_path if os.path.exists(yaml_path) else require_package_resource(
        RESOURCES_DIR, "ctp_rules.json",
        "matched no CTP de-identification rules")
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) if path.endswith('.yaml') else json.load(f)
        return (data or {}).get("rules", [])
    except (OSError, ValueError, yaml.YAMLError) as exc:
        get_logger().warning("Failed to load CTP rules: %s", describe_exception(exc))
        return []


def _match_machine_rule(equipment, kb_machines, ctp_rules):
    """The first knowledge-base entry describing this machine, or None.

    An exact serial number beats a manufacturer/model match from CTP, which in
    turn beats a model-only match.

    Args:
        equipment (Equipment): The machine.
        kb_machines (List[Dict[str, Any]]): The shipped knowledge base.
        ctp_rules (List[Dict[str, Any]]): The CTP-derived rules.

    Returns:
        Optional[Dict[str, Any]]: A copy of the matching rule, carrying the
        machine's serial and a comment naming its source.
    """
    # A serial identifies one scanner; a model match is an educated guess
    # about a family of them, so the order must not change.
    for rule in kb_machines:
        if rule.get("serial_number") == equipment.device_serial_number:
            return rule

    matched = _match_ctp_rule(equipment, ctp_rules)
    if matched:
        return matched

    return _match_kb_by_model(equipment, kb_machines)


def _match_ctp_rule(equipment, ctp_rules):
    """CTP's containment match on manufacturer and model.

    Args:
        equipment (Equipment): The machine.
        ctp_rules (List[Dict[str, Any]]): The CTP-derived rules.

    Returns:
        Optional[Dict[str, Any]]: A copy of the first rule whose manufacturer
        and model are contained in the machine's, or None.
    """
    eq_man = (equipment.manufacturer or "").lower()
    eq_mod = (equipment.model_name or "").lower()

    for rule in ctp_rules:
        r_man = rule.get("manufacturer", "").lower()
        r_mod = rule.get("model_name", "").lower()
        if not (r_man and r_mod):
            continue
        if r_man in eq_man and r_mod in eq_mod:
            matched = rule.copy()
            matched["serial_number"] = equipment.device_serial_number
            condition = matched.pop("_ctp_condition", None)
            if condition:
                matched["comment"] = f"Auto-matched from CTP. Condition: {condition}"
            else:
                matched["comment"] = (
                    f"Auto-matched from CTP Knowledge Base "
                    f"({rule.get('manufacturer')} {rule.get('model_name')})")
            return matched
    return None


def _match_kb_by_model(equipment, kb_machines):
    """Model-name match against the internal knowledge base, ignoring serial.

    Args:
        equipment (Equipment): The machine.
        kb_machines (List[Dict[str, Any]]): The shipped knowledge base.

    Returns:
        Optional[Dict[str, Any]]: A copy of the first rule for the machine's
        model (and manufacturer, when the rule names one), or None.
    """
    for rule in kb_machines:
        if rule.get("model_name") != equipment.model_name:
            continue
        manufacturer = rule.get("manufacturer")
        if manufacturer and manufacturer != equipment.manufacturer:
            continue
        matched = rule.copy()
        matched["serial_number"] = equipment.device_serial_number
        matched["comment"] = (
            f"Auto-matched from Model Knowledge Base ({equipment.model_name})")
        return matched
    return None


def _render_config_yaml(data: Dict[str, Any]) -> str:
    """Render the config dict as the commented YAML users edit.

    Each machine's `comment:` becomes a `#` line, flattened to one line.

    Args:
        data (Dict[str, Any]): The configuration to render.

    Returns:
        str: The YAML text.
    """
    # PyYAML cannot emit comments, so `comment:` keys are dumped as data
    # and rewritten into `#` lines afterwards. That is why comments are
    # flattened to one line first: a multi-line value would produce YAML
    # that this pass turns into a broken comment block.
    for machine in data.get("machines", []):
        comment = machine.get("comment")
        if isinstance(comment, str):
            machine["comment"] = re.sub(
                r'\s+', ' ', comment.replace("\n", " ").replace("\r", "")).strip()

        zones = machine.get("redaction_zones")
        if isinstance(zones, list):
            machine["redaction_zones"] = FlowList(
                FlowList(z) if isinstance(z, list) else z for z in zones)

    yaml_content = yaml.dump(
        data, sort_keys=False, default_flow_style=False, width=float("inf"))

    rendered = []
    for line in yaml_content.splitlines():
        match = re.search(r'^(\s*)comment:\s*(.*)$', line)
        if match:
            indent, content = match.group(1), match.group(2).strip()
            if content.startswith("'") and content.endswith("'"):
                content = content[1:-1].replace("''", "'")
            elif content.startswith('"') and content.endswith('"'):
                content = content[1:-1].replace('\\"', '"')
            rendered.append(f"{indent}# {content}")
            continue

        # A blank line before each machine keeps the list readable.
        if (line.strip().startswith("- ") and rendered
                and rendered[-1].strip() != ""):
            rendered.append("")
        rendered.append(line)

    # The constant, read now: a literal here went stale on a bump (#782).
    header = _CONFIG_HEADER.replace("<CONFIG_VERSION>", config_manager.CONFIG_VERSION)
    return header + "\n" + "\n".join(rendered) + "\n"


class _ExportOptions(NamedTuple):
    """Everything the export plan needs beyond the store itself."""
    folder: str
    identifying_uids: Optional[Set[str]]
    allowed_uids: Optional[Set[str]]
    use_compression: bool
    verify_readback: bool = False
    #: `check_burned_in=True` under a `burned_in_text` policy: the plan
    #: leaves the record gate out, because a fresh read of every planned
    #: instance decides it instead (#1108, Q6).
    read_burned_in_text: bool = False
    #: The format's name in the rows the plan writes: `DICOM`, or a
    #: plugin's registered name (#783).
    label: str = "DICOM"


#: What `_why_excluded` answers for an instance the subset did not select.
#: Every other non-None answer is a hierarchy level the pre-export scan
#: withheld the instance for; the plan builder tells the two apart by
#: this constant, so the branch that records a withheld instance cannot
#: drift from the one that returns it.
OUTSIDE_THE_SUBSET = "outside the subset"

#: The level words `_why_excluded` answers, in `_uid_path` order. The
#: inspector raises findings on patients, studies and instances only, so
#: "series" is not expected in practice; it is matched anyway, because a
#: filter that skipped a level would fail open for it.
_UID_PATH_LEVELS = ("patient", "study", "series", "instance")


def _why_excluded(options, patient, study, series, instance) -> Optional[str]:
    """Why an instance is filtered out of the export, or None if it is not.

    Two independent filters, both matching at every level of the hierarchy: a
    subset includes only what the caller selected, and the safety scan
    withholds anything still carrying an identifier. `None` means a filter is
    not in use; an empty set means it is in use and matched nothing. An
    instance the caller did not select is never reported as withheld.

    Args:
        options (_ExportOptions): The filters: `allowed_uids` (the subset) and
            `identifying_uids` (the scan's UIDs).
        patient (Patient): The instance's patient.
        study (Study): The instance's study.
        series (Series): The instance's series.
        instance (Instance): The instance.

    Returns:
        Optional[str]: `OUTSIDE_THE_SUBSET` for an instance the subset did not
        select (no log); the level (`"patient"`, `"study"`, `"series"` or
        `"instance"`, the first of `_uid_path`'s UIDs the scan raised a
        finding on) for one the scan withheld (logged); None otherwise.
    """
    uids = _uid_path(patient, study, series, instance)

    # The subset is tested first, and the order is load-bearing: an
    # instance the caller did not select was never asked for. Tested the
    # other way round, it would be logged as "still carries identifiers"
    # and written as a withheld-instance audit row, grading a run on an
    # instance outside the export entirely.
    if options.allowed_uids is not None and not any(
            uid in options.allowed_uids for uid in uids):
        return OUTSIDE_THE_SUBSET

    if options.identifying_uids is not None:
        for uid, level in zip(uids, _UID_PATH_LEVELS):
            if uid in options.identifying_uids:
                get_logger().warning(
                    "Skipping %s: it or one of its parents still carries "
                    "identifiers.", instance.sop_instance_uid)
                return level

    return None


@dataclasses.dataclass
class _ExportRun:
    """One export's plan, as its format built it (#783).

    `tasks` is the format's own unit of work: an `ExportContext` per
    instance for `dicom`, a `(patient, study, series, instance)` per
    instance walked for `wfdb`. `withheld` and `gated` are as
    `_build_export_plan` returns them.
    """
    tasks: list
    patient_count: int = 0
    withheld: list = dataclasses.field(default_factory=list)
    gated: list = dataclasses.field(default_factory=list)
    #: `(sop_instance_uid, why)` per instance withheld because `redact()`
    #: could not redact it and a configured zone covers it (#668).
    not_redacted: list = dataclasses.field(default_factory=list)
    #: The plan's walk, for `ExportSummary.withheld` (#572): `("held",
    #: uid)` for an instance a plan gate withheld and `("task", context)`
    #: for one planned, in store order. The gates' own lists are each in
    #: that order but not with each other, and the read gate of
    #: `check_burned_in=True` runs after the plan; this is what puts them
    #: back in one order.
    walk: list = dataclasses.field(default_factory=list)
    #: `id()` of each planned context the read gate withheld.
    read_held: set = dataclasses.field(default_factory=set)

    def withheld_uids(self):
        """The SOP Instance UID of every instance this run withheld, in
        plan order (#572)."""
        return [entry if kind == "held" else entry.instance.sop_instance_uid
                for kind, entry in self.walk
                if kind == "held" or id(entry) in self.read_held]


@dataclasses.dataclass
class _FormatResult:
    """What a format's write returned to `Session._export_pipeline` (#783).

    `value` is what `export()` returns. `ran` says the write was attempted
    (a DICOM batch ran; a WFDB walk had instances to walk). `failures` is
    `(uid, detail)` per instance that failed, for a format whose `value`
    does not carry them.
    """
    value: Any
    ran: bool = False
    failures: list = dataclasses.field(default_factory=list)


class _DicomFormat:
    """The `dicom` format's own part of an export (#783): the plan the
    session builds, the batch, and the words of its rows.

    Private, and not a plugin interface: `Session._export_pipeline` holds
    every gate the formats share.
    """
    label = "DICOM"
    #: The format writes pixels, so the `burned_in_text` policy applies.
    writes_pixels = True
    #: `_release_memory` after the save, before the walk loads pixels.
    releases_memory = True
    #: Each planned context names the file its instance goes to, so the
    #: collision report and the disclosure read the plan.
    files_by_plan = True

    @staticmethod
    def announce(folder):
        get_logger().info("Exporting session to: %s", folder)
        print("Preparing export plan...")
        print("Saving pending changes to free memory...")

    @staticmethod
    def delivered(result):
        """The UIDs the recoverable-identity disclosure counts as
        delivered before it looks at the folder: those written."""
        return result.value.written_uids

    @staticmethod
    def plan(session, options, target_ids):
        walk = []
        tasks, patient_count, withheld, gated, not_redacted = \
            session._build_export_plan(options, target_ids, walk=walk)
        return _ExportRun(tasks, patient_count, withheld, gated,
                          not_redacted, walk=walk)

    @staticmethod
    def attempted(session, run):
        # The plan holds instances; the notice reads their patient and
        # study too.
        if not run.tasks:
            return []
        planned = {id(task.instance) for task in run.tasks}
        return [(patient, study, instance)
                for patient in session.store.patients
                for study in patient.studies
                for series in study.series
                for instance in series.instances
                if id(instance) in planned]

    @staticmethod
    def write(session, folder, run, show_progress, format_options,
              held_by_policy):
        if not run.tasks and (run.withheld or held_by_policy
                              or run.not_redacted):
            requested = (len(run.withheld) + held_by_policy
                         + len(run.not_redacted))
            by = [name for name, count in (
                ("the pre-export scan", len(run.withheld)),
                ("the burned_in_text policy", held_by_policy),
                ("the redact() skip", len(run.not_redacted))) if count]
            get_logger().warning(
                "No instances exported: all %d were withheld by %s.",
                requested, " and ".join(by))
            # Returned, not `ExportError`: nothing was attempted and
            # nothing failed. The rows grade the run and the counters say
            # none of it was written; the summary names what was held
            # back (#572).
            return _FormatResult(ExportSummary(withheld=run.withheld_uids()))
        if not run.tasks:
            get_logger().warning("No instances found to export.")
            # Zero of zero, and deliberately not an `ExportError`: a
            # plan that matched nothing is not an export that failed,
            # and the `EXPORT` row says so. The caller still gets a
            # summary rather than `None`, so `.written` and `.failures`
            # are askable on every return path.
            return _FormatResult(ExportSummary())
        print(f"Exporting {len(run.tasks)} images from "
              f"{run.patient_count} patients...")
        summary = session._run_export_batch(run.tasks, show_progress,
                                            session.store_backend)
        summary.withheld = run.withheld_uids()
        return _FormatResult(summary, ran=True)

    @staticmethod
    def counters(run, result, held_by_policy):
        if result.ran:
            # Withheld instances were requested and not written, so they
            # are in the denominator: the count answers for the cohort,
            # not for the plan.
            return (result.value.written,
                    len(run.tasks) + len(run.withheld) + held_by_policy
                    + len(run.not_redacted))
        if run.withheld or held_by_policy or run.not_redacted:
            # Counted, unlike a true empty plan: the caller asked for
            # these instances and none was written, which is exactly what
            # "0 of K requested" says.
            return (0, len(run.withheld) + held_by_policy
                    + len(run.not_redacted))
        return None

    @staticmethod
    def export_row(folder, run, result, held_by_policy):
        withheld = run.withheld
        skipped = len(run.not_redacted)
        if not result.ran and (withheld or held_by_policy or skipped):
            requested = len(withheld) + held_by_policy + skipped
            if not held_by_policy and not skipped:
                # Byte for byte what it was before #1108.
                return (f"DICOM export to {folder}: wrote 0 of "
                        f"{len(withheld)} requested instances; all "
                        f"{len(withheld)} were withheld by the pre-export "
                        f"scan (check_burned_in=True).")
            by = ([f"{len(withheld)} by the pre-export scan "
                   f"(check_burned_in=True)"] if withheld else [])
            if held_by_policy:
                by.append(f"{held_by_policy} by the burned_in_text policy")
            if skipped:
                by.append(f"{skipped} because redact() could not redact "
                          f"them")
            return (f"DICOM export to {folder}: wrote 0 of {requested} "
                    f"requested instances; all {requested} were "
                    f"withheld, {' and '.join(by)}.")
        if not result.ran:
            # Still an export run, so it still writes its row: a subset
            # that matched nothing is a fact about this run the audit
            # trail has to carry, and the report's export boundary keys
            # on the row's existence, not on files.
            return (f"DICOM export to {folder}: wrote 0 of 0 planned "
                    f"instances; nothing matched the export plan.")
        # The withheld clause is appended only when something was
        # withheld, so a run that withheld nothing writes the row
        # without it, byte for byte.
        withheld_clause = (f"; {len(withheld)} more withheld by the "
                           f"pre-export scan (check_burned_in=True)"
                           if withheld else "")
        # The same for the `burned_in_text` gate (#1108): its own clause,
        # so neither count is said in the other's words.
        if held_by_policy:
            withheld_clause += (f"; {held_by_policy} more withheld by the "
                                f"burned_in_text policy")
        # And `redact()`'s skips (#668), in words of their own.
        if skipped:
            withheld_clause += (f"; {skipped} more withheld because "
                                f"redact() could not redact them")
        return (f"DICOM export to {folder}: wrote {result.value.written} "
                f"of {len(run.tasks)} planned instances from "
                f"{run.patient_count} patients{withheld_clause}.")

    @staticmethod
    def finish(result):
        if result.ran:
            print("Done.")

    @staticmethod
    def error(folder, run, result):
        # `written == 0 **and** failures`, never `written == 0` alone: an
        # empty plan reaching here would otherwise raise, and zero of
        # zero is not a failure. A *partial* export does not raise
        # either -- two files out of three is a real result, and raising
        # would discard the summary naming which two.
        summary = result.value
        if result.ran and summary.written == 0 and summary.failures:
            return ExportError(summary.failures, len(run.tasks), folder)
        return None


class _WfdbFormat:
    """The `wfdb` format's own part of an export (#783): the walk over the
    selected patients, the records, and the words of its `EXPORT` row.

    The records are written by `WfdbExporter._write_records`, in this
    process and in walk order; `Session._export_pipeline` holds every gate
    the formats share.
    """
    label = "WFDB"
    writes_pixels = False
    releases_memory = False
    #: A record's name is decided as it is written
    #: (`WfdbExporter._unique_record_name`), so no plan names a file.
    files_by_plan = False

    @staticmethod
    def announce(folder):
        pass

    @staticmethod
    def plan(session, options, target_ids):
        # Every instance of every selected patient, in walk order, as the
        # walk always took them: one that holds no waveform is written
        # nowhere and files nothing (`_write_instance`'s first arm). The
        # subset and the pre-export scan (#783, Q10/Q11) filter the
        # waveform instances through `_why_excluded`, the one reading the
        # `dicom` plan uses; only a waveform instance is withheld, with a
        # row, because no other is ever written.
        from .exporters.wfdb import WAVEFORM_SEQUENCE_TAG
        walk, withheld = [], []
        for patient in session.store.patients:
            if patient.patient_id not in target_ids:
                continue
            for study in patient.studies:
                for series in study.series:
                    for instance in series.instances:
                        if getattr(instance.sequences.get(
                                WAVEFORM_SEQUENCE_TAG), "items", None):
                            why = _why_excluded(options, patient, study,
                                                series, instance)
                            if why not in (None, OUTSIDE_THE_SUBSET):
                                withheld.append(
                                    (instance.sop_instance_uid, why))
                            if why is not None:
                                continue
                        walk.append((patient, study, series, instance))
        return _ExportRun(walk, withheld=withheld)

    @staticmethod
    def attempted(session, run):
        from .exporters.wfdb import WAVEFORM_SEQUENCE_TAG
        return [(patient, study, instance)
                for patient, study, _series, instance in run.tasks
                if getattr(instance.sequences.get(WAVEFORM_SEQUENCE_TAG),
                           "items", None)]

    @staticmethod
    def write(session, folder, run, show_progress, format_options,
              held_by_policy):
        from .exporters.wfdb import WfdbExporter
        written, failures = WfdbExporter()._write_records(
            folder, run.tasks,
            bool(format_options.get("include_annotation_text", False)),
            session.store_backend)
        return _FormatResult(written, ran=bool(run.tasks), failures=failures)

    @staticmethod
    def counters(run, result, held_by_policy):
        # Records written of the waveform instances asked for (#783, Q12),
        # the withheld ones included, as `dicom` counts them. A waveform
        # with no samples was asked for and is not written. None, as for
        # an empty DICOM plan, when nothing was asked for.
        asked = len(_WfdbFormat.attempted(None, run)) + len(run.withheld)
        if not asked:
            return None
        return (len(result.value), asked)

    @staticmethod
    def export_row(folder, run, result, held_by_policy):
        # It names the failure count as well as the written one.
        # "wrote 8 records" cannot be read as "8 of 10" or as "8 of 8",
        # and the whole-run question is the one a reader asks first --
        # the per-instance rows answer *which*, this answers *whether*. It
        # is stated on every run, including a clean one, so `0 instances
        # failed` is a fact rather than an absence.
        written, failed = len(result.value), len(result.failures)
        # The withheld clause only when something was withheld, so every
        # row an export without `check_burned_in` writes is as it was.
        withheld = (f"; {len(run.withheld)} more withheld by the pre-export "
                    f"scan (check_burned_in=True)" if run.withheld else "")
        return (f"WFDB export to {folder}: wrote {written} "
                f"{'record' if written == 1 else 'records'}, "
                f"{failed} "
                f"{'instance' if failed == 1 else 'instances'} "
                f"failed{withheld}.")

    @staticmethod
    def finish(result):
        pass

    @staticmethod
    def error(folder, run, result):
        # `failed and not written`, never `not written` alone: a store
        # with no waveform instances, or waveforms with no samples (a
        # skip with its own STANDARD row), attempted nothing and `[]` is
        # the truth about it. Never `failed` alone either: a partial
        # export is a real result, and raising would discard the list
        # naming what did reach disk.
        if result.failures and not result.value:
            return ExportError(result.failures, len(result.failures), folder)
        return None


class _PluginFormat(_DicomFormat):
    """A registered plugin's part of an export (#783).

    The `dicom` format's plan and batch, with the plugin class on every
    context: each worker builds the dataset the DICOM export would write
    and hands it to the class's `write`. Built per export, because it
    carries the class, the folder and the class's own options.
    """
    releases_memory = True
    files_by_plan = True

    def __init__(self, name, cls, folder, writer_options):
        self.label = name
        self.cls = cls
        self.folder = folder
        self.writer_options = dict(writer_options)

    @property
    def names(self):
        """`<format> export to <folder> by <module>.<qualname>`."""
        return (f"{self.label} export to {self.folder} by "
                f"{self.cls.__module__}.{self.cls.__qualname__}")

    @staticmethod
    def announce(folder):
        get_logger().info("Exporting session to: %s", folder)

    def plan(self, session, options, target_ids):
        # Never compressed and never read back: those are the DICOM
        # serializer's, and a plugin's dataset is handed over before it.
        run = _DicomFormat.plan(session, options._replace(
            use_compression=False, verify_readback=False), target_ids)
        for task in run.tasks:
            task.writer = self.cls
            task.writer_options = self.writer_options
            task.export_folder = self.folder
        return run

    def write(self, session, folder, run, show_progress, format_options,
              held_by_policy):
        result = _DicomFormat.write(session, folder, run, show_progress,
                                    format_options, held_by_policy)
        if result.ran:
            # The collision report and the disclosure read
            # `task.output_path`; for a plugin that is the path its
            # `write()` returned, or `""` for one it did not write.
            paths = result.value._paths_by_position
            for task in run.tasks:
                task.output_path = paths.get(task.position, "")
        return result

    @staticmethod
    def delivered(result):
        # Owner ruling Q-A (2026-11-21): every instance whose dataset
        # `write()` was handed is delivered, whether it returned a path,
        # returned None or raised. A plugin may write what it was handed
        # anywhere (one shared file, a database), so neither the paths it
        # returned nor the files on disk say what a recipient holds.
        return list(result.value.written_uids) + [
            uid for uid in result.value._handed if uid is not None]

    def export_row(self, folder, run, result, held_by_policy):
        # `_DicomFormat`'s words, opened with the format and the class
        # (Q7: the report says who wrote the files), and with the count of
        # instances `write()` returned None for.
        text = _DicomFormat.export_row(folder, run, result, held_by_policy)
        text = self.names + text[len(f"DICOM export to {folder}"):]
        skipped = len(result.value._skipped)
        if skipped:
            text = (text[:-1] + f"; {skipped} not written: the exporter "
                    f"wrote nothing for them.")
        return text

    @staticmethod
    def finish(result):
        pass


#: The formats `Session._export_pipeline` runs, by the key each door
#: passes. Private: a plugin is not one of these.
_EXPORT_FORMATS = {"dicom": _DicomFormat, "wfdb": _WfdbFormat}


def _uid_path(patient, study, series, instance) -> Tuple[str, str, str, str]:
    """The four UIDs locating one instance in the hierarchy.

    Both export filters, the safety scan and the subset, match against every
    level, so a UID given for a study selects its images.

    Args:
        patient (Patient): The instance's patient.
        study (Study): The instance's study.
        series (Series): The instance's series.
        instance (Instance): The instance.

    Returns:
        Tuple[str, str, str, str]: Patient ID, Study, Series and SOP Instance
        UIDs.
    """
    return (patient.patient_id, study.study_instance_uid,
            series.series_instance_uid, instance.sop_instance_uid)


#: The elements `export()` stamps to say how a file was de-identified:
#: Patient Identity Removed, De-identification Method, and
#: Longitudinal Temporal Information Modified. A rule on any of them, of
#: any action, KEEP included, means the configuration decides that element
#: and the export does not stamp it.
_IDENTITY_REMOVED, _DEID_METHOD, _TEMPORAL_MODIFIED = (
    "0012,0062", "0012,0063", "0028,0303")
#: De-identification Method Code Sequence: the codes of the PS3.15
#: options the policy applies whole (#1135). A rule of any action on it
#: means it is not stamped, as for the three above.
_DEID_METHOD_CODES = "0012,0064"


@functools.lru_cache(maxsize=None)
def _dictionary_vr(tag: str) -> Optional[str]:
    """A `gggg,eeee` key's dictionary VR.

    Args:
        tag (str): The key.

    Returns:
        Optional[str]: The VR, or None for a key that is not a tag (`_ISO...`
        bookkeeping, a malformed key) and for a tag the dictionary does not
        know, which every private tag is.
    """
    # Cached: the plan asks it for every element of every instance, and
    # the answer is a fact about the tag.
    try:
        group, element = (int(part, 16) for part in tag.split(","))
        return dictionary_VR((group << 16) | element)
    except (ValueError, KeyError):
        return None


def _date_state(value, vr: str, vouched: bool) -> str:
    """One DA or DT element as `(0028,0303)` reads it.

    Args:
        value (Any): The element's value.
        vr (str): `"DA"` or `"DT"`.
        vouched (bool): Whether a shift this store wrote vouches for the value,
            as the caller asked the item that holds it.

    Returns:
        str: `"gone"` when empty or every value is the VR's dummy (`VR_DUMMY`);
        `"shifted"` when vouched; `"found"` otherwise, a date as ingested,
        kept on purpose or not.
    """
    dummy = config_manager.VR_DUMMY[vr]
    values = (list(value) if isinstance(value, (list, tuple, MultiValue))
              else [value])
    if all(v is None or not str(v).strip() or str(v).strip() == dummy
           for v in values):
        return "gone"
    return "shifted" if vouched else "found"


#: `_longitudinal_temporal_marker`'s third answer: write nothing, and do not
#: carry a source's `UNMODIFIED` either (#1011). Never a value of
#: `(0028,0303)`: the planner turns it into `DeidMarkers.withdraw_unmodified`
#: and it reaches no file.
_SOURCE_CLAIM_WITHDRAWN = "WITHDRAWN"


def _tags_this_store_took(instance) -> frozenset:
    """The top-level standard tags this store's remediation record says a
    pass removed, emptied or wrote over on `instance`: the keys of
    `_remediated_values` and the words of `_remediated_blank` (never the
    word `private`). Both accumulate across passes and are stored with the
    instance, so a reopened store reads them too (#1135, review of X13b-1).
    """
    values = getattr(instance, "_remediated_values", None) or {}
    blank = (getattr(instance, "_remediated_blank", None) or "").split()
    return frozenset(values) | frozenset(blank)


def _a_date_this_store_took(instance, stamps) -> bool:
    """Whether the file `instance` exports as lacks a top-level date because
    this store's remediation emptied it, removed it, or wrote the VR's dummy
    to it.

    Read from the instance's own record (`Instance.record_remediation`), which
    is stored, so the answer is the same from a reopened store. DA and DT
    only, by the dictionary's VR: TM is not a date here, as it is not for the
    stamp. A date replaced by a value that is not the dummy counts too
    (#1044), by the record vouching for the value the file carries. A tag
    whose element held nothing when this store removed or emptied it
    (`Instance._remediated_held_nothing`, #1044) does not count: the source
    left that date empty. Not seen: a date inside a sequence (a nested item
    keeps no record, #991), and a private date (the record holds one word
    for every odd-group tag).

    Args:
        instance (Instance): The instance being exported.
        stamps (dict): What `export_stamp_attributes` writes over the
            instance's own top-level attributes.

    Returns:
        bool: True when the record names at least one DA or DT tag that
        held a value, and the file will carry nothing, the dummy, or the
        value the record vouches for there.
    """
    # Two halves, and both are needed. The record says this store wrote
    # there; the value says the date is still gone. The value is the one the
    # file will carry, the owner stamp where there is one: a Study Date the
    # pass removed is recorded on each instance's copy and written, empty,
    # from the `Study`. So a date written back since, by hand or by a
    # restore, stops counting with no invalidation pass, and
    # `_date_state(..., False)` is what makes "replaced" mean the dummy: a
    # rule's own non-dummy value is a date in the file, as the stamp reads
    # it.
    #
    # A graph stand-in that is no `Instance`, and an instance from a store
    # written before the record existed, have no record: nothing taken, and
    # a source's value stays, which is what #978 left.
    #
    # The vouch arm (#1044, owner ruling Q2 A): a value the record vouches
    # for is one this store wrote, so the source's date is gone from the
    # file whatever replaced it. `_remediated_values` holds jittered dates
    # too; that is safe only because `_longitudinal_temporal_marker` decides
    # `MODIFIED` from the shift record **before** it asks this function. Ask
    # here first and a shifted file would lose its `MODIFIED`.
    held_nothing = set(
        (getattr(instance, "_remediated_held_nothing", None) or "").split())
    values = getattr(instance, "_remediated_values", None) or {}
    tags = set((getattr(instance, "_remediated_blank", None) or "").split())
    tags |= set(values)
    carried = {**instance.attributes, **stamps}
    for tag in tags - held_nothing:
        vr = _dictionary_vr(tag)
        if vr not in ("DA", "DT"):
            continue
        value = carried.get(tag)
        if _date_state(value, vr, False) == "gone":
            return True
        if tag in values and instance.remediation_vouches_for(tag, value):
            return True
    return False


def _longitudinal_temporal_marker(study, instance, stamps) -> Optional[str]:
    """What Longitudinal Temporal Information Modified `(0028,0303)` says about
    the file `instance` exports as.

    Every DA and DT element the file will carry is read: the instance's own,
    with the owner stamps in their place; every nested item's; and private
    elements whose recorded VR is DA or DT. TM is not read. The stamped Study
    Date `(0008,0020)` is vouched for by the `Study`
    (`Study.date_shift_vouches_for`), never by the instance's copy; any other
    stamped date is vouched by nothing.

    Args:
        study (Study): The instance's study.
        instance (Instance): The instance being exported.
        stamps (dict): What `export_stamp_attributes` writes over the
            instance's own top-level attributes.

    Returns:
        Optional[str]: `"MODIFIED"` when at least one date is shifted by this
        store, whatever the rest are (#978); `"REMOVED"` when every date
        is gone (or there is none); None when nothing is shifted and a
        date is as found, and a source's value then stays;
        `_SOURCE_CLAIM_WITHDRAWN` in that last case when this store took
        a top-level date out of the file (`_a_date_this_store_took`),
        and a source's `UNMODIFIED` then does not stay (#1011).
        `UNMODIFIED` is never returned.
    """
    # A shift this store wrote is always marked (owner ruling on #978).
    # Until then a date as found withheld the marker, so a policy that
    # shifts some dates and names no rule for others -- `none`, which
    # shifts Study Date alone -- exported a shifted date under no
    # `(0028,0303)`, and a source's own `UNMODIFIED` stayed beside it,
    # which was a false statement about the file. `MODIFIED` beside a date
    # as found says a date was modified, not that all were.
    #
    # TM is not read: a time of day kept beside a shifted date does not
    # carry the patient's longitudinal position. `UNMODIFIED` is never
    # returned here: "as found" cannot tell "kept on purpose" from
    # "unknown". The planner writes it only beside the Full Dates code
    # `113106`, whose column says every date was kept on purpose (#1135,
    # owner ruling Q2 A on X13b). An
    # element the worker then drops (a write-time loss, a foreign icon)
    # was still read here. As found, it can only withhold `REMOVED`.
    # Shifted, it still says `MODIFIED` of a file that no longer carries
    # it, as it did before #978 when the rest were gone.
    shifted = found = False
    for item, path in iter_item_tree(instance):
        attributes = item.attributes
        if not path:
            attributes = {**attributes, **stamps}
        for tag, value in attributes.items():
            vr = _dictionary_vr(tag)
            if vr is None and _is_private_tag(tag):
                vr = item.attribute_vrs.get(tag)
            if vr not in ("DA", "DT"):
                continue
            if not path and tag in stamps:
                vouched = (tag == "0008,0020"
                           and study.date_shift_vouches_for(study.study_date))
            else:
                vouched = item.date_shift_vouches_for(tag, value)
            state = _date_state(value, vr, vouched)
            shifted = shifted or state == "shifted"
            found = found or state == "found"
    if shifted:
        return "MODIFIED"
    if not found:
        return "REMOVED"
    # Nothing shifted, a date as found: no enumerated value is true, so
    # nothing is written. A source's own `UNMODIFIED` was left beside a
    # date this run emptied, removed or dummied, in a file stamped
    # `(0012,0062) YES` (#1011). It is withdrawn on this store's own record
    # and on nothing else (owner ruling Q4 A): with no date of its doing
    # gone from the file, the source's claim is the source's and stays.
    return (_SOURCE_CLAIM_WITHDRAWN
            if _a_date_this_store_took(instance, stamps) else None)


def _insert_failure_in_plan_order(summary, task, failure) -> None:
    """Put `failure` into `summary.failures` at `task`'s plan position (#999).

    `summary._failure_positions` runs parallel to `failures`; the entry goes
    after every failure planned at or before it, and before any with a
    later position or none (a worker that died before it named its
    instance). A task with no position goes last.

    Args:
        summary (ExportSummary): Edited in place.
        task (ExportContext): The instance that failed.
        failure (tuple): `(entity_uid, details)`.
    """
    positions = summary._failure_positions
    if len(positions) != len(summary.failures):
        # A summary built by hand carries no positions: nothing to keep
        # in step with, so append as before.
        summary.failures.append(failure)
        return
    position = getattr(task, "position", None)
    if position is None:
        at = len(positions)
    else:
        # `bisect` over the positioned prefix only: None sorts last.
        named = sum(1 for p in positions if p is not None)
        at = bisect.bisect_right(positions, position, 0, named)
    summary.failures.insert(at, failure)
    positions.insert(at, position)


def _delivered_file_identity(path: str) -> Optional[Tuple[int, int]]:
    """Which file the volume says `path` is, for the two export checks.

    The one place the export asks the volume whether two names are one file,
    and the seam its tests replace: never patch `os.stat`, which every stat
    in the process goes through. Two callers ask it. The DICOM collision
    check of #1020 (`_report_export_collisions`) asks after the write, about
    paths a worker reported written. The WFDB writer
    (`exporters.wfdb._unique_record_name`, #1036) asks before the write,
    about a record's planned files: there a None answer for a path not yet
    written is the normal case, and means the name is free.

    Args:
        path (str): An output path a worker reported written, or a WFDB
            record file about to be written.

    Returns:
        Optional[Tuple[int, int]]: `(st_dev, st_ino)`, equal for two paths
        exactly when they are one file; None when the file cannot be
        asked about, or the volume reports no inode (`st_ino == 0`, as
        some network volumes do for every file), neither of which is
        evidence that two names are one.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if not stat.st_ino:
        return None
    return (stat.st_dev, stat.st_ino)


def _sop_instance_uid_in(path: str) -> Optional[str]:
    """The SOP Instance UID `(0008,0018)` the file at `path` holds.

    Args:
        path (str): A written DICOM file.

    Returns:
        Optional[str]: The UID, or None when the file cannot be read or
        holds none. Never raises: the caller is reporting on an export
        that has already finished.
    """
    try:
        ds = pydicom.dcmread(path, specific_tags=[0x00080018],
                             stop_before_pixels=True)
        value = ds.get(0x00080018)
        return None if value is None else str(value.value)
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _is_private_tag(tag: str) -> bool:
    """Whether a key is an odd-group `gggg,eeee` tag.

    Args:
        tag (str): The key.

    Returns:
        bool: True for an odd group; False for anything malformed.
    """
    try:
        return int(tag.split(",")[0], 16) % 2 == 1
    except ValueError:
        return False


#: The columns a subset DataFrame is read by, most precise first.
_SUBSET_FRAME_COLUMNS = ("SOPInstanceUID", "SeriesInstanceUID",
                         "StudyInstanceUID", "PatientID")


def _uids_from_frame(frame) -> List[Any]:
    """The values a subset DataFrame selects by, one per row in row order,
    from the most precise of `_SUBSET_FRAME_COLUMNS` present. Only that one
    column is read.

    Args:
        frame (pd.DataFrame): The caller's subset.

    Returns:
        List[Any]: The column's values.

    Raises:
        ValueError: If the frame has none of the four columns. A frame
            that has the column and no rows is a selection of nothing,
            and is not refused.
    """
    # Only one column, deliberately. A frame filtered down to the CT
    # series of a patient still carries that patient's ID in every row, so
    # adding PatientID to the set would pull the MR series back in and
    # undo the filter the caller asked for. A frame with none of the
    # columns is refused because it can never select anything, and read as
    # an empty selection the export would write nothing and say nothing.
    for column in _SUBSET_FRAME_COLUMNS:
        if column in frame.columns:
            return frame[column].tolist()
    raise ValueError(
        f"subset is a DataFrame with none of the columns it is read by "
        f"({', '.join(_SUBSET_FRAME_COLUMNS)}), so it could select nothing. "
        f"Pass a frame from get_cohort_report(), or one carrying one of "
        f"those columns.")


class _SubsetSelection(NamedTuple):
    """What a `subset` argument selected, from `_resolve_subset`:
    the shape `io_handlers.PatientSelection` has, so the two unmatched
    counts share one sentence's arithmetic."""

    #: The UIDs the walk lets through (the replacements included), or
    #: `None` for no subset.
    uids: Optional[Set[str]]
    #: How many values were given, counting each position.
    given: int
    #: The 1-based positions whose value names nothing in the session.
    unmatched: Tuple[int, ...]


def _report_phi_findings(findings) -> None:
    """Prints what the pre-export scan found, and how to configure it away.

    Prints each tag, its reason and its count, never a flagged value.

    Args:
        findings (Iterable[PhiFinding]): The scan's findings.
    """
    # Never a value: a flagged value printed here would reach the console
    # and any log capturing it. `finding.reason` is safe to print: every
    # reason the inspector writes is a literal or names the tag and the
    # config's own description.
    counts, descriptions = Counter(), {}
    for finding in findings:
        tag = finding.tag or finding.field_name
        counts[tag] += 1
        descriptions[tag] = finding.reason

    print("\nSafety Scan Found Issues")
    print("The following tags still carry identifiers:")
    print(f"{'Tag':<15} {'Description':<30} {'Count'}")
    print("-" * 56)
    for tag, count in counts.items():
        print(f"{tag:<15} {descriptions[tag][:28]:<30} {count}")

    _print_suggested_config(counts)


def _print_suggested_config(counts) -> None:
    """Prints a config fragment resolving every tag the scan flagged.

    The fragment is YAML in the shape `create_config()` writes, so it can
    be pasted into the user's file. Every rule is `REMOVE` except Patient
    ID's, which is `REPLACE` with no `value:` (the keyed pseudonym).
    Findings with no `gggg,eeee` tag get no rule and are counted in a
    comment instead.

    Args:
        counts (Counter): Findings per key, keyed the way the table labels
            a finding: `tag or field_name`.
    """
    # Only a `gggg,eeee` key becomes a rule: a finding with no tag --
    # burned-in text from `verification.py`, or one reloaded from the
    # store's `phi_findings` table, which keeps no tag -- would be a rule
    # keyed on its field name, which `load_config` refuses.
    #
    # Patient ID is REPLACE, never REMOVE: the ID is what keeps two
    # patients apart and `anonymize()` merges patients sharing one, so a
    # removed or emptied ID would collapse them, and the tag-policy rules
    # refuse any Patient ID rule but `KEEP` and that one. The fragment
    # must never suggest a rule `load_config` refuses.
    rules = {}
    untagged = 0
    for key, count in counts.items():
        if isinstance(key, str) and _is_tag_key(key):
            rules[key] = count
        else:
            untagged += count

    print("\nSuggested Config Update:")
    if rules:
        print("Add the following rules to your config to resolve these:")
        print()
        print("phi_tags:")
    for tag, count in rules.items():
        action = "REPLACE" if tag == _PATIENT_ID_TAG else "REMOVE"
        rule = {tag: {"name": _suggested_tag_name(tag), "action": action}}
        # Dumped per tag rather than as one mapping so the count can sit
        # above its own entry. yaml.dump owns the quoting -- a tag key
        # contains a comma, and hand-rolled quoting produces a document
        # nothing can read.
        block = yaml.dump(rule, sort_keys=False, default_flow_style=False)
        print(f"  # Found {count} times")
        for line in block.splitlines():
            print(f"  {line}")
    if untagged:
        print(f"# {untagged} finding(s) above carry no DICOM tag, so no "
              f"phi_tags rule can resolve them; review them by hand.")


#: The one tag whose suggested rule is not `REMOVE`.
_PATIENT_ID_TAG = "0010,0020"


def _suggested_tag_name(tag: str) -> str:
    """A readable name for a flagged tag, from the floor policy.

    Args:
        tag (str): The `gggg,eeee` key.

    Returns:
        str: The name `profiles.FLOOR_POLICY` gives the tag, which is the
        name the config file uses, or the tag itself when it has none.
    """
    # Falls back to the tag itself rather than to a placeholder name: the
    # name is a comment to the reader, and a tag repeated is at least
    # true, where three rules all called `unknown_tag` are
    # indistinguishable.
    entry = FLOOR_POLICY.get(tag)
    if isinstance(entry, dict) and entry.get("name"):
        return str(entry["name"])
    return tag


def _lock_selection(value, option):
    """Read a selection for the lock pair.

    Read as every other method reads a selection, except that `None` is refused
    and an item may be a finding.

    Args:
        value (Any): The caller's selection.
        option (str): The parameter's name, for the error message.

    Returns:
        Any: What `normalize_id_filter` returns for it.

    Raises:
        TypeError: For `None` and any shape `normalize_id_filter` refuses.
    """
    # `None` is refused because there is no "lock everyone" spelling: read as
    # every patient, it would lock the whole session.
    return normalize_id_filter(
        value, option, allow_none=False,
        element=lambda item: isinstance(item, str) or hasattr(item, 'patient_id'),
        element_is="a str or a finding")


class LockingResult(list):
    """
    What `lock_identities()` returns. It is a `list` of the `Instance`
    objects that received an identity token. Its repr is one line
    (`<LockingResult: N instances secured>`), not every instance.
    """

    def __repr__(self):
        """A one-line summary instead of every instance.

        Returns:
            str: `<LockingResult: N instances secured>`, where N is the
            count of instances locked.
        """
        return f"<LockingResult: {len(self)} instances secured>"


#: The tags `lock_identities()` embeds when the caller names none.
_DEFAULT_TAGS_TO_LOCK = (
    "0010,0010",  # PatientName
    "0010,0020",  # PatientID
    "0010,0030",  # PatientBirthDate
    "0010,0040",  # PatientSex
    "0008,0050",  # AccessionNumber
)


# `redact()`'s two fixed sentences for a pass with nothing to do (#807);
# the third, the zoneless count, is built in `_why_no_redaction_task`.
_NO_REDACTION_RULES = (
    "No redaction rules: the configuration names no machines. Load one "
    "with load_config(), or add machines to its rules.")
_NO_IMAGE_MATCHED = "No image matched any loaded rule's serial_number."

#: The `burned_in_text` pass (#1108): its `REDACTION` row's entity, and
#: the pass key its tasks' applications are counted under, apart from
#: the rule indices the zone passes are keyed by.
_BURNED_IN_TEXT_PASS = "burned_in_text"


def _frames_named(boxes) -> str:
    """The frames a list of `(frame, y1, y2, x1, x2)` boxes sit on, as a
    row names them: sorted, without repeats, comma-separated."""
    return ", ".join(str(f) for f in sorted({int(box[0]) for box in boxes}))


def _redaction_worker_count() -> int:
    """How many workers to redact pixels with.

    `ISOCENTER_MAX_WORKERS` when it is set to an integer of at least 1;
    otherwise half the CPUs, at least one and at most eight. A malformed
    or smaller value is warned about and the default is used.

    Returns:
        int: The worker count.
    """
    # Each worker holds a decoded image, so the cap of eight is a memory
    # ceiling rather than a throughput choice: one worker per CPU can
    # exhaust memory on large studies. The floor on the override is
    # `_env_int`'s, so there is no clamp on it here.
    override = _env_int("ISOCENTER_MAX_WORKERS", minimum=1)
    if override is not None:
        return override
    # The `max(1, ...)` must stay: `cpu_count() // 2` is `0` on a one-CPU box.
    return max(1, min((os.cpu_count() or 1) // 2, 8))


#: Why processes can never redact a `:memory:` store. Shared by the
#: warning and the refusal below, because it is one fact and two
#: spellings of one fact is what this project's conventions forbid.
_WHY_PROCESSES_CANNOT_REDACT_A_MEMORY_STORE = (
    "a spawned worker is handed _memory_conn=None by "
    "SqliteStore.__setstate__ and opens a fresh, empty in-memory database "
    "with no instance_blobs table")


def _report_processes_lever_on_a_memory_store(db_path, strategy):
    """Warn or refuse when a `:memory:` `redact()` was asked for processes.

    Does nothing for a file-backed store or when nobody asked for
    processes. When the request was discarded and the pass will run in
    threads, logs one WARNING; when it was obeyed, refuses.

    Args:
        db_path (str): The store's path; only `":memory:"` is checked.
        strategy (_Strategy): The execution strategy `redact()` resolved.

    Raises:
        RuntimeError: When the store is `:memory:` and a lever obtained
            processes. Plain, not `RedactionError`, because nothing was
            attempted.
    """
    # Two cases, told apart by `strategy.use_threads`, never by the
    # lever's name. `use_threads` True: the request was discarded and the
    # pass runs correctly in threads, so this warns. False: the request
    # was obeyed, and every redaction worker ends in `persist_pixel_data`,
    # which a process cannot reach on an in-memory database, so this
    # refuses.
    #
    # On the redaction path only two rows are reachable: `redact()` passes
    # `force_threads=True` for a `:memory:` store, which sits at rank 2,
    # so the only lever that can make `use_threads` false is rank 1,
    # worker recycling. Written on `use_threads` all the same, so a lever
    # added at a future rank is classified correctly without touching
    # this function.
    #
    # `strategy.processes_requested_by` is read, never re-derived: a
    # session-side `_env_is("ISOCENTER_FORCE_PROCESSES", ...)` would
    # re-encode the rank-2-beats-rank-3 ordering in a second file and
    # would speak up for an operator who set both force levers, whose
    # effective request is threads.
    #
    # Plain `RuntimeError`, not `RedactionError`: `RedactionError` is a
    # `RuntimeError`, and a caller writing `except RedactionError` to
    # handle a partial pass would read "your environment cannot run this"
    # as "some images failed".
    if db_path != ":memory:":
        return
    lever = strategy.processes_requested_by
    if lever is None:
        # Nobody asked. On 3.12 the ranking's last rank makes processes
        # the default for a store with no lever set, and a default is
        # not a request -- this is the line that keeps
        # `Session(":memory:")` working out of the box on the floor.
        return

    if strategy.use_threads:
        # Four properties this message holds. It names no knob the reader
        # did not set (`force_threads` appears nowhere -- redact() set
        # that, not them); it says in as many words that the result is
        # correct, because a warning in front of a correct result that
        # does not say so sends the reader looking for damage that is not
        # there; it bounds itself, since the fact an operator needs is
        # that their variable works at every step but this one; and it is
        # emitted once per `redact()` call rather than once per
        # `run_parallel`.
        get_logger().warning(
            '%s had no effect on this run. redact() requires threads on a '
            '":memory:" store and asks for them per call, and that request '
            'outranks the variable, so this pass ran in threads and its '
            'result is correct. Processes cannot redact a ":memory:" store '
            'at all: %s. The variable still applies to every other parallel '
            'pass in this process. If you set it expecting redaction in '
            'processes, that needs a file-backed store -- '
            'Session("session.db").',
            lever, _WHY_PROCESSES_CANNOT_REDACT_A_MEMORY_STORE)
        return

    raise RuntimeError(
        f'redact() cannot run on a ":memory:" store with {lever} set. '
        f'A redaction worker writes its redacted frame back to the store, '
        f'and {_WHY_PROCESSES_CANNOT_REDACT_A_MEMORY_STORE}, so processes '
        f'are never correct for this store. Worker recycling replaces '
        f'worker processes, so this call would have run in '
        f'processes and every task would have failed with "no such table: '
        f'instance_blobs". Unset {lever} for this session, or use a '
        f'file-backed store -- Session("session.db") -- where processes are '
        f'the default.')


def _same_stashed_value(new_value, kept) -> bool:
    """Whether `new_value` would stash exactly what a token already holds.

    Compares the JSON the token is built from.

    Args:
        new_value (Any): The value about to be stashed.
        kept (Any): The value the token already holds.

    Returns:
        bool: True when both serialize to the same JSON; False when they
        differ or either cannot be serialized (the token build refuses
        such a value anyway).
    """
    try:
        return json.dumps(new_value, sort_keys=True) == json.dumps(kept, sort_keys=True)
    except (TypeError, ValueError):
        return False


def _unheld_spelling(value):
    """How the lock's grouping key spells a value JSON cannot hold.

    Equal unheld values share a group, and the token build refuses that
    group, naming the tag. The spelling never reaches a token.

    Args:
        value (Any): A value `json.dumps` cannot serialize.

    Returns:
        list: A marker, the value's type name and its repr.
    """
    return ["\x00unheld", type(value).__name__, repr(value)]



# The cells a Parquet column may hold as a list: Python sequences and
# pydicom's `MultiValue` (a `MutableSequence`, not a `list`, which is why
# pyarrow refuses it, #816). `str` and `bytes` are sequences to Python but
# scalars here, so they are never in this tuple.
_PARQUET_SEQUENCES = (list, tuple, MultiValue, np.ndarray)

# The int64 range: an Arrow integer column holds nothing wider, and
# pyarrow raises on a wider Python int rather than widening.
_INT64_MIN, _INT64_MAX = -2 ** 63, 2 ** 63 - 1


def _parquet_null(value, isna) -> bool:
    """Whether a frame cell (or a sequence element) is a missing value.

    Args:
        value (Any): One cell or element.
        isna (Callable): `pandas.isna`, passed in by the caller that
            imported pandas, so a call per cell does not re-import it.

    Returns:
        bool: True for `None`, NaN, `pd.NA` and `NaT`. False for every
        sequence, `str` and `bytes`, whatever they hold.
    """
    # Sequences first: `pd.isna` of a list is element-wise, and the
    # truth of an array is an error.
    if value is None:
        return True
    if isinstance(value, _PARQUET_SEQUENCES + (str, bytes)):
        return False
    try:
        return bool(isna(value))
    except (TypeError, ValueError):
        return False


def _parquet_family(value) -> Optional[str]:
    """The scalar family of a non-null value, or None when it is not a scalar.

    Judged by `isinstance`, never by type name, so pydicom's `DSfloat`
    and `IS` (float and int subclasses) and numpy's numbers fall in
    `number`. `bool` is tested before `int`, of which it is a subclass,
    and `datetime` before `date`, likewise.

    Args:
        value (Any): A non-null cell or element.

    Returns:
        Optional[str]: `bool`, `number` (an int in the int64 range, or a
        float), `str`, `bytes`, `datetime` (naive), `datetime-tz`
        (aware), `date` or `time`; None for anything else -- a sequence, a pydicom `PersonName`
        (not a `str`), a `Decimal`, an int wider than int64.
    """
    if isinstance(value, (bool, np.bool_)):
        return "bool"
    if isinstance(value, numbers.Integral):
        return "number" if _INT64_MIN <= int(value) <= _INT64_MAX else None
    if isinstance(value, numbers.Real):
        return "number"
    if isinstance(value, str):
        return "str"
    if isinstance(value, bytes):
        return "bytes"
    if isinstance(value, datetime.datetime):
        # Aware and naive are two families: pyarrow writes them as one
        # timestamp column and drops the offset (review of #899).
        return "datetime" if value.tzinfo is None else "datetime-tz"
    if isinstance(value, datetime.date):
        return "date"
    if isinstance(value, datetime.time):
        return "time"
    return None


def _parquet_column_shape(values, isna) -> str:
    """How `export_dataframe` writes one object column to Parquet (#816).

    Nulls (`_parquet_null`) are skipped throughout; they stay null in
    every arm. Of the rest:

    - `"keep"`: every cell is a scalar (`_parquet_family` is not None)
      and all of one family. Written as it is, so the Arrow type is the
      engine's (`date` stays a date, `int` an integer). A column of
      nulls alone is kept.
    - `"list"` (the column is *uniform*): every cell is a sequence (a
      `list`, `tuple`, pydicom `MultiValue` or numpy array), and every
      non-null element of every cell is a scalar, all of one family. An
      empty sequence has no elements and does not break uniformity.
      Written as an Arrow list column of that family.
    - `"text"`: anything else. A column mixing scalars and sequences,
      or two families (`str` beside `int`; `date` beside `datetime`,
      which pyarrow would truncate to the day; `str` beside `bytes`,
      which pyarrow would encode; an aware `datetime` beside a naive
      one, whose offset pyarrow would drop), or holding one value that
      is not a scalar (a `PersonName`, a nested sequence, an int wider
      than int64, a 0-d numpy array). Each non-null cell becomes `str(cell)`, the text the CSV
      arm writes for it.

    Args:
        values (Iterable[Any]): The column's cells.
        isna (Callable): `pandas.isna`, as `_parquet_null` takes it.

    Returns:
        str: `"keep"`, `"list"` or `"text"`.
    """
    scalar_families = set()
    element_families = set()
    sequences = scalars = 0
    for value in values:
        if _parquet_null(value, isna):
            continue
        if isinstance(value, np.ndarray) and value.ndim == 0:
            # Neither a sequence (it cannot be iterated) nor a Python
            # scalar: written as its text.
            return "text"
        if isinstance(value, _PARQUET_SEQUENCES):
            sequences += 1
            for element in value:
                if _parquet_null(element, isna):
                    continue
                family = _parquet_family(element)
                if family is None:
                    return "text"
                element_families.add(family)
        else:
            scalars += 1
            family = _parquet_family(value)
            if family is None:
                return "text"
            scalar_families.add(family)
    if sequences and scalars:
        return "text"
    if sequences:
        return "list" if len(element_families) <= 1 else "text"
    return "keep" if len(scalar_families) <= 1 else "text"


def _parquet_safe(df):
    """A copy of `df` that a Parquet engine can write, by `_parquet_column_shape`.

    Only columns of dtype `object` are read; every other column, and
    every object column the rule keeps, is passed through unchanged, so
    a frame that was already writable keeps its schema.

    Args:
        df (pd.DataFrame): The cohort frame.

    Returns:
        pd.DataFrame: A copy; `df` is not changed.
    """
    import pandas as pd  # pylint: disable=import-outside-toplevel
    out = df.copy()
    for column in out.columns:
        series = out[column]
        if series.dtype != object:
            continue
        shape = _parquet_column_shape(series, pd.isna)
        if shape == "list":
            converted = [None if _parquet_null(v, pd.isna)
                         else [None if _parquet_null(e, pd.isna) else e
                               for e in v]
                         for v in series]
        elif shape == "text":
            converted = [None if _parquet_null(v, pd.isna) else str(v)
                         for v in series]
        else:
            continue
        out[column] = pd.Series(converted, index=series.index, dtype=object)
    return out



def _edited_since_its_status(entity) -> bool:
    """Whether a status recorded on `entity` is stale (grade condition 8).

    Args:
        entity (TrackedEntity): A `Patient`, `Study` or `Instance`; the
            scan records nothing on a Series, so none is passed.

    Returns:
        bool: True when a status other than UNSCANNED was recorded at a
        revision the entity has since left.
    """
    # The raw record is read, not `phi_status`: a status that no longer
    # applies reads UNSCANNED there, exactly as a never-scanned entity
    # does, and only the record tells the two apart. On a patient or a
    # study the revision moves on an assignment of a field the export
    # writes or a scan reads (`entities._assign_tracked_field`); on an
    # instance, on any change through its methods or to an item nested in
    # it (`DicomItem.mark_modified`), on an assignment of its
    # `sop_instance_uid`, and on an assignment of a field of its series.
    # On the ordinary paths everything the library itself writes after a
    # scan records a status after it: remediation stamps what it wrote, a
    # scan records what it read, and redaction and the reversible lock
    # carry the status they found when it still applied.
    status, recorded_at = entity._phi_status, entity._phi_status_revision
    return (status is not None and status is not PhiStatus.UNSCANNED
            and recorded_at != entity._revision)


def _holds_no_recorded_status(entity) -> bool:
    """Whether no PHI status was ever recorded on `entity` (grade condition 9).

    Args:
        entity (TrackedEntity): A `Patient`, `Study` or `Instance`; never a
            Series or a nested item.

    Returns:
        bool: True when its raw status is unset. False for a status of any
        value, a stale one included.
    """
    # The raw record again, for `_edited_since_its_status`'s reason, and
    # the two are disjoint: that one is a status set and left behind, this
    # one no status at all. A stale status is still a recorded one, and it
    # is what the store keeps (`phi_status_edited`), so a reopened store
    # answers as the session that scanned did. A status recorded and never
    # saved is not in the store, and reads unset after a reopen.
    # `io_handlers._its_key_is_in_use` holds the inverse as a local
    # function, for the #584 re-key gate.
    return entity._phi_status in (None, PhiStatus.UNSCANNED)

class DicomSession:
    """
    The session: an indexed store of DICOM files and the de-identification
    pipeline over it.

    Import it as `from isocenter import Session`. Use it in a `with` block,
    or call `close()`, because an open session holds a worker pool and two
    threads.

    Attributes:
        store (DicomStore): The object graph. `store.patients` is the
            `List[Patient]` of `Patient` -> `Study` -> `Series` ->
            `Instance`.
        configuration (IsocenterConfiguration): The configuration that
            `audit()`, `anonymize()`, `redact()` and `export()` apply.
        store_backend (SqliteStore): The session's SQLite store. Its
            `get_audit_*` methods read the audit trail.
        persistence_file (str): The store's path, or `":memory:"`.
    """

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    def __init__(self, persistence_file=None):
        """
        Open the session store at `persistence_file`, creating it if needed.

        The store is the SQLite file and a pixel file beside it
        (by default `isocenter.db` and `isocenter_pixels.bin`). **It holds the
        original identifiers and pixels** of everything ingested. Keep it
        where you keep the source data, on a local filesystem. The store uses
        SQLite's WAL mode and `flock` locks, which a network filesystem does
        not dependably support.

        When the store's filesystem is a known network type (NFS, SMB,
        Lustre, GPFS and others), one `WARNING` log line says so, and the
        store opens anyway. Until `export()`, the session writes only the
        store, `isocenter.log` and the files that you ask for (a
        configuration, a key).

        When a file named `isocenter.key` exists in the current working
        directory, the session calls `enable_reversible_anonymization()`
        with it. The path is resolved to an absolute path at construction.
        With no such file, reversible anonymization stays off and no key is
        created.

        Args:
            persistence_file (str): Path to the SQLite database file for session persistence.
                The default is `ISOCENTER_DB_PATH`, then `"isocenter.db"`.
                `":memory:"` is accepted and is part of the frozen surface.
                With it, the index lives in memory, and the pixel sidecar
                lives in a temporary file that the store unlinks on
                `close()`. On such a store, `redact()` runs in threads on
                every interpreter, because its worker writes to the store
                and a process cannot share an in-memory database. With
                `ISOCENTER_MAX_TASKS_PER_CHILD` set, recycling overrides
                that and the call fails. See that variable on the
                Environment Variables page.

        Raises:
            ValueError: If `isocenter.key` in the working directory is
                empty, is not a Fernet key, or is not a regular file (a
                directory, a FIFO). The message names its absolute path.
                The threads that the session had started are released
                before the error is raised, as they are for any exception
                from construction. Also raised when a stored instance row
                has a shape this library did not write; the message names
                the store, the instance and the key, never the value
                (#608).
            RuntimeError: If the store was written by a newer Isocenter
                (its format number is higher than this release reads).
                Nothing is written to it (#743).
            sqlite3.Error: If the database cannot be read while the store
                is loaded (#743).
        """
        configure_logger()
        self.persistence_file = persistence_file or os.getenv("ISOCENTER_DB_PATH", "isocenter.db")

        # Check existence before SqliteStore potentially creates it
        db_exists = os.path.exists(self.persistence_file)

        # `SqliteStore` starts its audit thread as its last statement, so a
        # raise inside it leaves nothing running. Everything after it can
        # raise with threads (and the store's sqlite handles) live -- a bad
        # `./isocenter.key`, a `KeyboardInterrupt` during `load_all()` --
        # and those threads hold the session by weakref, so they lived for
        # as long as anything referenced the failed session: its
        # traceback, or `sys.last_exc` in a REPL, indefinitely (#791).
        # `BaseException`, so an interrupt releases them too.
        self.store_backend = SqliteStore(self.persistence_file)
        try:
            self._open_after_the_store(db_exists)
        except BaseException:
            self._close_half_built()
            raise

    def _close_half_built(self):
        """Close what a failed `__init__` started; never raises.

        `close()` guards each step by `hasattr`, so a session that failed
        before its executor or its manager existed closes cleanly. A
        failure of `close()` itself is logged and swallowed: the exception
        that stopped construction is the one the caller needs (#791).
        """
        try:
            self.close()
        except Exception as exc:  # pylint: disable=broad-except
            get_logger().error(
                "Closing a session whose construction failed raised "
                f"{describe_exception(exc)}; the construction error follows")

    def _warn_on_a_network_filesystem(self):
        """Log one WARNING when the store sits on a known network
        filesystem; never refuses the open, and never raises (#839).

        The directories asked about are the database file's and the pixel
        sidecar's, each with symlinks resolved first: a `.db` that is a
        link onto NFS is opened there by SQLite, while its sidecar, named
        after the link, sits beside the link. A `:memory:` store has only
        its sidecar, in the temporary directory. A type the detector
        cannot read, or does not know as a network type, draws nothing.
        """
        paths = [self.store_backend.sidecar_path]
        if self.persistence_file != ":memory:":
            paths.insert(0, self.persistence_file)
        fstype = None
        for path in paths:
            # `realpath` of the file, not of its directory: the link is the
            # file, and its directory is where the link sits.
            where = os.path.dirname(os.path.realpath(path))
            fstype = _network_filesystem_type(where)
            if fstype is not None:
                break
        if fstype is None:
            return
        what = ("the session store's pixel file"
                if self.persistence_file == ":memory:" else "the session store")
        get_logger().warning(
            f"{where} holds {what} and is on a {fstype} filesystem, a "
            "network filesystem. The store uses SQLite's WAL mode, which "
            "does not work over a network filesystem, and flock locks, "
            "whose behaviour there depends on the mount; keep the store on "
            "a local disk (see the quickstart). The session is opened "
            "anyway.")

    def _open_after_the_store(self, db_exists):
        """The rest of `__init__`, after the store is open.

        Split out so `__init__` can close what this starts when it
        raises (#791).
        """
        self.persistence_manager = PersistenceManager(self.store_backend)
        self._warn_on_a_network_filesystem()

        # Hydrate memory from DB
        self.store = DicomStore()
        # The retry of a failed background save writes the session's
        # patients as they stand at the retry (#941). Both attributes are
        # read at the call, because a caller may assign `store.patients`
        # a new list or `session.store` a new store (#1030; a reference
        # to this first store saved a store the caller had put away, so a
        # patient dropped by that route was refused again at every drain).
        # Through a weak reference to the session: the manager is kept
        # alive by its exit handler, and must not keep a closed session's
        # graph alive with it. None once the session is gone, and the
        # manager then reads what it was handed.
        self.persistence_manager._current_patients = (
            lambda session=weakref.ref(self):
            getattr(getattr(session(), "store", None), "patients", None))

        if db_exists:
            print(f"Loading session from {self.persistence_file}...")
        else:
            print(f"Initializing new session at {self.persistence_file}...")

        self.store.patients = self.store_backend.load_all()

        # Detect descriptor damage an earlier release persisted
        # at the moment the store opens, so a session holding it
        # cannot run to a clean-looking export first. Detection only, on
        # purpose -- the sidecar's bytes are shape-free, so any repair
        # would be a best-effort guess; the remedy is in the message and
        # the same result reaches `generate_report`, where it costs the
        # run its PASS through the COMPLIANCE_CHECK channel.
        for uid, _path, details in self.store_backend.check_pixel_geometry():
            get_logger().warning(f"{uid}: {details}")

        self._audit_pre_1_0_id_less_groups()

        # Initialize Configuration Object
        self.configuration = IsocenterConfiguration()

        # Reversibility
        self.key_manager = None
        self.reversibility_service = None
        # The policy the last `audit()` resolved, whichever door it came
        # by. `audit(config_path=)` does not assign
        # `configuration.phi_tags`, and the lock judges a name or ID by the
        # rule that wrote it. None until an audit runs.
        self._audited_phi_tags = None

        # What the last DICOM export delivered, so the compliance report
        # can say how many instances were written beside how many are
        # indexed. None means "no export has run in this
        # session", which is not the same as "nothing was written" --
        # the report omits the row rather than claiming a zero.
        self._last_export_written = None
        self._last_export_requested = None
        # What the last `audit()` raised, per scan-time entity uid, so a
        # partial `anonymize(findings=...)` cannot stamp REMEDIATED over
        # identifiers it was not handed. None until an audit runs,
        # and not persisted: a reopened session keeps pass accounting.
        self._scan_tally = None
        # This session's working copy of each kept report's scan tally:
        # one per *audit*, keyed by
        # the audit token its tally carries (`_ScanTally._audit`), so
        # partial passes over one audit's reports -- copied, deep-copied,
        # pickled or loaded again -- complete one another as they would in
        # the session that scanned it (a patient-level pass now, the
        # instances later), while another session starts from its own
        # copy. A plain dict: nothing else holds a working copy, so a weak
        # mapping would drop it between passes. It keeps one entry per
        # audit handed to this session, two ints per uid it has not
        # completed plus the handled keys of any uid a pass left partial,
        # for the life of the session.
        self._report_tallies = {}
        # Every policy an `audit()` in this session scanned under,
        # fingerprint -> base. A status recorded under one of these
        # raises no export notice: the user chose it in
        # this session, by `audit(config_path=)` or by the configuration
        # then in force. Not persisted, deliberately: the notice is about
        # a policy change across sessions, and a fresh session has
        # scanned nothing.
        self._scanned_policies = {}

        # The verbs this session actually performed ("REDACTION",
        # "ANONYMIZE"), so `generate_report` can demand action-specific
        # evidence: a redacting run whose REDACTION rows were lost to a
        # second defect must not grade PASS on the strength of unrelated
        # rows. Transient, in-memory and session-scoped on
        # purpose -- persisted, this would be a second durable answer to
        # "what happened" that can disagree with the audit log. A verb
        # is recorded only where the run would have emitted
        # its audit rows, so a call that performed no work demands no
        # evidence; see the two recording sites.
        self._actions_performed: Set[str] = set()

        # Each `scan_pixel_content()` call this session made, for the
        # report's section 5, so it says whether pixel data was scanned.
        # Transient for `_actions_performed`'s
        # reason above, which is also why section 5 says "in this
        # session": a scan an earlier session ran over this store is not
        # known here, and the report says so rather than guessing.
        self._pixel_scans: List[PixelScanSummary] = []
        # Each `burned_in_text` pass this session ran, for section 5
        # (#1108): session-local like the scans above, never persisted.
        self._burned_in_text_passes: List[BurnedInTextSummary] = []

        if os.path.exists("isocenter.key"):
            # Only this call is wrapped: wider, a `ValueError` from
            # `load_all()` would carry a false sentence about a key. The
            # caller did not name this file, so the message says where it
            # came from; the type stays the frozen `ValueError` (#791).
            try:
                self.enable_reversible_anonymization("isocenter.key")
            except ValueError as exc:
                raise ValueError(
                    f"{exc}. Session() found it in the working directory "
                    "and enables reversible anonymization with any "
                    "isocenter.key there; fix it, or move it out of the "
                    "directory") from None

        # Shared Global Executor for Process Consistency.
        #
        # Spawn, not fork -- the same pin, for the same reason, as both
        # pools in parallel.py: a forked worker inherits the parent's
        # open SQLite handles and its sidecar file position, and this
        # session's threads (persistence drain, audit writer) can be
        # mid-write at any fork. Linux 3.12 defaults to fork; macOS to
        # spawn, so a fork-only failure does not show on a Mac.
        # How wide the pool below was built, and how many `ingest()`
        # calls are running on it right now. The width is recorded
        # rather than read back from the executor's private
        # `_max_workers`, and it moves with **every** assignment of
        # `self._executor` -- here, `_restart_executor()` and
        # `_ingest_executor()` -- because a stale number makes the next
        # ingest either skip a rebuild it needed or rebuild for nothing.
        # The counter exists so a resize never touches a pool a peer
        # ingest is mid-flight on; `_ingest_executor()` is the only
        # reader of both.
        #
        # `_ingest_lock` guards exactly those two fields and the swap.
        # It is **never held while any other lock is taken** -- not the
        # sidecar pass-lock, not the gate, not sqlite, and not a logging
        # handler's own lock, which the `PIXEL_STATE_LOCK` convention
        # counts as one -- so it is not part of the documented
        # lock order in CLAUDE.md and must not be made part of it: it is
        # taken and released at the top of `ingest()` with nothing held,
        # and again in that call's `finally` after the pass-lock has been
        # released, and once more after `import_files` returns, when the
        # pool broke during it, to replace it (`_restart_executor`)
        # -- after the pass-lock is released there too.
        # `_ingest_executor()` keeps that true by capturing its decision
        # as data and logging it, and retiring the pool it swapped out,
        # only after the lock is released; `_restart_executor()` does the
        # same with its log line and teardown. The one thing
        # under it that takes any lock at all is the replacement pool's
        # constructor, which takes the stdlib's own internal locks.
        self._executor_width = resolve_max_workers()
        self._ingest_lock = threading.Lock()
        self._ingests_in_flight = 0

        # Sized by the resolver `run_parallel` uses, so
        # `ISOCENTER_MAX_WORKERS` narrows `ingest()` as it narrows every
        # other parallel step; not `None`, which is the stdlib's one worker
        # per CPU whatever the variable says. Each `ingest()` re-resolves
        # this and rebuilds the pool when the width has changed, so the
        # variable is honoured whenever it is set rather than only here.
        # The spawn pin and the worker setup are the helper's (#667), so
        # the session's own pool cannot drift from the per-call ones.
        self._executor = new_spawn_process_pool(self._executor_width)

        if db_exists:
            print(f"Loaded session from {self.persistence_file}")

        get_logger().info(f"Session started. {len(self.store.patients)} patients loaded.")

    def __enter__(self) -> "DicomSession":
        """Support `with DicomSession(...) as session:`.

        The block calls `close()` on exit, which releases the process pool
        and the two threads holding sqlite handles.

        Returns:
            DicomSession: This session.
        """
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        """Close the session, including when the body raised.

        Exceptions from the body propagate.

        Args:
            exc_type (Optional[type]): The exception type raised in the
                body, or None.
            exc (Optional[BaseException]): The exception raised in the
                body, or None.
            traceback (Optional[TracebackType]): Its traceback, or None.
        """
        self.close()

    def close(self):
        """
        Shut the session down: the persistence-manager thread, the audit
        thread that owns the sqlite connection, and the process pool. A
        session that is never closed leaks its worker subprocesses for the
        life of the process. If the pool is broken because one of its
        workers ended outright, a worker of the pool that is still running
        10 s after `close()` finds the pool broken is sent `SIGKILL`, and
        one `WARNING` line names that worker.

        All three steps run even if an earlier one raises. If more than
        one fails, the first failure is raised and the later ones are
        logged. A second call is safe. It repeats the shutdown messages and
        the unsaved-instances WARNING.
        """
        print("Closing session persistence...")
        first_exception = None

        def _run_step(step):
            nonlocal first_exception
            try:
                step()
            except Exception as exc:  # pylint: disable=broad-except
                get_logger().error(f"Error during session close(): {describe_exception(exc)}", exc_info=True)
                if first_exception is None:
                    first_exception = exc

        # Order is load-bearing. `shutdown()` reconciles a save its
        # worker never finished and records an ERROR audit row when it
        # cannot; `stop()` flushes the audit queue, so those rows
        # settle before close() returns. Reversed, they would be written
        # into a queue nothing drains again.
        if hasattr(self, 'persistence_manager'):
            _run_step(self.persistence_manager.shutdown)

        # After `shutdown()`, and deliberately not through `_run_step`.
        # Order: `shutdown()` reconciles a save its worker never finished,
        # so asking before it would report instances that were
        # about to be marked persisted. Not `_run_step`, because that
        # records the first exception for `close()` to re-raise -- and a
        # bug in a diagnostic that turned `close()` into a raise would
        # abort before the executor shut down, leaking worker
        # subprocesses for the life of the interpreter, which is the
        # exact failure this method's ordering exists to prevent. It
        # swallows its own errors instead.
        self._warn_about_unsaved_instances()

        if hasattr(self, 'store_backend'):
            _run_step(self.store_backend.stop)  # Stops audit thread

        if hasattr(self, '_executor'):
            print("Shutting down process pool...")
            # For a pool that broke while idle: `shutdown()` takes the lock
            # its manager thread holds until every worker has ended (#796).
            # A step of its own, so that a raise cannot skip the shutdown.
            _run_step(lambda: _end_broken_pool_stragglers(self._executor))
            _run_step(lambda: self._executor.shutdown(wait=True))

        if first_exception is not None:
            raise first_exception

    def _warn_about_unsaved_instances(self):
        """Log a WARNING when `close()` is about to drop unsaved edits.

        Names up to three unsaved instances and counts the rest. Silent
        when every instance is saved; a second `close()` warns again. The
        message is a log line only, so under `ISOCENTER_LOG_LEVEL=ERROR` or
        above it is not shown. Never raises.
        """
        # Instances only. `SqliteStore.save_all` calls `mark_persisted()`
        # on instances and on nothing else, so every built-then-saved
        # patient, study and series reports `has_unsaved_changes` forever;
        # warning on those would fire on every correct session. Widening
        # this means fixing the save walk first, with per-parent revision
        # capture, not widening the walk here.
        #
        # A warning and not an audit row: a row written here would land
        # between `persistence_manager.shutdown()` and `store_backend.stop()`
        # and could only be read by a later session's report. It is not
        # also `print`ed, because the console handler already shows it.
        try:
            unsaved = [inst
                       for p in self.store.patients
                       for st in p.studies
                       for se in st.series
                       for inst in se.instances
                       if inst.has_unsaved_changes]
            if not unsaved:
                return

            named = ", ".join(
                # `sop_instance_uid` is `""` by dataclass default and can
                # be `None` on a hand-built or partly-ingested instance.
                # `""` joins fine and names nothing ("Affected: ."); `None`
                # raises `TypeError` into the guard below and the warning
                # is lost outright -- for the graph most in need of one,
                # since an instance with no UID is the one a caller can
                # least easily find again.
                #
                # The fallback has to *locate*, not merely be joinable:
                # three instances rendered as "<unknown>, <unknown>,
                # <unknown>" tell the caller nothing.
                # `source_path` and not `file_path` -- redaction detaches
                # `file_path` (see the field in `entities.py`), and
                # redaction is exactly what leaves an instance dirty at
                # close. `instance_number` is `int = 0` and never `None`,
                # so the last arm is total and the chain cannot raise.
                i.sop_instance_uid or i.source_path
                or f"<unidentified instance {i.instance_number}>"
                for i in unsaved[:3])
            if len(unsaved) > 3:
                named += f", and {len(unsaved) - 3} more"
            message = (
                f"Closing with {len(unsaved)} instance(s) holding unsaved "
                f"changes; they will not reach the store. Affected: "
                f"{named}. Call save(sync=True) before close() to keep "
                f"them.")
            get_logger().warning(message)
        except Exception:  # pylint: disable=broad-except
            # A diagnostic that cannot run is a diagnostic that is
            # missing, which is what the caller had before this existed.
            # A diagnostic that raises is a close() that leaks an
            # executor.
            get_logger().debug(
                "Could not check for unsaved instances during close().",
                exc_info=True)

    def save(self, sync: bool = False):
        """
        Persist the current session state to the store.

        Without `sync=True`, the save is queued and this method returns
        before the save is written, so a failure is not raised here. The
        failure is logged at ERROR, and the next call that drains the queue
        then hears it. `audit()`, `redact()`, `lock_identities()` and
        `lock_identities_batch()` run the failed save again themselves and
        raise what it raises. A failure that has passed heals there
        silently. `save(sync=True)`, `export()` and `compact()` save the
        session themselves and raise the same way.

        A session can close, or its process can exit, with a failed
        background save that no later save healed. Then one `ERROR` audit
        row keyed `SESSION` is written, so a later session's report on the
        store grades `REVIEW_REQUIRED` (#941).

        Args:
            sync (bool): If True, block until the save is complete. A
                synchronous save first waits for the persistence manager's
                queue, and never returns early: a background save that
                does not finish blocks it.

        Raises:
            ValueError: With `sync=True`, before anything is stored, when
                an instance with unsaved changes holds a SOP Instance UID
                that is not a `str` (#721); when a Patient ID, Study
                Instance UID or Series Instance UID is not a `str` (#949),
                or is a `str` that is empty or blank (#994); or when two
                instances, saved or not, hold one SOP Instance UID (#993).
                The message gives counts and no value.
        """
        if sync and hasattr(self, 'store_backend'):
            get_logger().info("Saving session (Synchronous)...")
            # `_wait()`, not `flush()` (#941): `flush()` would first run a
            # background save that failed, over this same list as it
            # stands, and raise what it raises. This call is about to
            # make that very save itself, so running it through `flush()`
            # first would save the session twice when the failure has
            # passed, and raise the same exception one call earlier when
            # it has not. On return this save has written everything that
            # one would have, so the manager forgets it.
            if hasattr(self, 'persistence_manager'):
                self.persistence_manager._wait()
            self.store_backend.save_all(
                self.store.patients, prune_absent_patients=True)
            if hasattr(self, 'persistence_manager'):
                self.persistence_manager._forget_failed_save()
        elif hasattr(self, 'persistence_manager'):
            # The session owns the whole store, so rows for patients it no
            # longer holds are stale -- including the pre-anonymisation row
            # of a patient whose identifier has since changed.
            self.persistence_manager.save_async(
                self.store.patients, prune_absent_patients=True)

    def _restart_executor(self, max_workers=None, *, broken=None):
        """Replace a broken shared process pool.

        `ingest()` calls this, with `broken=`, after a worker of the shared
        pool ended, so a later `ingest()` runs on a working pool. Work
        still queued on the old pool is cancelled, so a healthy resize
        must go through `_ingest_executor()` instead. Thread-safe.

        Args:
            max_workers (int, optional): The new pool's width. Defaults to
                `ISOCENTER_MAX_WORKERS`, else one per CPU, read now.
            broken (concurrent.futures.Executor, optional): The pool the
                caller saw break. When given, the pool is replaced only if
                it is still the session's.

        Raises:
            OSError: When the new pool cannot be built; the session keeps
                the pool it had.
        """
        # `broken` makes the swap a compare-and-swap: two `ingest()` calls
        # on two threads share the pool, so both see it break and both
        # call this; without the check the second would shut down the
        # replacement the first had just built. The check and the swap are
        # one critical section under `_ingest_lock`; the log line and the
        # teardown run after it is released. The replacement is built
        # before the old pool is retired, so a constructor that raises
        # `OSError` (EMFILE, ENOMEM) leaves the session as it was.
        if max_workers is None:
            # Not the stdlib's `None`, which is one per CPU. An OOM restart
            # that widened the pool back past `ISOCENTER_MAX_WORKERS`
            # would undo the setting at exactly the moment memory is short.
            max_workers = resolve_max_workers()
        with self._ingest_lock:
            if broken is not None and self._executor is not broken:
                # Another caller has replaced the pool that broke already;
                # the one here now is live.
                return
            # Re-init through the one helper construction uses: an OOM
            # recovery must not quietly downgrade the pool to fork, nor
            # drop the worker setup construction resolved.
            replacement = new_spawn_process_pool(max_workers)
            retired, self._executor = self._executor, replacement
            # The recorded width follows every swap. A restart
            # that narrowed the pool for an OOM recovery and left this at
            # the old number would make the next `ingest()` either
            # rebuild for nothing or -- with the variable narrowed to
            # match -- skip the rebuild it needed and run at the recovery
            # width in silence.
            self._executor_width = max_workers
        get_logger().warning(f"Restarting ProcessPoolExecutor (max_workers={max_workers})...")
        if retired:
            try:
                # This kills nothing, and waits for the shutdown lock, which
                # a broken pool's manager thread holds until every worker has
                # ended. `run_parallel` SIGKILLed any worker that outlived
                # the pool's SIGTERM before `ingest()` heard of the break
                # (`_end_broken_pool_stragglers`, #796).
                retired.shutdown(wait=False, cancel_futures=True)
            except (RuntimeError, OSError) as exc:
                # The executor is being replaced regardless; a failure to
                # shut the old one down is worth a line in the log, not a
                # crash.
                get_logger().debug("Could not shut down prior executor: %s", describe_exception(exc))

    @contextlib.contextmanager
    def _ingest_executor(self):
        """The shared pool for one `ingest()`, at the width asked for now.

        A context manager. `ISOCENTER_MAX_WORKERS` is re-read on entry and the
        pool is rebuilt when the width has changed; an unchanged width costs
        nothing. When another `ingest()` of this session is already running on
        the pool, a changed width is logged as a WARNING and this call runs on
        the pool as it stands. Thread-safe.

        Yields:
            concurrent.futures.ProcessPoolExecutor: The pool to dispatch on.
            Use it rather than re-reading `self._executor`.

        Raises:
            OSError: When a rebuild cannot create the new pool; the session
                keeps the pool it had.
        """
        # A peer ingest is never disturbed. The pool is the only thing two
        # concurrent ingests share. Cancelling the peer's futures (what
        # `_restart_executor()` does for a broken pool) would drop the files it
        # has not started with nothing raised; `shutdown(wait=True)` would make
        # a public method wait out the peer's whole ingest; a second pool
        # beside the first doubles the process count on a box whose operator is
        # narrowing workers because memory is short.
        #
        # The check, the swap and the snapshot are one critical section, and
        # the dispatch uses the snapshot: split, a peer can read the old pool,
        # this call shuts it down, and the peer's `map()` raises `cannot
        # schedule new futures after shutdown`.
        #
        # The replacement is built before the old pool is retired, and the
        # counter moves after the swap. A rebuild can raise `OSError` (EMFILE,
        # ENOMEM), the failure mode of the memory-short machine being narrowed.
        # Built first, nothing has been mutated when it raises. Retired first,
        # `self._executor` would point at a dead pool and, with the width left
        # stale, every later `ingest()` would fail. The counter moves after the
        # swap because an exception before the `try` escapes `__enter__` and
        # the `finally` never runs; a counter left at 1 is a phantom peer that
        # blocks every later resize. Building first does not double the process
        # count: a `ProcessPoolExecutor` spawns no worker until the first task
        # is submitted, and the retirement completes before this call
        # dispatches anything.
        #
        # Neither the log lines nor the teardown run under `_ingest_lock`:
        # `shutdown(wait=True)` under it would block every later `ingest()`
        # behind a wedged worker, and a logging handler takes its own lock,
        # which `_ingest_lock` is never held across. The `try` begins the
        # instant the lock is released, so everything between the increment and
        # the decrement is inside it; only the snapshot, which cannot raise,
        # sits between the increment and the release.
        requested = resolve_max_workers()
        retired = None
        resized = None
        skipped = None
        with self._ingest_lock:
            # Not `- 1` after an increment: the increment is below, after
            # the fallible rebuild.
            peers = self._ingests_in_flight
            if requested != self._executor_width:
                if peers:
                    skipped = (requested, self._executor_width, peers)
                else:
                    replacement = new_spawn_process_pool(requested)
                    resized = (self._executor_width, requested)
                    retired, self._executor = self._executor, replacement
                    self._executor_width = requested
            self._ingests_in_flight += 1
            executor = self._executor

        try:
            if skipped:
                get_logger().warning(
                    "ISOCENTER_MAX_WORKERS asks for %s worker(s) and "
                    "this session's shared process pool has %s, but "
                    "%s other ingest() is already running on that "
                    "pool in this session, so this ingest() ran at "
                    "%s. Resizing the pool now would cancel the "
                    "files the other ingest() has not started yet. "
                    "The next ingest() that starts with no other "
                    "ingest() in flight is built at %s.",
                    skipped[0], skipped[1], skipped[2], skipped[1],
                    skipped[0])
            elif resized:
                get_logger().info(
                    "Resizing the session's shared process pool from "
                    "%s to %s worker(s): ISOCENTER_MAX_WORKERS has "
                    "changed since the pool was built.",
                    resized[0], resized[1])
                self._retire_shared_executor(retired)
            yield executor
        finally:
            with self._ingest_lock:
                self._ingests_in_flight -= 1

    def _retire_shared_executor(self, executor):
        """Shut a swapped-out shared pool down, waiting for its workers and
        cancelling nothing.

        The caller must have established that no `ingest()` is running on it.

        Args:
            executor (concurrent.futures.Executor): The pool to retire, or None
                to do nothing. Passed in because `self._executor` is already
                the replacement by the time this is called.
        """
        if not executor:
            return
        try:
            # For a pool that broke while idle: `shutdown()` takes the lock
            # its manager thread holds until every worker has ended (#796).
            _end_broken_pool_stragglers(executor)
            executor.shutdown(wait=True)
        except (RuntimeError, OSError) as exc:
            # The pool has been replaced regardless; a failure to shut
            # the old one down is worth a line in the log, not a crash.
            get_logger().debug("Could not shut down the prior shared "
                               "executor: %s", describe_exception(exc))

    def release_memory(self):
        """
        Release cached pixel and waveform data from every instance.

        Each instance goes through `Instance.unload_pixel_data()`, with its
        precondition. So an array replaced through `set_pixel_data()` and
        not since written is kept. An array changed **in place** is not
        tracked, so it is dropped here, and the next `get_pixel_data()`
        returns the frame from before the change. Only an array that a save
        has already written can be changed in place, because a frame read
        from a file or from the store is read-only.

        Cached waveform samples are int16 of shape (num_samples,
        num_channels): about 80 KB for a 10-second 12-lead, about 104 MB
        for a 24-hour 3-channel Holter.

        Its progress bar follows `ISOCENTER_SHOW_PROGRESS`.
        """
        self._release_memory(show_progress=True)

    def _release_memory(self, show_progress: bool):
        """`release_memory()`, with the caller's `show_progress`.

        `_export_dicom` calls this so `export(show_progress=False)` draws no
        "Releasing Memory" bar.

        Args:
            show_progress (bool): Whether to draw the progress bar.
        """
        # Private so the public method keeps its frozen, parameterless
        # signature.
        get_logger().info("Releasing memory (RAM cleanup)...")
        count = 0
        pixels_freed = 0
        waveforms_freed = 0
        instances_freed = 0

        # Count total instances first for progress bar
        total_instances = sum(len(se.instances)
                              for p in self.store.patients for st in p.studies for se in st.series)

        if total_instances == 0:
            return

        with progress_bar(total=total_instances, show=show_progress,
                          desc="Releasing Memory", unit="inst") as pbar:
            for p in self.store.patients:
                for st in p.studies:
                    for se in st.series:
                        for inst in se.instances:
                            count += 1
                            # Both unloads report True when there was
                            # nothing cached, so the return value alone
                            # cannot tell "released" from "there was
                            # none". Counting it as freed would report
                            # every instance in a session holding nothing
                            # as reclaimed.
                            had_pixels = inst.pixel_array is not None
                            had_waveform = inst.waveform_array is not None

                            # `unload_pixel_data`, deliberately: an array
                            # replaced through `set_pixel_data()` and not
                            # yet written is refused here and stays
                            # resident. Do not "optimise" this to
                            # `discard_pixel_data()`; that would free more
                            # memory by throwing away pixels no one else
                            # holds.
                            #
                            # An array mutated in place is not tracked,
                            # so it is still dropped here silently --
                            # the limit `unload_pixel_data()`'s own
                            # docstring states.
                            gave_pixels = inst.unload_pixel_data() and had_pixels
                            gave_waveform = (inst.unload_waveform_data()
                                             and had_waveform)

                            pixels_freed += 1 if gave_pixels else 0
                            waveforms_freed += 1 if gave_waveform else 0
                            if gave_pixels or gave_waveform:
                                instances_freed += 1
                            pbar.update(1)

        get_logger().info(
            f"Memory release complete. Freed {instances_freed}/{count} "
            f"instances (pixels: {pixels_freed}, waveform samples: "
            f"{waveforms_freed}).")
        if instances_freed > 0:
            print(f"Memory Cleanup: Released {pixels_freed} pixel arrays and "
                  f"{waveforms_freed} waveform arrays from RAM.")

    def compact(self):
        """
        Rewrite the pixel sidecar (`_pixels.bin`) to reclaim the space of
        frames no instance references, and point every loader at the new
        offsets.

        This is an expensive I/O operation. It starts with
        `save(sync=True)`, so it waits for a background save that is running.

        Two behaviours are contract, observable from any thread of this
        session:

        1. It **raises** `RuntimeError` while a `redact()` or `ingest()`
           pass is open on the same store. The check comes first, before
           the leading save, so a refused call has done nothing.
        2. A `redact()` or `ingest()` that starts while it is saving or
           rewriting **waits**, bounded by 180 s, and then proceeds.

        Every frame writer, and this method for the whole rewrite, holds a
        cross-process lock beside the sidecar, so a frame written while
        compaction runs lands in the compacted file. A writer that cannot
        take the lock within 180 s raises `RuntimeError`. A background save
        that expires this way is logged as `Background save failed`, and its
        instances stay unsaved for the next save.

        The rewrite holds the lock for its whole length, about 0.2 s per GB
        on local SSD. A `close()` whose persistence worker is queued behind
        a compaction longer than 30 s reports that worker as wedged.

        Raises:
            RuntimeError: In three cases: while a `redact()` or `ingest()`
                pass is open on this store, when a save is still queued on
                the persistence manager after the leading save, or when the
                sidecar lock cannot be taken within 180 s.
            ValueError: From the leading save, before anything is
                rewritten, in the cases `save()` lists: a key or SOP
                Instance UID that is not a `str`, a key that is empty or
                blank (#994), or two instances holding one SOP Instance UID
                (#993).
        """
        if hasattr(self, 'store_backend'):
            print("Beginning Sidecar Compaction (this may take a while)...")

            # The refusal comes FIRST, before the leading save,
            # holding nothing, and is held through the rewire. Placed
            # between the save and the rewrite, it would admit a pass
            # that opens after the save's rows are written and closes
            # before the rewrite, with its `instances` rows on the old
            # UIDs and its blob rows on the regenerated ones (`redact()`
            # does not save at its end), and `_read_blob_index`'s
            # EXISTS predicate would reclaim every worker frame. Taken
            # here, a pass opening at any point of this method waits at
            # its own SH until the rewire is done. `LOCK_NB`: the
            # refusal is an answer, not a wait. Lock order
            # stays acyclic -- EX holding nothing, then the gate via
            # site 6 and below; passes take SH holding nothing; nothing
            # takes the pass-lock under the gate.
            with self.store_backend._refuse_while_pass_open():
                # 1. Sync DB so compaction knows true state
                self.save(sync=True)

                # The pending-save check, between the save and the
                # rewrite. What it does NOT cover: `has_pending_saves()`
                # reads the persistence manager's queue and in-flight set,
                # so a `save(sync=True)` on another thread and a
                # redaction's `persist_pixel_data` are both invisible to
                # it. The gate
                # and the pass-lock are what stop that population.
                if (hasattr(self, 'persistence_manager')
                        and self.persistence_manager.has_pending_saves()):
                    raise RuntimeError(
                        "compact() requires that no pending save be "
                        "outstanding: a background save writing pixel "
                        "state while the sidecar is rewritten leaves "
                        "loaders on offsets that no longer exist. Flush "
                        "the persistence manager and stop other writers "
                        "first.")

                # The gate, taken AFTER the leading save above --
                # that save runs site 6 on this thread and would deadlock
                # against a gate already held -- and released only after
                # the rewire below: release it at the end of
                # `compact_sidecar()` and a writer slipping in before
                # `_rewire_sidecar_loaders` has a correct loader
                # overwritten from a map computed before its write
                # existed. `compact_sidecar()` itself is not gated, so
                # this method is the only place the hold and the rewire
                # are tied together.
                with self.store_backend._hold_sidecar_gate():
                    self._compact_under_gate()

        else:
            print("Persistence backend does not support compaction.")

    def _compact_under_gate(self):
        """`compact()`'s rewrite and rewire; the caller holds the gate."""
        # 2. Compact and get updates
        # Returns Dict[sop_instance_uid, (new_offset, new_length)]
        updates = self.store_backend.compact_sidecar()

        # compact_sidecar's uid_map is pixels-only by design: it is keyed
        # by UID alone, so a waveform entry would be handed to a pixel
        # loader. Waveform offsets are re-read from the blob table
        # instead -- they moved in the same rewrite, and a loader left on
        # a pre-compaction offset reads the wrong bytes or runs off the
        # end of the file.
        wave_updates = self.store_backend.get_blob_refs('waveform')

        # Nested pixel payloads are in exactly the same position, and
        # cannot ride `updates` for a sharper version of the same
        # reason: that map is keyed by UID alone, and one instance can
        # carry a bare `pixels` blob plus a row per icon. Keyed
        # `(uid, kind)` instead.
        nested_updates = self.store_backend.get_nested_pixel_refs()

        if not updates and not wave_updates and not nested_updates:
            # Since #996 this is reached after a real rewrite too: a store
            # with no live frame still has its unnamed bytes reclaimed, so
            # say what is true in both cases, not "no changes".
            print("Compaction finished: no live frame, so no loader moved.")
            return

        # 3. Patch In-Memory Instances (Preserve References)
        print(f"Updating {len(updates)} in-memory instances...")
        count = self._rewire_sidecar_loaders(updates, wave_updates,
                                             nested_updates)

        print(f"Patched {count} active objects.")

    def _rewire_sidecar_loaders(self, updates, wave_updates,
                                nested_updates=None) -> int:
        """Point every in-memory sidecar loader at its post-compaction bytes.

        Takes `store_backend._pixel_swap_lock` per instance, around that
        instance's rebinds; the caller must not hold `_memory_lock` or
        `_audit_write_lock`.

        Args:
            updates (dict): `{sop_instance_uid: (offset, length)}` for pixels,
                as `compact_sidecar()` returns it.
            wave_updates (dict): The same for waveforms, read from the blob
                table because `compact_sidecar`'s map is pixels-only.
            nested_updates (dict): `{(uid, kind): (offset, length)}` for nested
                pixel payloads; one instance can carry several.

        Returns:
            int: How many loaders were rebound.
        """
        # The lock is taken per instance, around all its rebinds together:
        # `offset` and `length` are two assignments, and a reader landing
        # between them gets the wrong bytes or runs off the end of the sidecar.
        # Per instance rather than once around the loop because the offset map
        # is fully in hand before the loop starts, so the critical section
        # never spans a sqlite read. The lock is a leaf here: nothing is
        # acquired inside it.
        count = 0
        swap_lock = self.store_backend._pixel_swap_lock

        # We must traverse the whole graph.
        # DicomStore doesn't index by UID (yet).
        for p in self.store.patients:
            for st in p.studies:
                for se in st.series:
                    for inst in se.instances:
                        pixel_ref = updates.get(inst.sop_instance_uid)
                        # Note: a `_pixel_loader` of None (e.g. an
                        # instance loaded from its original DICOM file)
                        # does not use the sidecar, so there is nothing
                        # to update. Anything that was persisted has a
                        # loader, because `persist_pixel_data` creates
                        # one.
                        pixel_due = (
                            pixel_ref is not None
                            and isinstance(inst._pixel_loader,
                                           SidecarPixelLoader))

                        # Waveform loaders are patched from the blob
                        # table, not from `updates`: see the note in
                        # compact().
                        wave_ref = wave_updates.get(inst.sop_instance_uid)
                        wave_due = (
                            wave_ref is not None
                            and isinstance(inst._waveform_loader,
                                           SidecarWaveformLoader))

                        # Rebound under the same lock as the other two,
                        # for the same reason: `offset` and `length` are
                        # two assignments and a reader landing between them
                        # gets the wrong bytes or runs off the end of the
                        # sidecar.
                        nested_due = []
                        if nested_updates:
                            for key, ref in inst._nested_pixel_refs.items():
                                path, terminal_tag = key
                                moved = nested_updates.get((
                                    inst.sop_instance_uid,
                                    serialize_blob_kind(
                                        'pixels', path, terminal_tag)))
                                if moved is not None:
                                    nested_due.append((ref, moved))

                        if not pixel_due and not wave_due and not nested_due:
                            continue

                        with swap_lock:
                            if pixel_due:
                                # Deliberately does NOT clear
                                # `_pixel_array_unwritten`: compaction
                                # rewrites where a frame lives, not which
                                # frame it is, so a resident array that had
                                # diverged from the stored one still has
                                # diverged. Clearing here would make an
                                # unwritten array look saved because the
                                # sidecar was tidied.
                                inst._pixel_loader.offset = pixel_ref[0]
                                inst._pixel_loader.length = pixel_ref[1]
                                count += 1
                            if wave_due:
                                inst._waveform_loader.offset = wave_ref[0]
                                inst._waveform_loader.length = wave_ref[1]
                                count += 1
                            for ref, moved in nested_due:
                                ref.offset, ref.length = moved
                                count += 1

        return count

    def reconcile_private_tags(self) -> int:
        """Delete stored private-tag rows that the store's core attributes do not hold.

        A repair for a store de-identified before 0.9.1, whose stripped
        private tags come back when it is opened.

        It does three things:

        - It deletes every `instance_attributes` row whose tag is absent
          from its instance's stored core attributes.
        - It removes the same tags from the in-memory graph.
        - It writes one `RECONCILE_PRIVATE` audit row per affected instance.

        The graph edit advances no revision. Afterwards, the store and the
        graph agree, nothing reads as unsaved, and stored PHI statuses are
        kept.

        **Call it only for a store you know was de-identified before
        0.9.1.** In a store that keeps its private tags
        (`remove_private_tags: false`, saved by 0.9.1 or later), those rows
        are the private data, and this method deletes all of them. If you
        are not sure, run `anonymize()` and `save()` instead, because a save
        removes the rows of tags that the graph no longer holds. Nothing
        makes this choice automatically.

        Returns:
            int: The number of `instance_attributes` rows deleted, not
            tags. A value with multiplicity 3 is three rows, and a tag that
            holds an empty value is one row. 0 means that nothing changed.
        """
        rows_deleted, dropped = self.store_backend.reconcile_private_tags()
        if not dropped:
            get_logger().info(
                "reconcile_private_tags: nothing to reconcile; every "
                "stored private row matches the core attributes.")
            return 0

        by_uid = {
            inst.sop_instance_uid: inst
            for p in self.store.patients
            for st in p.studies for se in st.series for inst in se.instances}
        for uid, tags in dropped.items():
            inst = by_uid.get(uid)
            if inst is not None:
                for tag in tags:
                    inst.attributes.pop(tag, None)
            self.store_backend.log_audit(
                action_type="RECONCILE_PRIVATE",
                entity_uid=uid,
                details=(
                    f"Dropped stored private tag(s) {', '.join(tags)}: "
                    f"absent from the instance's core attributes, so a "
                    f"pre-0.9.1 session never saw or exported them. "
                    f"Explicitly requested via "
                    f"reconcile_private_tags()."))

        get_logger().warning(
            f"reconcile_private_tags: dropped {rows_deleted} stored "
            f"private-tag row(s) across {len(dropped)} instance(s). "
            f"This is the opt-in repair for a store de-identified "
            f"before the 0.9.1 upgrade; if this store was meant to "
            f"keep its vendor block, restore from backup and do not "
            f"call this again.")
        return rows_deleted

    def examine(self):
        """Prints a summary of the session contents and equipment."""
        get_logger().info("Generating inventory report.")

        # 1. Object Counts
        n_p = len(self.store.patients)
        n_st = sum(len(p.studies) for p in self.store.patients)
        n_se = sum(len(st.series) for p in self.store.patients for st in p.studies)
        n_i = sum(len(se.instances)
                  for p in self.store.patients for st in p.studies for se in st.series)

        # 2. Equipment Grouping
        eq_counts = {}  # (man, model) -> count

        for p in self.store.patients:
            for st in p.studies:
                for se in st.series:
                    for _ in se.instances:
                        if se.equipment:
                            key = (se.equipment.manufacturer, se.equipment.model_name)
                            eq_counts[key] = eq_counts.get(key, 0) + 1

        print(f"\nInventory Summary:")
        print(f" Patients:  {n_p}")
        print(f" Studies:   {n_st}")
        print(f" Series:    {n_se}")
        print(f" Instances: {n_i}")

        print(f"\nEquipment Inventory:")
        if not eq_counts:
            print(" No equipment metadata found.")
        else:
            for (man, mod), count in sorted(eq_counts.items()):
                print(f" - {man} - {mod} (Count: {count})")

    # =========================================================================
    # INGESTION
    # =========================================================================

    def _save_after_a_raised_ingest(self, exc: BaseException, linked: int):
        """Save the files an `ingest()` linked before it raised `exc` (#666).

        Called by `ingest()` after its pass-lock is released, then
        `ingest()` re-raises `exc`. With nothing linked it does nothing:
        no save and no log line. Otherwise it saves the whole graph and
        logs one `WARNING` line naming the exception and the count. It
        writes no audit row: an interruption is not a fact about the data
        in the store, and a row would cost every interrupted-then-resumed
        run its PASS (owner ruling of 2026-11-25 on #666).

        A save that raises an `Exception` is logged in one `WARNING` line,
        and the same sentence is added to `exc` as a note, so the caller
        still gets `exc`. Anything else the save raises (a second Ctrl-C)
        is not caught, and carries `exc` as its `__context__`.

        Args:
            exc (BaseException): What `ingest()` raised.
            linked (int): How many files this `ingest()` linked.
        """
        if not linked:
            return
        name = type(exc).__name__
        try:
            self.save(sync=True)
        except Exception as save_exc:  # pylint: disable=broad-except
            sentence = (
                f"ingest() raised {name} after linking {linked} file(s), "
                f"and saving them failed ({describe_exception(save_exc)}); "
                "they are not saved. Call save() to try again before "
                "close().")
            get_logger().warning(sentence)
            exc.add_note(sentence)
            return
        get_logger().warning(
            "ingest() raised %s after linking %d file(s); they were saved. "
            "Ingest the folder again to read the rest: files already in the "
            "store are skipped.", name, linked)

    def ingest(self, directory: str):
        """
        Ingest every DICOM file under a directory into the session store.

        It walks `directory` recursively, reads each DICOM file into the
        Patient -> Study -> Series -> Instance hierarchy, and saves the
        session when it finishes.

        A file that cannot be ingested does not raise. It is counted in the
        returned summary, and it gets an `ERROR` audit row that names the
        path and the reason. That row bars a `PASS` grade. Check the return
        value, because a run that rejected files completes normally.

        A file can be refused after its pixels or waveform samples were read
        (`Linkage Failed`). Such a file may leave them in the sidecar as dead
        space until `compact()`, which reclaims them in a store that holds
        at least one instance (#943). Such a file has no row but its
        `ERROR`, and nothing of it is in the session: the rows its header
        owes (a `WARNING` for HighBit other than BitsStored - 1, say) are
        written only for a file that is linked (#997, #995).

        **An ingest that raises.** Ctrl-C, or a failure of the worker
        pool that is not a dead worker, raises out of this call. The files
        it had linked before that are saved first, with their rows, and one
        `WARNING` line names the exception and the count. Then the same
        exception is raised (#666). Call `ingest()` on the folder again to
        read the rest: the files already in the store are skipped. When the
        call had linked nothing, nothing is saved or logged. When the save
        fails, the exception is raised with a note that names the failure,
        and the files are not saved. No audit row is written for an
        interruption. An interrupt can leave these:

        - A Ctrl-C between the moment a file's rows are written and the
          moment it is linked: the rows of a file the store does not hold.
          They bar a `PASS` grade, and the next ingest reads the file and
          writes its rows again.
        - A Ctrl-C after a file is linked and before it is counted: when
          this call counted another file, the save stores this one too,
          with its rows. Otherwise nothing is saved, and `close()` drops
          it with a `WARNING`.
        - A Ctrl-C while a file's study moves from a patient with no
          Patient ID onto one with that ID: the save can store a patient
          with no studies.
        - The frame of a file read and not linked stays in the sidecar
          until `compact()`.

        **A file linked by something that is not one text value.** A file
        is linked by its SOP Instance UID, Study Instance UID, Series
        Instance UID and Patient ID. A file is rejected as above when it
        holds two values in any of them (#747). It is also rejected when it
        states a VR for one of them that is not text (`OB`, `US`, `DS`,
        `SQ` and the like, in an Explicit VR file, #1022). Only that file is
        rejected. Its reason names the element and the count or the VR,
        never a value, and nothing of the file is in the sidecar.
        Until #1022, a SOP Instance UID or Patient ID under such a VR made
        this call raise `ValueError` from its save and store nothing.

        **Hidden files.** A file that the walk of `directory` finds, whose
        name starts with `.` (`.DS_Store`, AppleDouble `._*`), is not read.
        It is counted in `IngestSummary.hidden`, and the console summary
        prints the count, with no audit row. A directory whose name starts
        with `.` is walked, and a file named directly as `directory` is
        read whatever its name.

        **A file that ends the worker process reading it** (the
        out-of-memory killer, a decoder crash, `SIGKILL`) is read again
        alone on a fresh worker. It is rejected only if it ends that worker
        too. Files already read are kept. A death that does not recur costs
        no file and logs one `WARNING` line.

        When a worker ends, the pool's other workers are sent `SIGTERM`. A
        worker that is still running 10 s after `ingest()` finds the pool
        broken is sent `SIGKILL`, and one `WARNING` line names it. A worker
        of a script that handles `SIGTERM` can be such a worker. If fresh
        workers cannot run at all, every file left is rejected as "Not
        read", with a reason that names the usual causes (a script without
        the `if __name__ == "__main__":` guard among them). The call then
        returns. Any other failure of the worker pool raises.

        **Duplicate SOP Instance UIDs.** A file is declined when an
        instance in this session already holds its SOP Instance UID. That
        instance was ingested earlier in this call, by an earlier call, or
        loaded from the store. For a declined file:

        - the instance is kept
        - the file is not read into the store
        - the file is counted in `IngestSummary.declined`
        - a `WARNING` audit row names the UID, the file, and the file that
          the instance was ingested from

        An instance that the session already holds is always kept over a
        new file. Among files new to this call, the one whose path sorts
        first is kept, whatever order the filesystem lists them in. The sort
        is on the path string as walked (`os.path.join` of the directory and
        the name), which is the string that the `WARNING` row prints. A
        declined file is not recorded as imported, so a second ingest of the
        same folder declines it again.

        **A study another patient holds.** A file that carries a Patient ID
        is declined the same way, and in the same order, when a patient
        with a different Patient ID already holds its Study Instance UID
        (#745). Its `WARNING` row names the file and the instance, never a
        Patient ID. A file that carries the original ID of the patient whose
        study `anonymize()` renamed belongs to that patient, and is linked.
        A file with no Patient ID belongs to that patient too, and is linked.

        **Byte order.** A big-endian source's values in words wider than a
        byte (`OW`, `OL`, `OF`, `OD`, `OV` and the waveform samples) are
        stored little-endian, as its pixels are. A value that cannot be
        converted whole (a `UN` value, a length that is not a whole number
        of words, samples with no usable Waveform Bits Allocated) is kept as
        read, and it gets one `WARNING` audit row per element.

        **Environment.** `ISOCENTER_FORCE_THREADS` and
        `ISOCENTER_MAX_TASKS_PER_CHILD` have no effect, because ingest runs
        on the session's own process pool, which has no threads mode and
        never recycles a worker. When either is set, each call that has
        files to read logs one `WARNING`. `ISOCENTER_MAX_WORKERS` is read on
        every call, and the pool is rebuilt when the width has changed. An
        unchanged width rebuilds nothing. While another `ingest()` in this
        session is running on the pool, a changed width is reported in one
        `WARNING`, and this call runs at the pool's current width.

        **Concurrency.** `compact()` on any thread of this session raises
        while an ingest runs. While a `compact()` is saving or rewriting,
        this call waits (bounded, see `Raises`) and then proceeds. A file
        whose pixels cannot be written in that time is rejected like any
        other failed file, with an `ERROR` audit row that names the path
        and the reason.

        Args:
            directory (str): The path to the directory containing DICOM files.

        Returns:
            IngestSummary: How many files reached the store, and
            `(path, reason)` for each one that did not.

        Raises:
            RuntimeError: If the ingest cannot start within 180 s because a
                `compact()` is still saving or rewriting the sidecar.
            ValueError: From the closing save, in the cases `save()` lists,
                when the session already held an instance or owner the save
                refuses, such as two instances with one SOP Instance UID
                (#993) or a key that is empty or blank (#994). Ingest itself
                gives a file with no key a key of its own (#584).
            Exception: A failure of the worker pool that is not a dead
                worker, as the pool raised it, after the files this call
                linked are saved (see "An ingest that raises").
        """
        print(f"Ingesting from '{directory}'...")
        # The pass-lock, shared, around the import and not the
        # save after it. Ingest appends every
        # result's frames -- and commits the nested-icon and waveform
        # blob rows -- before the `instances` row that references them
        # exists, so a compaction inside this call would reclaim freshly
        # ingested frames as orphans. While this is held `compact()`
        # refuses; behind a running compaction this waits (bounded)
        # before the first worker is dispatched.
        # Outside the pass-lock, and entered before it: this re-resolves
        # `ISOCENTER_MAX_WORKERS` and rebuilds the shared pool when the
        # width has changed, and its own lock is never held while
        # the pass-lock is taken. The pool it yields is used as given --
        # `self._executor` is deliberately not read again below, so a
        # peer ingest that resizes between here and the dispatch cannot
        # pull this call's pool out from under it.
        #
        # `broken` receives that pool if a worker process of it ended
        # during the import. The import carries on by itself, on
        # pools of its own; the shared pool is replaced below, outside
        # both blocks, because `_restart_executor` takes `_ingest_lock`,
        # which is never taken with the pass-lock held.
        #
        # `linked` counts this call's links (#666), so that an ingest that
        # raises saves only when it linked something. Not
        # `has_unsaved_changes`, which also counts edits made before
        # this call.
        broken = []
        linked = []
        try:
            with self._ingest_executor() as executor:
                with self.store_backend._hold_pass_lock():
                    # Pass Sidecar Manager for eager pixel writing
                    summary = DicomImporter.import_files(
                        [directory],
                        self.store,
                        executor=executor,
                        sidecar_manager=self.store_backend.sidecar,
                        store_backend=self.store_backend,
                        on_executor_broken=broken.append,
                        on_linked=lambda: linked.append(1),
                        uid_root=self._uid_root())
        except BaseException as exc:
            # After both blocks have exited, where the save of a
            # completed ingest runs: never inside the pass-lock. The
            # broken-pool replacement below is not attempted on this
            # path; the next `ingest()` heals it.
            self._save_after_a_raised_ingest(exc, len(linked))
            raise

        self.save(sync=True)
        # Save first, then replace the pool -- not the natural order of
        # "fix the pool, then save". A rebuild that came first and raised
        # anything the guard below does not catch would skip this save,
        # and leave every instance the import linked unsaved with its
        # frames unreferenced in the sidecar. `OSError` is what the
        # constructor raises on a
        # box out of descriptors or memory (EMFILE, ENOMEM); the import
        # has completed and saved by then, so it is a log line, and the
        # next `ingest()` finds the pool broken at its first file and
        # heals through the same retry and this same call.
        if broken:
            try:
                self._restart_executor(broken=broken[0])
            except OSError as exc:
                get_logger().warning(
                    "A worker process of this session's shared ingest pool "
                    "ended during ingest(), and the pool could not be "
                    "replaced (%s). This ingest() completed and was saved; "
                    "the next ingest() reads on fresh pools of its own and "
                    "tries the replacement again.",
                    describe_exception(exc))

        # Calculate stats
        n_p = len(self.store.patients)
        n_st = sum(len(p.studies) for p in self.store.patients)
        n_se = sum(len(st.series) for p in self.store.patients for st in p.studies)
        n_i = sum(len(se.instances)
                  for p in self.store.patients for st in p.studies for se in st.series)

        print(f"Ingestion complete. Saved session state.")
        print("Summary:")
        print(f"  - {n_p} Patients")
        print(f"  - {n_st} Studies")
        print(f"  - {n_se} Series")
        print(f"  - {n_i} Instances")
        if summary.failed:
            # Declined files are new files this call read, so they are
            # in the total.
            new_files = summary.ingested + summary.failed + summary.declined
            print(f"  - {summary.failed} file(s) REJECTED -- ingested "
                  f"{summary.ingested} of {new_files} new files; see the "
                  f"returned IngestSummary.failures and the ERROR audit "
                  f"rows for the paths and reasons.")
        if summary.declined:
            print(f"  - {summary.declined} file(s) DECLINED -- see the "
                  f"returned IngestSummary.declined and the WARNING audit "
                  f"rows.")
        if summary.hidden:
            # A print line only: no log line, and no audit row, which
            # would cost every folder a Mac has touched its PASS (#795).
            print(f"  - {summary.hidden} file(s) whose name starts with '.' "
                  f"were not read; see IngestSummary.hidden.")

        return summary

    # =========================================================================
    # CONFIGURATION
    # =========================================================================

    def _uid_root(self) -> Optional[str]:
        """The root replacement UIDs are minted under (#858), or None.

        Judged at every use by the loader's rule
        (`config_manager.uid_root_in_force`), so a root assigned by hand
        that the loader would refuse is refused before anything is minted
        under it.

        Returns:
            Optional[str]: The root without a trailing period.

        Raises:
            ValueError: For a root the loader refuses.
        """
        return config_manager.uid_root_in_force(
            self.configuration.uid_root, "session.configuration")


    def _uid_roots(self, secret, *keyed) -> tuple:
        """The roots a replaced UID may be held under (#858, owner ruling
        R2 on X13a): the configuration's `uid_root`, None for `2.25.`, and
        every root this store already minted some of `keyed`'s UIDs under.

        Args:
            secret: The project secret, or falsy.
            *keyed: Collections (mappings or sets) whose keys are UIDs the
                graph holds.

        Returns:
            tuple: The roots, the one in force first.
        """
        from .privacy import _minted_roots  # pylint: disable=import-outside-toplevel
        uids = [uid for collection in keyed for uid in collection]
        return (self._uid_root(), None, *_minted_roots(uids, secret))
    def load_config(self, config_file: str):
        """
        Load a configuration file as the session's configuration.

        A load changes no data. `preview_config()` shows which instances
        its redaction rules match. `audit()`, `anonymize()` and `redact()`
        apply it.

        Args:
            config_file (str): Path to the YAML configuration file.

        Raises:
            FileNotFoundError: If `config_file` does not exist.
            ValueError: If the file fails validation: not `.yaml`/`.yml`,
                YAML syntax, a root that is not a mapping, a `version` this
                library does not read, a key the schema does not have at
                any level, a value of the wrong type, an unknown
                `privacy_profile` (including a `<profile>@<edition>` this
                version does not ship), an unknown `action`, a `phi_tags`,
                `date_jitter` or `machines` of the wrong shape, an invalid
                machine rule, or a `phi_tags` rule the pipeline cannot
                honour. After either error the configuration is exactly
                what it was before the call.
        """
        get_logger().info(f"Loading configuration from {config_file}...")
        print(f"Loading configuration from {config_file}...")

        # No `try`, and nothing assigned until the loader has returned: a
        # file that fails validation must raise and leave the policy the
        # session already had. The loader validates every shape it
        # returns, so the prints below cannot fail after the assignments
        # either and leave half of a failed file in the session.
        ((tags, rules, jitter, remove_private, base, burned_in_text),
         uid_root, options) = ConfigLoader._load_parts(config_file)

        self.configuration.phi_tags = tags
        self.configuration.rules = rules
        self.configuration.date_jitter = jitter
        self.configuration.remove_private_tags = remove_private
        # On every load, None included: a policy left from an earlier file
        # would OCR a store whose file never asked for it (#1108).
        self.configuration.burned_in_text = burned_in_text
        # On every load, None included: a root left from an earlier file
        # would mint under a root this file never named (#858).
        self.configuration.uid_root = uid_root
        # On every load, None for none: options left from an earlier file
        # would be claimed over rules this file did not resolve (#1135).
        self.configuration.profile_options = list(options) or None
        self.configuration.config_path = config_file
        # Both, on every load: the floor and `none` both leave
        # `privacy_profile` at None, and a flag set only when true would
        # still call a later `none` load the floor.
        floor = base is profiles.FLOOR
        self.configuration.privacy_profile = None if floor else base
        self.configuration._floor = floor
        # The file now holds what memory holds, so the next change that
        # stays in memory says so again. `auto_save` is not
        # assigned: it is the session's choice, and survives the load.
        self.configuration._file_in_sync = True

        get_logger().info(
            f"Loaded {len(self.configuration.rules)} machine rules and {len(self.configuration.phi_tags)} PHI tags.")
        print(
            f"Configuration Loaded:\n - Privacy Profile: {self.configuration._policy_base}\n - {len(self.configuration.rules)} Machine Redaction Rules\n - {len(self.configuration.phi_tags)} PHI Tags")
        print(
            f" - Date Jitter: {
                self.configuration.date_jitter['min_days']} to {
                self.configuration.date_jitter['max_days']} days")
        print(f" - Remove Private Tags: {self.configuration.remove_private_tags}")
        print("Tip: Run .audit() to check PHI, or .redact() to apply redaction.")

    def preview_config(self):
        """
        Runs a dry run of the currently loaded configuration.

        It checks the active redaction rules against the current session
        inventory, and prints a summary of the instances that the rules
        would affect (match). It does not change any data.
        """
        if not self.configuration.rules:
            get_logger().warning("No configuration loaded. Use .load_config() first.")
            print("No configuration loaded. Use .load_config() first.")
            return

        print("\n--- Dry Run / Configuration Preview ---")

        # We need the index to check matches
        # We instantiate the service just to query the index, not to modify
        service = RedactionService(self.store, self.store_backend)

        match_count = 0

        for rule in self.configuration.rules:
            serial = selector_label(rule_selector(rule)) if (
                "serial_number" in rule or "match" in rule) else "UNKNOWN"
            model = rule.get("model_name", "Unknown Model")
            zones = rule.get("redaction_zones", [])

            # The instances `redact()` would reach for this rule, by the
            # one predicate (`_targets_for`): `"*"` every series and `""`
            # the serial-less ones (#1108). A lookup of the literal serial
            # previewed a `"*"` rule as matching nothing.
            targets = (service._targets_for(rule)  # pylint: disable=protected-access
                       if "serial_number" in rule or "match" in rule else [])

            if targets:
                count = len(targets)
                match_count += count
                print(f"MATCH: '{serial}' ({model})")
                print(f"    - Found {count} images in current session.")
                print(f"    - Actions: Will apply {len(zones)} redaction zones.")
            else:
                print(f"NO MATCH: '{serial}'. Rule loaded, but no images found.")

        print(f"\nSummary: Execution will modify approximately {match_count} images.")
        print("---------------------------------------")

    def create_config(self, output_path: str):
        """
        Generates a unified configuration file (scaffold) in YAML format.

        It reads the session inventory, pre-fills redaction rules for any
        machine that the shipped knowledge bases recognise, adds the default
        PHI tag policy, and writes the result as commented YAML.

        Args:
            output_path (str): Where to write the generated YAML. A
                `.yaml` suffix is appended if missing.

        The `phi_tags` section names the session's own base, as `save()`
        does. It holds every rule that differs from the rules of that base,
        compared whole (#741). The file names the base as
        `privacy_profile: none` for a session under `none`, as the external
        file's path for an external profile, and as the pinned name for a
        built-in. The floor is the one exception. It is spelled
        `privacy_profile: basic@2026c`, with the research defaults as
        editable lines, and that loads to the same rules. The file loads to
        the session's `phi_tags`.

        Raises:
            ValueError: If `configuration.date_jitter` is a range that the
                loader would refuse in the file (#731). Also `save()`'s
                refusals: if `phi_tags` lacks a rule that its base supplies
                (#741), or if `output_path` is a file that declares a newer
                `version` minor than this library's (#784). Also if
                `configuration.burned_in_text` is a policy that the loader
                would refuse in a file (#1108). In each case, nothing is
                written.
            OSError: The write's own error, after it is logged (#741).
        """
        # First: the scaffold carries the range, and a range the loader
        # refuses would make a file that does not load (#731).
        config_manager._refuse_date_jitter_in_code(self.configuration.date_jitter)
        burned_in_text = config_manager._burned_in_text_policy(
            self.configuration.burned_in_text, "session.configuration")
        if not (output_path.endswith(".yaml") or output_path.endswith(".yml")):
            output_path += ".yaml"
            print(f"Note: Appending .yaml extension -> {output_path}")

        configuration = self.configuration
        # The session's own base, diffed whole by `save()`'s helper (#741).
        # The floor alone is spelled as its base profile, so the scaffold
        # shows the research defaults as lines to edit; it reloads to the
        # same rules, and so the same policy fingerprint. Every other base
        # is written as `save()` writes it. One name, read once, for the
        # line and the table diffed, so the file cannot name one table and
        # carry the overrides of another.
        # The options' rules are the base's too, and the scaffold names
        # them (#1135), as `save()` does.
        options = config_manager.profile_options_in_force(
            configuration.profile_options, "session.configuration")
        if configuration._floor and not configuration.privacy_profile:
            base = profiles.FLOOR_BASE
            base_rules = config_manager._policy_base_rules(
                base, False, options, configuration.date_jitter)
        else:
            base = configuration.privacy_profile or "none"
            base_rules = config_manager._policy_base_rules(
                configuration.privacy_profile, configuration._floor, options,
                configuration.date_jitter)
        # Before the machine scaffold and the write: a refusal writes
        # nothing.
        phi_tags = configuration._phi_tags_over(base_rules)

        machine_rules = self._scaffold_machine_rules()

        data = {
            # The module attribute, read now: one home for the number both
            # writers stamp.
            "version": config_manager.CONFIG_VERSION,
            "privacy_profile": base,
            "phi_tags": phi_tags,
            "date_jitter": self.configuration.date_jitter,
            "remove_private_tags": self.configuration.remove_private_tags,
            "machines": machine_rules + self.configuration.rules
        }
        # Carried when set (#1108), judged by the loader's rule first so
        # the scaffold loads; no line when there is no policy.
        if burned_in_text is not None:
            data["burned_in_text"] = burned_in_text
        if options:
            data["profile_options"] = list(options)

        if not machine_rules and not self.configuration.rules:
            print("No machines detected to scaffold.")

        # `save()`'s refusal, for the same reason (owner ruling on #895):
        # writing over a newer isocenter's file erases what it declared.
        config_manager._refuse_overwriting_a_newer_minor(output_path)
        try:
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(_render_config_yaml(data))

            get_logger().info(
                "Scaffolded Unified Config to %s (%d new machines)",
                output_path, len(machine_rules))
            print(f"Scaffolded Unified Config to {output_path}")
        except OSError as exc:
            # Logged, then raised, as `save()` raises (#741, owner ruling Q7
            # A): returning let a script go on as though the file existed.
            get_logger().error("Failed to write scaffold: %s", describe_exception(exc))
            raise

    def _scaffold_machine_rules(self) -> List[Dict[str, Any]]:
        """Build a redaction rule for every machine not already configured.

        Each machine is matched against the knowledge bases in priority order
        and annotated with a burned-in-annotation warning when its images
        declare one. A machine that matches nothing still gets an entry, with
        empty zones for the user to fill in.

        Returns:
            List[Dict[str, Any]]: One rule per unconfigured machine.
        """
        configured_serials = {
            rule.get("serial_number") for rule in self.configuration.rules}

        # Both knowledge bases are read once here, not inside the
        # per-machine loop.
        kb_machines = _load_redaction_knowledge_base()
        ctp_rules = _load_ctp_rules()

        service = RedactionService(self.store)
        scaffolded = []

        for equipment in self.store.get_unique_equipment():
            serial = equipment.device_serial_number
            if not serial or serial in configured_serials:
                continue

            matched = _match_machine_rule(equipment, kb_machines, ctp_rules)
            warning = self._burned_in_warning(service, serial)

            if matched:
                rule = dict(matched)      # never mutate the knowledge base
                if warning:
                    # Append: the KB comment says what to redact, the
                    # warning says the pixels need checking. Both matter.
                    rule["comment"] = f"{rule.get('comment', '')} {warning}".strip()
            else:
                rule = {
                    "manufacturer": equipment.manufacturer or "Unknown",
                    "model_name": equipment.model_name or "Unknown",
                    "serial_number": serial,
                    "redaction_zones": []
                }
                if warning:
                    rule["comment"] = warning

            scaffolded.append(rule)

        return scaffolded

    @staticmethod
    def _burned_in_warning(service, serial_number: str) -> str:
        """A warning when a machine's images declare burned-in annotations.

        Args:
            service (RedactionService): The service whose index lists the
                machine's instances.
            serial_number (str): The machine's Device Serial Number.

        Returns:
            str: The warning, or `""` when no image sets (0028,0301) to YES.
        """
        # (0028,0301) is the scanner's own claim that PHI is drawn into the
        # pixels. It is advisory -- absence proves nothing -- but its presence
        # means the zones need checking rather than trusting.
        flagged = sum(
            1 for inst in service.index.get_by_machine(serial_number)
            if isinstance(inst.attributes.get("0028,0301", "NO"), str)
            and "YES" in inst.attributes.get("0028,0301", "NO").upper())

        if not flagged:
            return ""
        return (f"WARNING: {flagged} images have 'Burned In Annotation' "
                f"flag. Verify pixel redaction.")

    # =========================================================================
    # AUDIT & ANALYSIS
    # =========================================================================

    def audit(self, config_path: str = None) -> "PhiReport":
        """
        Scan every patient in the session for PHI under a tag policy.

        The policy is the file at `config_path` when one is given, and
        otherwise `session.configuration.phi_tags`. The scan runs in
        parallel worker processes.

        Before the scan, two `Patient` objects that hold one Patient ID are
        merged into the one that was in the session first. So
        `store.patients` can get shorter, as after `anonymize()`.

        The scan records every status with the policy that it ran under.
        That is the configuration's policy, or, with `config_path`, that
        file's rules under this session's `remove_private_tags`. An entity
        whose status is unchanged but whose policy differs is recorded
        again, so the next `save()` writes it.

        Args:
            config_path (str, optional): Path to a configuration file
                whose PHI rules to scan with.

        Returns:
            PhiReport: The findings: iterable, indexable, and convertible
            with `to_dataframe()`.

        Raises:
            ValueError: If the file at `config_path` fails any check that
                `load_config()` makes. If the policy (that file's, or
                `configuration.phi_tags`) holds a rule that the pipeline
                cannot honour. With no `config_path`, if
                `configuration.date_jitter` is a range that the loader would
                refuse in a file (#731). In each case, it is raised before
                a project secret is created. Also, after the entry drain and
                before anything is scanned, if any instance's
                `sop_instance_uid` is not a `str` (None, or a value of
                another type); the message gives the count (#1038).
            RuntimeError: If patients that share a Patient ID were
                de-identified under different date-offset schemes, so they
                cannot be merged. It is raised after the policy is
                validated, and before anything is scanned or a project
                secret is created. Also on a store that holds dates shifted
                under a project secret that it no longer has.
                Also, after the scan began, if one patient's scan ran past
                `ISOCENTER_TASK_TIMEOUT` (600 s by default) in worker
                processes: every worker is stopped, and nothing is
                recorded, so every status stays as it was. The message
                names the bound, not the patient. Threads (the default on
                a free-threaded build) are not stopped.
            Exception: If a background `save()` failed and still fails. The
                entry drain runs that save again and raises what it raises
                (the store's named `TypeError` or `ValueError`, an
                `OSError`, the sidecar gate's `RuntimeError`), before
                anything is scanned. A failure that has passed is saved
                there, and nothing is raised (#941).
        """

        # A scan ENDS by advancing `_revision` on every entity it
        # touched (`_record_scan_results` -> `record_phi_status`), and
        # `save()` without `sync=True` returns with `save_all` still
        # running on the persistence manager's thread, for as long as
        # all of the save's pixel I/O. An instance
        # dirtied inside it is dropped from the frozen dirty set, left
        # dirty, and never saved -- `close()` shuts the manager down and
        # does not enqueue a save, so nothing says so. The documented
        # order in README and the quickstart is `save()` then `audit()`,
        # which is exactly this window.
        #
        # Entry is the right place ONLY because nothing inside `audit()`
        # enqueues a save. If that ever changes, this moves to
        # immediately before `_record_scan_results`.
        if hasattr(self, 'persistence_manager'):
            self.persistence_manager.flush()

        # After the drain, so a standing failed save is heard first (#941),
        # and before the scan records any status (#1038). A blind
        # `anonymize()` is refused here, under this call's name.
        _refuse_a_sop_uid_that_is_not_text(
            self.store.patients, "audit()", "scanned")

        # Default to current config
        tags_to_use = self.configuration.phi_tags

        if config_path:
            # The same loader, and the same exceptions, as `load_config`.
            # No fallback to reading the file as a plain tag list: a file
            # `load_config` refuses must be refused here too.
            tags_to_use, _, _, _, base, _ = ConfigLoader.load_unified_config(config_path)
            # The policy this scan runs with: the file's rules, and
            # the session's `remove_private_tags` -- the flag the inspector
            # below is given, not the file's -- under the file's base,
            # spelled by the helper the configuration spells its own with.
            policy = _scan_policy_for(tags_to_use,
                                      self.configuration.remove_private_tags,
                                      _policy_base_label(base))
        else:
            policy = self.configuration._scan_policy()
            # `configuration.phi_tags` can be assigned directly, which no
            # loader sees. The same refusal the loader raises, and before
            # the project secret below, so a refused policy leaves no new
            # secret in the store.
            validate_phi_policy(tags_to_use, "session.configuration.phi_tags")
            # Likewise `configuration.date_jitter` (#731): the range
            # `anonymize()` would shift by, judged as the loader judges a
            # file's, before the secret. With `config_path` the file's own
            # range was judged by the loader above.
            config_manager._refuse_date_jitter_in_code(self.configuration.date_jitter)

        # A SCRUB target naming `orgs` needs spaCy's model (#1130, R11):
        # refused here, after the policy is judged and before the merge,
        # the recorded policy, the project secret and any worker, so a
        # refused audit leaves the session as it was. Never at load.
        pixel_analysis._require_scrub_readers("audit", tags_to_use)

        # Two `Patient` objects holding one Patient ID are merged before the
        # scan, as `anonymize()` and a restore merge them. The scan
        # cannot see them as two: `_rehydrate_findings` binds a patient
        # finding by Patient ID, so every finding raised on either would
        # land on the last object, and both carry the same dedup key
        # `(uid, path, attr)`, so `anonymize()` would replace the ID on
        # one and leave the other's original in place. After the policy is
        # validated, so a refused policy leaves the pair as it was; before
        # `_audited_phi_tags` is recorded and before the project secret, so
        # a merge refused across date-offset schemes leaves neither a
        # policy no audit resolved (which the lock reads) nor a new secret
        # in the store. After the entry drain above, which
        # the merge's own `drain` repeats only when there is a pair. That
        # repeat is `_wait`, the wait alone: the entry drain is where a
        # failed background save is run again and raised (#941), and a
        # drain in the middle of the work is not.
        self.store._merge_patients_sharing_an_id(
            drain=(self.persistence_manager._wait
                   if hasattr(self, 'persistence_manager') else None))
        self._audited_phi_tags = tags_to_use

        # The project secret, once, in the parent, before any work: a
        # store holding dates shifted under a secret it no longer has
        # refuses here, with nothing scanned. After the config is resolved,
        # not before: on a store with no secret this call generates and
        # commits one, and a config that then raised would have left the
        # store changed by a call that did nothing. Read from the
        # store rather than held on the session, so no session can hold a
        # stale one. Workers get it by value in their tuple.
        uid_root = self._uid_root()
        project_secret = self.store_backend._project_secret_for_use()

        # Uses IsocenterConfiguration derived tags
        inspector = PhiInspector(config_tags=tags_to_use,
                                 remove_private_tags=self.configuration.remove_private_tags,
                                 project_secret=project_secret,
                                 uid_root=uid_root)
        if not inspector.phi_tags:
            # Reachable only when a config said `privacy_profile: none`
            # and listed no tags: a session with no config applies the
            # floor policy. The scan still runs the hardcoded
            # patient/study checks and the private-tag sweep.
            get_logger().warning(
                "PHI Scan Warning: No PHI tags defined (privacy_profile: none "
                "with no phi_tags). Only patient name, patient ID, study date "
                "and private tags will be checked.")

        get_logger().info("Scanning for PHI (Parallel)...")

        # Hybrid Approach:
        # Pass lightweight object CLONES to avoid "Assert left > 0" IPC error
        # AND to ensure we audit in-memory (unsaved) changes.
        worker_args = []
        for p in self.store.patients:
            # Strip pixels to reduce size
            light_p = self._make_lightweight_copy(p)
            worker_args.append((light_p, tags_to_use,
                                self.configuration.remove_private_tags,
                                project_secret, uid_root))

        # The time bound (#673, stage 2; owner ruling Q3 on X4). One task is
        # one patient, on `run_parallel`'s own process pool, where one
        # task's own time cannot be read: the bound is how long this call
        # waits on one result. Past it every worker is sent SIGKILL and the
        # call raises before anything is recorded. Never skip the patient
        # and go on: `_record_scan_results` stamps CLEARED on every entity
        # without a finding, so a patient not scanned would grade PASS. A
        # thread (3.14t's default) is not reached by the bound.
        bound = resolve_task_timeout()
        try:
            # `retry_alone=False`: under ISOCENTER_MAX_TASKS_PER_CHILD this
            # runs on the recycling pool, whose bound otherwise runs the
            # patient alone a second time and raises `_TaskDidNotFinish`,
            # which the arm below does not catch (review round 1 of X4).
            results = run_parallel(scan_worker, worker_args,
                                   desc="Scanning PHI", task_timeout=bound,
                                   retry_alone=False)
        except _RanPastTheBound as exc:
            raise RuntimeError(
                f"audit() did not finish: a patient's scan took longer than "
                f"the {bound:g} s bound (ISOCENTER_TASK_TIMEOUT), and every "
                f"worker process was stopped. Nothing was recorded. Set "
                f"ISOCENTER_TASK_TIMEOUT higher, or 0 for no limit.") from exc

        all_findings = []
        for findings in results:
            all_findings.extend(findings)

        # Rehydrate Entities!
        self._rehydrate_findings(all_findings)
        self._record_scan_results(all_findings, policy)
        self._scanned_policies[policy.fingerprint] = policy.base

        get_logger().info(f"PHI Scan Complete. Found {len(all_findings)} issues.")

        report = PhiReport(all_findings)
        # The policy the report's findings were raised under, for
        # `anonymize()` handed this report after a reopen, when the
        # entities it remediates carry no policy of their own. Private and
        # set here rather than a constructor argument, so `PhiReport`'s
        # shape is unchanged; a report rebuilt from its findings has none.
        report._scan_policy = policy
        # And the scan's tally, as the audit left it: a pass over
        # this report in a session that has no audit of its own -- the
        # report kept across `close()`, pickled or not -- settles against
        # a copy of it, demoting what it leaves unsettled as the same pass
        # would in this session, and gives the policy only to the entities
        # this scan raised under. A copy, not the session's object,
        # which this session's own passes drain.
        report._scan_tally = self._scan_tally.copy()
        return report

    def _audit_pre_1_0_id_less_groups(self):
        """Warn when the store holds a pre-1.0 group of ID-less files.

        Writes one count-only `WARNING` audit row and log line at every open
        when any patient's ID is `''` or `UnknownPatient`. Names no Patient ID
        and splits nothing.
        """
        # Before 1.0 ingest grouped every file with an empty Patient ID under
        # `''` and every file without one under `UnknownPatient`, so such a
        # patient may be several subjects. Splitting on open would give
        # already-shifted dates a second offset. An `UnknownPatient` group
        # shares one pseudonym and one offset and would otherwise grade PASS
        # silently. A real Patient ID `UnknownPatient` is counted too, which
        # "may" covers. Every open, not once: the row is about the store's
        # contents, and a report over any later session of this store has to
        # carry it.
        count = sum(1 for p in self.store.patients
                    if p.patient_id in ("", "UnknownPatient"))
        if not count:
            return
        detail = (f"{count} patient{' was' if count == 1 else 's were'} "
                  "grouped by a release before 1.0 from files with no Patient "
                  "ID and may be more than one subject; re-ingest their source "
                  "files into a new store to separate them.")
        get_logger().warning(detail)
        # The store's own path, absolute since #722, never
        # `self.persistence_file`: the three other notices about a store
        # from before 1.0 are keyed on `db_path`, and one store spelt two
        # ways in one audit log reads as two stores (owner ruling on the
        # review of #947).
        self.store_backend.log_audit(action_type="WARNING",
                                     entity_uid=self.store_backend.db_path,
                                     details=detail)

    def phi_status_summary(self) -> Dict[str, Counter]:
        """What the session currently knows about the PHI in each entity.

        It counts `PhiStatus` per level, as each entity stands now, not as
        the last scan left it. So an entity edited since it was scanned
        counts as UNSCANNED.

        Series are not counted, because the scan records a status on
        patients, studies and instances only.

        `redact()` is the one edit that keeps an instance's status. An
        instance that was REMEDIATED, CLEARED or IDENTIFIED before the pass
        reads the same after it, provided nothing but redaction's own
        writes changed it. See `PhiStatus`.

        A status is counted whatever policy it was recorded under.
        `phi_status_policy` names that policy. An `export()` of statuses
        recorded under a policy other than the one in force says so.

        Returns:
            Dict[str, Counter]: Keyed "patients", "studies", "instances".
            Each value is a Counter of PhiStatus to how many entities carry
            it.
        """
        summary = {"patients": Counter(), "studies": Counter(),
                   "instances": Counter()}

        for patient in self.store.patients:
            summary["patients"][patient.phi_status] += 1
            for study in patient.studies:
                summary["studies"][study.phi_status] += 1
                for series in study.series:
                    for instance in series.instances:
                        summary["instances"][instance.phi_status] += 1

        return summary

    def _record_scan_results(self, findings, policy):
        """Record what the scan concluded on every entity it scanned.

        Each patient, study and instance gets IDENTIFIED where a finding names
        it and CLEARED otherwise, at its current revision, so a later edit
        invalidates it. An instance also reads IDENTIFIED while its Series has
        a finding; one with no finding of its own is named on the tally's
        carried-only map (#777). Replaces the session's scan tally. Call it
        after rehydration: it needs the live objects, not worker copies.

        Args:
            findings (List[PhiFinding]): The rehydrated findings.
            policy (ScanPolicy): The policy the scan ran under.
        """
        # A Series has no status of its own (no store column, and nothing the
        # grade reads), so its instances bear its finding, and a Series finding
        # never acted on keeps the grade from PASS.
        from .remediation import _ScanTally

        # `is not None`, not truthiness: `''` is a Patient ID a store
        # written before 1.0 can hold, and a hand-built graph too (ingest
        # keys an ID-less subject on its study), and a
        # falsy filter would stamp such a patient CLEARED with its name
        # finding outstanding and let its instances through the safe
        # export. The same test in `_scan_before_export` and `_ScanTally`.
        identified = {f.entity_uid for f in findings if f.entity_uid is not None}
        # Keyed on the same scan-time uids as `identified`, and replaced
        # by every audit, so a new report settles against its own scan.
        self._scan_tally = _ScanTally(findings)

        series_identified = {f.entity_uid for f in findings
                             if f.entity_type == "Series" and f.entity_uid is not None}

        def record(entity, uid, carried=False):
            entity.record_phi_status(
                PhiStatus.IDENTIFIED if carried or uid in identified
                else PhiStatus.CLEARED, policy=policy)

        # The instances recorded IDENTIFIED by their Series alone, by the
        # audit-time UIDs (#777): read from `identified`, which counts every
        # finding, and never from the tally, which skips a finding with no
        # proposal. The pass end may complete these, and only these, when it
        # completes their Series (`RemediationService._promote_carried_only`).
        carried_only = {}
        for patient in self.store.patients:
            record(patient, patient.patient_id)
            for study in patient.studies:
                record(study, study.study_instance_uid)
                for series in study.series:
                    carried = series.series_instance_uid in series_identified
                    for instance in series.instances:
                        record(instance, instance.sop_instance_uid, carried)
                        if (carried and instance.sop_instance_uid is not None
                                and instance.sop_instance_uid not in identified):
                            carried_only[instance.sop_instance_uid] = (
                                series.series_instance_uid)
        self._scan_tally._carried_only = carried_only

    def scan_pixel_content(self, serial_number: str = None) -> "PhiReport":
        """
        Scan instances for burned-in text with OCR, and report the text no
        configured redaction zone covers.

        Only instances that meet two conditions are scanned:

        - A rule covers their machine, as `redact()` reads it: by exact
          Device Serial Number, by `""` for a series with no serial, by
          `"*"`, or by `match:`.
        - The covering rules hold at least one valid zone.

        Each instance is checked against the zones of every rule that
        covers it, `[y1, y2, x1, x2]` and `{"roi": [...]}` alike. These are
        the zones that `redact()` and `export()` apply. When nothing is
        scanned, the printed line counts two groups separately: the
        instances of machines that no rule names, and the instances whose
        rules hold no zone.

        Args:
            serial_number (str, optional): Scan only the machine with this
                serial number.

        Returns:
            PhiReport: Findings for burned-in text that no zone covers.
            Each finding's `entity` is the live `Instance` in
            `session.store`, whether the scan ran in threads or in
            processes. It is `None` when that instance cannot be found in
            the graph, and it is never a worker's copy.
            `PhiReport.failures` lists `(entity_uid, reason)` for each
            instance whose pixels could not be loaded or whose OCR raised
            on any frame, and a `WARNING` log line gives the count. Each
            failure is also one `WARNING` audit row that names the instance
            and the reason, so the compliance report grades
            `REVIEW_REQUIRED`. An instance with no pixel element is neither
            scanned nor a failure. A worker process runs the
            `pytesseract.pytesseract.tesseract_cmd` that the caller set.

        Raises:
            RuntimeError: `pixel_analysis.OcrUnavailableError` if the `ocr`
                extra is not installed, or if the `tesseract` binary does
                not answer in the calling process. It is raised before any
                worker is dispatched and before the graph is read.
                `pixel_analysis.PixelScanError`, which carries `.failures`
                and `.attempted`, if at least one instance failed and none
                could be read. It is raised after the pass, the audit rows
                and the warning. A plain `RuntimeError`, after the scan
                began, if one image's read ran past `ISOCENTER_TASK_TIMEOUT`
                (600 s by default) in worker processes: every worker is
                stopped, and nothing is returned.
        """
        # First, before the graph is read: a scaffolded config would
        # otherwise answer "nothing to scan" without OCR, and the missing
        # extra would surface only once zones were filled in.
        pixel_analysis._require_ocr("scan_pixel_content()")  # pylint: disable=protected-access
        # Right after the probe, so the workers run the binary it checked
        # (see `_caller_tesseract_cmd`).
        tesseract_cmd = _caller_tesseract_cmd()
        get_logger().info("Scanning pixel content for text (OCR)...")
        print("Scanning pixel content for text (OCR)...")

        # Gather all instances with their equipment context
        current_rules = self.configuration.rules

        worker_items = []
        # Counted apart (#808, owner ruling Q3-A): a machine no rule names,
        # and one whose covering rules hold no zone (a `create_config()`
        # scaffold), call for different fixes. `skipped_count` stays their
        # sum, which `PixelScanSummary.skipped` reports.
        unconfigured = 0
        zoneless = 0

        for p in self.store.patients:
            for st in p.studies:
                for se in st.series:
                    equip = se.equipment
                    sn = equip.device_serial_number if equip else None

                    # The explicit filter first: it is the caller's machine
                    # selector, compared exactly, not a rule.
                    if serial_number and sn != serial_number:
                        continue

                    # The rules `redact()` and the export's zones read for
                    # this series (`rules_matching`: exact, `""` for a
                    # series with no serial, or "*", #1108), never a
                    # reading of its own. Taking the first exact match
                    # missed "*" and every rule after the first (#808).
                    matched = rules_matching(current_rules, equip)
                    if not matched:
                        unconfigured += len(se.instances)
                        continue
                    # `zone_rois`, the one reader of a zone: `{"roi": [...]}`
                    # is a zone, `[1, 2, 3]` is not (#814).
                    if not any(zone_rois(r.get("redaction_zones"))
                               for r in matched):
                        zoneless += len(se.instances)
                        continue

                    for inst in se.instances:
                        worker_items.append((inst, equip, current_rules, tesseract_cmd))

        skipped_count = unconfigured + zoneless
        if not worker_items:
            msg = "No matching configured instances found to scan."
            parts = []
            if unconfigured:
                parts.append(f"{unconfigured} instance(s) of machines no "
                             f"rule names")
            if zoneless:
                parts.append(f"{zoneless} instance(s) whose rules have no "
                             f"redaction zones")
            if parts:
                msg += " (Skipped " + "; ".join(parts) + ")"
            print(msg)
            # Recorded: a call that found nothing configured to read still
            # ran, and "no scan ran" would be the wrong thing for section 5
            # to say about it.
            self._pixel_scans.append(PixelScanSummary(
                serial_number=serial_number, attempted=0, read=0, unread=0,
                findings=0, skipped=skipped_count))
            return PhiReport([])

        # The time bound (#673; owner ruling Q5 on X4), as `audit()` has
        # it: one task is one image's OCR read, on `run_parallel`'s own
        # pool, so the bound is how long this call waits on one result.
        bound = resolve_task_timeout()
        try:
            # `retry_alone=False`, as in `audit()`.
            outcomes = run_parallel(_verify_worker, worker_items,
                                    desc="OCR Verification",
                                    task_timeout=bound, retry_alone=False)
        except _RanPastTheBound as exc:
            raise RuntimeError(
                f"scan_pixel_content() did not finish: an image's OCR read "
                f"took longer than the {bound:g} s bound "
                f"(ISOCENTER_TASK_TIMEOUT), and every worker process was "
                f"stopped. Nothing was returned. Set ISOCENTER_TASK_TIMEOUT "
                f"higher, or 0 for no limit.") from exc

        all_findings = []
        failures = []
        read = 0
        for outcome in outcomes:
            all_findings.extend(outcome.findings)
            if outcome.failure is not None:
                failures.append((outcome.entity_uid, outcome.failure))
            if outcome.read:
                read += 1

        # Here, before anything below can raise: a pass that read nothing
        # ends in `PixelScanError`, and recorded after that raise it would
        # read in section 5 as "no scan ran" beside section 4's rows for
        # the very instances it could not read.
        self._pixel_scans.append(PixelScanSummary(
            serial_number=serial_number, attempted=len(worker_items),
            read=read, unread=len(failures), findings=len(all_findings),
            skipped=skipped_count))

        # Unconditionally, in both strategies: the worker strips the
        # entity, and this is the one path that puts it back, so
        # `PhiFinding.entity` has one meaning however `run_parallel()`
        # resolved. Deliberately not `_record_scan_results`: OCR
        # findings say nothing about an entity's metadata PHI status.
        self._rehydrate_findings(all_findings)

        # Before the warning and the raise, so every exit from here --
        # the report returned or `PixelScanError` -- leaves the rows.
        _audit_unread_instances(self.store_backend, "scan_pixel_content()",
                                failures)
        _warn_unread_instances("scan_pixel_content()", failures,
                               len(worker_items), "report.failures")
        summary = f"OCR Scan Complete. Found {len(all_findings)} suspicious regions (Uncovered)"
        if failures:
            summary += (f"; {len(failures)} instance(s) could not be read -- "
                        "see report.failures")
        print(summary + ".")
        # Last, after the warning, as `export()` raises `ExportError`: a
        # caller who catches this has heard everything the pass produced.
        # `read == 0` and not "no findings": a scan that read instances
        # and found nothing on them is a clean result, and an all-SR
        # series has neither reads nor failures.
        if failures and read == 0:
            raise pixel_analysis.PixelScanError(failures, len(worker_items))
        return PhiReport(all_findings, failures)

    def auto_remediate_config(self, report: "PhiReport") -> int:
        """
        Reads the given OCR report, and updates the session's configuration
        to fix the leaks that the report found (by expanding zones or adding
        new ones).

        Args:
            report (PhiReport): The findings from .scan_pixel_content()

        Returns:
            int: The number of changes applied.
        """
        get_logger().info("Analyzing report for auto-remediation...")

        suggestions = ConfigAutomator.suggest_config_updates(report)

        if not suggestions:
            print("No configuration updates suggested.")
            return 0

        print(f"Generated {len(suggestions)} suggestions for config updates.")

        count = ConfigAutomator.apply_suggestions(self, suggestions)

        if count > 0:
            print(f"Applied {count} updates to in-memory configuration.")
            # `.save()` writes to `configuration.config_path`, which only
            # `load_config()` sets, so a session configured by
            # `create_config()` reaches here with nothing to save to. The
            # tip names the attribute rather than hoping. `save()` raises
            # ValueError without one, and the suggestions above changed
            # memory only, as every change does without auto-save.
            print("Tip: Run .scan_pixel_content() again to verify the fix, "
                  "then .configuration.save() to write it to the loaded file "
                  "(save() raises ValueError when no file was loaded; set "
                  ".configuration.config_path first).")

        return count

    def _discovery_targets(self, serial_number: str) -> list:
        """Every instance of the series whose serial is `serial_number`.

        Read through `series_serial`, so `""` names every series with no
        Device Serial Number, an equipment-less one (no manufacturer, no
        model, no serial) included, as a
        `serial_number: ""` rule does (#1108). An exact compare: `"*"` is
        a literal here, as it always was for discovery.

        Args:
            serial_number (str): The serial, or `""`.

        Returns:
            list: The instances, in store order.
        """
        return [inst
                for p in self.store.patients
                for st in p.studies
                for se in st.series
                if series_serial(se) == serial_number
                for inst in se.instances]

    def discover_redaction_zones(self, serial_number: str, sample_size: int = 50, min_confidence: float = 80.0):
        """
        OCR a random sample of one machine's instances and collect where
        burned-in text appears.

        Args:
            serial_number (str): The Device Serial Number of the machine, or
                `""` for every series with no Device Serial Number.
            sample_size (int): The largest number of instances to read. A
                machine with more instances is sampled at random.
            min_confidence (float): The lowest OCR confidence, 0 to 100,
                that a text candidate needs to be kept.

        Returns:
            DiscoveryResult: Every text candidate found. Call `to_zones()`
            on it for grouped redaction zones. `n_sources` counts only
            the sampled instances that were read (at least one frame
            through OCR). So an instance that could not be read does not
            dilute a zone's occurrence rate. Each instance that failed is
            logged at ERROR, counted in a WARNING, and written as one
            `WARNING` audit row that names the instance and the reason.
            That row grades the run `REVIEW_REQUIRED`. A worker process
            runs the caller's `tesseract_cmd`.

        Raises:
            RuntimeError: `pixel_analysis.OcrUnavailableError` if the `ocr`
                extra is not installed, or if the `tesseract` binary does
                not answer. It is raised before any worker is dispatched and
                before the graph is read. `pixel_analysis.PixelScanError`,
                which carries `.failures` and `.attempted`, if at least one
                sampled instance failed and none could be read. It is raised
                after the pass, the audit rows and the warning. A plain
                `RuntimeError` if, in worker processes, one image's read
                runs past `ISOCENTER_TASK_TIMEOUT` (600 s by default):
                every worker process is stopped and nothing is returned.
                On threads (a free-threaded build, `ISOCENTER_FORCE_THREADS`,
                or a `":memory:"` store) the read is not bounded.
        """
        # First, and read through the module at call time -- never a copy
        # of `HAS_OCR` imported into this module, which a patch or a later
        # install would not reach.
        pixel_analysis._require_ocr("discover_redaction_zones()")  # pylint: disable=protected-access
        # Not only for show: discovery runs in worker processes on a file
        # store (#1210), and under `ISOCENTER_MAX_TASKS_PER_CHILD` on any
        # store (see `_discover_worker`).
        tesseract_cmd = _caller_tesseract_cmd()
        from isocenter.discovery import DiscoveryResult, DiscoveryCandidate, ZoneDiscoverer

        get_logger().info(f"Discovering zones for {serial_number}...")

        # 1. Gather instances
        target_instances = self._discovery_targets(serial_number)

        if not target_instances:
            print(f"No instances found for serial {serial_number}")
            return DiscoveryResult([], 0)

        print(f"Found {len(target_instances)} instances. Using sample of {min(len(target_instances), sample_size)}.")

        # 2. Sample
        import random
        if len(target_instances) > sample_size:
            sample = random.sample(target_instances, sample_size)
        else:
            sample = target_instances

        # 3. Analyze. The time bound (#1210, owner ruling Q4), as
        # `scan_pixel_content()` has it: one task is one image's OCR read,
        # and the first read past the bound stops the call whole
        # (`retry_alone=False`), because a partial discovery would
        # undercount every zone's occurrence rate. On processes, so the
        # bound can stop a read; a thread cannot be stopped.
        #
        # Threads on a `:memory:` store, and **this must stay** (Q8): a
        # spawned worker opens its own connection to the path, and
        # `:memory:` there is a new, empty database. `force_threads`
        # outranks `ISOCENTER_FORCE_PROCESSES` in `run_parallel`'s
        # dispatch, so such a store stays on threads even then; only
        # `ISOCENTER_MAX_TASKS_PER_CHILD` outranks it (see
        # `_discover_worker`). On threads the bound does not apply.
        bound = resolve_task_timeout()
        try:
            outcomes = run_parallel(
                _discover_worker,
                [(inst, tesseract_cmd) for inst in sample],
                desc="Discovery Scan",
                force_threads=self.store_backend.db_path == ":memory:",
                task_timeout=bound,
                retry_alone=False)
        except _RanPastTheBound as exc:
            raise RuntimeError(
                f"discover_redaction_zones() did not finish: an image's OCR "
                f"read took longer than the {bound:g} s bound "
                f"(ISOCENTER_TASK_TIMEOUT), and every worker process was "
                f"stopped. Nothing was returned. Set ISOCENTER_TASK_TIMEOUT "
                f"higher, or 0 for no limit.") from exc

        candidates = []
        failures = []
        n_read = 0

        for uid, ocr in outcomes:
            if ocr.failure is not None:
                # Kept at ERROR, as `analyze_pixels` logged it: with no
                # failure field on `DiscoveryResult`, the log is where each
                # one is named, and the warning below counts them.
                get_logger().error(f"Failed to analyze pixels for {uid}: {ocr.failure}")
                failures.append((uid, ocr.failure))
            # Only a read instance is a source. One that failed outright,
            # or carries no pixel element, saw no text because nobody
            # looked, and counting it in `n_sources` would lower every zone's
            # occurrence rate.
            if not ocr.read:
                continue
            i = n_read
            n_read += 1
            for r in ocr.regions:
                if r.confidence >= min_confidence:
                    # Classify immediately (or could be lazy)
                    cls = ZoneDiscoverer._classify_text(r.text)

                    cand = DiscoveryCandidate(
                        text=r.text,
                        confidence=r.confidence,
                        box=list(r.box),
                        source_index=i,
                        classification=cls
                    )
                    candidates.append(cand)

        # Before the warning and the raise, as in `scan_pixel_content()`.
        # Discovery reads nothing into the configuration, but a
        # session whose discovery could not read an instance has the same
        # gap in what it looked at.
        _audit_unread_instances(self.store_backend,
                                "discover_redaction_zones()", failures)
        _warn_unread_instances("discover_redaction_zones()", failures,
                               len(sample), "the ERROR log above")
        # After the warning, and on `ExportError`'s rule, as in
        # `scan_pixel_content()`: nothing read at all is not a result.
        if failures and n_read == 0:
            raise pixel_analysis.PixelScanError(failures, len(sample))
        result = DiscoveryResult(candidates, n_read)
        print(f"Discovery complete. Found {len(candidates)} raw candidates.")
        return result

    def get_cohort_report(self,
                          expand_metadata: bool = False,
                          patient_ids: Optional[List[str]] = None) -> 'pd.DataFrame':
        """
        Return a pandas DataFrame of the cohort, one row per instance.

        Args:
            expand_metadata (bool): If True, add a column for every DICOM
                attribute. A multi-valued attribute is a `list` of its
                values, whether the graph holds a pydicom `MultiValue` (as
                ingested) or a `list` (as reloaded), so a frame reads the
                same before and after a reopen (#737).
            patient_ids (Iterable[str], optional): Restrict the report to
                these Patient IDs, read exactly as `export()` reads its
                `patient_ids`. `None` means every patient in the session. An
                empty iterable matches nobody, because it is a filter that
                selected nothing, not an absent filter. An iterator is read
                once. An ID that no patient holds selects nothing, and one
                `WARNING` log line counts it but never names it. A report is
                a read, so it writes no audit row. A subject whose files
                carried no Patient ID is selected by the key that this
                report's `PatientID` column shows for it, not by `""`.

        Returns:
            pd.DataFrame: One row per instance.

        Raises:
            TypeError: If `patient_ids` is a bare `str` (wrap one ID in a
                list), is bytes-like, is not iterable, or holds an element
                that is not a `str`. The message names such an element by
                its position and type, never by its value.
        """
        import pandas as pd
        # Before anything is read, so a refusal is the whole answer.
        selection = select_patient_ids(patient_ids, self.store.patients)
        if selection.unmatched:
            get_logger().warning(unmatched_patient_ids_sentence(selection))
        rows = []
        for p in self.store.patients:
            # `is not None` rather than a truth test: an empty selection
            # must exclude everyone. A caller computing a cohort that came
            # back empty would otherwise export the whole dataset.
            if selection.ids is not None and p.patient_id not in selection.ids:
                continue
            for s in p.studies:
                for se in s.series:
                    manufacturer = se.equipment.manufacturer if se.equipment else ""
                    model = se.equipment.model_name if se.equipment else ""
                    device_serial = se.equipment.device_serial_number if se.equipment else ""

                    for inst in se.instances:
                        # Basic row info
                        row = {
                            "PatientID": p.patient_id,
                            "PatientName": p.patient_name,
                            "StudyInstanceUID": s.study_instance_uid,
                            "StudyDate": s.study_date,
                            "SeriesInstanceUID": se.series_instance_uid,
                            "Modality": se.modality,
                            "SOPInstanceUID": inst.sop_instance_uid,
                            "Manufacturer": manufacturer,
                            "Model": model,
                            "DeviceSerial": device_serial
                        }

                        if expand_metadata and hasattr(inst, 'attributes') and inst.attributes:
                            # A `MultiValue` as a `list`, one level, its
                            # values unchanged (#737): a live graph holds
                            # pydicom's `MultiValue`, a reloaded one a
                            # `list`, and the CSV wrote the two differently
                            # (`[0.66, 0.66]` against `['0.66', '0.66']`).
                            # The list keeps Parquet's list columns (#816).
                            row.update(
                                (key, list(value)
                                 if isinstance(value, MultiValue) else value)
                                for key, value in inst.attributes.items())

                        rows.append(row)

        # Name the columns explicitly so an empty cohort still has a
        # schema. `pd.DataFrame([])` has no columns at all, so the
        # obvious downstream `df[df.Modality == "CT"]` breaks only when
        # the filter happened to match nothing -- the case least likely
        # to be exercised before it reaches production.
        #
        # Only when there are no rows: with rows, pandas takes the union
        # of the dicts' keys, and passing `columns` here would clip the
        # `expand_metadata` attributes back out.
        if not rows:
            return pd.DataFrame(rows, columns=COHORT_REPORT_COLUMNS)

        return pd.DataFrame(rows)

    def _resolve_scan_gaps(self, rows: list) -> list:
        """Say, per `SCAN_GAP` row, whether the element is still held.

        A presence test on the graph, at every depth: an element still held is
        one the next `export()` writes.

        Args:
            rows (list): `(timestamp, entity_uid, details, element_tag)` from
                `SqliteStore.get_audit_scan_gaps`.

        Returns:
            list: The same rows with `element_tag` replaced by a disposition:
            `GAP_REMOVED`, `GAP_RETAINED` or `GAP_UNRESOLVED`.
        """
        # The row is written at ingest, where nothing knows what the export
        # will carry: `remove_private_tags` is applied later, by the sweep in
        # `PhiInspector`, which deletes the element from the graph. The graph
        # is a sound oracle because `remove_private_tags` has exactly one
        # consumer and the exporter applies no private filtering of its own.
        # This never re-runs `_sequence_from_un_bytes`: which elements the gate
        # refused was settled at ingest and is read back off the row.
        # Only the instances a gap row names are walked. The rows are
        # few and the graph is not; walking every instance to answer a
        # question about three of them is how a report starts costing
        # what an export costs.
        wanted = {row[1] for row in rows}
        held = {}
        if wanted:
            for patient in self.store.patients:
                for study in patient.studies:
                    for series in study.series:
                        for inst in series.instances:
                            if inst.sop_instance_uid not in wanted:
                                continue
                            # Every depth: the gate runs on the way down
                            # through sequences too, so a gap can name an
                            # element that only exists inside an item.
                            held[inst.sop_instance_uid] = {
                                tag
                                for item, _path in iter_item_tree(inst)
                                for tag in item.attributes}

        resolved = []
        for timestamp, uid, details, tag in rows:
            if not tag or uid not in held:
                disposition = GAP_UNRESOLVED
            elif tag in held[uid]:
                disposition = GAP_RETAINED
            else:
                disposition = GAP_REMOVED
            resolved.append((timestamp, uid, details, disposition))
        return resolved

    @staticmethod
    def _review_reasons(*, audit_summary, exceptions, graded_losses,
                        open_gaps, declined_remediations,
                        unattested, unacted, edited, never_scanned,
                        status_recorded) -> List[str]:
        """Why a run is not PASS, one entry per grade condition that holds.

        `generate_report` grades PASS exactly when the list is empty, and
        section 5 of the report renders it.

        Args:
            audit_summary (dict): Audit action to row count; empty when the
                trail holds no rows.
            exceptions (list): The report's section 4 rows.
            graded_losses (list): Data-loss rows in a graded scope.
            open_gaps (list): Unscanned elements not removed before export.
            declined_remediations (list): Declined remediation rows.
            unattested (list): Verbs that ran with no audit row of their own.
            unacted (Dict[str, int]): Per level (`patients`, `studies`,
                `instances`), the count of entities that read IDENTIFIED.
            edited (Dict[str, int]): Per level (`patients`, `studies`,
                `instances`), the count of entities edited after their
                status was recorded.
            never_scanned (Dict[str, int]): Per level (`patients`,
                `studies`, `instances`), the count of entities on which no
                status was ever recorded.
            status_recorded (bool): Whether any patient, study or instance
                in the store holds a recorded status, stale or not.

        Returns:
            List[str]: One sentence per condition that keeps the run from PASS.
        """
        # The grade is this list, so a new grade term cannot move the grade
        # without also appearing in section 5: there is no second expression
        # for it to live in. The conditions are numbered in
        # `docs/analytics.md`, "How the grade is decided", in the order they
        # are appended here, and they are a 1.x promise: none is removed or
        # narrowed, and one may be added with a CHANGELOG entry.
        review_reasons = []
        if not audit_summary:
            review_reasons.append(
                "the audit trail holds no rows, so nothing this run did is "
                "attested (section 2)")
        if exceptions:
            review_reasons.append(
                f"{len(exceptions)} row(s) in section 4 (Exceptions & Errors)")
        if graded_losses:
            review_reasons.append(
                f"{len(graded_losses)} graded data loss(es) in section 3.1 "
                f"(scope {' or '.join(sorted(GRADED_LOSS_SCOPES))})")
        if open_gaps:
            review_reasons.append(
                f"{len(open_gaps)} unscanned element(s) in section 3.2 not "
                "removed before export")
        if declined_remediations:
            review_reasons.append(
                f"{len(declined_remediations)} declined remediation(s) in "
                "section 3.3")
        for verb in unattested:
            review_reasons.append(
                f"{verb} ran in this session and the audit trail holds none "
                "of the rows it writes")
        # Condition 7. "The policy it ran with", not "the policy in
        # force": a status is recorded by a scan, and a later session may
        # load another configuration without rescanning.
        n_unacted = sum(unacted.values())
        if n_unacted:
            noun = "entity" if n_unacted == 1 else "entities"
            review_reasons.append(
                f"{n_unacted} {noun} read IDENTIFIED: the last PHI scan "
                "raised a finding under the policy it ran with, and no "
                "`anonymize()` pass since acted on it "
                f"(patients {unacted['patients']}, "
                f"studies {unacted['studies']}, "
                f"instances {unacted['instances']})")
        # Condition 8. A status an edit made stale, not the absence
        # of one: an entity never scanned is condition 9's, below.
        # Every edit made after a scan costs the PASS until a scan
        # reads it (instances, nested items and series fields included).
        # Its own line, not folded into condition 7's:
        # that one names a finding, this one the absence of a measurement
        # a scan once made.
        n_edited = sum(edited.values())
        if n_edited:
            noun = "entity" if n_edited == 1 else "entities"
            review_reasons.append(
                f"{n_edited} {noun} edited after the last PHI scan: its "
                "content was changed after its PHI status was recorded, "
                "and no scan has read the change; `audit()` reads it "
                f"(patients {edited['patients']}, "
                f"studies {edited['studies']}, "
                f"instances {edited['instances']})")
        # Condition 9 (#1064). No status at all, in a store that holds
        # one: a file ingested after a pass was exported as ingested under
        # a PASS. Gated on `status_recorded` by owner ruling: a store
        # nobody ever audited still grades PASS (Q3 on #573), so a plain
        # ingest -> export conversion is not REVIEW_REQUIRED. The wording
        # claims only what the record shows -- "no status is recorded",
        # not "no scan ran": a scan whose statuses were never saved leaves
        # the same record in a reopened store.
        n_never = sum(never_scanned.values())
        if status_recorded and n_never:
            noun = "entity" if n_never == 1 else "entities"
            review_reasons.append(
                f"{n_never} {noun} never scanned, in a store that holds a "
                "recorded PHI status: no PHI status is recorded on it, by a "
                "scan or by a pass, so nothing says what the policy names "
                "was looked for in it; `audit()` reads it "
                f"(patients {never_scanned['patients']}, "
                f"studies {never_scanned['studies']}, "
                f"instances {never_scanned['instances']})")
        return review_reasons

    def generate_report(self, output_path: str, format: str = "markdown") -> None:
        """
        Write the compliance report for the session's store.

        The report holds the grade (`PASS` or `REVIEW_REQUIRED`). The grade
        is decided from the audit trail that the store holds and the graph's
        PHI statuses ("How the grade is decided" in Analytics & Reporting).
        The report also holds the session's counts, the audit actions, data
        loss, exceptions, and the policy in force. Generate it after
        `export()`, because an export writes rows of its own. A report
        generated before any export carries a note that says so.

        Args:
            output_path (str): The file path where the report should be saved.
            format (str): `'markdown'`, the one spelling accepted. Defaults
                to `'markdown'`.

        Raises:
            ValueError: For any other `format`, `'md'` and case variants
                included. In that case, no file is written.
        """
        # The spelling first: a refused format is
        # known before a report over the whole store is built.
        renderer = get_renderer(format)
        get_logger().info(f"Generating Compliance Report ({format}) to {output_path}...")

        # 1. Gather Statistics
        n_p = len(self.store.patients)
        n_st = sum(len(p.studies) for p in self.store.patients)
        n_se = sum(len(st.series) for p in self.store.patients for st in p.studies)
        n_i = sum(len(se.instances)
                  for p in self.store.patients for st in p.studies for se in st.series)

        # 2. Gather Audit Logs & Exceptions
        audit_summary = self.store_backend.get_audit_summary()
        exceptions = self.store_backend.get_audit_errors()
        data_losses = self.store_backend.get_audit_losses()
        scan_gaps = self._resolve_scan_gaps(
            self.store_backend.get_audit_scan_gaps())
        declined_remediations = self.store_backend.get_audit_declines()

        # Check for unsafe attributes (BurnedInAnnotation)
        unsafe_items = self.store_backend.check_unsafe_attributes()
        if unsafe_items:
            for uid, _path, msg in unsafe_items:
                exceptions.append(
                    (datetime.datetime.now().isoformat(),
                     "COMPLIANCE_CHECK",
                     f"{msg} - {uid}"))

        # Descriptor damage an earlier release persisted.
        # Same channel as the BurnedInAnnotation hit above because it is
        # the same claim one attribute over: the store holds an instance
        # whose export cannot be trusted, and a report over such a store
        # must not say PASS. Re-derived from the store on every report
        # rather than remembered from open, so a report generated by any
        # session over this store carries it.
        for uid, _path, msg in self.store_backend.check_pixel_geometry():
            exceptions.append(
                (datetime.datetime.now().isoformat(),
                 "COMPLIANCE_CHECK",
                 f"{msg} - {uid}"))

        # Audit rows a failed batch write dropped. Filed as an
        # exception -- not merely rendered -- because everything above
        # was read from a table those rows never reached: any count,
        # loss, or error here may under-state what happened, and a
        # report that cannot vouch for its own inputs must not PASS.
        # The rows are dropped rather than retried; the reasoning lives
        # on `SqliteStore.log_audit_batch`.
        dropped_audit_rows = self.store_backend.get_audit_drops()
        if dropped_audit_rows:
            exceptions.append(
                (datetime.datetime.now().isoformat(),
                 "AUDIT_DROP",
                 f"{dropped_audit_rows} audit row(s) failed to write and "
                 "were dropped; this report under-counts the actions "
                 "actually taken"))

        # Export-side DATA_LOSS rows are written during `export()`, so
        # a report generated first cannot contain them, and can grade
        # PASS on a run that then drops a private element; this note
        # says so. The audit log is the arbiter, not
        # a session flag: an EXPORT row survives a session
        # reopened on this store. A log line only, never an audit row
        # -- a WARNING row would flip the grade this note deliberately
        # leaves alone.
        export_recorded = "EXPORT" in audit_summary
        if not export_recorded:
            get_logger().warning(
                "Report generated before any export was recorded: "
                "export-time data losses cannot appear in it. If this "
                "session exports, regenerate the report afterwards.")

        # 3. Determine Context
        #
        # Describe what was configured, never what standard it might
        # satisfy: no report asserts a standard such as HIPAA Safe Harbor.
        # The tag count is what `audit()` scans with: the session's
        # policy, with no fallback, so the count and the scan cannot
        # disagree. A bare session carries the floor; an empty policy
        # means `privacy_profile: none` with no tags, and "0 tag rules"
        # is then the truth.
        effective_tags = self.configuration.phi_tags

        # Which table the rules were built from, never a claim that the
        # output conforms to it. The floor and `privacy_profile:
        # none` both leave `privacy_profile` at None; `_floor` is what
        # tells them apart. The edition is read from the pinned name, not
        # from a second table that could disagree with it.
        #
        # A name assigned into the public field in code (`"basic"`) goes
        # through the aliases as a file would; it is a built-in, not a
        # custom profile.
        profile_name = self.configuration.privacy_profile
        if isinstance(profile_name, str):
            profile_name = profiles.PROFILE_ALIASES.get(profile_name, profile_name)
        if not profile_name and self.configuration._floor:
            floor_base = profiles.FLOOR_BASE
            source = _profile_source(floor_base)
            privacy_profile = (
                f"None (session defaults: the floor policy over {floor_base})")
            method = f"Session defaults, the floor policy over '{floor_base}' {source}"
        elif not profile_name:
            # `privacy_profile: none`, or an external profile that
            # contributed no rules (the loader drops its path). Worded to be
            # true of both: this row does not quote a line the file may not
            # have.
            privacy_profile = "None (no base profile)"
            method = "No profile"
        elif profile_name in profiles.PRIVACY_PROFILES:
            privacy_profile = profile_name
            method = f"Profile '{profile_name}' {_profile_source(profile_name)}"
        else:
            # Resolved, but from a file rather than a built-in name.
            privacy_profile = profile_name
            method = f"Custom profile '{profile_name}'"

        deid_method = (
            f"{method}: {len(effective_tags)} tag rules, "
            f"{len(self.configuration.rules)} pixel redaction rules")
        # The rows above describe the configuration in force, and an
        # `audit(config_path=)` scans under another policy without
        # changing it, so a status this session recorded can name a
        # policy these rows do not. Said here, not
        # counted: statuses by recorded policy are a report row of their
        # own. Fingerprints, not bases, decide "another".
        policy_in_force = self.configuration._scan_policy()
        in_force = policy_in_force.fingerprint
        also = [f"{base} ({fingerprint[:15]})"
                for fingerprint, base in sorted(self._scanned_policies.items())
                if fingerprint != in_force]
        if also:
            deid_method += (
                "; this session also scanned under " + "; ".join(also)
                + ", and a status recorded by that scan names it "
                "(`phi_status_policy`), not the configuration above")
            deid_method = deid_method.replace("|", "\\|")

        # 4. Grade the run
        #
        # A dropped *private* element fails the grade; a dropped
        # standard one does not. The asymmetry is deliberate rather than
        # a rule half-applied; the argument is in CHANGELOG.md.
        # The one loss parity sits badly on -- the discarded waveform
        # multiplex group, standard-group and not remotely routine -- is
        # scoped SIGNAL by its emitter and grades here too.
        #
        # Membership in GRADED_LOSS_SCOPES, never a wider test: the
        # scope is set by the emitter, and grading STANDARD here would
        # take every overlay with it.
        #
        # `row[3]` is `loss_scope`. NULL for rows written before the
        # column existed, which read as ungraded rather than as
        # standard, because nothing here can know which they were.
        graded_losses = [row for row in data_losses
                         if row[3] in GRADED_LOSS_SCOPES]

        # A scan gap is graded on its disposition, not on its existence.
        # The row says the scan could not read an element; that only
        # costs the run its PASS if the element is still there to be
        # written. A gap the sweep removed is content the export does
        # not carry, which is the same test applied to DATA_LOSS --
        # and grading it REVIEW_REQUIRED would make the report disagree
        # with itself, because a *parseable* private sequence swept by
        # the same default configuration grades PASS.
        #
        # `GAP_UNRESOLVED` grades like a retained one. A disposition
        # nothing could establish is not a clean one.
        open_gaps = [row for row in scan_gaps if row[3] != GAP_REMOVED]

        # A declined remediation grades exactly like an open gap, and
        # for the same reason: the value it targeted is **still in the
        # graph** and reaches the exported file, so a report that graded
        # PASS over one would be asserting the removal happened. Graded
        # on the row existing rather than on any property of it -- there
        # is no disposition to resolve here, because unlike a `SCAN_GAP`
        # nothing downstream removes a value a remediation declined to
        # touch.
        #
        # An empty date writes no row at all, so this cannot fire over a
        # graph with nothing wrong in it; that gate is in
        # `_apply_single_remediation`, where the value is in hand.

        # Action-specific evidence. The `audit_summary` arm below
        # asks whether the audit log heard about *anything*; this asks
        # whether it heard about what this session did. Without it, a
        # session that redacted and whose REDACTION rows were lost (a
        # dropped batch write) would grade PASS on the strength of its
        # other rows. `_actions_performed` is the session's
        # transient memory of its own verbs; see `__init__` for why it
        # is deliberately not persisted.
        from .remediation import REMEDIATION_ACTION_TYPES
        expected_evidence = {
            "REDACTION": frozenset({"REDACTION"}),
            "ANONYMIZE": REMEDIATION_ACTION_TYPES,
        }
        unattested = [verb for verb in sorted(self._actions_performed)
                      if not expected_evidence[verb] & audit_summary.keys()]

        # Findings raised and never acted on (condition 7). `audit()`
        # writes no audit row for a finding, so every term above is blind
        # to one nobody passed to `anonymize()`: without this, an audit
        # followed by an export, or a pass handed part of a report, would
        # grade PASS with the identifiers the user's own policy names
        # still in the file.
        #
        # Read from `phi_status`, never from the session's scan: the status
        # is persisted per entity, so a session reopened on this store
        # grades as the one that scanned did, like every store-wide term.
        # IDENTIFIED only. UNSCANNED -- never scanned, or edited since --
        # is the absence of a measurement, not a finding: it is
        # counted for section 5, and grades under conditions 8 and 9
        # below, never here. Series are left out
        # for the reason `phi_status_summary` gives: nothing scans one.
        unacted = {"patients": 0, "studies": 0, "instances": 0}
        unscanned_instances = 0
        # Condition 8: an entity edited
        # after its status was recorded. Counted beside condition 7 in
        # the same walk, per level, at the levels condition 7 counts.
        # **Not series**: the scan records
        # nothing on a Series, so a Series status an edit made stale could
        # never be cleared by `audit()`, the one thing the line says does.
        # A Series field edit is counted where it is read -- the cascade
        # marks every instance of the series changed -- and an edit of a
        # nested item moves its instance the same way.
        edited = {"patients": 0, "studies": 0, "instances": 0}
        # Condition 9 (#1064): an entity no status was ever recorded on,
        # counted at the same three levels, and whether the store holds a
        # recorded status at all, which gates it. **Not series, for either
        # half**: a pass leaves a raw status on a Series in memory and the
        # store has no column for it, so a rule that read one would grade
        # a store differently from its own reopened self. An unscanned
        # instance is in exactly one of `edited` and `never_scanned`, so
        # with the gate open every instance section 5 counts is graded.
        never_scanned = {"patients": 0, "studies": 0, "instances": 0}
        # #1134: images and icons read with a Planar Configuration inferred
        # at ingest, counted over the store from the key ingest left, so a
        # report before any export, or after a reopen, says the same.
        # Icons apart from images: an icon is not an image instance.
        planar_inferred = {"images": 0, "icons": 0}
        # #1137: the same count, apart, for a declared value read as 0
        # under a syntax whose stream fixes the layout.
        planar_overridden = {"images": 0, "icons": 0}
        # #724: current statuses per recorded policy, by fingerprint, as
        # `[bases, patients, studies, instances]`.
        by_policy = {}

        def _count_policy(entity, level):
            policy = entity.phi_status_policy
            if policy is not None:
                entry = by_policy.setdefault(policy.fingerprint,
                                             [set(), 0, 0, 0])
                entry[0].add(policy.base)
                entry[level] += 1

        walked = 0
        for patient in self.store.patients:
            _count_policy(patient, 1)
            unacted["patients"] += patient.phi_status is PhiStatus.IDENTIFIED
            edited["patients"] += _edited_since_its_status(patient)
            never_scanned["patients"] += _holds_no_recorded_status(patient)
            walked += 1
            for study in patient.studies:
                _count_policy(study, 2)
                unacted["studies"] += study.phi_status is PhiStatus.IDENTIFIED
                edited["studies"] += _edited_since_its_status(study)
                never_scanned["studies"] += _holds_no_recorded_status(study)
                walked += 1
                for series in study.series:
                    for instance in series.instances:
                        _count_policy(instance, 3)
                        status = instance.phi_status
                        unacted["instances"] += status is PhiStatus.IDENTIFIED
                        unscanned_instances += status is PhiStatus.UNSCANNED
                        edited["instances"] += _edited_since_its_status(instance)
                        never_scanned["instances"] += (
                            _holds_no_recorded_status(instance))
                        walked += 1
                        planar_inferred["images"] += bool(
                            instance.attributes.get(PLANAR_INFERRED_ATTR))
                        planar_inferred["icons"] += sum(
                            1 for item, path in iter_item_tree(instance)
                            if path and item.attributes.get(
                                PLANAR_INFERRED_ATTR))
                        planar_overridden["images"] += bool(
                            instance.attributes.get(PLANAR_OVERRIDDEN_ATTR))
                        planar_overridden["icons"] += sum(
                            1 for item, path in iter_item_tree(instance)
                            if path and item.attributes.get(
                                PLANAR_OVERRIDDEN_ATTR))
        # At least one of the entities walked holds a recorded status.
        status_recorded = sum(never_scanned.values()) < walked

        # The grade IS this list: PASS exactly when it is empty. See
        # `_review_reasons` for why it is a list and not a boolean.
        # Keyword-only: seven lists in a row is an easy pair to transpose,
        # and a transposed pair would still grade -- it would name the
        # wrong section.
        review_reasons = self._review_reasons(
            audit_summary=audit_summary, exceptions=exceptions,
            graded_losses=graded_losses, open_gaps=open_gaps,
            declined_remediations=declined_remediations,
            unattested=unattested, unacted=unacted, edited=edited,
            never_scanned=never_scanned, status_recorded=status_recorded)

        # 5. Build Report DTO
        report = ComplianceReport(
            # The running code's version, the name the (0012,0063) stamp
            # reads. Not importlib.metadata: that answers "what is
            # installed under this name", which in an editable or
            # PYTHONPATH install can be another tree's (#806).
            isocenter_version=__version__,
            project_name=os.path.basename(self.persistence_file),
            privacy_profile=privacy_profile,
            deid_method=deid_method,
            total_patients=n_p,
            total_studies=n_st,
            total_series=n_se,
            total_instances=n_i,
            instances_written=self._last_export_written,
            instances_requested=self._last_export_requested,
            audit_summary=audit_summary,
            exceptions=exceptions,
            data_losses=data_losses,
            scan_gaps=scan_gaps,
            declined_remediations=declined_remediations,
            export_recorded=export_recorded,
            validation_status="REVIEW_REQUIRED" if review_reasons else "PASS",
            review_reasons=review_reasons,
            metadata_remediations=sum(
                audit_summary.get(action, 0)
                for action in REMEDIATION_ACTION_TYPES),
            pixel_scans=list(self._pixel_scans),
            burned_in_text_passes=list(self._burned_in_text_passes),
            unacted_findings=unacted,
            unscanned_instances=unscanned_instances,
            never_scanned=never_scanned,
            phi_status_recorded=status_recorded,
            planar_configuration_inferred=planar_inferred,
            planar_configuration_overridden=planar_overridden,
            status_policies=sorted(
                ((" or ".join(sorted(bases)), fingerprint, patients, studies,
                  instances)
                 for fingerprint, (bases, patients, studies, instances)
                 in by_policy.items()),
                key=lambda row: (-row[4], row[1])),
            policy_in_force=(policy_in_force.base, in_force),
        )

        renderer.render(report, output_path)

    @staticmethod
    def _manifest_anonymized(patient, study, instance) -> bool:
        """The manifest's `anonymized` for one instance.

        Args:
            patient (Patient): The instance's patient.
            study (Study): The instance's study.
            instance (Instance): The instance.

        Returns:
            bool: True when the patient, the study and the instance each read
            REMEDIATED or CLEARED; `phi_status` reads UNSCANNED for an
            entity edited since its scan.
        """
        # The series is not consulted: the inspector never scans one, so it is
        # UNSCANNED in every session and would make every item False.
        #
        # REMEDIATED is not required: a re-audit of an anonymized graph records
        # CLEARED over it, and requiring it would call a re-checked graph
        # un-anonymized. So an input the scan found clean reads True after
        # `audit()` alone, as `generate_manifest` documents.
        #
        # The study matters: a declined study-date remediation leaves the study
        # IDENTIFIED while its instances read CLEARED, and consulting the
        # instance alone would say True over a date that reaches the export
        # unshifted.
        return all(entity.phi_status in (PhiStatus.REMEDIATED, PhiStatus.CLEARED)
                   for entity in (patient, study, instance))

    @staticmethod
    def _manifest_policy(patient, study, instance) -> Optional[ScanPolicy]:
        """The policy a manifest item names (#724).

        Args:
            patient (Patient): The instance's patient.
            study (Study): The instance's study.
            instance (Instance): The instance.

        Returns:
            Optional[ScanPolicy]: The instance's recorded policy when the
            patient, the study and the instance each hold a current status
            recorded under one fingerprint; otherwise None.
        """
        # `_deid_marker_policy`'s agreement rule, without its status and
        # accepted-policy conditions: the manifest says what the statuses
        # were recorded under, whatever they read and whatever is in force
        # now. Kept to the same reading (a stale status names no policy,
        # three that disagree name none) so the two cannot disagree about
        # which policy a triple shares.
        policies = [entity.phi_status_policy
                    for entity in (patient, study, instance)]
        if any(policy is None for policy in policies) or len(
                {policy.fingerprint for policy in policies}) != 1:
            return None
        return policies[-1]

    def generate_manifest(self, output_path: str, format: str = "html") -> None:
        """
        Write an HTML or JSON manifest of every instance in the session.

        It has one entry per SOP Instance in the session, with its source
        file path and key metadata (Modality, Manufacturer, and so on).

        Each JSON item's `anonymized` is True when both of these are true:

        - The last tag-policy PHI scan left no identifier unremediated on
          that instance's patient, study or instance.
        - None of the three has been edited since.

        It does not mean "`anonymize()` ran" (a clean input reads True after
        `audit()` alone), and it says nothing about burned-in pixel text.

        Each item's `phi_policy` and `phi_policy_base` name the policy that
        the patient's, the study's and the instance's current statuses were
        all recorded under, which need not be the policy in force (#724).
        Both are `null` when any of the three holds no current status, or
        the three name different policies.

        After `anonymize()`, the UIDs listed are the replacements, beside
        each instance's source file path. So the manifest maps source files
        to exported UIDs. Keep it with the store, not with an export.

        Args:
            output_path (str): The file path where the manifest should be saved.
            format (str): `'html'` or `'json'`, exactly. Defaults to
                `'html'`.

        Raises:
            ValueError: For any other `format`, a case variant included.
                In that case, no file is written.
        """
        # The spelling first, before every instance
        # is walked.
        renderer = get_manifest_renderer(format)
        get_logger().info(f"Generating Manifest ({format}) to {output_path}...")

        items = []
        for p in self.store.patients:
            for st in p.studies:
                for se in st.series:
                    modality = se.modality
                    manufacturer = se.equipment.manufacturer if se.equipment else ""
                    model = se.equipment.model_name if se.equipment else ""

                    for inst in se.instances:
                        # `source_path` first: it is the file `ingest()`
                        # read, which is what the key documents, and
                        # `redact()` leaves it in place while detaching
                        # `file_path` (#794). `None` stays `None` (JSON
                        # `null`), never the string `"None"`.
                        fpath = inst.source_path or inst.file_path

                        item = ManifestItem(
                            patient_id=p.patient_id,
                            study_instance_uid=st.study_instance_uid,
                            series_instance_uid=se.series_instance_uid,
                            sop_instance_uid=inst.sop_instance_uid,
                            file_path=None if fpath is None else str(fpath),
                            modality=modality,
                            manufacturer=manufacturer,
                            model_name=model,
                            anonymized=self._manifest_anonymized(p, st, inst),
                        )
                        policy = self._manifest_policy(p, st, inst)
                        if policy is not None:
                            item.phi_policy = policy.fingerprint
                            item.phi_policy_base = policy.base
                        items.append(item)

        manifest = Manifest(
            generated_at=datetime.datetime.now().isoformat(),
            items=items,
            project_name=os.path.basename(self.persistence_file)
        )

        renderer.render(manifest, output_path)

    def save_analysis(self, report):
        """
        Saves the results of a PHI analysis to the store.

        Args:
            report (Union[PhiReport, List[PhiFinding]]): The PHI report object or list of findings to save.
        """
        findings = report
        if hasattr(report, 'findings'):
            findings = report.findings

        self.store_backend.save_findings(findings)

    # =========================================================================
    # PRIVACY & SECURITY
    # =========================================================================

    def lock_identities(self,
                        patient_id: str,
                        persist: bool = False,
                        *,
                        verbose: bool = True,
                        tags_to_lock: Optional[List[str]] = None
                        ) -> Union[List["Instance"], LockingResult]:
        """
        Encrypt each instance's original identifiers into an identity
        token carried in the instance, for reversible anonymization.

        The token is written into the Encrypted Attributes Sequence
        `(0400,0500)`, under the key that `enable_reversible_anonymization()`
        names. Values are captured from each instance, and one token is
        written per distinct set of them. So under the default tags, a
        patient with several studies carries about one token per study.
        Each instance's token holds that instance's own values.

        If recovery is required, call it **before** `anonymize()`. After
        `anonymize()`, the identifying tags no longer hold their original
        values, and the lock refuses to capture what a remediation wrote.

        Anything but a `str` (an iterable of Patient IDs, a `PhiReport` or
        a list of findings) is handed to `lock_identities_batch()`, with
        the same `persist`, `verbose` and `tags_to_lock`.
        `auto_persist_chunk_size` is that method's own argument.

        **Refusals.** The lock raises `RuntimeError` and writes no token
        when the patient cannot be locked as asked:

        - A remediation wrote a value that the lock would capture
          (`ANONYMIZED`, `ANON_...`, a rule's `value:`, a shifted date).
          Where other instances still hold an original in a tag that the
          message drops (a series ingested after the pass), the message
          counts both. On a first lock it says that the lock it names
          stashes those tags for none of them; a re-lock names no lock.
        - `anonymize()` emptied or removed a tag that the lock names, on
          any of the patient's instances. The message names the
          `tags_to_lock` that works without that tag. Where other instances
          still hold a value there (a study or series ingested after the
          pass), the message counts both, and that lock stashes the tag for
          none of them.
        - A re-lock would lose a value that the existing token holds.
        - The patient carries an identity token that this library wrote,
          and one of these is true of the token: the key at the path given
          to `enable_reversible_anonymization()` does not decrypt it, it
          opens to no identity record, or it is in the layout that releases
          before 1.0 wrote, which 1.x does not read.
        - A re-lock over a token that this store did not write (one that
          arrived inside a file, or one that a release before 0.9.8 wrote)
          would change a value that the token holds. The message names the
          tag, which need not be one that `tags_to_lock` names. The way
          through is `recover_patient_identity(..., restore=True)`,
          followed by a lock.
        - A value that the lock would capture is one that no token can hold
          (`bytes`). The message names the tag.
        - Patient's Name is blank under a rule of EMPTY or REMOVE on it.
        - The patient holds a Patient ID (or a Patient's Name), and every
          instance's copy of `0010,0020` (or `0010,0010`) is present and
          blank. The message names the tag. The token would restore the
          patient without it (#761).
        - The patient has instances, and any of them holds no value in any
          tag that `tags_to_lock` names (or `tags_to_lock` names none). The
          message counts them. For `0010,0010` and `0010,0020`, the lock
          reads the patient's value when an instance holds none. A tag held
          blank is a value, except as the refusal above says. A patient with no instances locks as 0
          instances.

        Each of these is judged on every instance's own values, so a value
        that a pass wrote on any study refuses the lock. An existing token
        is judged against the first instance that carries it. Before any
        patient is planned, the lock also refuses when no key file exists
        at the path and an instance in the session carries a token that this
        library wrote. No key is created then. Given a list or a report,
        every patient is checked first. If any is refused, one error lists
        each refused patient, and no patient is locked.

        No message carries a Patient ID. A message says "this patient", its
        advice spells the ID `<its Patient ID>`, and a replaced Patient ID
        is described, not quoted.

        Only a lock that writes a token creates the key file (the first such
        lock under a path with none). It creates the file after every
        patient is planned, already written and with mode 0600. A lock that
        writes no token (refused, no patient found, or none with an
        instance) creates no key file (#813).

        Args:
            patient_id (str): The ID of the patient to lock. Anything that
                is not a `str` (a list, set, frozenset or iterator of IDs,
                or a report) is handed to `lock_identities_batch()`.
            persist (bool): If True, writes each instance's token immediately
                into the row that the store holds for it. An instance that
                the store holds no row for raises (see `RuntimeError`). If
                False, returns the modified instances for a later `save()`.
            verbose (bool): If True, logs debug information.
            tags_to_lock (List[str], optional): The tags whose original values
                are embedded. When omitted: PatientName, PatientID,
                PatientBirthDate, PatientSex and AccessionNumber.

        Returns:
            Union[List[Instance], LockingResult]: A list of modified instances.

        Raises:
            RuntimeError: If reversible anonymization is not enabled, or for
                a refusal above, before any token is written. Also, with
                `persist=True`, if some instance's current SOP Instance UID
                has no row in the store to write its token into. This
                happens for a patient built by hand and never saved, or for
                a UID that `regenerate_uid()` moved (as `redact()` does)
                since the last save. That error is raised **after** the
                tokens are embedded. They are in memory and marked modified,
                so a later `save(sync=True)` stores them. This write stored
                none of them, and one `ERROR` audit row gives the counts.
                `ingest()` writes the rows itself, and the lock drains a save
                queued by `save()` before it embeds anything. So neither
                ingest-then-lock nor `save()`-then-lock raises it.
            TypeError: If `patient_id` is not a `str` and is not a
                selection that `lock_identities_batch()` accepts: `None`,
                bytes-like, not iterable, or an iterable that holds an item
                that is neither a `str` nor a finding. It is raised before
                the key is loaded or created.
            ValueError: If the key file at the path is empty (the message
                names the path) or is not a Fernet key. Neither result is
                cached, so a later call reads the file again.
            sqlite3.Error: With `persist=True`, if the store refused the
                write. The instances already carry the new token in memory,
                marked modified, so a later `save()` writes them. This write
                stored none of them, and one `ERROR` audit row says so. The
                row speaks for the write, not for the store, which keeps
                whatever an earlier write put there. Given a list or a
                report, the batch form's `sqlite3.Error` applies.
            Exception: If a background `save()` failed and still fails. The
                lock's drain runs that save again and raises what it
                raises, before any token is embedded. A failure that has
                passed is saved there, and nothing is raised (#941). The
                batch form does the same.
        """
        if not self.reversibility_service:
            raise RuntimeError(
                "Reversible anonymization not enabled. Call enable_reversible_anonymization() first.")

        # A `str` is the single-id spelling; everything else goes to the
        # batch, which locks a selection or refuses what is not one. Not an
        # `isinstance` check against a few container types: a `frozenset`
        # or a generator would be looked up as one Patient ID and lock
        # nobody, and a patient left unlocked loses its identity at
        # `anonymize()`.
        if not isinstance(patient_id, str):
            # Read here, under the name the caller used, so a refusal says
            # `patient_id`; the batch gets the tuple and
            # reads it again, which a tuple survives.
            if not hasattr(patient_id, 'findings'):
                patient_id = _lock_selection(patient_id, "patient_id")
            return self.lock_identities_batch(
                patient_id, persist=persist, verbose=verbose, tags_to_lock=tags_to_lock)

        patient = next((p for p in self.store.patients if p.patient_id == patient_id), None)
        if not patient:
            # The ID is not logged: it may be an original Patient ID, and
            # the log file is not guarded as the store is.
            get_logger().error("lock_identities: no patient in the session "
                               "has the Patient ID given.")
            return LockingResult([])

        self._key_for_locking()
        # Drained before anything is embedded, as `audit()` drains on entry
        # and `redact()` before it writes: a queued `save()` may be capturing
        # these instances, and with `persist=True` the write below updates rows
        # that save has not committed yet -- it would find none, raise,
        # and leave an ERROR row saying the store held no row for
        # instances whose save the caller had already asked for. The
        # batch form drains in `lock_identities_batch`.
        if hasattr(self, 'persistence_manager'):
            self.persistence_manager.flush()
        return self._lock_patient_identity(patient, persist, verbose, tags_to_lock)

    def _key_for_locking(self) -> None:
        """Choose the key the lock plans under, and build its engine.

        Call it before any patient's lock is planned. The key is the file's;
        when no file exists and no instance in the session carries a token
        this library wrote, it is a key held in memory, which
        `_commit_lock_key` writes only once a plan carries a token (#813).
        Writes no token and no file.

        Raises:
            RuntimeError: No key file at the path, and an instance in the
                session carries a token this library wrote. No key is created.
                The message names the key path and no patient.
            ValueError: The key file is empty or not a Fernet key.
        """
        # The engine is built here and not left to the plan: the plan builds
        # the token inside `except (TypeError, ValueError)` and reports that as
        # a value no token can hold, and the batch collects every plan's
        # `RuntimeError` as a refusal, so a malformed key or a key never loaded
        # would be misreported as either.
        #
        # A key created under a path with no file opens nothing locked before
        # it existed, so where a token of ours is in the session the lock
        # refuses rather than leave a valid key that opens nothing. Session
        # scope, not the patient's: a key minted here would be the session's
        # key from then on.
        #
        # Nothing is written here (#813). The batch calls this after reading
        # its selection and before it plans, found or not, because it cannot
        # plan without the engine; were the key written here, a batch of IDs
        # matching no patient, an empty report, or a lock then refused would
        # each leave a key file that opens nothing, and every later
        # `Session()` in that directory would turn reversible anonymization
        # on by itself. The file is written by `_commit_lock_key`, after
        # every plan has succeeded.
        try:
            self.key_manager.load_key()
        except FileNotFoundError:
            # `holds_a_token_of_ours`, not `token_of_ours`: a token in
            # the layout releases before 1.0 wrote is one a key created
            # here could not open either, and the patient's own plan
            # refuses it by name; raising that here would refuse every
            # patient in the session over one.
            if any(self.reversibility_service.holds_a_token_of_ours(inst)
                   for p in self.store.patients for st in p.studies
                   for se in st.series for inst in se.instances):
                raise RuntimeError(
                    "lock_identities: there is no key file at "
                    f"{self.key_manager.key_path}, and this session holds an "
                    "identity token this library wrote, which a key created "
                    "here could not open and a lock would replace. Enable "
                    "reversible anonymization with the key the identities "
                    "were locked with, or remove the tokens no key opens with "
                    "discard_identity_tokens(); no key was created, and the "
                    "token this call would have written is unchanged.") from None
        self.reversibility_service._use_key(self.key_manager._key_for_planning())

    def _commit_lock_key(self, plans) -> bool:
        """Write the key the plans were made under, when any carries a token.

        Call it after every plan of the call has succeeded and before the
        first token is embedded. Writes nothing unless some value-set has
        both a token and an instance to embed it in (#813).

        Args:
            plans: Each `_planned_identity_lock` result of the call.

        Returns:
            bool: True when another session wrote a key first: the engine
            is now built over that key, and the caller must plan every
            patient again before embedding anything.
        """
        # A token embedded somewhere: a patient with no instances plans a
        # token from the patient's own values and embeds it on nothing.
        if not any(token and members for _, value_sets in plans
                   for _, token, members in value_sets):
            return False
        planned = self.reversibility_service._engine_key
        key = self.key_manager._commit_planned_key()
        if key == planned:
            return False
        # Lost the race to another session's key: a token built under the
        # planned key would open under no key anyone holds.
        self.reversibility_service._use_key(key)
        return True

    def _lock_patient_identity(self, patient: "Patient", persist: bool,
                               verbose: bool, tags_to_lock: Optional[List[str]]
                               ) -> LockingResult:
        """Plan and write one patient's identity lock.

        Args:
            patient (Patient): The patient, already resolved; the lookup by ID
                is `lock_identities`' alone.
            persist (bool): Write each token to the store immediately.
            verbose (bool): Log a debug line per patient.
            tags_to_lock (Optional[List[str]]): The tags to capture; None for
                the defaults.

        Returns:
            LockingResult: The instances modified.

        Raises:
            RuntimeError: For any refusal `_planned_identity_lock` makes, or a
                persist `_write_identity_lock` cannot complete.
        """
        plan = self._planned_identity_lock(patient, tags_to_lock)
        if self._commit_lock_key([plan]):
            plan = self._planned_identity_lock(patient, tags_to_lock)
        return self._write_identity_lock(patient, plan, persist, verbose)

    def _planned_identity_lock(self, patient: "Patient",
                               tags_to_lock: Optional[List[str]]
                               ) -> Tuple[List[str], List[Tuple[Dict[str, Any], bytes,
                                                                List["Instance"]]]]:
        """Every refusal of one patient's lock, and the tokens it would write.

        Reads the graph and the existing tokens and writes nothing, so the
        batch can plan every patient before it locks any. One token is built
        per distinct record, captured per instance: a restore never writes one
        study's or one instance's values onto another. Every refusal is judged
        on every value-set, and an existing token against its first holder's
        capture.

        Args:
            patient (Patient): The patient to plan.
            tags_to_lock (Optional[List[str]]): The tags to capture; None for
                the defaults.

        Returns:
            Tuple: `(tags, value_sets)`. `tags` names every tag any record
            holds, in `tags_to_lock` order, for the log. Each value-set is
            `(record, token, instances)`: the record all those instances
            share, and the one token that holds it.

        Raises:
            RuntimeError: When the lock would stash what `anonymize()` left,
                lose what the existing token holds, or stash a value no token
                can hold.
        """
        patient_id = patient.patient_id
        if tags_to_lock is None:
            tags_to_lock = list(_DEFAULT_TAGS_TO_LOCK)

        instances = [inst for st in patient.studies for se in st.series
                     for inst in se.instances]

        # A name or ID an instance no longer carries is stashed from the
        # patient, as the no-instances arm below does. The
        # floor's instance rules remove those copies, so after an
        # instance-only anonymize() the copies are gone while the patient
        # still holds the originals, nothing reads as a replacement, and a
        # stash of the copies alone would write a token holding only
        # {'0010,0040': 'O'} over the good one. Where the
        # patient is itself a replacement, the refusal below names it.
        entity_fallback = {"0010,0010": patient.patient_name,
                           # What the export writes: never the synthetic
                           # key of a subject with no Patient ID.
                           "0010,0020": exported_patient_id(patient)}

        def captured(inst, tag):
            """The value the lock stashes for `tag` on `inst`.

            Args:
                inst (Instance): The instance.
                tag (str): The tag, as `gggg,eeee`.

            Returns:
                tuple: `(value, from_patient)`; `from_patient` is True when the
                value came from the patient rather than the instance.
            """
            val = inst.attributes.get(tag)
            if val is None and tag in entity_fallback:
                return entity_fallback[tag], True
            return val, False

        # Grouped by the JSON the token would hold, sorted keys: two
        # instances whose records spell the same JSON share one token and
        # one encryption. A value JSON cannot hold (`bytes`) is keyed by
        # its type and repr, so its group still reaches the refusal at the
        # token build below, which names the tag. Graph order within and
        # across groups, so "first" is the first holder in the graph.
        groups: List[Tuple[Dict[str, Any], List["Instance"]]] = []
        by_key: Dict[str, Tuple[Dict[str, Any], List["Instance"]]] = {}
        for inst in instances:
            record = {}
            for tag in tags_to_lock:
                val, _ = captured(inst, tag)
                if val is not None:
                    record[tag] = val
            key = json.dumps(record, sort_keys=True, default=_unheld_spelling)
            if key not in by_key:
                by_key[key] = (record, [])
                groups.append(by_key[key])
            by_key[key][1].append(inst)
        if not instances:
            # Fallback to Patient object properties if no instances
            # (unlikely): judged by the refusals below like any record,
            # and embedded on nothing.
            record = {}
            if "0010,0010" in tags_to_lock:
                record["0010,0010"] = patient.patient_name
            if "0010,0020" in tags_to_lock:
                record["0010,0020"] = exported_patient_id(patient)
            groups.append((record, []))

        # A replacement is not an identity to keep. The
        # instance carries `anonymize()`'s replacement in its own tags,
        # so a lock taken after it -- the reverse of the documented
        # order, or a re-lock of an already-anonymized patient -- would
        # stash `ANONYMIZED`/`ANON_<hash>` over a good token, report
        # success, and `recover_patient_identity()` would then restore
        # the replacements everywhere while export prints that the
        # originals are recoverable. Refused, naming the value, rather
        # than skipped: a lock must never silently keep nothing. A
        # re-lock of still-original values is allowed and is what
        # recovery answers with.
        #
        # What is refused, exactly: any value about to be stashed
        # -- each tag's copy on every instance, and for name and ID the
        # patient's own value where that copy is absent (above). A copy
        # that is present is what gets stashed, so it alone is checked: a
        # patient reading ANONYMIZED beside copies that still hold the
        # originals has originals to stash.
        #
        # **What a pass wrote is read off the instance, never off a
        # policy.** Once the rule governs the name, the ID's KEEP
        # and every `value:`, `anonymize()` can leave a custom value, an
        # empty one, a shifted date or no element at all, on any tag, and
        # the constants catch none of it. The rule the session holds is
        # gone after a reopen and replaced by a re-audit or
        # `load_config()`, so a predicate on it would let a re-lock after
        # `audit(config_path=)` under a changed rule stash `Project-X`
        # over a held name, or a first lock after a reopen stash an
        # empty one. So each
        # remediation records on the instance what it left, before it
        # writes (`Instance.record_remediation`), and a value is a
        # replacement when it reads as a constant or when the instance it
        # was read from vouches for it -- that record, or `__shifted__`
        # for a shifted date. A name or ID read from the patient is on no
        # instance, so any instance whose copy the patient's write reached
        # vouches for it. The record is keyed on the value, so a restore
        # puts back originals that nothing vouches for.
        #
        # **Per value-set, not per first instance.** Each group's
        # instances are asked about the value they hold, so a patient
        # whose study 2 holds a pass's Accession Number beside a raw study
        # 1 is refused. The
        # patient's own value is asked of every instance **once per tag**
        # and remembered: it is one value, and asking it for each instance
        # that lacks a copy would make the plan quadratic.
        patient_vouched: Dict[str, bool] = {}

        def vouches(inst, tag, val, blank):
            """Whether a remediation or date shift wrote `val` on `inst`.

            Args:
                inst (Instance): The instance holding the value.
                tag (str): The tag, as `gggg,eeee`.
                val (Any): The value.
                blank (bool): Whether `val` is blank; a blank value is
                    never a shifted date.

            Returns:
                bool: True when the instance vouches for the value.
            """
            return (inst.remediation_vouches_for(tag, val)
                    or (not blank and inst.date_shift_vouches_for(tag, val)))

        def written_by_a_pass(tag, val, members):
            """Whether a pass wrote `val` at `tag` on `members`.

            Args:
                tag (str): The tag, as `gggg,eeee`.
                val (Any): The value every member holds.
                members (list): A value-set's instances.

            Returns:
                bool: True when a remediation or date shift vouches for the
                value on an instance that holds it, or on any of the
                patient's instances where some member holds the patient's
                own value.
            """
            if not members:
                return False
            blank = not str(val if val is not None else "").strip()
            own = members
            if tag in entity_fallback:
                own = [inst for inst in members if inst.attributes.get(tag) is not None]
                if len(own) < len(members):
                    # Some hold the patient's value, so `val` is it.
                    if tag not in patient_vouched:
                        patient_vouched[tag] = any(vouches(inst, tag, val, blank)
                                                   for inst in instances)
                    if patient_vouched[tag]:
                        return True
            return any(vouches(inst, tag, val, blank) for inst in own)

        def is_replacement(tag, val, members):
            """Whether `val` at `tag` is a replacement rather than an original.

            Args:
                tag (str): The tag, as `gggg,eeee`.
                val (Any): The value every member holds.
                members (list): A value-set's instances.

            Returns:
                bool: True for an `ANON_` name or ID, or a value a pass
                wrote.
            """
            return (_is_replacement_name(val) or _is_replacement_id(val)
                    or written_by_a_pass(tag, val, members))

        # **No message below names the patient.** Before `anonymize()`
        # its Patient ID is the original, and after it the pseudonym, which
        # is kept off the console; so "this patient", and the advice
        # spells the ID as a placeholder -- the caller holds the one it
        # passed, and the batch numbers each refusal. A replaced Patient ID
        # is described rather than quoted, because the validator refuses
        # any literal on it: the value is always the patient's own ID.
        # Every other replacement is quoted; it is what says which pass
        # wrote it.
        def blanked_tags():
            """The tags of `tags_to_lock` a pass emptied or removed.

            Returns:
                list: Each tag, in `tags_to_lock` order, that is blank or
                absent in some value-set whose instances' records say
                a pass left it so.
            """
            return [tag for tag in tags_to_lock
                    if any(not str(record.get(tag) or "").strip()
                           and written_by_a_pass(tag, record.get(tag), members)
                           for record, members in groups)]

        def carries_a_token_of_ours():
            """Whether any instance holds an identity token this library
            wrote, in either layout: whether this lock is a re-lock.

            Returns:
                bool: True for a token `token_of_ours` returns, and for
                one in the layout releases before 1.0 wrote.
            """
            for inst in instances:
                try:
                    if self.reversibility_service.token_of_ours(inst) is not None:
                        return True
                except _TokenOfAnEarlierLayout:
                    return True
            return False

        def replacement_counts(dropped):
            """Per instance, over `dropped`: how many a pass wrote, and how
            many still hold an original. For the replacement refusal only.

            Each instance's own record is read, never
            `written_by_a_pass`. That asks every instance of the patient
            about a name or ID an instance has no copy of, which answers
            whether the patient is refused, not how many instances a pass
            reached (the review of #1061; the blank-tag refusal's `left`
            below is the same rule). An instance is written when a dropped tag holds a
            replacement constant, or its own copy (present, or absent for
            a tag the patient does not stand in for) is one its own
            record or date shift vouches for. It is holding when a dropped
            tag holds what the lock would stash, non-blank, no constant,
            and vouched by nothing: its own record for a copy, and for a
            name or ID taken from the patient, no instance of the patient
            (the patient's value is one value, asked once per tag). A
            source's own blank is neither, so the two need not add up.

            Args:
                dropped (list): The tags the refusal's advice drops.

            Returns:
                tuple: `(written, holding)`, instance counts.
            """
            from_patient_vouched = {}
            written = holding = 0
            for inst in instances:
                wrote = held = False
                for tag in dropped:
                    val, from_patient = captured(inst, tag)
                    blank = not str(val if val is not None else "").strip()
                    if not blank and (_is_replacement_name(val)
                                      or _is_replacement_id(val)):
                        wrote = True
                        continue
                    if from_patient:
                        if blank:
                            continue
                        if tag not in from_patient_vouched:
                            from_patient_vouched[tag] = any(
                                vouches(other, tag, val, False)
                                for other in instances)
                        held = held or not from_patient_vouched[tag]
                        continue
                    if vouches(inst, tag, val, blank):
                        wrote = True
                    elif not blank:
                        held = True
                written += wrote
                holding += held
            return written, holding

        for record, members in groups:
            for tag, val in record.items():
                if not (str(val).strip() and is_replacement(tag, val, members)):
                    continue
                shown = ("a replacement Patient ID"
                         if tag == "0010,0020" or str(val) == patient_id else repr(val))
                where = ("lock_identities: this patient already "
                         f"carries a replacement in {tag} ({shown})")
                opening = where + (", so there is no original identity left "
                                   "to stash. ")
                # Both arms drop the same tags: every tag holding a
                # replacement in any value-set, and every tag the pass
                # emptied or removed, which the blank-tag refusal below
                # would refuse next (#593).
                replaced = {t for rec, mem in groups for t, v in rec.items()
                            if str(v).strip() and is_replacement(t, v, mem)}
                emptied = set(blanked_tags())
                dropped = [t for t in dict.fromkeys(tags_to_lock)
                           if t in replaced or t in emptied]
                # **A patient part of which a pass wrote is counted
                # (#1069).** A series ingested after `anonymize()` holds
                # every original beside an instance holding the pass's
                # values, and "no original identity left to stash" is
                # false of it. Same treatment as #594's blank-tag refusal:
                # counts and tags, no value; with nothing held, the
                # sentence it has had, byte for byte.
                written, holding = replacement_counts(dropped)
                counted = None
                if holding:
                    one = len(dropped) == 1
                    named = (dropped[0] if one else
                             "one or more of " + ", ".join(dropped))
                    counted = (
                        f"{where}. anonymize() replaced, emptied or removed "
                        f"{named} on {written} of this patient's "
                        f"{len(instances)} instances, and "
                        f"{'it' if one else 'one or more of them'} still holds "
                        f"an original on {holding}, "
                        + ("so the lock would stash an original for some "
                           "instances and none for others. " if one else
                           "so the lock would not stash an original in each "
                           "of them for every instance. "))
                # **A re-lock keeps the advice it has had since #492.**
                # Where the patient already carries a token of ours,
                # dropping the replaced tags is refused by the loss check
                # below ("would replace it with nothing"), so no list
                # works and the true advice is not to re-lock. Asked only
                # here, on the refusal path: a lock that goes through
                # pays nothing for it, and `token_of_ours` reads the
                # item's shape with no key and no decrypt. This refusal
                # is still raised before any token is opened, so a
                # patient carrying a token 1.x cannot read *and* a
                # replacement meets this one first, as before.
                #
                # Over a patient some instance of which still holds an
                # original, the opening is the counted one (#1069) and the
                # advice is the same (owner ruling X9-Q5, "Count, no
                # path"): the only path that runs today --
                # `recover_patient_identity(restore=True)`, lock, pass --
                # writes the token's name, birth date and sex over the
                # late instance's own, so naming it would advise a loss.
                if carries_a_token_of_ours():
                    raise RuntimeError(
                        (counted or opening) + "Lock identities before "
                        "anonymize(), and do not re-lock a patient after it; "
                        "the token this call would have written is unchanged.")
                # A first lock (#593): the only way to follow "before
                # anonymize()" after it has run is to drop the tag, so
                # the advice is the caller's `tags_to_lock` less every
                # tag holding a replacement in any value-set *and* every
                # tag the pass emptied or removed, which the blank-tag
                # refusal below would refuse next. Under the floor that
                # is one retry where it was three. It names tags and a
                # placeholder, never a value or the patient. Not a
                # promise that the advised call succeeds: the rarer
                # refusals below can still meet it, each with its own
                # advice.
                rest = [t for t in tags_to_lock if t not in dropped]
                if counted is not None:
                    # #594's words: the advised lock stashes the dropped
                    # tags for no instance, so the originals still there
                    # are in no token. Not #593's "names no tag that still
                    # holds an original" when nothing is left: the dropped
                    # tags still hold one.
                    one = len(dropped) == 1
                    advice = (
                        f"To lock this patient now without "
                        f"{'it' if one else 'them'}, call lock_identities("
                        f"<its Patient ID>, tags_to_lock={rest!r}), which "
                        f"stashes {'it' if one else 'them'} for no instance: a "
                        f"value {'it still holds' if one else 'they still hold'} "
                        "would be in no token, and could not be recovered if a "
                        "later anonymize() replaces, empties or removes it "
                        "there too"
                        if rest else
                        "tags_to_lock names no other tag, so there is nothing "
                        "else to lock")
                    raise RuntimeError(
                        f"{counted}{advice}; the token this call would have "
                        "written is unchanged.")
                advice = (f"To lock this patient now without {', '.join(dropped)}, "
                          f"call lock_identities(<its Patient ID>, tags_to_lock={rest!r})"
                          if rest else
                          "tags_to_lock names no tag that still holds an original, "
                          "so there is nothing else to lock")
                raise RuntimeError(
                    opening + f"Lock identities before anonymize(). {advice}; "
                    "the token this call would have written is unchanged.")

        # A re-lock may not stash less than the token it replaces.
        # Under an EMPTY or REMOVE rule, `anonymize()` leaves `""` or
        # nothing, which no replacement test catches, and a lock taken
        # after it would write a token without the value over one that
        # held it. Every tag the existing token holds non-blank is
        # checked, whether or not `tags_to_lock` names it: a narrower
        # re-lock after `anonymize()` drops the held name just as a blank
        # does. A tag this lock does not name is lost
        # only where the instance no longer carries an original for it --
        # blank, absent, or a replacement -- so a narrower re-lock of
        # still-original values is allowed, and a wider re-lock
        # (a tag the token never held) loses nothing.
        #
        # **Every distinct token on the patient is read, not the first
        # instance's**, because the write embeds the new token on
        # every instance: a token on a second study -- a pair merged by
        # `audit()`, a study ingested after the lock -- would otherwise
        # be replaced unexamined. Read through the strict `held_identity`,
        # so a token of ours this key cannot open is a refusal rather
        # than "no token": a tolerant read answers None for both, and a
        # re-lock under a mistyped key path would replace a token the
        # real key opens. A foreign `(0400,0500)` is "no token" and
        # is replaced. The instances are grouped by
        # token bytes first and each distinct token is decrypted once: a
        # value-set's instances share one, and a 100k-instance patient
        # must not pay 100k decrypts.
        #
        # **Each token is judged against its first holder's capture.**
        # The token's own first instance, in graph order,
        # stands where the patient's first instance stood. Not every
        # holder: a store a release before 0.9.8 wrote carries one token
        # holding study 1's values on every study, and a re-lock of its
        # raw data would then be refused on study 2 -- whose own
        # `ACC-TWO` is not the `ACC-ONE` the token holds -- with advice
        # (restore, then lock) that writes `ACC-ONE` over it. Judged by
        # the first holder, that store re-locks, and study 2
        # gets a token of its own. The residual: on
        # such a store *anonymized*, a holder outside study 1 holds the
        # pass's value, which only a record written since 0.9.8
        # could vouch for, so its new token can stash that value -- one
        # the old token never held either.
        if instances:
            carrying: Dict[bytes, List["Instance"]] = {}
            for inst in instances:
                try:
                    content = self.reversibility_service.token_of_ours(inst)
                except _TokenOfAnEarlierLayout:
                    # Not foreign: read as foreign it would be replaced
                    # and the identity lost under a lock that
                    # reported success.
                    # 1.x does not read it, so nothing says what a
                    # replacement would lose.
                    raise RuntimeError(
                        "lock_identities: this patient carries an identity "
                        "token in the layout Isocenter wrote before 1.0, "
                        "which 1.x does not read, and this lock would "
                        "replace it; recover it with Isocenter 0.9.x and the "
                        "key it was locked with, or remove it with "
                        "discard_identity_tokens() to lock this patient "
                        "again. The token this call would have written is "
                        "unchanged.") from None
                if content is not None:
                    carrying.setdefault(content, []).append(inst)
            tokens = []
            for content, holders in carrying.items():
                try:
                    values = self.reversibility_service.open_token(content)
                except _TokenOfALaterScheme:
                    # It holds a record, so the no-record text below would
                    # be false; a later release's scheme is not this one's
                    # to read, and replacing it unread is what the next
                    # refusal exists to stop.
                    raise RuntimeError(
                        "lock_identities: this patient carries an identity "
                        f"token that the key at {self.key_manager.key_path} "
                        "opens but that was written by a later release of "
                        "this library, so what it holds cannot be read here, "
                        "and this lock would replace it unread; the token "
                        "this call would have written is unchanged.") from None
                except _TokenHoldsNoRecord:
                    # The key *opens* this one, so the wrong-key text
                    # below would be false. Refused all the same: what it
                    # holds cannot be read, so nothing says what a
                    # replacement would lose. Another key is no advice: a
                    # key that opens it is already in hand. The way out is
                    # to remove it, which discard_identity_tokens() does
                    # for a token that opens to no record (#629).
                    raise RuntimeError(
                        "lock_identities: this patient carries an identity "
                        f"token that the key at {self.key_manager.key_path} "
                        "opens but that holds no identity record this "
                        "library writes, so what it holds cannot be "
                        "recovered, and this lock would replace it unread. "
                        "To lock this patient again, remove it with "
                        "discard_identity_tokens(); the token this call "
                        "would have written is unchanged.") from None
                except RuntimeError:
                    raise RuntimeError(
                        "lock_identities: this patient carries an identity "
                        f"token that the key at {self.key_manager.key_path} "
                        "does not decrypt, and this lock would replace it. "
                        "Enable reversible anonymization with the key the "
                        "identity was locked with, or remove the tokens it "
                        "does not open with discard_identity_tokens(); the "
                        "token this call would have written is unchanged.") from None
                # `all`, not `any`: an instance carrying the same bytes
                # without a stamp is a file that arrived carrying it.
                stamped = all(inst.identity_token_is_this_stores(content)
                              for inst in holders)
                tokens.append((values, stamped, holders[0]))

            for held, _, holder in tokens:
                for tag, kept in held.items():
                    if not str(kept or "").strip():
                        continue
                    named = tag in tags_to_lock
                    new, _ = captured(holder, tag)
                    if not named and new is not None and str(new).strip() \
                            and is_replacement(tag, new, [holder]):
                        new = None
                    if new is None or not str(new).strip():
                        lost = ("nothing" if new is None else "an empty value") if named \
                            else "nothing (tags_to_lock does not name it)"
                        raise RuntimeError(
                            "lock_identities: this patient already has a "
                            f"locked identity holding {tag}, and this lock would "
                            f"replace it with {lost}; lock identities before "
                            "anonymize(), and do not re-lock a patient after it; "
                            "the token this call would have written is unchanged.")

            # A token this store did not write may not be replaced with a
            # value that differs from what it holds. A file
            # exported with a locked identity carries the token and the
            # pass's values but no record -- a record is never a written
            # byte -- so on a store that ingested it nothing says whether
            # a `value:` or `KEEP` rule's output is an original, and a
            # re-lock would stash `Project-X`, or a shifted birth date,
            # over the held one. The lock stamps every token it embeds
            # (`Instance.record_identity_token`, persisted as
            # `__locked__`), and a token nothing vouches for is judged by
            # what it holds: each non-blank value must be exactly what
            # this lock would stash. For a token this store wrote, a
            # deliberate `set_attr` then a re-lock
            # stashes the new value, and a tag the token never held is
            # not protected. After the loss check above, so
            # `floor_birth_only`'s message stays what it was: a blank is
            # a loss, not a different value. The message names no value:
            # the held one is an original, and the current one may be.
            for held, stamped, holder in tokens:
                if stamped:
                    continue
                for tag, kept in held.items():
                    if not str(kept or "").strip():
                        continue
                    named = tag in tags_to_lock
                    new = captured(holder, tag)[0]
                    if not _same_stashed_value(new, kept):
                        # A tag this lock does not name leaves the token
                        # altogether, and the instance keeps whatever the
                        # pass left there: "nothing", not "a different
                        # one". So the tag named is the
                        # token's own, which the caller need not have
                        # named.
                        lost = "a different one" if named \
                            else "nothing (tags_to_lock does not name it)"
                        raise RuntimeError(
                            "lock_identities: this patient's identity token did "
                            "not come from this store, so the value it holds in "
                            f"{tag} cannot be told from what anonymize() left, and "
                            f"this lock would replace it with {lost}. "
                            "recover_patient_identity(<its Patient ID>, "
                            "restore=True) puts the held values back, and a lock "
                            "after that is accepted; the token this call would "
                            "have written is unchanged.")

            # A first lock of a tag the pass emptied or removed has no
            # token to lose, but would report success over a token without
            # the value it exists to hold: a lock that silently
            # kept nothing. The record names the
            # tags themselves, on any tag and after a reopen. The advice is
            # the caller's `tags_to_lock` less those tags.
            #
            # **A patient part of which a pass wrote is counted (#594).**
            # A study or series ingested after `anonymize()` still holds
            # the originals beside instances the pass blanked, and "this
            # patient holds no value" is then true of some instances
            # only; the advised lock goes through and stashes the tag for
            # none, so the originals that are still there are in no
            # token. Still refused (owner ruling Q5 A; stashing them is
            # #1054), in a sentence that counts both and says what the
            # advice leaves out. Per instance, never per value-set: a
            # source's own blank shares a record with a pass's blank and
            # is neither a pass's doing nor a value held, so it is in
            # neither count and the two need not add up to the total.
            # `holding` reads the blanked tags only, since those are what
            # the advice drops, and reads what the lock would stash, so
            # a name the patient holds for an instance with no copy is a
            # value held. Counts and tags; no value. With nothing held,
            # the sentence is the one it has been, byte for byte.
            #
            # **Whether the patient is refused and how many instances a
            # pass reached are two questions.** `blanked_tags()` answers
            # the first, and for a name or ID an instance has no copy of
            # it asks every instance of the patient (`patient_vouched`):
            # the value is the patient's, and any instance the patient's
            # write reached vouches for it. `left` answers the second
            # from the instance's own record alone. Asked through
            # `written_by_a_pass`, a file that never carried a Patient's
            # Name was counted as one a pass emptied because another
            # instance's record said so (review of #1061). Do not fold
            # the two back into one predicate.
            blanked = blanked_tags()
            holding = sum(len(members) for record, members in groups
                          if any(str(record.get(tag) or "").strip() for tag in blanked))
            if holding:
                left = sum(any(not str(record.get(tag) or "").strip()
                               and vouches(inst, tag, inst.attributes.get(tag), True)
                               for tag in blanked)
                           for record, members in groups for inst in members)
                rest = [tag for tag in tags_to_lock if tag not in blanked]
                one = len(blanked) == 1
                named = blanked[0] if one else "one or more of " + ", ".join(blanked)
                # With one tag, some instance holds it and some does not.
                # With several that is true per tag and not per instance
                # (each instance may hold one of them), so the clause
                # says only what holds in every shape.
                uneven = ("so the lock would stash an original for some instances "
                          "and none for others" if one else
                          "so the lock would not stash an original in each of them "
                          "for every instance")
                advice = (f"To lock this patient without {'it' if one else 'them'}, "
                          f"call lock_identities(<its Patient ID>, tags_to_lock={rest!r}), "
                          f"which stashes {'it' if one else 'them'} for no instance: a "
                          f"value {'it still holds' if one else 'they still hold'} would "
                          "be in no token, and could not be recovered if a later "
                          "anonymize() empties or removes it there too"
                          if rest else
                          "tags_to_lock names no other tag, so there is nothing "
                          "else to lock")
                if not left:
                    # **No instance is blank by its own record (#1070).**
                    # Then every blanked tag is a name or ID an instance
                    # has no copy of, named because the patient's own
                    # value is blank and a record of a pass on some
                    # instance vouches for that blank (`patient_vouched`)
                    # -- an inference from another instance, which a hand
                    # edit can make stale. "On 0 of N" gave no reason for
                    # the refusal, so the sentence says what was found:
                    # the patient's blank, the record behind it, and how
                    # many instances take it for want of a copy. `left`
                    # is not widened to count them: that is the fold the
                    # comment above forbids.
                    taken = sum(any(inst.attributes.get(tag) is None
                                    for tag in blanked)
                                for inst in instances)
                    held, takes = (("holds", "takes") if taken == 1
                                   else ("hold", "take"))
                    found = (
                        f"is blank, and a record anonymize() left on one or "
                        f"more of its instances vouches for that blank; "
                        f"{taken} of its {len(instances)} instances {held} no "
                        f"copy of it and {takes} the patient's, and it still "
                        f"holds a value on {holding}"
                        if one else
                        f"are blank, and records anonymize() left on its "
                        f"instances vouch for those blanks; {taken} of its "
                        f"{len(instances)} instances {held} no copy of one or "
                        f"more of them and {takes} the patient's, and one or "
                        f"more of them still holds a value on {holding}")
                    raise RuntimeError(
                        f"lock_identities: this patient's own "
                        f"{' and '.join(blanked)} {found}, {uneven}. "
                        f"{advice}; the token this call would have written is "
                        "unchanged.")
                raise RuntimeError(
                    f"lock_identities: anonymize() emptied or removed {named} on "
                    f"{left} of this patient's {len(instances)} instances, and "
                    f"{'it' if one else 'one or more of them'} still holds a value "
                    f"on {holding}, {uneven}. "
                    f"{advice}; the token this call would have written is unchanged.")
            if blanked:
                rest = [tag for tag in tags_to_lock if tag not in blanked]
                advice = (f"To lock this patient without "
                          f"{'it' if len(blanked) == 1 else 'them'}, call "
                          f"lock_identities(<its Patient ID>, tags_to_lock={rest!r})"
                          if rest else
                          "tags_to_lock names no other tag, so there is nothing "
                          "else to lock")
                raise RuntimeError(
                    "lock_identities: this patient holds no value in "
                    f"{', '.join(blanked)}, which anonymize() emptied or removed, "
                    "so there is no original left to stash. "
                    f"{advice}; the token this call would have written is unchanged.")

        # A blank Patient's Name under a rule that blanks it is refused
        # even where no record says a pass wrote the blank. On a store
        # this release wrote, that blank may be the source's own, and it
        # is refused all the same. It is also what stands over a store
        # with no record that left `""` on each copy under an EMPTY rule:
        # with the rule loaded this refuses it. **Do not gate it on a
        # status.** `anonymize() -> audit() -> lock_identities()`
        # re-records CLEARED over the REMEDIATED, so a gate on REMEDIATED
        # would read "not anonymized", and the lock would write a token
        # without the original name. The rule is every policy that can
        # have written the name:
        # the one the last `audit()` resolved, and
        # `configuration.phi_tags`, which `audit(config_path=)` does not
        # assign; the audited one is named first.
        if "0010,0010" in tags_to_lock and any(
                not str(record.get("0010,0010") or "").strip() for record, _ in groups):
            policies = [policy for policy in (self._audited_phi_tags,
                                              self.configuration.phi_tags)
                        if policy is not None]
            emptying = [_owned_rule(policy, "0010,0010")[0] for policy in policies]
            emptying = [action for action in emptying if action in ("EMPTY", "REMOVE")]
            if emptying:
                rest = [tag for tag in tags_to_lock if tag != "0010,0010"]
                advice = (f"To lock this patient without the name, call "
                          f"lock_identities(<its Patient ID>, tags_to_lock={rest!r})"
                          if rest else
                          "tags_to_lock names no other tag, so there is nothing "
                          "else to lock")
                raise RuntimeError(
                    "lock_identities: this patient holds no value in "
                    f"0010,0010 under a rule of {emptying[0]} on it, and a blank "
                    "Patient's Name is not locked under a rule that blanks it. "
                    f"{advice}; the token this call would have written is unchanged.")

        # Every copy of an owner-stamped tag blanked while the owner holds
        # a value (#761). A token keeps what each instance held (the L8
        # ruling), so it would hold `''`, the lock would report success,
        # and a restore would write the blank over the patient -- for the
        # ID, an ID-less patient, and the original unrecoverable. Refused
        # rather than read from the patient, which would reverse the
        # ruling; only when *every* copy is present and blank, because
        # recovery takes the first non-blank token, and a copy that is
        # absent is already read from the patient (`captured`). A subject
        # with no Patient ID exports `''`, so its blank is the truth.
        owned = (("0010,0020", exported_patient_id(patient), "Patient ID"),
                 ("0010,0010", patient.patient_name, "Patient's Name"))
        for tag, held, what in owned:
            if (tag not in tags_to_lock or not instances
                    or not str(held or "").strip()):
                continue
            copies = [captured(inst, tag) for inst in instances]
            if all(not from_patient and not str(val if val is not None else "").strip()
                   for val, from_patient in copies):
                rest = [t for t in tags_to_lock if t != tag]
                advice = (f"call lock_identities(<its Patient ID>, tags_to_lock={rest!r})"
                          if rest else
                          "tags_to_lock names no other tag, so there is nothing "
                          "else to lock")
                raise RuntimeError(
                    f"lock_identities: this patient holds a {what}, and every "
                    f"instance's copy of {tag} is blank, so the token would "
                    f"restore the patient with no {what}. Put the value back "
                    f"on its instances, or {advice}; the token this call would "
                    "have written is unchanged.")

        # Instances to secure and nothing to stash. An empty record
        # builds no token (`generate_identity_token` returns `b""`) and
        # `embed_identity_token` embeds nothing for it, so the lock
        # would touch no instance -- a re-lock would leave the earlier
        # token in place -- and still return `N instances secured`.
        # Last among the refusals, so every more
        # specific one keeps its message. Not for a patient with no
        # instances, whose `0 instances secured` is already true; and not
        # for a record holding a blank, which is not empty (blanks are the
        # loss checks' concern above). The tags are the caller's own
        # argument; no patient, no value. **Counted per instance:** any
        # instance with nothing to stash refuses the lock, and the
        # message counts them: a patient partly locked would be reported
        # secured.
        if instances:
            empty = sum(len(members) for record, members in groups if not record)
            if empty and tags_to_lock:
                raise RuntimeError(
                    f"lock_identities: {empty} of {len(instances)} instances of this "
                    f"patient hold no value in {', '.join(tags_to_lock)}, every tag "
                    "tags_to_lock names, so there is nothing to stash on them and "
                    "the lock would secure nothing there. Name tags every instance "
                    "of this patient carries; the token this call would have "
                    "written is unchanged.")
            if empty:
                raise RuntimeError(
                    "lock_identities: tags_to_lock names no tag, so there is "
                    "nothing to stash and the lock would secure nothing. Name a "
                    "tag this patient's instances carry; the token this call "
                    "would have written is unchanged.")

        # The token is built here, in the plan, and not where it is
        # embedded: it is `json.dumps` of the values, and a value JSON
        # cannot hold (an OB element is ingested as `bytes`) would raise
        # `TypeError` from the write, after every earlier patient of a
        # batch was locked and persisted. Building it reads and writes
        # nothing, so
        # the plan still locks no one, and the failure is a refusal like
        # any other, naming the tag. One encryption per value-set, not per
        # instance: equal records share the bytes.
        value_sets = []
        for record, members in groups:
            try:
                token = self.reversibility_service.generate_identity_token(
                    original_attributes=record)
            except (TypeError, ValueError):
                unheld = []
                for tag, val in record.items():
                    try:
                        json.dumps(val)
                    except (TypeError, ValueError):
                        unheld.append(tag)
                unheld = unheld or list(record)
                rest = [tag for tag in tags_to_lock if tag not in unheld]
                kinds = sorted({type(record[tag]).__name__ for tag in unheld})
                advice = (f"To lock this patient without "
                          f"{'it' if len(unheld) == 1 else 'them'}, call "
                          f"lock_identities(<its Patient ID>, tags_to_lock={rest!r})"
                          if rest else
                          "tags_to_lock names no other tag, so there is nothing "
                          "else to lock")
                raise RuntimeError(
                    "lock_identities: this patient holds a value in "
                    f"{', '.join(unheld)} that no token can hold ({', '.join(kinds)}), "
                    "so there is nothing to stash for it. "
                    f"{advice}; the token this call would have written is unchanged."
                ) from None
            value_sets.append((record, token, members))

        tags = [tag for tag in dict.fromkeys(tags_to_lock)
                if any(tag in record for record, _ in groups)]
        return tags, value_sets

    def _write_identity_lock(self, patient: "Patient",
                             plan: Tuple[List[str], List[Tuple[Dict[str, Any], bytes,
                                                              List["Instance"]]]],
                             persist: bool, verbose: bool) -> LockingResult:
        """Embed each token of a plan in its value-set's instances.

        Args:
            patient (Patient): The patient the plan is for.
            plan (Tuple): What `_planned_identity_lock` returned for it.
            persist (bool): Write each token to the store immediately.
            verbose (bool): Log a debug line for the patient.

        Returns:
            LockingResult: The instances modified.
        """
        if verbose:
            # Counts, not the ID: see `lock_identities`. Here and not in
            # the plan, so the batch logs each patient as it locks it.
            get_logger().debug(
                f"Preserving identity for a patient of {len(patient.studies)} "
                f"stud{'y' if len(patient.studies) == 1 else 'ies'}...")
        # Encrypted once per value-set, in the plan (see its end).
        tags, value_sets = plan
        token_of = {id(inst): token for _, token, members in value_sets
                    for inst in members}
        modified_instances = []

        # Graph order, as before: every instance the plan read is in
        # exactly one value-set, and nothing runs between plan and write.
        for st in patient.studies:
            for se in st.series:
                for inst in se.instances:
                    self.reversibility_service.embed_identity_token(
                        inst, token_of[id(inst)])
                    modified_instances.append(inst)

        if persist and modified_instances:
            self.store_backend.update_attributes(modified_instances)
            get_logger().info(
                f"Secured identity (tags: {tags}) in "
                f"{len(modified_instances)} instances of one patient.")

        return LockingResult(modified_instances)

    def lock_identities_batch(self,
                              patient_ids: Union[List[str],
                                                 "PhiReport",
                                                 List["PhiFinding"]],
                              auto_persist_chunk_size: int = 0,
                              tags_to_lock: Optional[List[str]] = None,
                              *,
                              persist: bool = False,
                              verbose: bool = True
                              ) -> Union[List["Instance"], LockingResult]:
        """
        Lock the identities of several patients. See `lock_identities()`.

        Args:
            patient_ids (Union[Iterable[str], PhiReport]): The patients to
                lock: an iterable of Patient IDs (read once, so an iterator
                works), a `PhiReport`, or an iterable of findings, which
                may be mixed with IDs. It is read as every other method
                reads `patient_ids`, except that `None` is refused. There is
                no spelling for "lock every patient", and the report that
                `audit()` returns locks every patient that its scan found.
            auto_persist_chunk_size (int): If > 0, persists changes and
                releases memory every N instances, and the call returns an
                empty list.
            tags_to_lock (List[str], optional): Passed to every patient's
                lock. When omitted, `lock_identities()`'s five default tags
                apply.
            persist (bool): Passed to every patient's lock: each patient's
                instances are written as they are locked. With
                `auto_persist_chunk_size > 0` as well, an instance is
                written twice (with its patient, then with its chunk),
                which is redundant, not wrong.
            verbose (bool): Passed to every patient's lock: one debug line
                per patient.

        Returns:
            Union[List[Instance], LockingResult]: All modified instances, or
            an empty list when `auto_persist_chunk_size > 0`.

        Raises:
            RuntimeError: If reversible anonymization is not enabled, or if
                any patient found cannot be locked as asked (the refusals
                that `lock_identities()` lists). Every patient is checked
                before any is locked. So the one error lists each refused
                patient with its own message, in Patient ID order, and no
                patient is locked, whatever `persist` or
                `auto_persist_chunk_size` says. A Patient ID that matches no
                patient is logged, not raised. The promise is about
                refusals, not about the store (see `sqlite3.Error`). No
                message names a patient. Each refusal is prefixed
                `[n of m]`, its place among the `m` patients found, in
                Patient ID order. So the refused patient is
                `sorted(ids that matched a patient)[n - 1]`. The refusal
                raised before any plan (no key file, and a token that this
                library wrote somewhere in the session) is one message with
                no number, and it creates no key.
            TypeError: If `patient_ids` is `None`, is a bare `str` (the
                single-ID spelling is `lock_identities(patient_id)`), is
                bytes-like, is not iterable, or holds an item that is
                neither a `str` nor a finding. The message names such an
                item by its position and type, never by its value. It is
                raised before the key is loaded or created, and before any
                patient is planned.
            ValueError: If the key file is empty or is not a Fernet key, as
                for `lock_identities()`.
            Exception: If a background `save()` failed and still fails. The
                lock's drain runs that save again and raises what it
                raises, before any token is embedded, as for
                `lock_identities()` (#941).
            sqlite3.Error: If a store write failed while tokens were being
                persisted (`persist=True` writes per patient,
                `auto_persist_chunk_size` per chunk). It is raised after one
                `ERROR` audit row. A store write that found no row for an
                instance raises `RuntimeError` instead (see
                `lock_identities()`), with the same shape and timing. Both
                are raised after the tokens are embedded, unlike the
                refusals above. **Nothing is rolled back across writes.**
                Patients written before the failure stay locked in the
                store. The failed write stored none of its instances (they
                hold their new tokens in memory, marked modified, and a
                later `save()` writes them). The patients after it in
                Patient ID order are not locked. One write is one
                transaction. With both `persist=True` and
                `auto_persist_chunk_size`, each instance is written with its
                patient and again with its chunk. So where a chunk write
                fails, its instances were already stored with their
                patients.
        """
        if not self.reversibility_service:
            raise RuntimeError("Reversible anonymization not enabled.")

        # The selection is read before the key, so a refused argument
        # creates no key file. Its shape through the one helper
        # every door uses, with the two knobs that exist for this caller:
        # `None` is refused rather than read as every patient -- which
        # would lock the whole session -- and an item may be a finding,
        # this method's documented input. A bare `str` or `bytes` is
        # refused, not iterated.
        if hasattr(patient_ids, 'findings'):  # PhiReport
            iterable_data = patient_ids.findings
        else:
            iterable_data = _lock_selection(patient_ids, "patient_ids")
        self._key_for_locking()

        # Normalize input to a set of strings
        normalized_ids = set()

        for item in iterable_data:
            if isinstance(item, str):
                normalized_ids.add(item)
            # `is not None`, not truthiness: an empty Patient ID is a
            # patient, and a report that names one must lock it --
            # skipped, its name would be unrecoverable after `anonymize()`
            # and the `[n of m]` numbering below would name the wrong
            # patient.
            elif hasattr(item, 'patient_id') and item.patient_id is not None:
                normalized_ids.add(item.patient_id)

        # Sorted, not a set's hash order: the refusal below names patients
        # in this order, and the locks run in it.
        start_ids = sorted(normalized_ids)

        modified_instances = []  # Only used if auto_persist_chunk_size == 0
        current_chunk = []      # Used if auto_persist_chunk_size > 0

        count_patients = 0
        count_instances_chunked = 0

        # Optimization: Create a lookup map for O(1) access
        patient_map = {p.patient_id: p for p in self.store.patients}

        # Every patient is planned before any is locked: locking as it
        # planned, a refusal part-way would leave an arbitrary subset
        # locked, and nothing would say which. A plan reads and writes
        # nothing, so a refusal leaves no token, whatever `persist` or
        # `auto_persist_chunk_size` says.
        #
        # A refusal names no patient (`_planned_identity_lock`), so each
        # is numbered by its place among the patients found, in Patient ID
        # order -- the order they are planned and locked in -- and
        # `sorted(found)[n - 1]` is the patient. An ID that matched no
        # patient is not counted.
        plans, refusals = {}, []
        found = [pid for pid in start_ids if pid in patient_map]
        missing_ids = len(start_ids) - len(found)
        for place, pid in enumerate(found, start=1):
            try:
                plans[pid] = self._planned_identity_lock(patient_map[pid], tags_to_lock)
            except RuntimeError as refusal:
                refusals.append(f"[{place} of {len(found)}] {refusal}")

        if missing_ids:
            # Counted, not named: see `lock_identities`. Before the refusal
            # below, which would otherwise swallow it.
            get_logger().error(
                f"lock_identities: {missing_ids} Patient ID"
                f"{'' if missing_ids == 1 else 's'} given matched no patient "
                "in the session (batch processing).")

        if refusals:
            raise RuntimeError(
                f"lock_identities: {len(refusals)} of {len(found)} "
                "patients cannot be locked as asked, so no patient was locked. "
                "Each is numbered by its place among the patients found, in "
                "Patient ID order. Lock the others without these, and each of "
                "these as its message says:\n" + "\n".join(refusals))

        # Drained after every plan and before the first token is embedded,
        # for the reason `lock_identities` gives. Once, here: nothing
        # below enqueues a save, so the
        # per-patient writes (`persist=True`) and the chunk flushes
        # (`auto_persist_chunk_size`) all find the rows a queued save was
        # about to write. **Before the key is committed**: the drain can
        # raise a failed background save (#941), and a lock that raises
        # there has locked nobody, so it must not leave a new key file
        # behind (#813; review of #1015, finding 3).
        if hasattr(self, 'persistence_manager'):
            self.persistence_manager.flush()

        # The key file is written only now, every plan having succeeded,
        # and only when one carries a token (#813). If another session
        # wrote its key first, every patient is planned again under it.
        if self._commit_lock_key(plans.values()):
            plans = {pid: self._planned_identity_lock(patient_map[pid], tags_to_lock)
                     for pid in plans}

        with progress_bar(plans, desc="Locking Identities",
                          unit="patient") as pbar:
            for pid in pbar:
                # Forwarded, not hardcoded: a `PhiReport` is the README's
                # form of `lock_identities`, and a loop that writes
                # `persist=False` here turns `persist=True` on that call
                # into one that writes nothing and says nothing.
                res = self._write_identity_lock(
                    patient_map[pid], plans[pid], persist=persist, verbose=verbose)

                if auto_persist_chunk_size > 0:
                    current_chunk.extend(res)
                    if len(current_chunk) >= auto_persist_chunk_size:
                        self.store_backend.update_attributes(current_chunk)
                        count_instances_chunked += len(current_chunk)
                        current_chunk = []  # Release memory
                else:
                    modified_instances.extend(res)

                count_patients += 1

        # Final cleanup
        if auto_persist_chunk_size > 0:
            if current_chunk:
                self.store_backend.update_attributes(current_chunk)
                count_instances_chunked += len(current_chunk)

            get_logger().info(
                f"Batch preserved identity for {count_patients} patients ({count_instances_chunked} instances). Persisted incrementally.")
            return LockingResult([])

        if modified_instances:
            msg = f"Preserved identity for {len(modified_instances)} instances."
            get_logger().info(msg)

        get_logger().info(
            f"Batch preserved identity for {count_patients} patients ({
                len(modified_instances)} instances).")
        return LockingResult(modified_instances)

    def recover_patient_identity(self, patient_id: str,
                                 restore: bool = True) -> Dict[str, Dict[str, Any]]:
        """
        Decrypt a patient's identity tokens and return the identity they
        hold. With `restore=True`, also write it back onto the patient.

        **Which token speaks for the patient.** It is the first token of
        ours in study, series and instance order. A study without a token,
        or with an Encrypted Attributes Sequence that this library did not
        write, is walked past. For a patient with a Patient ID, a first
        token that holds a blank Patient ID is passed over for the first
        token that holds a non-blank one, when there is one. For a subject
        with no Patient ID, its first token always speaks, and the subject
        keeps its key.

        **Every distinct token is opened before anything is written**, with
        `restore=False` too. A token of ours on any study that this key
        cannot open, or that holds no record, raises and writes nothing. So
        `restore=False` also checks that the patient is recoverable under
        this key. Every failure raises. Nothing is printed, and no message
        names a Patient ID.

        **What** `restore=True` **writes.** Every instance of the patient
        in memory takes the locked identity tags from the token that it
        carries. The restore is recorded, so a later `save()` stores it. A
        patient that already holds the restored Patient ID is merged into
        whichever of the two was in the session first.

        - Only the locked tags are put back. Every other date stays shifted
          by the patient's offset, so intervals are intact and a later
          `audit()` does not shift it again. A date among the locked tags is
          put back like any locked tag, and a later `audit()` raises it
          again.
        - When the restored value reads as a date, a restored Study Date is
          also put back on each `Study`, from that study's own token.
          `export()` reads it there. A blank or unreadable value leaves the
          `Study` as it is, with one WARNING per such study that carries no
          date.
        - An instance that carries no token takes only the patient-level
          identifiers of the token that speaks for the patient. These are
          group 0010, which includes Patient's Age, Size and Weight, and so
          may be another study's. The instance keeps its other locked
          identifiers as the pass left them, and one WARNING gives the
          count. For a patient with no Patient ID, such an instance keeps a
          non-blank Patient ID of its own, and does not take the token's
          blank one. A second WARNING counts those instances.
        - Where tokens disagree on Patient's Name or Patient ID, each
          instance keeps its own and the `Patient` takes the speaking
          token's, with a WARNING. A token whose Patient ID is blank does
          not disagree on it.

        Args:
            patient_id (str): The Patient ID the patient holds now
                (normally its pseudonym).
            restore (bool): If True, write the recovered identity back, as
                above. If False, write nothing.

        Returns:
            Dict[str, Dict[str, Any]]: The identity recovered. Each key is
            the SOP Instance UID of an instance that carries an identity
            token of ours, as the UID was when the call began. Each value
            is a deep copy of the values that the instance's token holds,
            keyed `"gggg,eeee"`, in study, series and instance order. An
            instance that carries no token is absent, and the dict is
            never empty (a patient with no token raises). Both modes
            return the same mapping, taken before `restore=True` writes
            anything. It is **what the tokens hold, not what the
            restore wrote**, so a tokenless instance to which a restore
            gives group 0010 of the first token is absent. The
            patient-level answer (the token whose name and ID a restore
            stamps on the `Patient`) is `next(iter(result.values()))`.
            Two instances that share one SOP Instance UID, which only a
            hand-built graph can hold, share one key, and the later
            instance's token is the value. These are the original
            identifiers, handed to the holder of the key. Nothing prints
            or logs them.

        Raises:
            FileNotFoundError: If there is no key file at the path given to
                `enable_reversible_anonymization()`. This is checked first,
                before the patient is looked up, and no key is created.
            ValueError: If no patient in this session holds `patient_id`.
                Also if the key file is empty or is not a Fernet key. The
                key file is read before the patient is looked up, and it is
                not cached.
            RuntimeError: If reversibility is not enabled. If the patient
                has no instances, or no instance that carries an identity
                token (an Encrypted Attributes Sequence that did not come
                from this library counts as no token, not as the wrong key).
                If the key does not decrypt the token, or the key opens it
                but it holds no identity record that this library writes, or
                the token was written by a later release of this library. If
                an instance's token is in the layout that releases before 1.0
                wrote, the token in `(0400,0510)`, which 1.x does not read.
                With `restore=True`, if a patient that holds the restored
                Patient ID was de-identified under a different date-offset
                scheme. That case is raised before anything is restored.
        """
        if not self.reversibility_service:
            raise RuntimeError("Reversibility not enabled.")

        # The key before the patient: a typo'd key path is the answer
        # whatever ID was given, and `load_key` never creates the file.
        self.key_manager.load_key()

        p = next((x for x in self.store.patients if x.patient_id == patient_id), None)
        if not p:
            raise ValueError("recover_patient_identity: no patient in this "
                             "session holds the Patient ID given")

        # Every instance of the patient, in study, series and instance
        # order, with the token of ours it carries. The whole walk, so a
        # patient whose token sits on an earlier study -- a pair merged
        # by `audit()`, a study ingested after the lock -- is found.
        # `token_of_ours`, not "any Encrypted Attributes
        # Sequence": a foreign sequence is "no token". A
        # patient with instances and no token of ours gets
        # `recover_or_raise`'s "no token", one with none gets the raise
        # below. An instance whose token is in the layout releases before
        # 1.0 wrote raises `_TokenOfAnEarlierLayout` out of this walk,
        # before anything is opened or written.
        rs = self.reversibility_service
        walk = [(st, inst, rs.token_of_ours(inst))
                for st in p.studies for se in st.series for inst in se.instances]
        if not walk:
            raise RuntimeError("recover_patient_identity: the patient has no "
                               "instances to recover an identity from")
        carrying: Dict[bytes, List[Tuple["Study", "Instance"]]] = {}
        for st, inst, content in walk:
            if content is not None:
                carrying.setdefault(content, []).append((st, inst))
        if not carrying:
            rs.recover_or_raise(walk[0][1])  # raises "no token"

        # **Every distinct token is opened before anything is
        # written.** Since the lock writes one token per value-set, a
        # patient carries several, and each instance is restored from its
        # own. A token on study 2 this key
        # cannot open raises the wrong-key text with nothing written,
        # under `restore=False` too, which is how that call answers "is
        # this patient recoverable under this key". One decrypt per
        # distinct token, in the order found, so a token on study 1 the
        # key cannot open is still the one the message is about.
        #
        # The scheme each token names comes from **that same decrypt**:
        # `schemes` is filled beside `opened` and never by a
        # second read. `open_token_with_scheme(content)` is what
        # `recover_or_raise(holders[0][1])` read, since `carrying` holds
        # only `token_of_ours(inst)` of its holders.
        opened: Dict[bytes, Dict[str, Any]] = {}
        schemes: Dict[bytes, int] = {}
        for content in carrying:
            opened[content], schemes[content] = rs.open_token_with_scheme(content)
        # **What the call returns**: each instance carrying a token
        # of ours, by the SOP Instance UID it holds now, mapped to a copy
        # of what its own token holds, in graph order. Taken here, before
        # the restore writes anything, and from `opened`, not from the
        # instances: it reports what the tokens hold, not what the
        # restore below writes (group 0010 only, for a tokenless instance
        # or a pre-0.9.8 shared token outside its first study). A **deep**
        # copy per key: instances sharing a token share one `opened` dict,
        # and the restore below writes that dict's very values onto them,
        # so a multi-valued tag (a list once the token is read, e.g. Other
        # Patient Names) copied shallowly would be the list the graph
        # holds -- an in-place edit of the result would reach the
        # sibling's entry and the graph, and move no revision.
        # From `walk`, not `carrying`: `carrying` groups by token, and a
        # token reappearing after another would put its later holder out
        # of graph order.
        recovered: Dict[str, Dict[str, Any]] = {
            inst.sop_instance_uid: copy.deepcopy(opened[content])
            for _, inst, content in walk if content is not None}
        # One token speaks for the patient -- its name and ID, the merge's
        # scheme check, and the instances carrying no token. The first found,
        # unless its Patient ID is blank and a later token's is not: a patient
        # whose first file had an empty ID and whose second carried `PA` (a
        # re-key, or a join) holds a token of `''` first, since the lock
        # stashes each copy as it is, and a restore from it would write `''`
        # over `PA`. **Not for a subject with no Patient ID**: its first token
        # is the file that made it, and a later token holding a real ID is a
        # file that linked under it (the WARNING case) -- taking that ID would
        # rename the patient after values were derived under its key.
        speaker = next(iter(carrying))
        if not is_synthetic_patient_id(p.patient_id) and not str(
                opened[speaker].get("0010,0020") or "").strip():
            speaker = next((content for content in carrying
                            if str(opened[content].get("0010,0020") or "").strip()),
                           speaker)
        original_attrs = opened[speaker]
        # The Patient ID a restore gives the patient. A subject with no
        # Patient ID locked a blank one; writing that back would make every
        # restored ID-less subject `''`, and `audit()`'s shared-ID merge
        # would collapse them into one. So a blank token ID leaves the
        # synthetic key in place.
        restored_id = original_attrs.get("0010,0020", p.patient_id)
        if (is_synthetic_patient_id(p.patient_id)
                and not str(restored_id or "").strip()):
            restored_id = p.patient_id

        if original_attrs:
            if restore:
                # Asked before anything is written: the merge below
                # refuses a group mixing jitter schemes too, but after the
                # loop every instance already holds the original values,
                # and a refusal there would leave two patients with one
                # ID under two schemes in the graph.
                self.store._refuse_a_merge_across_schemes(
                    renamed=(p, restored_id))
                # Drained before the first write, as `audit()` drains on
                # entry and `redact()` before it writes: the loop below writes
                # onto every instance and the patient, and a queued save could
                # be walking them. After the refusal, so a refused
                # restore leaves the queue as it found it. The merge's own
                # drain cannot stand in -- it runs only on a collision,
                # after these writes. `_wait`, the wait alone, here and at
                # that merge: a restore is not one of the calls that run
                # a failed background save again and raise it (#941), and
                # the merge's drain comes after every instance is written.
                self.persistence_manager._wait()

                def patient_level(values):
                    """The group 0010 entries of a token's values.

                    Args:
                        values (dict): Tag to value.

                    Returns:
                        dict: The entries whose tag is in group 0010.
                    """
                    return {tag: val for tag, val in values.items()
                            if tag.startswith("0010,")}

                # **A token a release before 0.9.8 shared across
                # studies.** That lock captured study 1's values and
                # embedded them on every study, so its token, on study 2,
                # holds study 1's Accession Number. It is told from a
                # token this release writes by three things together: it
                # is shared across studies, it holds a non-blank value
                # outside group 0010 (a blank one -- CT_small's Accession
                # Number, locked by the defaults -- is no study's), and it
                # is not stamped by this store on every holder. Its first
                # holding study, in graph order, takes it in full; the
                # others take its group 0010 only. **And it names no
                # scheme**: every token 1.0 writes carries
                # `"__isocenter_token__": 2` inside its encryption, which
                # says it was captured per value-set, so a marked token is
                # restored in full on every holder in any store -- the
                # stamp never reaches a file, the scheme travels with the
                # token. The stamp check stays for unmarked tokens, because
                # a 0.9.8 pre-release stamped its shared token (case (i)
                # below). The WARNING names no release: a token 0.9.8 wrote
                # per value-set carries no scheme, so exported and
                # re-ingested over values equal across studies it still
                # reads as one an earlier release shared.
                #
                # **"First in graph order" is the owner only in the store
                # that locked.** There graph order is the lock's order, so
                # the first holding study is the one the token was captured
                # from. A store built by ingesting an export loads studies
                # in path order, and export folders are `Study_<date>_...`,
                # so the full restore goes to the earliest-dated study,
                # which may not be the owner: that study then holds another
                # study's values, and the owner keeps the pass's and is the
                # one the WARNING counts. Kept, and disclosed.
                #
                # What this cannot tell: (i) a 0.9.8
                # pre-release stamped its shared token, and reads as this
                # release's; (ii) two studies whose values were equal read
                # as two that differed; (iii) a token shared inside one
                # study, over series- or instance-level tags, is not shared
                # across studies at all; (iv) an earlier release's shared
                # token whose other studies are not in the session -- one
                # of its studies ingested from its export -- is shared
                # across none, and is restored in full with values that may
                # be another study's, silently.
                partial: Dict[bytes, "Study"] = {}
                for content, holders in carrying.items():
                    values = opened[content]
                    if (schemes[content] < ReversibilityService.TOKEN_SCHEME
                            and len({id(st) for st, _ in holders}) > 1
                            and any(not tag.startswith("0010,")
                                    and str(val if val is not None else "").strip()
                                    for tag, val in values.items())
                            and not all(inst.identity_token_is_this_stores(content)
                                        for _, inst in holders)):
                        partial[content] = holders[0][0]

                tokenless = elsewhere = count = kept_ids = 0
                study_dates: Dict[int, Tuple["Study", Any]] = {}
                fallback = patient_level(original_attrs)
                for st, inst, content in walk:
                    if content is None:
                        # **An instance carrying no token takes the
                        # patient-level identifiers only**:
                        # group 0010, from the token that speaks for the
                        # patient (`original_attrs`, above). Every value of
                        # that token would give a study ingested after the
                        # lock, or the unlocked half of a pair `audit()`
                        # merged, another study's Accession Number.
                        # Nothing at all would leave a half-restored file:
                        # `export()` stamps the name and ID from the
                        # `Patient` whatever the instance holds, and birth
                        # date and sex from the instance. Group 0010
                        # includes the Patient Study module's Age, Size and
                        # Weight, which can differ by study; disclosed.
                        values = fallback
                        tokenless += 1
                        # **Not a blank token ID over a real one.**
                        # An ID-less patient's token holds the ID the
                        # export writes, `''`. A file carrying a Patient ID
                        # that linked under it after the lock (the WARNING
                        # case) holds its own; writing `''` over that would
                        # lose it, not restore it. The instance mirror of
                        # the `restored_id` guard; only this tag, only a
                        # blank token value, only a non-blank copy.
                        if (is_synthetic_patient_id(p.patient_id)
                                and "0010,0020" in values
                                and not str(values["0010,0020"] or "").strip()
                                and str(inst.attributes.get("0010,0020") or "").strip()):
                            values = {tag: val for tag, val in values.items()
                                      if tag != "0010,0020"}
                            kept_ids += 1
                    elif content in partial and st is not partial[content]:
                        values = patient_level(opened[content])
                        elsewhere += 1
                    else:
                        values = opened[content]
                        if "0008,0020" in values and id(st) not in study_dates:
                            study_dates[id(st)] = (st, values["0008,0020"])
                    # Each instance its own copy (#733). `values` is one
                    # dict per distinct token, the one `fallback` for
                    # every tokenless instance, or a new dict over the
                    # same value objects on the partial arm; a
                    # multi-valued tag's value is a `list` once the
                    # token's JSON is read, and `set_attr` stores the
                    # object it is given. Shared, an in-place edit on one
                    # instance showed on its siblings in the graph, moved
                    # only its own revision, and was saved for it alone.
                    # Here, where all three arms meet. `deepcopy`: a
                    # record is JSON, so a list may hold a list.
                    for tag, val in values.items():
                        inst.set_attr(tag, copy.deepcopy(val))
                    count += 1
                # Log lines, not audit rows: a restore is not a
                # de-identification step. Counts only, never an ID.
                if tokenless:
                    get_logger().warning(
                        "%d of %d instances of this patient carry no identity "
                        "token, so they took only the patient-level identifiers "
                        "(group 0010) of the token the patient's identity was "
                        "restored from, and their other "
                        "locked identifiers keep what anonymize() left.",
                        tokenless, count)
                if kept_ids:
                    get_logger().warning(
                        "%d of them kept their own Patient ID: the token holds "
                        "the blank one a subject with no Patient ID exports, "
                        "and a restore does not write it over a real one.",
                        kept_ids)
                if elsewhere:
                    get_logger().warning(
                        "%d of %d instances of this patient carry an identity "
                        "token shared across studies that this store did not "
                        "stamp, which may hold one study's values, so outside "
                        "the first study carrying it they took only its "
                        "patient-level identifiers (group 0010), and their other "
                        "locked identifiers keep what anonymize() left.",
                        elsewhere, count)
                # **Tokens that disagree on the name or ID.**
                # Each instance keeps its own token's, so a re-lock after
                # the restore stashes each again; the `Patient` has one
                # name and one ID, and takes the speaking token's
                # (`original_attrs`), which is what `export()` stamps on
                # every study -- as the shared-ID merge stamps the
                # surviving patient's. The speaker is not always the first
                # token found: the WARNING names it, and a token
                # whose Patient ID is blank does not count as disagreeing
                # on the ID -- for a patient with one, the speaker rule
                # passed that token over on purpose, and its `''` is the
                # file's own empty copy, not a rival ID. A later token
                # holding `PA` under an ID-less patient still disagrees:
                # the patient keeps its key.
                def disagrees(values, tag):
                    """Whether a token disagrees with the speaker at `tag`.

                    Args:
                        values (dict): The token's values.
                        tag (str): The tag, as `gggg,eeee`.

                    Returns:
                        bool: True when both hold the tag with different
                        values; a blank Patient ID never disagrees.
                    """
                    if tag not in values or tag not in original_attrs:
                        return False
                    if tag == "0010,0020" and not str(values[tag] or "").strip():
                        return False
                    return values[tag] != original_attrs[tag]
                disagreeing = sum(
                    1 for values in opened.values()
                    if any(disagrees(values, tag)
                           for tag in ("0010,0010", "0010,0020")))
                if disagreeing:
                    get_logger().warning(
                        "%d of %d identity tokens of this patient hold a "
                        "Patient's Name or Patient ID different from the token "
                        "the patient's identity was restored from (the first "
                        "found, or the first holding a Patient ID); the patient "
                        "takes that token's, which export() stamps on every "
                        "study.",
                        disagreeing, len(opened))

                # Update Patient Object top-level properties if Name/ID changed
                before = (p.patient_name, p.patient_id)
                if "0010,0010" in original_attrs:
                    p.patient_name = original_attrs["0010,0010"]
                if "0010,0020" in original_attrs:
                    p.patient_id = restored_id
                # Recorded, because `Patient` tracks no assignment: a
                # restore that marked nothing would be skipped by the next
                # save, which would then delete the pseudonym's row and
                # every study under it. It also retires the patient's stale
                # REMEDIATED -- a status recorded at an earlier revision
                # reads UNSCANNED, which is the truth for a patient holding
                # its original identifiers again.
                if (p.patient_name, p.patient_id) != before:
                    p.mark_modified()
                # Study Date is written onto the instances above, but the
                # exporter stamps it from the `Study` (`export_stamp_attributes`),
                # so an instance-only restore would never reach the file.
                # **Each study from its own token**: the first of
                # its instances restored in full from a token holding
                # `0008,0020`. A study whose instances carry no token, or
                # only a shared pre-0.9.8 token's group 0010, keeps its date.
                # Taken before the merge below, which can move a raw
                # patient's studies onto `p`. `_shifted_study_date` is left
                # as it is: it vouches only for the value the shift wrote,
                # so the next `audit()` raises the restored date again.
                for study, restored in study_dates.values():
                    # Read as `Study` would hold it, through the one parser
                    # its setter and hydration share: ingest maps a blank
                    # or unreadable Study Date to `None`, and writing the
                    # token's `''` or `'20041399'` over it would be saved,
                    # exported, and raised by the next `audit()` as a
                    # Study-level date to shift. A value that is not
                    # a date is not written; the instances above still take
                    # it, which is what the source held, so the instance's
                    # unreadable copy is still raised, as the source's own
                    # was. `isinstance`, not
                    # truthiness: `'20041399'` is truthy. One WARNING per
                    # such study. No date in the text, and no ID.
                    restored_date = entities.normalize_study_date(restored)
                    if not isinstance(restored_date, datetime.date):
                        get_logger().warning(
                            "The restored Study Date could not be read as "
                            "a date, so the Study keeps its de-identified "
                            "Study Date.")
                    # A restore onto a date that never moved records
                    # no change.
                    elif study.study_date != restored_date:
                        study.study_date = restored
                        study.mark_modified()
                # A raw study for the restored ID, ingested before the
                # restore, is a second `Patient` holding it: the same
                # subject by construction, so the two are merged as
                # `anonymize()` merges them, or refused if they were
                # de-identified under different date-offset schemes.
                self.store._merge_patients_sharing_an_id(
                    drain=self.persistence_manager._wait)

                get_logger().info(f"Restored identity attributes to {count} instances.")

        return recovered

    def discard_identity_tokens(self, patient_id: str) -> int:
        """
        Remove from one patient's instances every identity token of ours
        that this session's key does not open. The identities those tokens
        held are lost. Use it when the key a patient was locked with is
        gone, so that `lock_identities()` can lock the patient again.

        **Which tokens are removed.** A token of ours is decided by its
        shape, with no key and no decrypt: an Encrypted Attributes Sequence
        `(0400,0500)` whose first item holds, in `(0400,0520)` (or in
        `(0400,0510)` in the layout before 1.0), a value whose first 12
        characters are base64url and decode to a first byte of `0x80`,
        Fernet's version byte. The rest of the value is not checked, so a
        value of that shape is ours even when it is not a whole token. This
        call removes a token
        that another key wrote, a token that opens to no identity record,
        and a token in the layout that releases before 1.0 wrote. When no
        key file is at the path given to `enable_reversible_anonymization()`,
        no token can be opened, so it removes every token of ours on the
        patient, a token that a later release wrote included. With a key
        file, it keeps a token that this key opens, including a token that
        a later release wrote. It always keeps an Encrypted Attributes
        Sequence that this library did not write.

        **What it changes.** It removes the whole sequence from each such
        instance, writes the change to the store in this call, and keeps the
        PHI status each instance carried. It touches no other patient. It
        creates no key file. A call that removes a token writes one
        `WARNING` row, which holds counts only and grades the run
        `REVIEW_REQUIRED`. The row's entity is the SOP Instance UID of the
        instance when one token is removed, and `MULTIPLE` when more than
        one is, as for the export's rows. A call that removes nothing writes no row and
        returns 0. A file exported after the call carries no `(0400,0500)`
        for those instances.

        Since 1.1.

        Args:
            patient_id (str): The Patient ID of the patient whose tokens to
                remove.

        Returns:
            int: The number of instances whose token was removed.

        Raises:
            RuntimeError: If reversibility is not enabled.
            ValueError: If no patient in this session holds `patient_id`. Also
                if the key file is empty, is not a Fernet key, or is not a
                regular file. Nothing is removed.
            sqlite3.Error: If the store write fails. The store writes its own
                `ERROR` row, and this call writes no `WARNING` row. The
                tokens are already removed in memory and are not put back;
                the instances still hold unsaved changes, so the next
                `save()` writes them.
            RuntimeError: Also if the store holds no row for the SOP
                Instance UID of an instance whose token was removed (a
                graph built by hand and never saved, or a UID that
                `regenerate_uid()` moved since the last save). The store
                rolls the write back and writes its own `ERROR` row; as for
                `sqlite3.Error`, this call writes no `WARNING` row and the
                removal stays in memory.
            Exception: If a background `save()` failed and still fails. The
                drain on entry runs that save again and raises what it
                raises, before any token is removed, as for
                `lock_identities()` (#941).
        """
        if not self.reversibility_service:
            raise RuntimeError(
                "Reversible anonymization not enabled. Call "
                "enable_reversible_anonymization() first.")

        p = next((x for x in self.store.patients if x.patient_id == patient_id), None)
        if not p:
            raise ValueError("discard_identity_tokens: no patient in this "
                             "session holds the Patient ID given")

        # A background save may be mid-capture on the instances this call
        # edits, as for the lock.
        if hasattr(self, 'persistence_manager'):
            self.persistence_manager.flush()

        # `load_key`, never `_key_for_planning` or `load_or_generate_key`:
        # this call creates no key file and plans no key (#813). With no
        # file no token can be opened, so every token of ours goes (Q8 of
        # #629). An empty or malformed file raises before anything is
        # removed: it is not "no key file".
        rs = self.reversibility_service
        try:
            rs._use_key(self.key_manager.load_key())
            keyed = True
        except FileNotFoundError:
            keyed = False

        # One decrypt per distinct token. `_TokenOfALaterScheme` before its
        # base `_TokenHoldsNoRecord`: a later release's token holds a record
        # that release can recover, so it stays (Q7).
        opens: Dict[bytes, bool] = {}

        def _this_key_opens(content) -> bool:
            content = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            if content not in opens:
                try:
                    rs.open_token(content)
                    opens[content] = True
                except _TokenOfALaterScheme:
                    opens[content] = True
                except RuntimeError:
                    # `_TokenHoldsNoRecord` and the wrong key alike.
                    opens[content] = False
            return opens[content]

        instances = [inst for st in p.studies for se in st.series
                     for inst in se.instances]
        removed = []
        for inst in instances:
            item = rs._token_item(inst)
            content = rs._token_content(item) if item is not None else None
            if content is None:
                continue
            if (content is not rs.EARLIER_LAYOUT and keyed
                    and _this_key_opens(content)):
                continue
            removed.append(inst)
        if not removed:
            return 0

        for inst in removed:
            rs._discard_token(inst)
        # The row after the store write, as #599's lock does: a write that
        # fails raises as the store raised it, with its own ERROR row, and
        # writes no discard row. Memory is not rolled back, and the instances
        # stay modified, so a later save stores the removal. Counts only
        # (Q9): no Patient ID, no key path, no token. The entity is the one
        # instance's SOP UID, or MULTIPLE as the export's rows say it (owner
        # ruling 2026-12-08).
        self.store_backend.update_attributes(removed)
        self.store_backend.log_audit(
            action_type="WARNING",
            entity_uid=(removed[0].sop_instance_uid if len(removed) == 1
                        else "MULTIPLE"),
            details=(
                "discard_identity_tokens: removed the identity token from "
                f"{len(removed)} of this patient's {len(instances)} instances, "
                "because it is not a token this key opens. The identities "
                "those tokens held cannot be recovered."))
        return len(removed)

    def enable_reversible_anonymization(self, key_path: str = "isocenter.key"):
        """
        Turn on reversible anonymization with the key file at `key_path`.

        It loads the key when a file is there. This call never creates the
        key file, and neither does recovery. The first `lock_identities()`
        that writes a token creates it when none exists. So a mistyped path
        before `recover_patient_identity()` fails there with
        `FileNotFoundError`, and does not mint a key that the data was never
        locked under.

        Args:
            key_path (str): Path to the key file.

        Raises:
            ValueError: If the file at `key_path` is not a Fernet key, or is
                empty, or the path is not a regular file (a directory, a
                FIFO). The message names the path. A failed enable caches
                nothing, and the session stays open and usable. Fix the file
                and enable again.
        """
        key_manager = KeyManager(key_path)
        service = ReversibilityService(key_manager)
        if os.path.exists(key_manager.key_path):
            key_manager.load_key()
            service.engine  # pylint: disable=pointless-statement
        self.key_manager = key_manager
        self.reversibility_service = service
        get_logger().info(f"Reversible anonymization enabled. Key: {key_path}")

    # =========================================================================
    # REDACTION & REMEDIATION
    # =========================================================================

    def redact(self, show_progress=True, force=False):
        """
        Apply the configured pixel redaction zones to every matching image.

        It uses `session.configuration.rules`. Every image of a series that
        a rule covers, by its Device Serial Number or by `match:`, has each
        of the rule's zones set to zero. This changes pixel data in memory
        (and the sidecar, for persistence). Call `save()` afterwards to
        persist it.

        An image that several rules match (an exact rule and `"*"`) is
        redacted once, with the zones of every matching rule. A redacted
        instance takes a new SOP Instance UID. The UID is derived from its
        source SOP Instance UID and the zones of every rule that matches
        it, whatever order the work runs in.

        **The** `burned_in_text` **policy** (`configuration.burned_in_text`, #1108).
        When the configuration holds one, this call also reads every
        instance in the policy's `scope`, serial or not, after the zones its
        rules hold. It reads with OCR by tesseract, or with the text
        detector under `detector: db`. The scope is `flagged`, `modalities`
        or `all` (#1121). An instance out of scope is neither read nor gated
        at export. The call records the boxes of the text that it finds at
        `min_confidence` or above (under tesseract, with two letters or
        digits), never the text itself. The policy's `action` decides the
        rest:

        - `redact` blanks each box, padded, on its own frame, in the same
          task as the zones. The instance's UID is derived from the zones
          and the boxes.
        - `report` writes one `WARNING` audit row per instance with text,
          and changes no pixel.
        - `withhold` changes nothing here, and `export()` withholds each
          instance with text.

        The record names, by a digest, the pixels that the read saw. An
        instance already read under this threshold and these zones, whose
        pixels still match the digest, is not read again unless
        `force=True`. A redacted instance is read once more, which moves
        the digest to its redacted pixels. A failure of that read writes a
        `WARNING` row and leaves the instance unchecked. Text still found
        writes a `WARNING` row.

        An instance that only this policy redacted carries `DERIVED` and
        the derivation code, but keeps Burned In Annotation as the source
        had it. Every pass writes one `REDACTION` row with its counts and
        what read: the tesseract version, or under `detector: db` the
        detector model and the OpenCV version (with the tesseract version
        too under a narrowed `target`). `redact_by_machine()` does not run
        the policy.

        **Concurrency.** `compact()` on any thread of this session raises
        while a pass runs. While a `compact()` is saving or rewriting, this
        call waits (bounded, see `Raises`) and then proceeds. A worker whose
        pixels cannot be written in time comes back as a failed redaction,
        with an `ERROR` audit row.

        Args:
            show_progress (bool): If True, displays a progress bar.
            force (bool): Redact again the instances already redacted under
                this configuration, instead of skipping them. Every
                instance that the rules match is redacted again. Its SOP
                Instance UID is derived again from its source SOP Instance
                UID and the zones of its matching rules. Unchanged zones
                give the UID and exported filename that it already has, and
                other zones give another. `file_path` becomes None either
                way. Under a `burned_in_text` policy, also read every
                instance again, and keep every box that its record held
                beside the ones found now.

        Returns:
            int: How many instances had at least one configured zone, or
            one `burned_in_text` box, applied to their pixels. An
            instance that a rule *matched* but whose every zone fell
            outside the image is **not** counted. A zone with no area
            fails its instance, and the pass raises `RedactionError`, so
            that instance is never counted. Zero means that nothing was
            redacted: no rules loaded and no `burned_in_text` policy, no
            image matched one, every match was already redacted under
            this configuration, no zone landed, or the policy's action is
            `report` or `withhold`. An instance skipped because its
            redaction ended a fresh worker process alone, did not finish
            within `ISOCENTER_TASK_TIMEOUT` twice, or was never run because
            no worker process could start, is not counted. It gets one
            `ERROR` row keyed on its SOP Instance UID and a mark that
            `export()` reads to withhold it while a configured zone covers
            it. A skip alone raises nothing. In threads (a free-threaded
            build, a `:memory:` store) nothing is isolated or stopped.

        Raises:
            RedactionError: If any instance's zone could not be applied.
                A skipped instance is then listed in `.failures` and in the
                count too.
                It is raised at the *end* of the pass, not at the first
                failure. By then the instances that could be redacted are
                redacted, the failures are already `ERROR` rows in the audit
                log, and the console summary has been printed. So a caller
                that catches it still has a correct object graph and a
                compliance report that grades `REVIEW_REQUIRED`.
                `.failures` carries `(sop_uid, detail)` per failed instance.
                It subclasses `RuntimeError`, so `except RuntimeError`
                catches it and the `RuntimeError` exceptions below alike. A
                failed instance is left exactly as it was found: no
                `DERIVED` flag, no record of the redaction, nothing
                persisted. So a corrected configuration retries it.
            Exception: Whatever the redaction backend raised, after it is
                logged. Also, before the pass starts, what a failed
                background `save()` raises when its drain runs it again and
                it still fails. The drain comes after the call reads its
                `burned_in_text` policy. A failure that has passed is
                saved there, and nothing is raised (#941). A call with no
                rules loaded and no `burned_in_text` policy returns 0 before
                that drain.
            ValueError: If `burned_in_text` was assigned in code to a policy
                that `load_config()` would refuse in a file. It is raised
                before the drain. Also, before the drain and before the
                no-rules return, if any instance's `sop_instance_uid` is not
                a `str` (None, or a value of another type); the message
                gives the count, and nothing is redacted (#1038).
            OcrUnavailableError: A `RuntimeError`. It is raised when a
                `burned_in_text` policy is configured and a reader that the
                policy needs cannot run: tesseract (the `ocr` extra and the
                binary) under `detector: tesseract` or a narrowed `target`,
                the text detector under `detector: db`
                (`TextDetectorUnavailableError`), or the names model when
                `target` names `names` (`NlpUnavailableError`). Under
                `detector: db` with `target: any`, tesseract is not needed.
                It is raised after the drain, and before any task, UID,
                pixel or row, zones included.
            RuntimeError: If the pass cannot start within 180 s because a
                `compact()` is still saving or rewriting the sidecar. It is
                raised before any worker is dispatched and before any UID
                is regenerated, so there is nothing to undo.
            RuntimeError: On a `":memory:"` store, when the environment asks
                for worker recycling (`ISOCENTER_MAX_TASKS_PER_CHILD`). A
                recycled worker is a process, and a process cannot reach an
                in-memory database. The message names the store, the
                variable, the cause and two remedies. It is raised after the
                persistence drain and before the pass-lock: no task is
                prepared, no SOP Instance UID is regenerated, no pixel is
                touched, and no audit row is written. It is not a
                `RedactionError`, because nothing was attempted.
                `ISOCENTER_FORCE_PROCESSES` does not raise. This call asks
                for threads, which outranks the variable, and a `WARNING`
                names the variable instead.
        """
        # The `burned_in_text` policy (#1108), judged by the loader's rule
        # before anything else: one assigned in code that a file could not
        # hold is refused here, before the drain, as `audit()` refuses a
        # `date_jitter` (#731). None when there is no policy, and when
        # `redact_by_machine()` has swapped it out.
        policy = config_manager._burned_in_text_policy(
            self.configuration.burned_in_text, "session.configuration")
        # Before the no-rules return, so a pass that would redact nothing
        # is refused the same way, and before the drain, as the policy
        # refusal above is (#1038). Moved below the return, a store
        # holding such an instance would be told only "no rules".
        _refuse_a_sop_uid_that_is_not_text(
            self.store.patients, "redact()", "redacted")
        if not self.configuration.rules and policy is None:
            # True whether or not a file was loaded (#807): a scaffold over
            # a cohort with no Device Serial Number loads with no machines.
            # Not branched on `configuration.config_path`, which only
            # `load_config()` sets, so rules assigned in code and then
            # emptied would take the wrong branch.
            get_logger().warning(_NO_REDACTION_RULES)
            print(_NO_REDACTION_RULES)
            return 0

        # A redaction pass must not run concurrently with a background
        # save that is serializing the very pixels it is about to
        # replace: `save()` without `sync=True` returns with `save_all`
        # still running on the persistence manager's thread, against
        # these same instances. The store's `_pixel_swap_lock` is
        # what protects direct `RedactionService` users; the pipeline
        # can simply refuse to open the window at all.
        if hasattr(self, 'persistence_manager'):
            self.persistence_manager.flush()

        # After the drain, which stays true of every call, and before any
        # task, UID or row: a policy that asks for OCR on a machine that
        # cannot run it is refused whole, zones included, so one pass is
        # all or nothing (#1108).
        if policy is not None:
            _require_burned_in_text_reader(policy, "redact()")

        # Resolved here, once, and carried to the pool. The console line
        # a few lines into `_apply_redaction_rules` names the strategy
        # off this object and `run_parallel` is handed the same object,
        # so the sentence a user reads and the pool that runs are two
        # readings of one decision rather than two guesses at it.
        # A second reading of the environment at the print site would be
        # a second implementation of `_resolve_execution_choice`'s four
        # ranks, and a second implementation is a second thing that can
        # disagree.
        #
        # Threads for a `:memory:` store, asked for per call. The
        # redaction worker is the only one that *writes to the store*
        # from inside the child (`execute_redaction_task` ->
        # `persist_pixel_data`), and `SqliteStore.__setstate__` hands a
        # spawned child `_memory_conn = None`, so a process opens a
        # fresh, empty in-memory database with no `instance_blobs`
        # table. Threads share the parent's connection. The argument
        # rather than `ISOCENTER_FORCE_THREADS`: the variable is
        # process-global and does not reach every pool.
        strategy = _resolve_strategy(
            max_workers=_redaction_worker_count(),
            chunksize=1,
            maxtasksperchild=None,
            disable_gc=False,
            force_threads=self.store_backend.db_path == ":memory:",
            show_progress=show_progress,
            desc="Redacting Pixels",
            total=None)
        # After the drain, so stability.md's frozen clause that `redact()`
        # drains the persistence manager after it reads its policy is true
        # of this refusal too, not only of the calls that pass it -- the
        # drain mutates nothing a caller can observe, is idempotent, and
        # a caller who fixes their environment and retries wants it to
        # have happened. Outside the `try` below, so a refusal is not
        # preceded by `Redaction failed. Images already processed are
        # still redacted in memory; ...`, a sentence about work that
        # never started. Before task preparation, so a configuration
        # that cannot run is refused whether or not it had work to do.
        _report_processes_lever_on_a_memory_store(
            self.store_backend.db_path, strategy)
        # One read of the open-file limit for the whole pass (#1209), on the
        # object every dispatch of this `redact()` is built from: the
        # `burned_in_text` read, the zone pass, and the "Executing using N
        # workers" line and its INFO line, which read `strategy.max_workers`
        # and so name the width the recycling pool will run (#384: never
        # derived a second time at the print site). Processes only: a
        # thread holds no descriptor of its own. After the refusal above,
        # so a refused call says nothing about a pool it never builds. The
        # pool narrows again, and warns again, only if the room shrinks
        # before it starts.
        if not strategy.use_threads:
            strategy = dataclasses.replace(
                strategy, max_workers=_narrowed_width(
                    strategy.max_workers, alone_possible=True))

        # The project secret each redacted UID is derived under,
        # read once, in the parent, and handed to task preparation: no
        # worker and no task ever holds it. Created on a store that has
        # none, as `audit()` and `anonymize()` create it, and refused on a
        # store that lost the one its dates or UIDs were derived under.
        # After the refusal above, which changes nothing, and before the
        # pass-lock and any task.
        uid_root = self._uid_root()
        project_secret = self.store_backend._project_secret_for_use(
            diagnose=False)

        service = RedactionService(self.store, self.store_backend)
        service.uid_root = uid_root
        try:
            # The pass-lock, shared, held from before the first
            # worker can call `regenerate_uid()` until after
            # `_apply_redaction_outcomes` has bound every loader --
            # `_apply_redaction_rules` is both -- and released by this
            # `with` on every exit, including the `RedactionError` it
            # raises at the end of a pass. While it is held, `compact()`
            # refuses; while a compaction holds it exclusive, this waits
            # (bounded) before dispatching anything. Taken holding
            # nothing: the drain above has already returned. Direct
            # `RedactionService` callers are not covered -- the pass is
            # a `Session` concept -- and `redact_by_machine` goes
            # through here, so it does not open a second one.
            with self.store_backend._hold_pass_lock(), (
                    _one_tesseract_thread() if policy is not None
                    else contextlib.nullcontext()):
                return self._apply_redaction_rules(service, strategy, force,
                                                   project_secret, policy)
        except Exception:
            get_logger().exception(
                "Redaction failed. Images already processed are still redacted "
                "in memory; the rest are untouched.")
            raise

    def _why_no_redaction_task(self, service) -> str:
        """The sentence for a pass whose rules prepared no task (#807).

        Asks the predicates task preparation asks, never a second reading:
        `RedactionService._targets_for` for which instances a rule covers,
        and `zone_rois` for whether it holds a zone. `prepare_redaction_tasks`
        returns a task for every target of a rule with a valid ROI, so a
        pass with no task has either no covered instance or only covered
        instances whose every rule is zoneless. Reads only the index the
        service built: no pixel I/O, no sqlite, no lock.

        Args:
            service (RedactionService): The pass's service.

        Returns:
            str: The no-match sentence, or the count of covered instances
            with no zone.
        """
        # Keyed by `id()`: two rules can cover one instance (an exact rule
        # and `"*"`), and it is one instance. True once any covering rule
        # holds a valid zone.
        zoned = {}
        for rule in self.configuration.rules:
            has_zone = bool(zone_rois(rule.get("redaction_zones")))
            for inst in service._targets_for(rule):
                zoned[id(inst)] = zoned.get(id(inst), False) or has_zone
        if not zoned:
            return _NO_IMAGE_MATCHED
        count = sum(1 for has_zone in zoned.values() if not has_zone)
        noun = "instance" if count == 1 else "instances"
        return (f"{count} {noun} matched rules with no redaction zones; "
                f"nothing to redact.")

    def _apply_redaction_rules(self, service, strategy, force=False,
                               project_secret=None, policy=None):
        """Run every loaded rule and apply the results to the store.

        The caller logs and re-raises a failure.

        Args:
            service (RedactionService): Prepares and runs the tasks.
            strategy (_Strategy): What `redact()` resolved before it took
                the pass-lock: worker count, progress bar, and threads or
                processes.
            force (bool): Redact instances already attested under this
                configuration; read only by the attestation skip. Under a
                `burned_in_text` policy, also read every instance again.
            project_secret (bytes, optional): The store's secret, used in this
                process to derive each redacted instance's new UID.
            policy (dict, optional): The normalised `burned_in_text`
                policy, or None for no OCR (#1108).

        Returns:
            int: How many instances had a zone or a box applied to their
            pixels.

        Raises:
            RedactionError: When any instance could not be redacted, at the end
                of the pass.
        """
        # `strategy` carries every execution decision so there is no second
        # spelling of any of them here, nothing to keep in sync with what the
        # pool is built from.
        #
        # The time bound, read once and handed to all three dispatches, so
        # every row of the pass names the same one (#673, stage 2).
        bound = resolve_task_timeout()
        tasks = []
        get_logger().info("Analyzing workload...")
        for pass_key, rule in enumerate(self.configuration.rules):
            rule_tasks = service.prepare_redaction_tasks(
                rule, force=force, project_secret=project_secret)
            # The audit accounting's unit is the rule-pass, and the rule
            # index is the only thing that can key it: `load_config`
            # takes rules verbatim from user YAML with no serial
            # de-duplication, so two rules can share one serial spelling
            # -- keyed on the serial they collapse into one row carrying
            # the first rule's zone count.
            for task in rule_tasks:
                task['pass_keys'] = [pass_key]
            tasks.extend(rule_tasks)

        # Audit accounting per rule-pass, counted over the rules' own tasks
        # before they are folded below, so each pass's row still names its
        # rule's zone count and the images it targeted. `applied` is
        # tallied by `_apply_redaction_outcomes` from each mutation's own
        # `pass_keys`.
        passes = {}
        for t in tasks:
            acct = passes.setdefault(
                t['pass_keys'][0], {'machine_sn': t['machine_sn'],
                                    'zones': len(t['rois']),
                                    'targeted': 0, 'applied': 0})
            acct['targeted'] += 1

        # One task per instance (#908): an image two rules cover is redacted
        # with both rules' zones in one task, attested and given its UID
        # over the whole set. Two tasks made its UID the last one's, and its
        # frame one rule's: every time under processes, by a race under
        # threads.
        tasks = service._one_task_per_instance(  # pylint: disable=protected-access
            tasks, project_secret=project_secret)

        # The `burned_in_text` pass (#1108). Phase 1 here: workers OCR and
        # hand back boxes, and the parent records them. Under `redact`,
        # each instance with boxes then joins the zone tasks as one task
        # per instance, its hash and UID taken over the zones and the
        # boxes here in the parent, where the secret is; phase 2 is the
        # dispatch below, run by the redaction workers unchanged in shape.
        burned = None
        if policy is not None:
            burned = self._read_burned_in_text(policy, strategy, force,
                                               bound)
            if policy["action"] == "redact":
                tasks = self._fold_burned_in_text(
                    service, tasks, burned, force, project_secret)
                passes[_BURNED_IN_TEXT_PASS] = {'applied': 0}

        if not tasks:
            if burned is not None:
                # A pass that read and found nothing to blank still ran,
                # and still writes its row: without it a clean `report`
                # pass would leave no evidence, and condition 6 would hold.
                self._finish_burned_in_text(service, burned, policy, 0, [])
                return 0
            message = self._why_no_redaction_task(service)
            get_logger().warning(message)
            print(message)
            return 0

        print(f"Queued {len(tasks)} redaction tasks across "
              f"{len(self.configuration.rules)} rules"
              + (" and the burned_in_text policy." if burned is not None
                 else "."))
        # The parenthetical is read off the resolved strategy -- the very
        # object the pool below is built from -- and not derived a second
        # time here. It says *what*, never *why*: a
        # `(threads: the store is in memory)` would put the four-rank
        # order in a second place, and the `why` is what
        # `_report_processes_lever_on_a_memory_store`'s warning and
        # refusal are for, said only when it matters. The recycling pool
        # is processes and says so.
        named_strategy = "threads" if strategy.use_threads else "processes"
        print(f"Executing using {strategy.max_workers} workers "
              f"({named_strategy})...")
        get_logger().info(
            f"Starting granular redaction ({len(tasks)} tasks, "
            f"workers={strategy.max_workers}, strategy={named_strategy})...")

        # Keyed before any worker starts. A redacted image gets a new SOP
        # UID, and `run_parallel` uses threads on a free-threaded build --
        # where the workers share these very objects, not copies of them.
        # A map built after dispatch would be keyed on the post-redaction
        # UIDs and match none of the results coming back, so every image
        # would be dropped by a run that reported no error.
        #
        # Keyed on the *task's* capture, not on a fresh read of the live
        # attribute: `prepare_redaction_tasks` recorded each instance's
        # pre-dispatch UID on its task, the worker keys its mutation on
        # that same value, and one authority for "what was this
        # instance called before redaction" is what keeps the two sides
        # of the round-trip agreeing. One task per instance, so one key.
        instances = {t['original_sop_uid']: t['instance'] for t in tasks}

        # Pixel I/O and NumPy ops release the GIL. The generator is consumed
        # incrementally so each worker's image is applied and released rather
        # than held until the end.
        # `yield_exceptions=True` is what makes `_apply_redaction_outcomes`'
        # Exception arm reachable. Without it every strategy re-raises a
        # lost worker at the point of iteration, so the `for` below would
        # end mid-pass: every mutation still queued discarded unapplied,
        # no ERROR row written for anything, and a bare
        # `BrokenProcessPool` raised instead of `RedactionError`.
        # The strategy `redact()` resolved, handed over rather than
        # resolved again: `max_workers`, `chunksize`, `desc`, the
        # progress-bar setting and the threads-or-processes decision are
        # all inside it, and the console line above printed from the same
        # object. The `:memory:` store's request for threads is on
        # the `_resolve_strategy` call in `redact()`, with the comment
        # explaining why it has to be an argument; it beats
        # `ISOCENTER_FORCE_PROCESSES` by the documented order and loses to
        # worker recycling, which is why that combination is refused
        # before this point rather than failing here.
        # Before dispatch, not when each outcome lands: under threads the
        # worker writes to the live instance, so by the time the parent
        # sees an outcome the status it would read is already UNSCANNED.
        # See `capture_phi_status_for_redaction` for what is kept and why.
        captured = {sop: capture_phi_status_for_redaction(inst)
                    for sop, inst in instances.items()}

        # Isolated (#668): a worker that dies costs its instance alone. The
        # instance whose redaction ends a fresh worker alone, or runs past
        # the bound twice, or is never run, comes back as a `_TaskNotDone`
        # in its place; it is taken out of the stream here, before
        # `_apply_redaction_outcomes` (whose signature thirteen test files
        # call), and skipped below. No effect on threads (3.14t, a
        # `:memory:` store), which cannot be isolated or bounded.
        mutations = run_parallel(
            service.execute_redaction_task,
            tasks,
            strategy=strategy,
            return_generator=True,
            yield_exceptions=True,
            isolate=True,
            task_timeout=bound)
        not_done = []
        redacted = []

        def without_reports(stream):
            for outcome in stream:
                if isinstance(outcome, _TaskNotDone):
                    not_done.append(outcome)
                    continue
                if isinstance(outcome, RedactionOutcome) and outcome.ok:
                    redacted.append(outcome.sop_instance_uid)
                yield outcome

        applied, failures = self._apply_redaction_outcomes(
            without_reports(mutations), instances, self.store_backend, passes)

        # Inside the carry window, before the carry loop below: the mark is
        # in `_REDACTION_SKIPPED_ATTRS`, so the carry does not read it as a
        # caller's edit and the skipped instance's status stays current.
        skipped = self._skip_instances_not_redacted(not_done, instances,
                                                    redacted, bound)

        # Before the carry below, which re-records each captured status
        # over what changed: the record's `redaction` is one of
        # redaction's own writes, and the carry must see it.
        landed = (self._record_burned_in_text_redactions(burned, force)
                  if burned is not None else [])

        # Every instance, landed or not, and before the raise below: a
        # skipped instance was not written to and records the status it
        # already carries, which `record_phi_status` ignores; a failed one
        # may have been half-written under threads, and the guard decides
        # on what actually changed, not on the outcome's word for it.
        for sop, inst in instances.items():
            carry_phi_status_across_redaction(inst, captured[sop])

        # The audit row for every pass that targeted anything, written in
        # the parent and before the failure raise below, exactly
        # as the serial path orders it: a caller that catches
        # `RedactionError` still holds a report whose section 2 accounts
        # for this run. Before `scan_burned_in_annotations` too,
        # so a crash in the risk scan cannot cost the run its redaction
        # accounting.
        for key, acct in passes.items():
            # The `burned_in_text` pass writes its own row, with its own
            # counts, in `_finish_burned_in_text`.
            if key == _BURNED_IN_TEXT_PASS:
                continue
            service.record_redaction_pass(
                acct['machine_sn'], acct['zones'],
                acct['targeted'], acct['applied'])
        if burned is not None:
            self._finish_burned_in_text(
                service, burned, policy,
                passes.get(_BURNED_IN_TEXT_PASS, {}).get('applied', 0),
                landed)
        # Recorded beside the emitter, not at the top of `redact()`: the
        # grade demands REDACTION evidence only from a session that
        # would have emitted it, and a call with no rules loaded or no
        # matching images returned before this point.
        self._actions_performed.add("REDACTION")

        if applied < len(tasks):
            get_logger().warning(
                f"Redaction updated {applied} of {len(tasks)} targeted images"
                + (f", and skipped {len(skipped)}" if skipped else "") + ". "
                "The remainder returned no change: already redacted under this "
                "configuration, pixel data that would not load, no configured "
                "zone that landed inside the image, or a worker that failed "
                "-- see the entries above for which.")

        service.scan_burned_in_annotations()

        # The skip clause only when something was skipped, so a pass that
        # skipped nothing prints what it always printed.
        print(f"Redaction complete: {applied} of {len(tasks)} images updated"
              + (f"; {len(skipped)} skipped (see the ERROR rows)"
                 if skipped else "")
              + ". Remember to call .save() to persist.")

        # Last, deliberately. The RISK rows `scan_burned_in_annotations`
        # writes and the summary a user reads have to be in place whether
        # or not the caller catches this, and every successful mutation is
        # already on the graph -- so a caller that catches `RedactionError`
        # still has a correct object graph and a report that grades
        # REVIEW_REQUIRED.
        if failures:
            # A skip is listed too, and counted (owner ruling Q6 on X4); a
            # skip alone never raises (#668).
            raise RedactionError(failures + skipped, len(tasks))
        return applied

    def _skip_instances_not_redacted(self, not_done, instances, redacted,
                                     bound):
        """Mark and report each instance `redact()` could not redact (#668),
        and clear the mark on each it redacted.

        One `ERROR` row per skip, keyed on the instance's pre-redaction SOP
        Instance UID, naming why and that `export()` withholds it while a
        configured zone covers it. The mark is written directly with
        `mark_modified()`, never through `set_attr`, which lower-cases its
        key; it reaches the store only through `save()`, as every result of
        `redact()` does.

        Args:
            not_done (list): The pool's `_TaskNotDone` reports; each one's
                `item` is the task dict.
            instances (dict): Pre-redaction SOP UID to the instance.
            redacted (list): The pre-redaction UID of every `ok=True`
                outcome: a pass that redacted an instance, or found nothing
                to change in it, clears its mark.
            bound (Optional[float]): The pass's time bound.

        Returns:
            list: `(entity_uid, details)` per skip, as reported.
        """
        for uid in redacted:
            inst = instances.get(uid)
            if inst is not None and REDACTION_NOT_DONE_ATTR in inst.attributes:
                del inst.attributes[REDACTION_NOT_DONE_ATTR]
                inst.mark_modified()
        rows = []
        for marker in not_done:
            uid = marker.item.get("original_sop_uid")
            inst = instances.get(uid)
            if inst is None:
                continue
            why = REDACTION_NOT_DONE_WHY[type(marker)]
            inst.attributes[REDACTION_NOT_DONE_ATTR] = why
            inst.mark_modified()
            if isinstance(marker, _TaskEndedItsWorker):
                code = (f" (exit code {marker.exit_code})"
                        if marker.exit_code else "")
                what = (f"its redaction ended the worker process it ran "
                        f"on{code}, the second time alone on a fresh worker "
                        f"process after a trivial task had run on it")
            elif isinstance(marker, _TaskDidNotFinish):
                what = (f"its redaction did not finish within the "
                        f"{bound:g} s bound (ISOCENTER_TASK_TIMEOUT) twice, "
                        f"the second time alone on a fresh worker process")
            else:
                what = ("no worker process could start, so its redaction "
                        "was not run")
            # Flattened, then each character that is not printable as its
            # escape, as the ingest and export rows are (#1076, #1021): a
            # UID can hold ESC through a caller's assignment. The key
            # stays the UID as held.
            text = (f"Redaction skipped instance {uid}: {what}. It was not "
                    f"redacted, and export() withholds it while a "
                    f"configured zone covers it.")
            rows.append((uid, printable(" ".join(text.split()))))
        return _report_redaction_failures(rows, self.store_backend)

    def _burned_in_text_entries(self, policy, names_by=None, reader=None):
        """Every instance the `burned_in_text` policy covers, with the
        zones its series' rules hold and the policy hash its record must
        carry to be current.

        Args:
            policy (dict): The normalised policy.
            names_by (Optional[str]): The names model loaded now, under a
                target naming `names`: a record another model read is not
                current (#1121, owner ruling (a): `names_by` lives in the
                record, not the hash, so plain `export()` needs no model).
            reader (dict, optional): `_burned_in_text_reader`'s answer: a
                record another detector build read is not current
                (#1121). None compares nothing.

        Returns:
            tuple: `(entries, out_of_scope)`: one dict per instance in the
            policy's scope (`_in_burned_in_text_scope`): `instance`,
            `zones`, `policy` (the hash), `record` (its current
            record, or None); and how many instances holding pixels
            the scope left out.
        """
        entries = []
        out_of_scope = 0
        for patient in self.store.patients:
            for study in patient.studies:
                for series in study.series:
                    # The zones `redact()` and the export apply, read by the
                    # one helper both read, so the read sees what will be
                    # written.
                    zones = self._redaction_zones_for(series)
                    policy_hash = _burned_in_text_policy_hash(policy, zones)
                    for inst in series.instances:
                        if not _in_burned_in_text_scope(
                                inst, series.modality, policy):
                            if _holds_pixels(inst):
                                out_of_scope += 1
                            continue
                        record = burned_in_text_record(inst)
                        if record is not None and (
                                record.get("policy") != policy_hash
                                or (names_by is not None
                                    and record.get("names_by") != names_by)
                                or (reader is not None and not
                                    _read_by_this_build(record, reader))):
                            record = None
                        entries.append({"instance": inst, "zones": zones,
                                        "policy": policy_hash,
                                        "record": record})
        return entries, out_of_scope

    def _read_burned_in_text(self, policy, strategy, force, bound=None):
        """Phase 1 of the `burned_in_text` pass: read, then record (#1108).

        Reads every instance in the policy's scope whose record is not
        current under this policy (every one under `force`), in workers that hand
        back boxes and never text, and writes each read instance's record
        in this process, carrying its PHI status across the write as a
        redaction carries it. An instance a frame of which could not be
        read gets no record, so the export gate treats it as never
        checked; a forced re-read that fails keeps the record it had.

        Args:
            policy (dict): The normalised policy.
            strategy (_Strategy): `redact()`'s resolved strategy.
            force (bool): Read every instance again, and keep every box
                its record held beside the ones found now.
            bound (Optional[float]): The pass's time bound, read once by
                `_apply_redaction_rules` (#673).

        Returns:
            dict: The pass's state: `entries`, `failures`, `read`, `version`.
        """
        target = policy["target"]
        # The names model's identity, read in this process after
        # `_require_target_readers` loaded it (#1121).
        names_by = (text_kinds._names_by()  # pylint: disable=protected-access
                    if target != "any" and "names" in target else None)
        # What reads, in the parent after the readers were required, so
        # the workers run what was checked (#1121, PR C).
        reader = _burned_in_text_reader(policy)
        entries, out_of_scope = self._burned_in_text_entries(
            policy, names_by, reader)
        # Every instance goes to a worker: one whose record is current
        # under this policy carries the record's pixel digest, and is read
        # by OCR only when its pixels no longer match it.
        to_read = entries

        def expected(entry):
            if force or entry["record"] is None:
                return None
            # A record with no digest names no pixels: "" matches none.
            return entry["record"].get("pixels") or ""

        # The caller's binary for tesseract; under `db` with `target:
        # any`, None, and pytesseract need not be installed.
        tesseract_cmd = (_caller_tesseract_cmd()
                         if _reads_with_tesseract(policy) else None)
        reads = []
        if to_read:
            print(f"Checking {len(to_read)} image(s) for burned-in text (OCR)...")
            # Isolated and bounded (#668, #673): a read that ends its worker
            # alone, or runs past the bound twice, is that instance's
            # unread outcome, in its place, and the rest are read.
            reads = list(_read_of(run_parallel(
                _burned_in_text_worker,
                [(e["instance"], e["zones"], policy["min_confidence"],
                  tesseract_cmd, expected(e), target, policy["detector"])
                 for e in to_read],
                strategy=dataclasses.replace(
                    strategy, desc="Reading burned-in text", total=len(to_read)),
                ordered=True, yield_exceptions=True, isolate=True,
                task_timeout=bound), [e["instance"] for e in to_read]))
        failures = []
        read = 0
        skipped = 0
        kind_counts = Counter()
        oversized = 0
        for entry, outcome in zip(to_read, reads):
            if outcome.unchanged:
                skipped += 1
                continue
            if outcome.failure is not None:
                # Fail closed: a frame not read is a frame not checked.
                failures.append((outcome.entity_uid, outcome.failure))
                if not force:
                    # A record whose pixels were replaced, and could not
                    # be read again, speaks for pixels the instance no
                    # longer holds: its boxes must not be blanked on the
                    # new ones. Under `force` the pixels are the ones it
                    # read, and it is kept.
                    entry["record"] = None
                continue
            if not outcome.read:
                if not force:
                    entry["record"] = None
                continue
            read += 1
            oversized += outcome.oversized
            boxes = {tuple(box) for box in outcome.boxes}
            if force and entry["record"] is not None:
                # The union, so the hash and the UID describe every region
                # that is zero: the frame read now is already blanked
                # where the record's boxes are.
                boxes |= {tuple(box) for box in entry["record"]["boxes"]}
            record = {"policy": entry["policy"],
                      "boxes": sorted(list(box) for box in boxes),
                      **reader,
                      "pixels": outcome.pixels}
            if target != "any":
                # Counts only (#1121): how many regions this read took as
                # each kind and left in place, never which or what.
                record["counts"] = dict(outcome.counts)
                kind_counts.update(dict(outcome.counts))
                entry["left"] = outcome.left
            if names_by is not None:
                record["names_by"] = names_by
            inst = entry["instance"]
            captured = capture_phi_status_for_redaction(inst)
            write_burned_in_text_record(inst, record)
            carry_phi_status_across_redaction(inst, captured)
            entry["record"] = record
            entry["found_now"] = True
        return {"entries": entries, "failures": failures, "read": read,
                "attempted": len(entries), "out_of_scope": out_of_scope,
                "skipped": skipped, "oversized": oversized,
                "reader": reader, "strategy": strategy, "bound": bound,
                "tesseract_cmd": tesseract_cmd, "names_by": names_by,
                "kind_counts": kind_counts}

    def _fold_burned_in_text(self, service, tasks, burned, force, project_secret):
        """Join each instance's boxes to its zone task, or give it one.

        Under `action: redact`. The hash and the redacted UID are taken
        here, in this process, over the zones and the boxes: the boxes
        are what the UID depends on, and the secret it is derived under
        never reaches a worker (#1108).

        Args:
            service (RedactionService): The pass's service.
            tasks (list): One zone task per instance.
            burned (dict): `_read_burned_in_text`'s state.
            force (bool): Carried into each new task.
            project_secret (bytes): The store's secret.

        Returns:
            list: The tasks, one per instance.
        """
        by_instance = {id(task["instance"]): task for task in tasks}
        secret = None
        for entry in burned["entries"]:
            record = entry["record"]
            if record is None or not record["boxes"]:
                continue
            if secret is None:
                secret = service._redaction_secret(project_secret)  # pylint: disable=protected-access
            inst = entry["instance"]
            boxes = [tuple(box) for box in record["boxes"]]
            task = by_instance.get(id(inst))
            if task is None:
                config_hash = _redaction_config_hash(
                    [], [], ocr=(record["policy"], boxes))
                task = {"instance": inst,
                        "original_sop_uid": inst.sop_instance_uid,
                        "rois": [], "serials": [], "force": force,
                        "pass_keys": [_BURNED_IN_TEXT_PASS],
                        "ocr_only": True}
                tasks.append(task)
            else:
                config_hash = _redaction_config_hash(
                    task["serials"], task["rois"], ocr=(record["policy"], boxes))
                task["pass_keys"] = list(task["pass_keys"]) + [_BURNED_IN_TEXT_PASS]
            task["frame_boxes"] = boxes
            task["config_hash"] = config_hash
            task["new_sop_uid"] = _redacted_uid_for(inst, config_hash, secret,
                                                    self._uid_root())
            entry["task_hash"] = config_hash
            entry["hash_before"] = inst.attributes.get("_ISOCENTER_REDACTION_HASH")
        return tasks

    @staticmethod
    def _record_burned_in_text_redactions(burned, force):
        """Mark each record whose boxes a landed redaction blanked.

        The export gate reads `redaction` beside the instance's
        attestation: a record with boxes and no redaction that matches is
        text found and not blanked, whatever became of the task.

        Args:
            burned (dict): `_read_burned_in_text`'s state.
            force (bool): Whether the pass re-redacted attested instances.

        Returns:
            list: The entries whose redaction landed in this pass.
        """
        landed = []
        for entry in burned["entries"]:
            task_hash = entry.get("task_hash")
            if task_hash is None:
                continue
            inst = entry["instance"]
            if inst.attributes.get("_ISOCENTER_REDACTION_HASH") != task_hash:
                continue
            if force or entry["hash_before"] != task_hash:
                landed.append(entry)
            if entry["record"].get("redaction") != task_hash:
                entry["record"] = {**entry["record"], "redaction": task_hash}
                write_burned_in_text_record(inst, entry["record"])
        return landed

    def _finish_burned_in_text(self, service, burned, policy, blanked, landed):
        """The residual read, the rows and section 5's record of the pass.

        Args:
            service (RedactionService): The pass's service.
            burned (dict): `_read_burned_in_text`'s state.
            policy (dict): The normalised policy.
            blanked (int): How many instances a box was applied to.
            landed (list): The entries redacted in this pass.
        """
        action = policy["action"]
        # The residual read (phase 3): each instance redacted in this pass
        # is read once more under the same threshold. Read-only, and in
        # threads or processes as the pass ran; the redacted frame is what
        # the loader reads now, under both.
        target = policy["target"]
        if landed:
            # Under the pass's target (#1121): only text of a named kind
            # still found counts, or every label a narrowed target left on
            # purpose would come back as a `WARNING` row.
            items = [(e["instance"], e["zones"], policy["min_confidence"],
                      burned["tesseract_cmd"], None, target, policy["detector"])
                     for e in landed]
            residual = list(_read_of(run_parallel(
                _burned_in_text_worker, items,
                strategy=dataclasses.replace(
                    burned["strategy"], desc="Re-reading redacted images",
                    total=len(items)),
                ordered=True, yield_exceptions=True, isolate=True,
                task_timeout=burned.get("bound")),
                [e["instance"] for e in landed]))
            for entry, outcome in zip(landed, residual):
                inst = entry["instance"]
                if outcome.failure is None and outcome.read:
                    # This read is what names the redacted pixels: the
                    # record's digest moves to them, its boxes and its
                    # redaction stay. Carried as the phase-1 write is.
                    captured = capture_phi_status_for_redaction(inst)
                    entry["record"] = {**entry["record"], "pixels": outcome.pixels}
                    write_burned_in_text_record(inst, entry["record"])
                    carry_phi_status_across_redaction(inst, captured)
                else:
                    # O5: the record still names the pixels before the
                    # redaction, so the export treats the instance as never
                    # checked; this row says why. No reason is quoted.
                    uid = inst.sop_instance_uid
                    self.store_backend.log_audit(
                        action_type="WARNING", entity_uid=uid,
                        details=(f"burned_in_text: the read after redaction "
                                 f"could not read instance {uid} in full, so "
                                 f"its redacted pixels are not checked under "
                                 f"this policy."))
                if outcome.boxes:
                    uid = entry["instance"].sop_instance_uid
                    self.store_backend.log_audit(
                        action_type="WARNING", entity_uid=uid,
                        details=(f"burned_in_text: {len(outcome.boxes)} text "
                                 f"region(s) still found after redaction on "
                                 f"frame(s) {_frames_named(outcome.boxes)} of "
                                 f"instance {uid}. Run redact(force=True) to "
                                 f"read it again and redact what is found."))
        with_text = [e for e in burned["entries"]
                     if e["record"] is not None and e["record"]["boxes"]]
        if action == "report":
            # One row per instance read in this pass with text: a row is
            # permanent, and an instance read in an earlier pass already
            # has its own.
            for entry in with_text:
                if not entry.get("found_now"):
                    continue
                uid = entry["instance"].sop_instance_uid
                boxes = entry["record"]["boxes"]
                self.store_backend.log_audit(
                    action_type="WARNING", entity_uid=uid,
                    details=(f"burned_in_text: {len(boxes)} text region(s) "
                             f"found on frame(s) {_frames_named(boxes)} of "
                             f"instance {uid}; not redacted (action: report)."))
        if target != "any":
            # One `RISK` row per image read in this pass with text left in
            # place (owner ruling Q-B16 (a)); `RISK` does not grade. It
            # names the target's kinds and the frames, never the text.
            # `left` is set only on an entry read in this pass, so an
            # image read before and skipped now writes no second row.
            named = ", ".join(_target_kinds(target))
            for entry in burned["entries"]:
                left = entry.get("left")
                if not left:
                    continue
                uid = entry["instance"].sop_instance_uid
                frames = ", ".join(str(f) for f in sorted(set(left)))
                self.store_backend.log_audit(
                    action_type="RISK", entity_uid=uid,
                    details=(f"burned_in_text: {len(left)} text region(s) on "
                             f"frame(s) {frames} of instance {uid} were read "
                             f"as none of {named} (target) and left in place."))
        failures = burned["failures"]
        _audit_unread_instances(self.store_backend, "redact()", failures)
        _warn_unread_instances("redact()", failures, len(failures) + burned["read"],
                               "the audit log")
        acted = {"redact": f"{blanked} redacted",
                 "report": f"{len(with_text)} reported, not redacted",
                 "withhold": f"{len(with_text)} to be withheld at export"}[action]
        regions = sum(len(e["record"]["boxes"]) for e in with_text)
        scope = _scope_named(policy)
        kinds = _kinds_read(target, burned["kind_counts"], policy["detector"])
        names_by = (f"; names by {burned['names_by']}"
                    if burned["names_by"] else "")
        # Under `db`, the boxes the box-size rule dropped (#1121): counts
        # only, as everything here is.
        dropped = (f"; {burned['oversized']} box(es) over a quarter of the "
                   f"frame not redacted"
                   if policy["detector"] == "db" else "")
        # The detector is named only when it is not rc19's: the row's tail
        # says what read either way.
        named = (", detector db" if policy["detector"] == "db" else "")
        details = (f"burned_in_text (action {action}, scope {scope}, target "
                   f"{_target_named(target)}{named}, min_confidence "
                   f"{policy['min_confidence']:g}): read "
                   f"{burned['read']} of {burned['attempted']} in-scope "
                   f"instance(s) holding pixels ({burned['out_of_scope']} out "
                   f"of scope), {len(failures)} could not be read, {burned['skipped']} "
                   f"already checked under this policy; text found on "
                   f"{len(with_text)} ({regions} region(s)){dropped}; {acted}"
                   f"{'; ' + kinds if kinds else ''}. "
                   f"{_read_by(burned['reader'])}{names_by}.")
        # Through the one spelling of the pass row, under its own entity.
        service.record_redaction_pass(_BURNED_IN_TEXT_PASS, 0, 0, 0,
                                      details=details)
        self._actions_performed.add("REDACTION")
        self._burned_in_text_passes.append(BurnedInTextSummary(
            source="redact()", action=action,
            attempted=burned["attempted"], read=burned["read"],
            unread=len(failures), skipped=burned["skipped"],
            with_text=len(with_text), regions=regions,
            acted=blanked if action == "redact" else len(with_text),
            scope=scope, out_of_scope=burned["out_of_scope"],
            target=_target_named(target) if target != "any" else "",
            kinds=kinds, detector=policy["detector"],
            oversized=burned["oversized"]))
        print(f"burned_in_text: {details}")

    @staticmethod
    def _apply_redaction_outcomes(outcomes, instances, store_backend=None,
                                  passes=None):
        """Copy each worker's result back onto the in-memory instance.

        A mutation is applied whole, including the new SOP Instance UID the
        worker regenerated; an instance whose zones all missed returns no
        mutation and keeps its identity. A failed or unrecognised result
        (`Exception`, `None`, anything but a `RedactionOutcome`) becomes a
        failure row. Must run in the parent process, which writes the audit
        rows.

        Args:
            outcomes (Iterable): What the workers returned.
            instances (dict): Pre-redaction SOP UID to the instance in this
                process.
            store_backend (SqliteStore, optional): The store the failure rows
                go to, and whose pixel-swap lock guards each write.
            passes (dict, optional): Rule-pass key to its audit accounting.

        Returns:
            Tuple[int, List[Tuple[str, str]]]: How many mutations landed, and
            `(entity_uid, details)` per failure.
        """
        # The new identity must be applied here: `execute_redaction_task` calls
        # `regenerate_uid()` in the worker, which under threads is the parent's
        # object and under processes a copy, so without this the SOP Instance
        # UID (and the exported filename) would depend on which executor ran.
        #
        # The gate is the existence of the mutation: `execute_redaction_task`
        # builds it only inside `if modified:`. There is no second gate on the
        # UIDs differing, because two gates on one question can disagree.
        #
        # The audit write stays in the parent: `SqliteStore.__setstate__`
        # starts a new audit thread in a child that is torn down at pool
        # shutdown without `stop()`, so a queued row can be lost, and for a
        # `:memory:` database the child writes nowhere at all.
        applied = 0
        failures = []

        for outcome in outcomes:
            if isinstance(outcome, RedactionOutcome):
                if not outcome.ok:
                    sop = outcome.sop_instance_uid or "UNKNOWN"
                    failures.append(
                        (sop, f"Redaction failed for {sop}: {outcome.error}"))
                    continue
                mutation = outcome.mutation
                if not mutation:
                    # A legitimate skip: already redacted under this
                    # configuration, no pixel data to redact, or no
                    # configured zone that landed inside the image. The
                    # shortfall is summarised by the caller.
                    continue
            elif isinstance(outcome, Exception):
                # `run_parallel` handing back a worker that died -- a shape
                # that only exists because the dispatch above asks for it
                # with `yield_exceptions=True`. There is no outcome
                # to name the instance with, and the row still has to
                # exist.
                failures.append(
                    ("UNKNOWN",
                     f"Redaction worker failed: {describe_exception(outcome)}"))
                continue
            else:
                failures.append(
                    ("UNKNOWN", "Redaction worker returned an unrecognised "
                                f"result: {outcome!r}"))
                continue

            # `original_sop_uid` only. `instances` is keyed on
            # **pre**-redaction UIDs (see `_apply_redaction_rules`), and
            # `sop_uid` is the **post**-redaction one, so a fallback to
            # `sop_uid` could never find anything, and one name meaning
            # both the lookup key and the new identity would read wrong.
            sop = mutation.get('original_sop_uid')
            instance = instances.get(sop)
            if instance is None:
                get_logger().error(
                    f"Redacted image {sop} does not match any targeted "
                    "instance, so its redaction was discarded.")
                continue

            if mutation.get('attributes'):
                instance.attributes.update(mutation['attributes'])
            if mutation.get('sequences'):
                instance.sequences.update(mutation['sequences'])

            loader = mutation.get('pixel_loader')
            if loader or mutation.get('pixel_hash'):
                # Under the store's pixel-swap lock: this rebind is the
                # process-executor arm of the same straddle
                # `persist_pixel_data` closes -- a background save
                # (`_persist_pixels`) that read this instance's resident
                # array before the worker redacted its copy must not
                # publish its loader *after* this one lands, or the
                # instance reads back unredacted pixels under a full
                # redaction attestation. A store-less call (unit
                # tests drive this method directly) has no second writer
                # to race, so it also needs no lock.
                lock = (store_backend._pixel_swap_lock
                        if store_backend is not None
                        else contextlib.nullcontext())
                # And the pixel-state leaf inside it: the rebind,
                # the record clear and the null below land wholly before or
                # after a `set_pixel_data()` or `discard_pixel_data()` on
                # another thread. Nothing under it logs or takes a lock.
                with lock, entities.PIXEL_STATE_LOCK:
                    if loader:
                        instance._pixel_loader = loader
                        # And the label of the frame it reads. The
                        # worker's read relabelled its own copy wherever
                        # the decode converted, so this is `RGB` over a YBR
                        # file that pydicom or the handler returned as RGB.
                        # Under threads the worker *is* this instance and
                        # the write repeats what is already there.
                        #
                        # Not `Instance._relabel_to_decoded_colour`, which
                        # is a *read's* relabel, called only by a read that
                        # publishes into an empty slot: this copies
                        # a result across, beside the loader it describes,
                        # whatever is resident. A dict
                        # write takes no lock and logs nothing, so the leaf
                        # stays a leaf. The `mark_modified()` after the
                        # lock moves the revision.
                        #
                        # Inside `if loader:`, beside the rebind, for the
                        # reason the `_pixel_descriptors_replaced` null
                        # below gives: the label describes the frame the
                        # loader reads, and a mutation carrying only a hash
                        # leaves the loader, and so the label, where they
                        # were. That placement is reasoned, not pinned by
                        # a test.
                        label = mutation.get('photometric_interpretation')
                        if label is not None:
                            instance.attributes["0028,0004"] = label
                        # The loader reads the worker's frame now, and the
                        # descriptors in `attributes` describe it: a record
                        # from a `set_pixel_data()` made before the pass
                        # describes the frame this rebind replaced, and a
                        # discard restoring it would put those over the
                        # redacted frame. Inside `if loader:`, never
                        # one indent out, for the reason the null below
                        # gives: a mutation carrying only a hash leaves the
                        # loader on the frame the record describes.
                        instance._pixel_descriptors_replaced = None
                        # And drop whatever this process is still holding.
                        # Under processes the worker redacted a
                        # *copy*: its `discard_pixel_data()` freed the
                        # child's array, and the parent kept the
                        # pre-redaction one. Rebinding the loader without
                        # this line leaves the instance with two answers
                        # to "what are my pixels" -- a resident stale
                        # array and a loader on the redacted frame -- and
                        # everything that asks the instance takes the
                        # stale one: `_persist_pixels` hashes it, misses
                        # its `_pixel_hash == digest` dedup guard (that
                        # hash is the redacted one), appends the stale
                        # frame to the sidecar and rewires the loader to
                        # it, so the corruption becomes durable and every
                        # later session exports pre-redaction pixels under
                        # a full redaction attestation.
                        #
                        # Inside `if loader:`, never one indent out. A
                        # mutation carrying `pixel_hash` and no loader has
                        # no redacted frame to fall back on, so nulling
                        # there would leave `_persist_pixels` recording
                        # the *stale* loader frame stamped with the *new*
                        # hash -- store, sidecar and `_pixel_hash` all
                        # agreeing on the wrong frame with every integrity
                        # check passing.
                        #
                        # Inside the lock, and it belongs there: this is
                        # the same `_pixel_swap_lock` `_persist_pixels`
                        # reads under, so the null is atomic against a
                        # concurrent background save rather than a second
                        # window into it. The
                        # `mark_modified()` below runs after the lock and
                        # the null does not depend on that ordering; do
                        # not tidy the null out to join it.
                        #
                        # Not a memory hazard: nulling the instance's
                        # reference does not invalidate an array the
                        # caller already holds. It only stops the
                        # *instance* serving pre-redaction pixels.
                        #
                        # This is the third `pixel_array = None` site, and
                        # `_persist_pixels`' `arr is None` arm enumerates
                        # them -- it is updated with this one.
                        #
                        # The null is also what makes the divergence flag
                        # irrelevant here, so no `_pixel_array_unwritten =
                        # False` stands beside it: `unload_pixel_data()`
                        # returns True on a `None` array *before* it
                        # consults the flag, and `get_pixel_data()`'s
                        # loader arm clears it on the next read. Restore
                        # one without the other -- put the array back and
                        # leave the flag set -- and the instance becomes
                        # silently unfreeable: `release_memory()` refuses
                        # it for the rest of the session and only logs a
                        # count.
                        #
                        # On the threads path the worker mutated this very
                        # instance and its `finally` already discarded the
                        # array, so this null lands on `None`; both
                        # executors leave identical state.
                        instance.pixel_array = None
                    if mutation.get('pixel_hash'):
                        instance._pixel_hash = mutation['pixel_hash']

            new_uid = mutation.get('sop_uid')
            if new_uid:
                # A `None`-safety guard on a `dict.get`, not a gate. The
                # gate was passed above: reaching here means the worker
                # returned a mutation, which it does only after
                # `regenerate_uid()`. Do not add `and new_uid != sop`: it
                # is always true, and a condition that reads as a gate
                # while deciding nothing is a second answer to the one
                # question. A mutation built for an instance nothing was
                # applied to is caught by the tests, not by this line.
                #
                # Assign all three or none. Under processes the child
                # mutated a copy, so without this the parent would keep
                # the source's identity while carrying `DERIVED` and a
                # Derivation Code Sequence -- and the blob the worker
                # persisted under the regenerated UID would be stranded.
                instance.sop_instance_uid = new_uid
                instance.attributes["0008,0018"] = new_uid
                # Recorded here as well as in `regenerate_uid()`, and
                # both are needed. Under threads the worker *is* this
                # object and has already written it; under processes it
                # wrote it on a copy that is discarded, and `sop` --
                # `mutation['original_sop_uid']` -- is this process's own
                # authority for the same fact. `setdefault` makes the
                # two paths agree and keeps a `force=True` re-redaction
                # from replacing the original identity with a generated
                # one. Same shape and same reason as the
                # `file_path = None` below it.
                instance.attributes.setdefault(SOURCE_SOP_UID_ATTR, sop)
                # `regenerate_uid()` ends the same way, deliberately: the
                # instance no longer matches the file it was read from.
                instance.file_path = None

            instance.mark_modified()
            applied += 1
            # Attributed by the mutation's own `pass_keys` rather than by
            # joining the UID back to a task: an instance two rules cover
            # is one mutation carrying both rules' zones, and it counts in
            # each of their passes' rows (#908).
            if passes is not None:
                for key in mutation.get('pass_keys') or ():
                    acct = passes.get(key)
                    if acct is not None:
                        acct['applied'] += 1

        return applied, _report_redaction_failures(failures, store_backend)

    def redact_by_machine(self, serial_number: str, roi: List[int]):
        """
        Redact one zone on one machine's images, without editing the
        configuration.

        It replaces the configuration's rules with one rule for
        `serial_number` that holds `roi`, and runs `redact()`. Then it
        restores the original rules, also when `redact()` raises. A
        `burned_in_text` policy is set aside and restored in the same way,
        so this call runs no OCR (#1108).

        Args:
            serial_number (str): The device serial number to target. Use
                `""` for every series with no Device Serial Number, and
                `"*"` for every series, as in a rule (#1108).
            roi (List[int]): The Region of Interest as [y1, y2, x1, x2].

        Raises:
            RedactionError: Propagated from `redact()` if the zone could
                not be applied. The original rules are restored first.
            RuntimeError: Propagated from `redact()`, which refuses a
                `":memory:"` store whose environment asks for worker
                recycling, and a pass-lock wait that expires. The original
                rules are restored first.
            Exception: Propagated from `redact()`'s drain, if a
                background `save()` failed and still fails (#941). It is
                raised before anything is redacted. The original rules are
                restored first.
        """
        # Swap in a single-rule configuration, run redact() against it, then
        # restore the original rules in `finally` regardless of outcome.
        original = list(self.configuration.rules)  # Shallow copy
        # The `burned_in_text` policy is swapped out with the rules and put
        # back with them (#1108): this call is frozen as "apply this one
        # zone to this machine", and with the policy in place it would OCR
        # the whole store.
        policy = self.configuration.burned_in_text
        try:
            self.configuration.rules = [{"serial_number": serial_number, "redaction_zones": [roi]}]
            self.configuration.burned_in_text = None
            self.redact()
        finally:
            self.configuration.rules = original
            self.configuration.burned_in_text = policy

    def anonymize(self, findings: List[PhiFinding] = None):
        """
        Apply the remediation each PHI finding proposes (tag anonymization).

        With `findings`, only those findings are remediated. An empty list,
        tuple, `PhiReport` or iterator applies nothing and returns 0,
        because a filtered report that matched nothing is not a request to
        remediate everything. Only `findings=None`, or no argument, runs a
        full `audit()` under the current configuration and remediates every
        finding that it raises. An empty call still reads the store's
        project secret, so a store that has lost the secret refuses and
        does not return 0.

        Nothing outside `session.store` is written. A finding whose
        `entity` is itself in the graph is acted on as it is, with one
        exception. For a `REMOVE_TAG`, "already gone" is read on the object
        at the finding's address, and the finding declines where that
        object and `entity` differ. Any other finding is resolved against the live
        graph at its `entity_uid` and `entity_path`, and acts on the object
        found there. That `entity_uid` may be an instance's UID from before
        `redact()`, or a patient's original Patient ID after the pseudonym
        that this store minted for it. Because the finding acts on the live
        object, a report kept across `close()` and a reopen cleans the graph
        that `export()` writes.

        A finding whose address names no single object declines. A finding
        inside a sequence that a pass already removed or emptied is
        satisfied. A Patient ID is written, and a date is shifted, only with
        a value that belongs to the live patient that holds it (this store's
        pseudonym, and an offset seeded on that patient under its own
        scheme). Otherwise the finding declines. The findings passed are not
        modified.

        A finding whose end state is already there, with the record that a
        remediation left it there, is satisfied: it writes no row, is not
        counted, and no later finding on the same attribute runs in that
        pass. So a report handed a second time writes nothing and returns
        0. Two cases are read on equality alone, with no record: a value
        inside a sequence that holds exactly what the finding writes, and
        a patient, study or series field whose tag no instance holds. The
        findings are settled against the session's last `audit()`
        when there is one, so a report from an earlier or a different
        audit can leave an entity IDENTIFIED until the next `audit()`.

        A patient, study or instance edited after its last scan and before
        this pass is not stamped by the pass. It keeps the status that the
        scan left, and still reads `UNSCANNED` afterwards. So it grades
        under condition 8 until `audit()` reads the edit (#752).

        Two patients can be left holding one Patient ID (a study ingested
        under a patient's original ID after that patient was anonymized).
        They are merged into whichever was in the session first, and the
        other is removed from `store.patients`.

        Args:
            findings (List[PhiFinding], optional): Specific findings to clean.

        Returns:
            int: How many remediations were applied. Failures are logged and
            excluded, so a caller can tell a clean run from a partial
            one, and so are findings already satisfied.

        Raises:
            ValueError: If `configuration.date_jitter` is a range that the
                loader would refuse in a file (#731). It is raised first,
                before anything is scanned or shifted. Also, given
                `findings` (an empty one included), if any instance's
                `sop_instance_uid` is not a `str` (None, or a value of
                another type); the message gives the count, and it is
                raised before the project secret is read. With no
                `findings`, the starting `audit()` raises it (#1038).
            RuntimeError: If two patients left holding one Patient ID
                were de-identified under different date-offset schemes.
                It is raised at the merge, after the remediations are
                applied. It cannot occur on a graph that the library built,
                but it can occur on one built in user code.
            Exception: With no `findings`, whatever the starting `audit()`
                raises, including a failed background `save()` that still
                fails (#941). It is raised before anything is remediated.
                Given its findings, the method makes no such call and does
                not raise that.
        """
        from .remediation import RemediationService

        # First, before the blind `audit()` and before the secret: the
        # findings-given path never enters `audit()`, and a range the
        # loader would refuse used to be swapped silently (#731).
        config_manager._refuse_date_jitter_in_code(self.configuration.date_jitter)

        if findings is None:
            # Blind execution: scan with the current configuration, then
            # remediate. First, so the secret below is read after the
            # scan's own first use and its notices are written once.
            #
            # `is None`, not `not findings`: `PhiReport` has `__len__`,
            # so an empty report is falsy, and `anonymize([])` or a
            # filtered report that matched nothing would run a full audit
            # and a full pass, while an empty *iterator*, which is
            # truthy, would apply 0. An empty argument is a request for
            # nothing, whatever container it arrives in.
            findings = self.audit()
        else:
            # Given its findings, the method never enters `audit()`, so the
            # refusal is made here, before the secret below: that read can
            # mint a secret into a store that has none (#1038). An empty
            # argument is refused too, as it still reads the secret.
            _refuse_a_sop_uid_that_is_not_text(
                self.store.patients, "anonymize()", "changed")

        # Asked for here as well as in `audit()`, and never skipped: the
        # findings-given path does not enter `audit()`, and a store that
        # lost its secret has to refuse before anything is shifted.
        # `diagnose=False` because the audit that produced these findings
        # already wrote its notices.
        uid_root = self._uid_root()
        project_secret = self.store_backend._project_secret_for_use(
            diagnose=False)
        remediator = RemediationService(
            store_backend=self.persistence_manager.store_backend,
            date_jitter_config=self.configuration.date_jitter,
            project_secret=project_secret,
            uid_root=uid_root,
        )

        # What `audit()` put on this report: the policy it scanned
        # under and its tally. Read before `findings` is rebound below.
        report_policy = getattr(findings, "_scan_policy", None)
        report_tally = getattr(findings, "_scan_tally", None)
        # The session's own tally when it has one;
        # otherwise this session's working copy of the report's, so a pass
        # over a kept report records what the same pass would have in the
        # session that scanned it, and the report stays as its audit left
        # it.
        from_report = self._scan_tally is None and report_tally is not None
        tally = (self._working_tally(report_tally) if from_report
                 else self._scan_tally)

        count = 0
        if findings:
            # Which revision each status was recorded at before the pass,
            # so the statuses the pass records can be told from the rest.
            recorded_at = {id(entity): entity._phi_status_revision
                           for entity in self._status_bearers()}
            # The entities whose status was already stale -- recorded, then
            # edited with no scan since -- with the status and policy the
            # scan left (#752). The pass reads none of the edit, so its
            # stamps would vouch for content no scan saw; `_keep_stale`
            # puts them back after it.
            stale_at_start = [
                (entity, entity._phi_status, entity._phi_status_policy)
                for entity in self._status_bearers()
                if _edited_since_its_status(entity)]
            # The entities the report's scan raised under, read before the
            # pass can replace a patient's ID. Only when the tally settling
            # this pass is the report's own: under another audit's tally,
            # the report's policy is not the scan being settled against.
            named = (self._named_by(tally)
                     if from_report and report_policy is not None
                     else frozenset())
            # Resolved against the live graph before the service sees them,
            # and only here, after the blind-execution check above:
            # a report every finding of which a pass already settled
            # resolves to an empty list, and that is not the `None` that
            # asks for a full audit and pass. An argument that
            # arrived empty reaches here too, and what this guard saves
            # then is cost, not behaviour: the three resolvers would walk
            # the whole graph for nothing and `apply_remediation([])`
            # would return 0 either way. One UID map for the three
            # readers, so "the instance at this address" cannot mean one
            # thing to the resolver and another to the owners or the
            # removal targets.
            by_uid = self._instances_by_uid()
            findings, gone = self._live_findings(list(findings), project_secret, by_uid)
            owners = self._nested_finding_owners(findings, by_uid)
            remediator._use_gone_keys(gone)
            remediator._use_instance_owners(owners)
            remediator._use_holders(self._finding_holders(findings, owners))
            remediator._use_copy_owners(
                self._copy_owners(),
                {(None if f.entity is None else id(f.entity),
                  f.remediation_proposal.target_attr) for f in findings
                 if f.entity_type in ("Patient", "Study", "Series")
                 and f.remediation_proposal is not None})
            remediator._use_removal_targets(
                self._removal_targets(findings, by_uid, project_secret))
            remediator._use_scan_tally(tally, findings)
            remediator._use_series(
                (series for patient in self.store.patients
                 for study in patient.studies for series in study.series),
                # The policy the lock reads a rule by: the
                # last audit's, which `audit(config_path=)` does not put on
                # the configuration, else the configuration's.
                (self._audited_phi_tags if self._audited_phi_tags is not None
                 else self.configuration.phi_tags))
            # The pass's own Series writes do not cascade to its instances
            # (`entities.PASS_WRITING`); set here rather than in
            # `apply_remediation`, whose three line-pinned `mark_modified()`
            # calls would move.
            passing = PASS_WRITING.set(True)
            try:
                count = remediator.apply_remediation(findings)
            finally:
                PASS_WRITING.reset(passing)
            if named:
                self._adopt_the_reports_policy(report_policy, recorded_at, named)
            self._keep_stale(stale_at_start, recorded_at)

        # A patient ingested under its original ID after that patient was
        # anonymized has just been given the pseudonym the stored patient
        # already carries: two objects, one row, and the next save's
        # scoped deletes would remove each other's studies. Merged
        # here, after every proposal in the report has been applied
        # under the scheme its scan stamped -- never inside
        # `apply_remediation`, which would move the three line-pinned
        # `mark_modified()` calls. The drain
        # runs only when there is something to merge: `audit()` drains on
        # entry and this path, handed its findings, does not. `_wait`,
        # the wait alone, and never `flush()`: `flush()` runs a failed
        # background save again and raises it (#941), and a raise here
        # would leave the pass applied in memory with its merge undone
        # and its rows unflushed.
        self.store._merge_patients_sharing_an_id(
            drain=self.persistence_manager._wait)

        if count:
            # A nonzero count is the session claiming remediations were
            # applied, and an applied remediation queues its audit row
            # -- so this is where "performed" and "would have emitted"
            # coincide. A call that applied nothing records
            # nothing and owes the summary no evidence.
            self._actions_performed.add("ANONYMIZE")

        get_logger().info(f"Anonymized {count} entities.")
        print(f"Anonymized/Remediated {count} tags according to policy.")
        return count

    # =========================================================================
    # EXPORT
    # =========================================================================

    def export(self, folder: str, format: str = "dicom", **options):
        """Export the session to a directory in the requested format.

        Both built-in formats save the session (`save(sync=True)`) before
        they write, after any refusal listed under `Raises:`. A refused
        call saves nothing.

        Either format writes one `WARNING` audit row, and changes nothing
        that it writes, when the instances that it writes carry PHI
        statuses of one of these kinds:

        - Statuses recorded under a policy that is neither the one in force
          nor one that this session scanned under.
        - Statuses with no recorded policy (a store written before 1.0).

        The report then grades `REVIEW_REQUIRED`. `check_burned_in=True`
        re-audits first, so it never writes this row.

        Under a `burned_in_text` policy (#1108), the `dicom` format reads
        each instance's record of the last `redact()` pass, and runs no
        OCR. It loads each frame once to check that the record names the
        pixels that the instance holds now. With `check_burned_in=True`, it
        reads with the policy's reader the pixels that it is about to write
        instead (see `check_burned_in` under "DICOM export options" on the
        Session API page). These rules apply to an instance that holds
        pixels:

        - If it was never checked under the policy's threshold and zones,
          or its pixels changed after the read, it is withheld under
          `redact` and `withhold`, and written under `report`.
        - If text was found in it, it is withheld under `withhold`. Under
          `redact` it is withheld until a redaction that carries its boxes
          has landed. Under `report` it is written.

        Each of these writes one `WARNING` row, and the `EXPORT` row counts
        the withheld instances apart. An instance with no pixels is neither
        read nor gated.

        An instance that `redact()` skipped (its redaction ended a fresh
        worker process alone, did not finish within
        `ISOCENTER_TASK_TIMEOUT` twice, or was never run) is withheld while
        a loaded rule's zone covers its series, with one `WARNING` row, and
        the `EXPORT` row counts it apart. Once no rule's zone covers it, it
        is written like any instance no rule covers.

        Either format also writes one `WARNING` audit row, and logs one
        `WARNING` line, when `patient_ids` names an ID that no patient in
        the session holds. The row and the log line count such IDs by
        position and never name them, and the report then grades
        `REVIEW_REQUIRED`. The
        patients that match are exported as asked, and nothing raises.
        Every format does the same for a `subset` value that names
        nothing in the session at any level (`wfdb` since 1.1, #783).

        A format registered through `exporters.register` is a plugin. It
        runs behind every gate above, as `dicom` does, with the options
        `patient_ids`, `subset`, `check_burned_in`, `check_reversibility`
        and `show_progress`, and the options its class names. Its class's
        `write` is called once per instance, in an export worker process,
        with the dataset that the `dicom` format would write, before
        compression, and never with the session. Its `EXPORT` row names
        the class, and the export can grade `PASS` (#783). See
        :mod:`Exporter registry <isocenter.exporters>`.

        Args:
            folder (str): Output directory.
            format (str): Registered format name. "dicom" (default) writes
                cleaned DICOM files. "wfdb" writes PhysioNet WFDB records.
            **options (dict): Passed through to the selected exporter. The
                DICOM format's options are listed under "DICOM export
                options" on the Session API page.

        Returns:
            Any: The selected format's own result object. The DICOM
            exporter, and a plugin, return an
            :class:`ExportSummary <isocenter.io_handlers.ExportSummary>`.
            Its `written` counts the files that reached disk, and its
            `failures` names the instances that did not. Its
            `written_uids` and `failures` are in plan order: the store's
            patient, study, series and instance order (#999). An instance
            whose export ends a fresh worker process alone, after the one
            it was first given died, is in `failures` with its exit code;
            every other instance is written (#668). `written` is
            counted over *de-duplicated* UIDs, because the UID names the
            output file. Two instances that share one UID are two
            successful write operations and one file, because the second
            write overwrote the first. The WFDB exporter returns a
            `List[str]` of paths. An empty list means that nothing was
            attempted, because an export that attempted records and wrote
            none raises instead.

        Raises:
            ValueError: If `format` is not a registered export format.
                Also, on every format that takes `subset`, before anything
                is written, for a `subset` query that does not run, or a `subset` DataFrame with none of
                SOPInstanceUID, SeriesInstanceUID, StudyInstanceUID and
                PatientID. Also, on both formats, from the save that an
                export begins with, if an instance with unsaved changes holds
                a SOP Instance UID that is not a `str`. The message gives the
                count, and nothing is saved or written (#721: this was
                sqlite's `IntegrityError`). The same applies if a patient,
                study or series holds a Patient ID, Study Instance UID or
                Series Instance UID that is not a `str`, with a count per
                level (#949: `None` was sqlite's `IntegrityError`, and for
                any other type the save returned and the store lost the
                rows). The same applies if one of those three keys is a
                `str` that is empty or blank (#994), and if two instances,
                saved or not, hold one SOP Instance UID, with the counts of
                instances and of UIDs (#993): the store keys each row by
                that text, so such rows were saved as one row.
            TypeError: For an option name that the selected exporter does
                not recognise. Then nothing is written. The two formats do
                not accept the same options, so a caller that forwards one
                dict to both must split it. Also, on both formats and before
                anything is written, for a `patient_ids` that is a bare
                `str` (wrap one ID in a list), is bytes-like, is not
                iterable, or holds an element that is not a `str`. Also, on
                every format that takes `subset`, for a `subset` that is
                bytes-like, is not iterable, or holds an element that is not
                a `str`.
            OcrUnavailableError: On `dicom` with `check_burned_in=True`
                under a `burned_in_text` policy, if a reader that the policy
                needs cannot run (#1108): tesseract (the `ocr` extra and the
                binary) under `detector: tesseract` or a narrowed `target`,
                the text detector under `detector: db`
                (`TextDetectorUnavailableError`), or the names model when
                `target` names `names` (`NlpUnavailableError`). Under
                `detector: db` with `target: any`, tesseract is not needed.
                It is a
                `RuntimeError`, raised before the tag scan, the save, any
                row or any file.
            ExportError: From either exporter, if zero of N attempted
                instances are reported written and at least one failed.
                The folder then holds none of them, with one exception
                (#1020). If every planned instance was written under file
                names that the volume resolved to one file, and that file
                could not be read back as any of them, the folder holds
                that one file, and the `ERROR` row keyed `MULTIPLE` says
                so. An empty plan (zero of zero) does not raise, because a
                subset that matched nothing is a fact about the run, and
                the `EXPORT` audit row already carries it. A DICOM export
                whose every instance the pre-export scan withheld does not
                raise either. Nothing was attempted, and its `WARNING` rows
                grade the run.
        """
        # Cleared first, before the exporter is even resolved. These are
        # session-scoped, and assigning them only on success would let an
        # export with an empty plan -- or one whose batch died at the
        # pool -- leave a *previous* export's numbers standing. None
        # makes the report omit the row, and an
        # absent row says "not answered here" -- which is the truth
        # about an export that never completed, where a zero would say
        # "nothing was written" and a stale pair answers for the wrong
        # export.
        #
        # Here and not in `_export_pipeline`: a call that
        # raises before any exporter runs (an unknown format), or inside
        # one (an option it does not take), answers nothing about delivery
        # either, and must not leave the last export's pair answering for
        # it. `_export_dicom` and `_export_pipeline` are private; a caller
        # reaching either directly bypasses this and inherits the pair.
        self._last_export_written = None
        self._last_export_requested = None

        from . import exporters

        exporter = exporters.get_exporter(format)
        # By class identity: `__module__` is whatever a plugin spells and
        # a subclass inherits it, a subclass may override anything, and
        # `register()` refuses the two built-in names (#783, Q9). `is`,
        # never `in (...)`: a tuple's `in` falls back to `==`, and a
        # metaclass whose `__eq__` answers True would pass for a built-in
        # (review of #786). Every other class is a plugin, and runs behind
        # every export gate, handed the dataset the DICOM export would
        # write; 1.0 wrote a "not attested" `WARNING` row here instead,
        # because no gate ran for one (owner ruling Q7, 2026-11-20).
        cls = type(exporter)
        if (cls is exporters.dicom.DicomFormatExporter
                or cls is exporters.wfdb.WfdbExporter):
            return exporter.export(self, folder, **options)
        return self._export_through_plugin(format, cls, folder, options)

    def _export_through_plugin(self, name, cls, folder, options):
        """`export()` for a registered plugin class (#783).

        Splits `options` into the session's and the class's own, refuses
        any other name and any value of the class's that cannot reach a
        worker, then runs `_export_pipeline` with the class on every
        planned instance's context.

        Args:
            name (str): The format name the class is registered under.
            cls (type): The plugin class.
            folder (str): The output folder.
            options (dict): What the caller passed.

        Returns:
            ExportSummary: As the `dicom` format returns it.

        Raises:
            TypeError: For an option name neither the session nor the
                class takes, or a value of the class's own that does not
                pickle. Nothing is saved or written.
        """
        from .exporters import _SESSION_OPTIONS

        own = getattr(cls, "options", frozenset())
        accepted = _SESSION_OPTIONS | own
        # First, before anything is read or saved, as the two built-in
        # doors refuse: a refusal after the save has moved the session for
        # an export that will not happen. `sorted`, so the message is
        # deterministic.
        unknown = sorted(set(options) - accepted)
        if unknown:
            raise TypeError(
                f"export(format={name!r}) got unexpected keyword "
                f"argument(s) {', '.join(repr(n) for n in unknown)}; the "
                f"{name!r} options are "
                f"{', '.join(repr(n) for n in sorted(accepted))}.")
        writer_options = {key: value for key, value in options.items()
                          if key in own}
        # Each value rides every task's context to a worker process; one
        # that does not pickle would fail every instance there.
        for key in sorted(writer_options):
            try:
                pickle.dumps(writer_options[key])
            except Exception as exc:  # pylint: disable=broad-except
                raise TypeError(
                    f"export(format={name!r}): option {key!r} cannot be "
                    f"handed to an export worker process "
                    f"({type(exc).__name__}); pass a value that pickles."
                ) from None
        return self._export_pipeline(
            _PluginFormat(name, cls, folder, writer_options), folder,
            patient_ids=options.get("patient_ids"),
            subset=options.get("subset"),
            check_burned_in=options.get("check_burned_in", False),
            check_reversibility=options.get("check_reversibility", True),
            show_progress=options.get("show_progress", True))

    def _export_dicom(self, folder: str, use_compression=True,
                      check_burned_in=False, check_reversibility=True,
                      patient_ids: List[str] = None, show_progress=True,
                      subset=None, verify_readback=False):
        """
        Export the session as DICOM, one folder per patient, study and series.

        Args:
            folder (str): The output directory path.
            use_compression (bool): If True, compresses output images with
                JPEG 2000 (lossless). A 16-bit image with more than one
                sample is also written this way, and pydicom with only its
                Pillow plugin cannot decode it. The export names each such
                instance at INFO. An image of 32- or 64-bit integer
                samples, which JPEG 2000 here cannot carry exactly, is
                written uncompressed instead, and is also named at INFO
                (#771).
            check_burned_in (bool): If True, scans for PHI before exporting,
                and withholds every instance that still carries an
                identifier at any level of its hierarchy. The scan is an
                `audit()`, run before the export's own save. So it raises
                what `audit()` raises, including a failed background
                `save()` that still fails (#941), and nothing is written to
                the folder. Each withheld instance writes one `WARNING`
                audit row. The row names the instance and the level
                (patient, study, series or instance) that carried the
                identifier, but never the value. So the report grades
                `REVIEW_REQUIRED` and lists these instances in section 4.
                Withheld instances count as requested and not written ("1
                of 2 requested"), and the `EXPORT` row says how many were
                withheld. An export that withheld everything returns a
                summary with nothing written and does not raise, because
                nothing failed. `ExportSummary.withheld` names each
                withheld instance, from every gate (#572).
                An instance outside `subset` is not withheld, because it
                was never asked for. Under a `burned_in_text` policy
                (#1108), the export also reads with the policy's reader
                (OCR by tesseract, or the text detector under
                `detector: db`) every planned instance that holds pixels,
                as it is about to be written,
                after the configured zones. That read, not the record of
                the last `redact()`, decides the instance. An instance with
                text found is withheld under `redact` and `withhold`, and
                written under `report`. An instance with nothing found is
                written. An instance whose read failed is withheld under
                `redact` and `withhold`, and written under `report`. Each of
                these writes one `WARNING` row that names the instance, the
                count and the frames, but never the text. The read changes
                nothing in the session. It redacts no pixel and moves no
                UID. If a reader that the policy needs cannot run, it
                raises `OcrUnavailableError` before the scan, the save and
                any row. Tesseract (the `ocr` extra and the binary) is
                needed under `detector: tesseract` or a narrowed `target`,
                the text detector under `detector: db`
                (`TextDetectorUnavailableError`), and the names model when
                `target` names `names` (`NlpUnavailableError`). Under
                `detector: db` with `target: any`, tesseract is not needed.
            check_reversibility (bool): If True (the default), warn when the
                files that this export wrote still carry the encrypted
                originals that `lock_identities()` embeds, and record the
                disclosure in the audit log. The check runs after the
                write, against what reached disk. Anyone who holds the key
                can recover those identities, and a recipient of the cohort
                cannot see this for themselves. Passing False silences the
                warning and skips the audit row. The export itself is the
                same either way, because this check reports and does not
                withhold.
            patient_ids (Iterable[str], optional): Limit export to
                specific Patient IDs. Only `None`, or the parameter
                omitted, means every patient. An empty list, tuple or set
                is a filter that selected nobody, and nothing is written.
                An iterator is read once before the walk. A bare `str`
                (wrap one ID in a list), a bytes-like value, a
                non-iterable, or an element that is not a `str` is refused
                with `TypeError` before anything is flushed or written. An
                ID that no patient in the session holds selects nothing.
                It is counted but never named, in one `WARNING` log line
                and one `WARNING` audit row, so the report grades
                `REVIEW_REQUIRED`. The patients that do match are exported
                as asked. After `anonymize()`, a patient is selected by its
                replacement ID. The `wfdb` format and `get_cohort_report()`
                read `patient_ids` in the same way.
            show_progress (bool): If True, shows progress bar.
            subset (Union[str, pd.DataFrame, Iterable[str]]): Filter the
                export with one of these:

                - A pandas query string, run against
                  `get_cohort_report(expand_metadata=True)`.
                - A DataFrame. It is read by the first of SOPInstanceUID,
                  SeriesInstanceUID, StudyInstanceUID and PatientID that it
                  carries. One with none of them raises `ValueError`.
                - Any other iterable of UIDs at any level (list, tuple,
                  set, a generator), read as `patient_ids` is.

                Only `None` means no filter, and an empty one selects
                nothing. A bytes-like value, a non-iterable, or an element
                that is not a `str` raises `TypeError` before anything is
                scanned, flushed or written. A value that names nothing in
                the session at any level (as itself, as the UID that this
                store replaced it with, or, for a SOP Instance UID taken
                before `redact()`, as the instance's redacted UID) is
                counted by position and never named, in one
                `WARNING` log line and one `WARNING` audit row, so the
                report grades `REVIEW_REQUIRED`. The rest is exported as
                asked. A query cannot name anything that the session lacks,
                so it is never counted.
            verify_readback (bool): If True, each worker reads again the
                file that it just wrote, before the file is published under
                its real name. The worker compares the file with what it
                meant to write, in this order:

                - Rows, Columns, SamplesPerPixel, NumberOfFrames and
                  BitsAllocated, against the dataset that it serialized.
                - The file's `PhotometricInterpretation`, against the
                  transfer syntax that the file itself carries. The syntax
                  must admit it, and it must be a single value.
                - Every pixel sample, decoded the way `ingest()` decodes it
                  and compared bit for bit with the samples written, after
                  redaction.
                - A DICOM waveform's `WaveformData` bytes.

                The stored samples are compared, not a colour conversion of
                them. A file labelled `YBR_FULL` or `YBR_FULL_422` over
                samples that are not unsigned 8-bit is also decoded with
                pydicom's colour conversion, as `ingest()` decodes it. It
                fails when that decode raises, which it does for 16-bit and
                int8 samples. A value outside the declared BitsStored fails
                an uncompressed file, because every conformant reader masks
                it (-3024 at BitsStored 12 reads as 1072).

                **Passing True can cost a file that the default export
                delivers.** By default, a Photometric Interpretation that
                the written syntax does not admit (`YBR_ICT` or `YBR_RCT`
                on an uncompressed file, `YBR_PARTIAL_422`/`_420` on any
                file that this exporter writes) is written exactly as the
                instance declared it, with a `WARNING` audit row and a
                `REVIEW_REQUIRED` grade. With True, that instance fails, gets an `ERROR`
                row, and no file for it reaches the output folder. The
                reason names the label, the syntax and a remedy. The check
                does not ask whether the samples are really in the colour
                space that the label names. `RGB` over YBR samples passes,
                and so does a file under a transfer syntax that the check
                has no row for.

                It compares values, not value representations: an element
                is not checked for the VR it was written under (#694). A
                long value that the export writes as `UN` or `UC` (issues
                692 and 901) passes, and so does a relabel by pydicom's
                writer; none was found over 71 of pydicom's bundled test
                files that export.

                An unreadable or undecodable file, or any mismatch, fails
                that instance's export. The instance is counted out of
                "Instances Written", gets an `ERROR` audit row, and takes
                the grade to `REVIEW_REQUIRED`. When every instance fails,
                the call raises `ExportError`. This option is off by
                default because it costs a second parse and a full decode
                per instance. That is about twice the time of a default
                (JPEG 2000) export, and little more for an uncompressed
                one. Each worker holds one more decoded array while it
                checks.

        Returns:
            ExportSummary: What reached disk, what did not, and what the
            export withheld (`withheld`, #572). It is empty when nothing
            was planned and nothing was withheld.

        Raises:
            TypeError: If `patient_ids` or `subset` is of a type that the
                selection does not take. It is raised before anything is
                flushed or written.
            ValueError: If `subset` is a DataFrame that carries none of
                SOPInstanceUID, SeriesInstanceUID, StudyInstanceUID and
                PatientID, or a query string that does not run against
                the cohort report. Also if `configuration.burned_in_text`
                is a policy that the loader would refuse in a file (#1108).
                It is raised before the pre-export scan and the save.
            OcrUnavailableError: If `check_burned_in=True` under a
                `burned_in_text` policy, and a reader that the policy needs
                cannot run (#1108): tesseract (the `ocr` extra and the
                binary) under `detector: tesseract` or a narrowed `target`,
                the text detector under `detector: db`
                (`TextDetectorUnavailableError`), or the names model when
                `target` names `names` (`NlpUnavailableError`). Under
                `detector: db` with `target: any`, tesseract is not needed.
                It is a
                `RuntimeError`, raised before the tag scan, the save, any
                row or any file.
            ExportError: If every planned instance failed (nothing written
                and at least one failure). It is raised last, after the
                audit rows and the `EXPORT` row are written. A partial
                export and an empty plan return a summary instead.
        """
        # Python's binding of this signature is the DICOM unknown-option
        # refusal, raised before any line below runs, and the signature is
        # the one place the DICOM option names and defaults are spelled:
        # `tests/test_frozen_surface.py` and
        # `tests/test_documented_api_exists.py` both read it. Every gate the
        # formats share runs in `_export_pipeline` (#783); what is left
        # here is the split between the session's options and the
        # format's own.
        return self._export_pipeline(
            "dicom", folder, patient_ids=patient_ids, subset=subset,
            check_burned_in=check_burned_in,
            check_reversibility=check_reversibility,
            show_progress=show_progress,
            format_options={"use_compression": use_compression,
                            "verify_readback": verify_readback})

    def _export_pipeline(self, fmt, folder, *, patient_ids=None, subset=None,
                         check_burned_in=False, check_reversibility=True,
                         show_progress=True, format_options=None):
        """Run one export: the gates every format shares, around its own work.

        Both built-in formats come here (#783): `_export_dicom` after Python
        has bound its options, and `WfdbExporter.export` after its own
        option check. The format contributes its plan, its write, its
        `EXPORT` row text and its error. Everything else is here, once, in
        this order:

        1. The selections: `patient_ids` (`select_patient_ids`) and
           `subset` (`_resolve_subset`), each refused for its shape.
        2. The `burned_in_text` policy and reader refusals, for a format
           that writes pixels, and the re-audit's scrub refusal.
        3. The tag re-audit, under `check_burned_in`.
        4. The save, then (`dicom`) the memory release.
        5. The format's plan, then (under the policy) the read of what it
           will write.
        6. The rows about the plan: withheld, gated, unmatched IDs and
           subset values, and the stale-policy notice over the instances
           attempted.
        7. The format's write.
        8. The collision report and the recoverable-identity disclosure,
           for a format whose files the plan names; the delivery counters;
           the `EXPORT` row; `ExportError`, last.

        Nothing refuses after the save, and no row is written before it.

        Args:
            fmt (Union[str, _PluginFormat]): `"dicom"` or `"wfdb"`, a key
                of `_EXPORT_FORMATS`, or a plugin's adapter.
            folder (str): The output folder.
            patient_ids (Iterable[str], optional): As `export()` takes it.
            subset (optional): As `export()` takes it.
            check_burned_in (bool): Re-audit, and withhold what still
                carries an identifier.
            check_reversibility (bool): Report a delivered identity token.
            show_progress (bool): Draw progress bars.
            format_options (dict, optional): The format's own options,
                already checked by its door.

        Returns:
            Any: The format's result: an `ExportSummary` for `dicom`, a
            `List[str]` for `wfdb`.
        """
        # A built-in by its key; a plugin's adapter is built per call
        # (`_export_through_plugin`).
        if isinstance(fmt, str):
            fmt = _EXPORT_FORMATS[fmt]
        format_options = dict(format_options or {})
        # One helper for every door that selects patients, so
        # `patient_ids` means the same thing whichever format was named
        # and whichever door was used: only `None` is every
        # patient, an iterator is materialised before the walk can eat
        # it, and a bare `str`, a bytes-like value, a non-iterable or a
        # non-`str` element is refused. `get_cohort_report` calls the same
        # function; a door that reads the argument its own way would
        # disagree with the others.
        #
        # First statement, and before the `save(sync=True)`
        # below on purpose: a refusal that arrives after the flush has
        # already moved the session for an export that will not happen.
        selection = select_patient_ids(patient_ids, self.store.patients)
        target_ids = selection.ids
        if target_ids is None:
            target_ids = frozenset(p.patient_id for p in self.store.patients)

        # The subset, read whole -- shape, query and count -- before the
        # pre-export scan: read after it, a subset refused for its shape
        # would arrive once `check_burned_in=True` had re-recorded every
        # status, and an export that never ran would have moved the
        # session.
        subset_selection = self._resolve_subset(subset)
        allowed_uids = subset_selection.uids

        # A `burned_in_text` policy assigned in code that a file could not
        # hold is refused here, before the scan and the save, as the
        # subset is (#1108). Only for a format that writes pixels: `wfdb`
        # writes none, and never read the policy.
        policy = (config_manager._burned_in_text_policy(
            self.configuration.burned_in_text, "session.configuration")
            if fmt.writes_pixels else None)
        # Under the policy, `check_burned_in=True` also reads the pixels
        # it is about to write (#1108, Q6). Refused here when OCR cannot
        # run, before the tag scan re-records a status and before the
        # save: an export that will not happen must not move the session.
        read_pixels = bool(check_burned_in) and policy is not None
        if read_pixels:
            _require_burned_in_text_reader(policy, "export(check_burned_in=True)")
        if check_burned_in:
            # The re-audit's own refusal, named for this call (#1130).
            pixel_analysis._require_scrub_readers(
                "export(check_burned_in=True)", self.configuration.phi_tags)

        # None means "no safety filter"; an empty set means "the scan ran and
        # found nothing". The two are not the same and the walk treats them
        # differently, so they must not collapse into one falsy value.
        identifying_uids = (self._scan_before_export()
                            if check_burned_in else None)

        fmt.announce(folder)

        # Flush before the walk: a large export loads pixels back in, and
        # holding both the pending edits and the frames being written has
        # been enough to run a redaction session out of memory. A WFDB
        # export saves for the same reason the DICOM one does (#809):
        # `export()` is documented to save the session before it writes,
        # and one that did not left `anonymize()`'s edits only in memory.
        #
        # `sync=True`, and it must stay. A plain `save()` enqueues on the
        # persistence worker and returns, so it would flush *concurrently
        # with* the walk: `release_memory()` frees an instance only once
        # the background save has attached its `_pixel_loader`, so which
        # instances were swept would depend on which thread got there
        # first, and one whose `pixel_array` was assigned directly with
        # no Rows/Columns would reload as an empty image. `audit()` drains on
        # entry and `redact()` before it writes, for the same reason. The price
        # is `save()`'s documented one: a wedged worker wedges the export
        # instead of racing it.
        #
        # Only with a store behind the session: `save()` writes to
        # `store_backend`, and None is a value a caller can set (the WFDB
        # door always allowed it).
        if self.store_backend is not None:
            self.save(sync=True)
        if fmt.releases_memory:
            self._release_memory(show_progress)

        options = _ExportOptions(
            folder, identifying_uids, allowed_uids,
            bool(format_options.get("use_compression", False)),
            bool(format_options.get("verify_readback", False)),
            read_burned_in_text=read_pixels, label=fmt.label)
        run = fmt.plan(self, options, target_ids)
        if read_pixels and run.tasks:
            planned = run.tasks
            run.tasks, read_gated = self._read_before_export(
                run.tasks, policy, folder, show_progress, fmt.label)
            run.gated.extend(read_gated)
            # The contexts it withheld, so the summary can name them at
            # their place in the plan (#572).
            kept = {id(task) for task in run.tasks}
            run.read_held = {id(task) for task in planned
                             if id(task) not in kept}

        # Before the empty-plan branch, so an export that withheld
        # everything still leaves one row per instance it held back,
        # rather than reading as an empty plan under PASS.
        _audit_withheld_instances(self.store_backend, folder, run.withheld,
                                  fmt.label)
        # The instances `redact()` skipped (#668) that a zone covers: one
        # `WARNING` row each, in the same place for the same reason.
        if self.store_backend is not None:
            for uid, why in run.not_redacted:
                detail = (f"{fmt.label} export to {folder} withheld instance "
                          f"{uid}: redact() could not redact it ({why}), and "
                          f"a configured zone covers it. Run redact() again "
                          f"to redact it.")
                # Printable, as the skip row is (#1076, #1021); the key
                # stays the UID as held.
                self.store_backend.log_audit(
                    action_type="WARNING", entity_uid=uid or "UNKNOWN",
                    details=printable(" ".join(detail.split())).replace(
                        "|", "\\|"))
        # The `burned_in_text` gate's rows (#1108), one per instance it
        # withheld or wrote unchecked, in the same place for the same
        # reason. `WARNING`, so each costs the run its PASS.
        for uid, detail, _hold in run.gated:
            if self.store_backend is not None:
                self.store_backend.log_audit(
                    action_type="WARNING", entity_uid=uid or "UNKNOWN",
                    details=" ".join(detail.split()).replace("|", "\\|"))
        held_by_policy = sum(1 for _uid, _detail, hold in run.gated if hold)

        # The ids that selected nobody, counted and never named,
        # and the subset's values that name nothing, the same way.
        # Here and not at the selections above: `_scan_before_export` and
        # the save can still refuse after them (#721, #949), and a row
        # saying an export selected short, for an export that never ran, is
        # a fabrication (before #783 the `wfdb` door wrote it there). Before
        # every empty-plan branch, so an export whose every id was
        # unknown -- which plans nothing -- still says why. `WARNING`, so
        # the report grades `REVIEW_REQUIRED`: a short export under PASS
        # would read as a complete one.
        if selection.unmatched:
            sentence = unmatched_patient_ids_sentence(selection)
            get_logger().warning(sentence)
            if self.store_backend is not None:
                self.store_backend.log_audit(
                    action_type="WARNING", entity_uid=folder,
                    details=f"{fmt.label} export to {folder}: {sentence}")
        if subset_selection.unmatched:
            sentence = unmatched_subset_uids_sentence(subset_selection)
            get_logger().warning(sentence)
            if self.store_backend is not None:
                self.store_backend.log_audit(
                    action_type="WARNING", entity_uid=folder,
                    details=f"{fmt.label} export to {folder}: {sentence}")

        # Over the instances this export will attempt, after the pre-export
        # scan -- which re-records every status under the policy in force,
        # so `check_burned_in=True` never draws it -- and only when there
        # are some. For `wfdb` only the instances that hold a waveform: a
        # CT slice sharing a series with an ECG is written nowhere, so its
        # status is not this export's to report.
        attempted = fmt.attempted(self, run)
        if attempted:
            self._report_statuses_under_another_policy(attempted, folder,
                                                       fmt.label)

        result = fmt.write(self, folder, run, show_progress, format_options,
                           held_by_policy)

        if result.ran and fmt.files_by_plan:
            # Edits `summary`: an instance whose file another instance's
            # write replaced leaves `written_uids` for `failures` (#1020),
            # so everything below counts what the folder holds.
            replaced = self._report_export_collisions(run.tasks, result.value)
            # After the collision report, so it reads what the folder holds.
            self._report_documents_not_written(run.tasks, result.value,
                                               folder, fmt.label)
            # After the batch, not before it. The disclosure is a statement
            # about files a recipient holds, so it has to be made from what
            # was written rather than from what was planned.
            if check_reversibility:
                self._report_recoverable_identities(
                    run.tasks, fmt.delivered(result), replaced)

        # Recorded for `generate_report`, so the report counts what was
        # written, not only the object graph. None leaves the row out.
        counters = fmt.counters(run, result, held_by_policy)
        if counters is not None:
            self._last_export_written, self._last_export_requested = counters

        # The run itself is an audited action, not only its failures: one
        # row per run, whose existence is what `generate_report` keys the
        # export boundary on, durably across a session reopened on this
        # store. Its text is the format's, byte for byte.
        #
        # Guarded, as every row here is: None is a value a caller can set
        # for `store_backend` (the WFDB door always allowed it). `log_audit`
        # with the action word spelled at the call, which the frozen
        # vocabulary pin reads.
        if self.store_backend is not None:
            self.store_backend.log_audit(
                action_type="EXPORT", entity_uid=folder,
                details=fmt.export_row(folder, run, result, held_by_policy))
        fmt.finish(result)

        # Last, after every record -- the collision report, the
        # recoverable-identity disclosure, the delivery counters, the
        # `EXPORT` row -- and in that order for the reason
        # `_apply_redaction_rules` raises `RedactionError` last: a caller
        # who catches this still holds a correct graph, a complete audit
        # trail and a report that grades REVIEW_REQUIRED. Raising earlier
        # would trade all of that for the exception. Not guarded on
        # `store_backend`: the exception is the caller's channel.
        error = fmt.error(folder, run, result)
        if error is not None:
            raise error
        return result.value

    def _report_recoverable_identities(self, tasks, written_uids,
                                       replaced=frozenset()) -> int:
        """Report delivered instances whose file still carries its originals.

        An instance carrying an Encrypted Attributes Sequence (0400,0500) from
        `lock_identities()` is recoverable by any holder of the key. When any
        delivered instance carries one, logs a WARNING and writes one
        `REVERSIBLE_EXPORT` audit row; a token in the layout releases before
        1.0 wrote adds a `WARNING` row. An instance counts as delivered when a
        worker wrote it or its planned file exists on disk, unless
        `_report_export_collisions` found that file to hold another instance.
        For a plugin export, every instance whose dataset `write()` was
        handed is delivered too, whatever `write()` did (#783, Q-A).

        Args:
            tasks (list): The export plan: each task's instance and output
                path.
            written_uids (Iterable[str]): The UID of every instance whose
                content a file holds, as `_report_export_collisions` left it;
                for a plugin, also every instance `write()` was handed.
            replaced (Collection[int]): `id()` of each task whose file was
                replaced by another instance's, as that method returned it.

        Returns:
            int: How many delivered instances carry recoverable identities; 0,
            with no audit row, when none does.
        """
        # Keyed on the data rather than on `self.reversibility_service`: a
        # store can hold tokens embedded by an earlier session that never
        # enabled the service in this one.
        #
        # Delivered means a file is there, not that a worker said so. The union
        # with the files on disk covers a worker that renamed its file and then
        # died before answering, and a re-identifiable file left by an earlier
        # export into the same folder. Both would otherwise be under-claims,
        # which get a re-identifiable file treated as safe; an over-claim costs
        # only a disclosure. Only instances not already known to be written are
        # stat-ed, so a clean export does no filesystem work here.
        #
        # A replaced task is the one exception to "a file is there" (#1020):
        # its planned name exists because the volume resolves it to another
        # instance's file, which was read back and does not hold this one, so
        # its token is not in the folder. A replaced task never shares the
        # survivor's UID (`_report_export_collisions`), so leaving it out
        # of `delivered` leaves it out of `affected` below, unless another
        # delivered instance holds its UID, which is counted as before.
        delivered = set(written_uids)
        delivered |= {task.instance.sop_instance_uid for task in tasks
                      if task.instance.sop_instance_uid not in delivered
                      and id(task) not in replaced
                      and os.path.exists(task.output_path)}
        # A set, like `delivered`: the numerator and the denominator
        # must be counted over the same collection, or a duplicate SOP
        # Instance UID renders "2 of 1 exported instances". One UID is
        # one file, whatever wrote it.
        affected = {
            task.instance.sop_instance_uid
            for task in tasks
            if (task.instance.sop_instance_uid in delivered
                and task.instance.sequences.get(
                    ReversibilityService.TAG_ENCRYPTED_ATTRS_SEQ) is not None
                and task.instance.sequences[
                    ReversibilityService.TAG_ENCRYPTED_ATTRS_SEQ].items)
        }
        if not affected:
            return 0

        detail = (
            f"{len(affected)} of {len(delivered)} exported instances carry "
            f"encrypted original identities (0400,0500). They are "
            f"recoverable with the session key; treat the export as "
            f"re-identifiable by any holder of it.")
        get_logger().warning(detail)

        # The warning goes to a log the recipient of the cohort never
        # reads. The audit entry is what puts the disclosure somewhere it
        # survives the session.
        if getattr(self, "store_backend", None) is not None:
            self.store_backend.log_audit(
                action_type="REVERSIBLE_EXPORT",
                entity_uid=(next(iter(affected)) if len(affected) == 1
                            else "MULTIPLE"),
                details=detail)

        # A token in the layout releases before 1.0 wrote is
        # written as the graph holds it -- the file 0.9.x would have
        # written, which 0.9.x recovers with its key -- and counted above,
        # because it is re-identifiable all the same. 1.x does not read
        # it, so the export says so: a `WARNING` row, which grades the
        # report REVIEW_REQUIRED. Passed through rather than refused or
        # dropped: refusing would leave a 0.9.x
        # store that holds a lock with no export at all, and dropping
        # the item would lose the one way back to the identity silently.
        # A set over `affected`, for `affected`'s reason.
        earlier = {
            task.instance.sop_instance_uid for task in tasks
            if task.instance.sop_instance_uid in affected
            and ReversibilityService.holds_an_earlier_layout_token(task.instance)}
        if earlier:
            sentence = (
                f"{len(earlier)} of {len(delivered)} exported instances carry an "
                "identity token in the layout Isocenter wrote before 1.0, "
                "which 1.x cannot recover; Isocenter 0.9.x recovers it with "
                "its key.")
            get_logger().warning(sentence)
            if getattr(self, "store_backend", None) is not None:
                self.store_backend.log_audit(
                    action_type="WARNING",
                    entity_uid=(next(iter(earlier)) if len(earlier) == 1
                                else "MULTIPLE"),
                    details=sentence)
        return len(affected)

    def _report_export_collisions(self, tasks, summary) -> Set[int]:
        """Audit every file that more than one instance was written to.

        Files are named by SOP Instance UID. Two arms, one `ERROR` audit row
        per file each, which grades the run `REVIEW_REQUIRED`:

        - **One planned path for several instances** (they share a UID):
          grouped by the exact output path. A path every write to failed is
          not reported, since its failures carry their own rows. `summary` is
          left as it is.
        - **Different planned paths the volume resolves to one file** (#1020:
          names differing only in letter case on a case-insensitive volume,
          or in Unicode composition): asked of the volume, after the write,
          over the tasks this run delivered. The file's `(0008,0018)` is read
          back; the instance it names stays in `summary.written_uids` and
          every other member moves to `summary.failures` under the row's
          sentence. When the file cannot be read back as one of them, all of
          them move.

        Args:
            tasks (list): The export plan: each task's instance and output
                path.
            summary (ExportSummary): What the workers reported; edited in
                place by the second arm.

        Returns:
            Set[int]: `id()` of each task whose file is known to hold another
            instance: the second arm's losers where the survivor was
            read and has another UID. Empty when nothing collided.
        """
        # `ERROR`, not `DATA_LOSS`: the end state is a requested instance that
        # is not in the folder, which is what `_report_export_failures` files
        # `ERROR` for. A `DATA_LOSS` row is graded by `loss_scope`, and
        # `STANDARD` leaves the run at PASS, while nothing here can say whether
        # the colliding instances were identical copies or two images wrongly
        # sharing a UID.
        by_path = {}
        for task in tasks:
            by_path.setdefault(task.output_path, []).append(task)

        written = set(summary.written_uids)
        for path, group in by_path.items():
            if len(group) < 2:
                continue
            uid = group[0].instance.sop_instance_uid
            # A DICOM path is named by the UID, so one path is one UID. A
            # plugin names its own paths (#783): one path holding several
            # UIDs is the second arm's case, read back from the file.
            if any(task.instance.sop_instance_uid != uid for task in group):
                continue
            if uid not in written and not os.path.exists(path):
                continue
            # Flattened and pipe-escaped for the same reason as
            # `_report_export_failures`: the detail is rendered straight
            # into a markdown table row. No `path`: it is
            # `<folder>/Subject_<Patient ID>/...`, and the UID already
            # names the file.
            detail = " ".join(
                f"{len(group)} exported instances share SOP Instance UID "
                f"{uid} and were written to one file: each "
                f"successful write overwrote the previous one, and the "
                f"folder holds one file for all {len(group)} of "
                f"them.".split()).replace("|", "\\|")
            get_logger().error("%s: %s", uid, detail)
            if getattr(self, "store_backend", None) is not None:
                # `log_audit`, not `log_audit_batch` -- see the note in
                # `_report_export_losses`.
                self.store_backend.log_audit(
                    action_type="ERROR", entity_uid=uid, details=detail)

        # Different planned paths, one file (#1020). The volume is asked, and
        # no name is folded as text, because no text key is right on every
        # volume: measured on APFS, `SOPa`/`SOPA` are one file where the
        # volume ignores case and two where it does not, while U+212B and
        # U+00C5 are one file on both; `lower()` misses the second pair and
        # NFC + `casefold()` reports the first on a volume that wrote two
        # files. Asked after the write, never before or by an exclusive
        # create: re-exporting into a folder that holds an earlier export is
        # allowed, and each write is a rename that gives its name a file of
        # its own, so two paths of one inode *afterwards* are one directory
        # entry (or one folder reached twice), whatever was linked there
        # before.
        #
        # Over what this run delivered only: a task whose worker reported no
        # write has its own `ERROR` row, and a file found under its name is
        # an earlier export's. An identity of None (the file is gone, or the
        # volume gives no inode) is no evidence of one file.
        by_identity = {}
        for path, group in by_path.items():
            delivered = [task for task in group
                         if task.instance.sop_instance_uid in written]
            if not path or not delivered:
                continue
            identity = _delivered_file_identity(path)
            if identity is not None:
                by_identity.setdefault(identity, []).extend(delivered)

        replaced = set()
        for group in by_identity.values():
            paths = {task.output_path for task in group}
            # Several paths of one file; or, for a plugin, one path that
            # several instances of different UIDs returned (#783).
            if len(paths) < 2 and len(
                    {task.instance.sop_instance_uid for task in group}) < 2:
                continue
            # Which instance the file holds is read from the file: the last
            # rename wins, and which was last varies by run. One read; every
            # path of the group is that file.
            held = _sop_instance_uid_in(group[0].output_path)
            survivor = next((task for task in group
                             if task.instance.sop_instance_uid == held), None)
            uids = sorted(str(task.instance.sop_instance_uid) for task in group)
            count = len(group)
            opening = (
                f"{count} exported instances ({', '.join(uids)}) were written "
                f"under file names this volume resolves to one file: each "
                f"successful write replaced the one before it, and the folder "
                f"holds one file for all {count} of them.")
            if survivor is None:
                # Unreadable, or a UID none of them has. Nothing says whose
                # file it is, so none is reported written, and none is
                # reported replaced either: the disclosure that follows
                # still counts every one of them as possibly in the folder.
                key = "MULTIPLE"
                closing = (f"Which of them that file carries could not be "
                           f"read from it, so none of the {count} is reported "
                           f"as written.")
            else:
                key = survivor.instance.sop_instance_uid
                others = ("other was" if count == 2
                          else f"other {count - 1} were")
                closing = (f"That file carries {key}; the {others} not "
                           f"delivered.")
            # No path, and pipe-escaped, as the arm above. The sentence above
            # is not reused: these instances do not share a UID.
            detail = f"{opening} {closing}".replace("|", "\\|")
            get_logger().error("%s: %s", key, detail)
            for task in group:
                if task is survivor:
                    continue
                # By task, one occurrence each: a loser may share the
                # survivor's UID, which then stays in the list once.
                # `remove` in place keeps `written_uids` in plan order, so
                # it is not sorted again.
                if task.instance.sop_instance_uid in summary.written_uids:
                    summary.written_uids.remove(task.instance.sop_instance_uid)
                _insert_failure_in_plan_order(
                    summary, task, (task.instance.sop_instance_uid, detail))
                # Known to be absent from the folder only when the file was
                # read and names another UID. A loser sharing the
                # survivor's UID may be the one the file holds: which of
                # two instances of one UID was written last is not read.
                if survivor is not None \
                        and task.instance.sop_instance_uid != key:
                    replaced.add(id(task))
            if getattr(self, "store_backend", None) is not None:
                self.store_backend.log_audit(
                    action_type="ERROR", entity_uid=key, details=detail)
        return replaced

    def _scan_before_export(self) -> Set[str]:
        """Scan for PHI and report what it found, before anything is written.

        Returns:
            Set[str]: The UID of every entity carrying an identifier, at any
            level. An instance is withheld when its own UID or any of its
            parents' is here.
        """
        get_logger().info("Performing pre-export safety scan...")
        findings = self.audit()
        if not findings:
            return set()

        _report_phi_findings(findings)
        get_logger().warning(
            "Safe export: identifiers detected. Exporting only the instances "
            "that carry none, and skipping the rest.")
        # `''` is a uid: an empty Patient ID (see `_record_scan_results`).
        return {f.entity_uid for f in findings if f.entity_uid is not None}

    def _resolve_subset(self, subset) -> _SubsetSelection:
        """Turn a subset argument into the UIDs allowed through the walk.

        Accepts a pandas query string, a DataFrame, or any other iterable of
        UIDs at any level, read by `normalize_id_filter` as `patient_ids` is. A
        value is unmatched when it names nothing in the session at any level,
        itself or anything it stands for (`_subset_names`). A query never
        counts as unmatched. Logs and writes nothing; `_export_dicom` reports
        the count once the export is certain to run.

        Args:
            subset (Union[str, pd.DataFrame, Iterable[str]], optional): The
                caller's `subset`.

        Returns:
            _SubsetSelection: `uids` (None when no subset was given, an empty
            set when it matched nothing), how many values were read, and
            the positions of the unmatched ones.

        Raises:
            TypeError: For a bytes-like value, a non-iterable, or an element
                that is not a `str` (a DataFrame column's too), naming the
                position.
            ValueError: If a query string does not run against the cohort
                report, or a DataFrame has none of `_SUBSET_FRAME_COLUMNS`.
        """
        # A non-iterable is refused because, ignored, a mistyped filter would
        # become a full export. A query error is not treated as a query that
        # matched nothing. Unmatched is judged against the whole graph, not
        # this export's `patient_ids`, as `select_patient_ids` counts.
        if subset is None:
            return _SubsetSelection(None, 0, ())

        # pandas is imported only on the paths that need it, to keep it
        # off `import isocenter`'s cost.
        import pandas as pd

        if isinstance(subset, str):
            report = self.get_cohort_report(expand_metadata=True)
            try:
                frame = report.query(subset)
            except Exception as exc:
                raise ValueError(
                    f"subset query {subset!r} could not be run against the "
                    f"cohort report: {exc}") from exc
            subset = _uids_from_frame(frame)
        elif isinstance(subset, pd.DataFrame):
            subset = _uids_from_frame(subset)
        # The one reading of a list of UIDs, the one `patient_ids` has. A
        # str was a query above, so the helper's bare-str refusal is never
        # reached from here.
        values = normalize_id_filter(
            subset, "subset", kind="UID",
            takes="None, a query str, a DataFrame, or an iterable of UIDs")

        held, names_of = self._subset_names()
        allowed, unmatched = set(), []
        for position, value in enumerate(values, start=1):
            names = names_of(value)
            allowed |= names
            if held.isdisjoint(names):
                unmatched.append(position)
        return _SubsetSelection(allowed, len(values), tuple(unmatched))

    def _subset_names(self):
        """What the session holds, and what one subset value names.

        A value names itself; the UID this store replaces it with; and the
        current SOP Instance UID of an instance whose recorded source UID
        (`SOURCE_SOP_UID_ATTR`) it is, or whose source's replacement it is. So
        a subset taken before `anonymize()` or `redact()` still selects. Reads
        the project secret, if any, once.

        Returns:
            tuple: `(held, names_of)`. `held` is every Patient ID, Study,
            Series and SOP Instance UID in the graph; `names_of(value)` is
            the set of UIDs the value may stand for. A value is unknown
            only when none of them is in `held`.
        """
        # A Patient ID's replacement names nothing, so adding it is harmless,
        # and a source Patient ID is counted as unknown, because the pseudonym
        # is keyed, not a UID replacement. Only the first SOP UID move is
        # recorded (`_take_sop_uid`), so a UID taken between a first redaction
        # and a `force=True` second one still names nothing, and is counted.
        # The source map widens what a value names, never `held`: a UID no
        # instance here was ever ingested under stays unknown.
        #
        # Every root the store minted under, not only the one in force
        # (owner ruling R2 on X13a): a subset taken under one root names
        # the same instances after the configuration names another.
        secret = self.store_backend._project_secret_if_present()
        held, sources = set(), []
        for patient in self.store.patients:
            held.add(patient.patient_id)
            for study in patient.studies:
                held.add(study.study_instance_uid)
                for series in study.series:
                    held.add(series.series_instance_uid)
                    for instance in series.instances:
                        current = instance.sop_instance_uid
                        held.add(current)
                        source = instance.attributes.get(SOURCE_SOP_UID_ATTR)
                        if source and source != current:
                            sources.append((source, current))
        if secret:
            from .privacy import _replacement_uids_for  # pylint: disable=import-outside-toplevel
            roots = self._uid_roots(secret, held)
            replacements = lambda uid: _replacement_uids_for(uid, secret, roots)  # noqa: E731
        else:
            replacements = None
        moved = {}
        for source, current in sources:
            # A set per key: a hand-built graph can give two instances one
            # source, and both are named.
            moved.setdefault(source, set()).add(current)
            if replacements is not None:
                for replaced in replacements(source):
                    moved.setdefault(replaced, set()).add(current)

        def names_of(value):
            """The UIDs one subset value may stand for.

            Args:
                value (str): A subset value.

            Returns:
                set: The value, its replacement, and the current SOP
                Instance UID of each instance moved off either.
            """
            names = {value}
            if replacements is not None and value:
                names.update(replacements(value))
            for name in tuple(names):
                names |= moved.get(name, set())
            return names

        return held, names_of

    #: The substring the export notice is pinned by.
    _OTHER_POLICY_NOTICE = ("recorded under a policy other than the one "
                            "in force")

    def _accepted_policy_fingerprints(self, in_force) -> Set[str]:
        """The fingerprints a status may be recorded under and still speak for
        what `export()` writes.

        The one answer for both the other-policy notice, which is silent
        exactly on these, and the de-identification markers, which are written
        exactly on these.

        Args:
            in_force (ScanPolicy): The policy in force, as the caller read it.

        Returns:
            Set[str]: Its fingerprint and that of every policy this session
            audited under.
        """
        # Fingerprints, never bases: a scaffold and the bare floor are one
        # policy under two labels.
        return set(self._scanned_policies) | {in_force.fingerprint}

    @staticmethod
    def _deid_marker_policy(patient, study, instance, accepted) -> Optional[ScanPolicy]:
        """The policy an instance's file may say it was de-identified under.

        Args:
            patient (Patient): The instance's patient.
            study (Study): The instance's study.
            instance (Instance): The instance.
            accepted (Set[str]): From `_accepted_policy_fingerprints`.

        Returns:
            Optional[ScanPolicy]: The instance's recorded policy when the
            patient, the study and the instance each read REMEDIATED or
            CLEARED, all under one fingerprint in `accepted`; otherwise
            None.
        """
        # The condition is a fact the graph already holds, so every way the
        # file can differ from the pass moves a status off it: never audited or
        # edited after the pass reads UNSCANNED; a finding declined, not handed
        # in, or a Series finding left open reads IDENTIFIED; another policy
        # gives a fingerprint outside `accepted`, or three that disagree; a
        # store written before 1.0 has no policy.
        #
        # All three are read, because each is written into the file: the
        # instance alone would miss a patient whose name was set back after the
        # pass. Nested items are not read: the instance's status carries their
        # outcome. A stand-in that is no `TrackedEntity` records no status, so
        # it gets none. A declared burned-in annotation is the writer's to
        # read, from the file itself. The recorded policy is returned, not the
        # one in force, because its base is what the scan ran under.
        policies = []
        for entity in (patient, study, instance):
            if not isinstance(entity, entities.TrackedEntity):
                return None
            # One read of the pair, as the save thread reads it.
            status, policy = entity._phi_status_record()
            if status not in (PhiStatus.REMEDIATED, PhiStatus.CLEARED) \
                    or policy is None:
                return None
            policies.append(policy)
        if len({policy.fingerprint for policy in policies}) != 1 \
                or policies[-1].fingerprint not in accepted:
            return None
        return policies[-1]

    def _deid_markers_planner(self):
        """Build the de-identification marker plan for one export.

        The plan is built once per export, because the policy in force is
        hashed to read it. A rule of any action on a marker tag means that tag
        is not stamped (KEEP over a source `NO` stays `NO`).

        Returns:
            Callable: `plan(patient, study, instance, stamps)`, returning the
            `DeidMarkers` the instance's file carries, or None.
        """
        in_force = self.configuration._scan_policy()
        accepted = self._accepted_policy_fingerprints(in_force)
        ruled = set(self.configuration.phi_tags or {})
        # The options the policy in force applies whole (#1135), as
        # `(code value, scheme, code meaning)`, in code order. Never
        # `113100` (owner ruling Q8 B on X13).
        claimed = ()
        if _DEID_METHOD_CODES not in ruled:
            claimed, _ = config_manager.claimed_profile_options(
                self.configuration.phi_tags, self.configuration.profile_options)
        # The `K` cells of each claimed retain option (D2 A on the review
        # of X13b-1), and Clean Structured Content's `CLEAN` cells, which
        # keep sequences the profile removes or empties (#1139): a file
        # whose record names one does not get the code.
        kept_cells = {name: frozenset(
            tag for tag, rule in annex_e_options.HONOUR[name].items()
            if rule["action"] in annex_e_options.HELD_CELLS)
            for name in claimed if name in annex_e_options.RETAIN_OPTIONS
            or name == annex_e_options.CLEAN_STRUCTURED}
        # The options chosen beside Clean Structured Content, as its rules
        # name them: where two mark one Table E.3.4-1 row differently, the
        # losing option's code is withheld from a file holding such an
        # item (`sr_clean.CELL_PRECEDENCE`), and an option whose cell kept
        # or scrubbed an item takes 113104 with it when its own code is
        # not on the file. Read from whichever of the four sequences still
        # holds the option's rule, whether or not 113104 is claimed: the
        # walk runs on every one that does (review of X13b-2, N4).
        # Local, so no module-level line of this file moves.
        from . import sr_clean  # pylint: disable=import-outside-toplevel
        beside_clean = ()
        for container in sr_clean.CONTAINERS:
            rule = (self.configuration.phi_tags or {}).get(container)
            if (isinstance(rule, dict)
                    and rule.get("action") == annex_e_options.CLEAN):
                beside_clean = tuple(rule.get("with") or ())
                break

        def plan(patient, study, instance, stamps):
            """The de-identification markers one instance's file carries.

            Args:
                patient (Patient): The instance's patient.
                study (Study): The instance's study.
                instance (Instance): The instance.
                stamps (dict): The values the export stamps on the file.

            Returns:
                Optional[DeidMarkers]: The markers, or None when the
                instance's statuses do not qualify.
            """
            policy = self._deid_marker_policy(patient, study, instance, accepted)
            if policy is None:
                return None
            method = None
            if _DEID_METHOD not in ruled:
                method = _deid_method_value(policy, __version__)
            # The codes speak for the policy in force, so they go only on
            # a file remediated under exactly it (#1135): the accepted
            # set also holds every policy this session audited under,
            # which could stamp an option on a file remediated before it
            # was set. Equal fingerprints are equal rules, and the claim
            # was judged on those rules.
            names, decided = [], ()
            if policy.fingerprint == in_force.fingerprint:
                # Per file (owner ruling D2 A on the review of X13b-1): a
                # status recorded under the policy in force says the last
                # pass ran under it, not that no earlier pass took an
                # element a `K` cell keeps. The record says that, and it
                # accumulates across passes and survives a reopen. It
                # holds top-level tags only, so an element taken inside a
                # sequence item by an earlier pass is not seen (#991).
                taken = _tags_this_store_took(instance)
                names = [name for name in claimed
                         if not kept_cells.get(name, frozenset()) & taken]
                lost, decided = (sr_clean.cell_options(instance, beside_clean)
                                 if beside_clean else ((), ()))
                names = [name for name in names if name not in lost]
            temporal = None
            if _TEMPORAL_MODIFIED not in ruled:
                temporal = _longitudinal_temporal_marker(study, instance, stamps)
                if temporal == "MODIFIED" and annex_e_options.FULL_DATES in names:
                    # A date this store shifted is in the file, in the
                    # column or out of it (S2 of the review): the file
                    # says MODIFIED, and so cannot carry 113106.
                    names.remove(annex_e_options.FULL_DATES)
                if annex_e_options.FULL_DATES in names:
                    # PS3.15 E.3.6: with Full Dates, (0028,0303) "shall be
                    # added ... UNMODIFIED" (owner ruling Q2 A on X13b,
                    # reversing Q9 A). Only on a file that carries 113106;
                    # a rule on (0028,0303) withdraws the option (D1 A).
                    temporal = "UNMODIFIED"
            if (annex_e_options.CLEAN_STRUCTURED in names
                    and not set(decided) <= set(names)):
                # Last, on the codes the file carries: an item kept or
                # scrubbed by an option whose code is withheld here is not
                # cleaned by the column 113104 claims (S2).
                names.remove(annex_e_options.CLEAN_STRUCTURED)
            option_codes = tuple((annex_e_options.OPTIONS[name][0],
                                  annex_e_options.CODING_SCHEME,
                                  annex_e_options.OPTIONS[name][1])
                                 for name in names)
            # The third answer is an instruction, never a value (#1011).
            withdraw = temporal == _SOURCE_CLAIM_WITHDRAWN
            return DeidMarkers(identity_removed=_IDENTITY_REMOVED not in ruled,
                               method_value=method,
                               temporal=None if withdraw else temporal,
                               withdraw_unmodified=withdraw,
                               option_codes=option_codes)
        return plan

    def _report_statuses_under_another_policy(self, triples, folder, fmt):
        """Warn when an export writes statuses recorded under another policy.

        Writes one `WARNING` audit row and one log line per call, which grades
        the report `REVIEW_REQUIRED`; nothing is reinterpreted. An instance
        counts once when its patient, study or itself reads a status other than
        UNSCANNED with no policy (written before 1.0, or remediated from
        findings that are not a whole `audit()` report) or with a fingerprint
        outside `_accepted_policy_fingerprints`.

        Args:
            triples (list): `(patient, study, instance)` for every instance the
                export will attempt. Empty says nothing.
            folder (str): The export's folder, the row's `entity_uid`.
            fmt (str): `"DICOM"` or `"WFDB"`, the lead word of the row.
        """
        # A store remediated under one policy and reopened under another reads
        # REMEDIATED and exports what the first policy left; this says so where
        # the harm happens. Nested items are not read, because the instance
        # carries their outcome.
        in_force = self.configuration._scan_policy()
        accepted = self._accepted_policy_fingerprints(in_force)
        others = {}
        legacy = written = 0
        for triple in triples:
            policies = set()
            for entity in triple:
                # A stand-in built in user code (a mock graph) records no
                # status, so it has none to disagree with.
                if not isinstance(entity, entities.TrackedEntity):
                    continue
                # One read of the pair, as the save thread reads it.
                status, policy = entity._phi_status_record()
                if status is PhiStatus.UNSCANNED:
                    continue
                if policy is None or policy.fingerprint not in accepted:
                    policies.add(policy)
            if not policies:
                continue
            written += 1
            if None in policies:
                legacy += 1
            for policy in policies - {None}:
                others.setdefault(policy.fingerprint, set()).add(policy.base)
        if not written:
            return
        named = [f"{' or '.join(sorted(bases))} ({fingerprint[:15]})"
                 for fingerprint, bases in sorted(others.items())]
        if legacy:
            # True of all three routes to None: a store written before
            # 1.0, a findings list with no scan behind
            # it, and a report that scan did run for but that was rebuilt
            # or narrowed, so no longer speaks for it.
            named.append(f"{legacy} with no recorded policy (written "
                         f"before 1.0, or remediated from findings that are "
                         f"not a whole audit() report)")
        detail = (f"{fmt} export to {folder} writes {written} instance(s) "
                  f"whose PHI status was {self._OTHER_POLICY_NOTICE} "
                  f"({in_force.base}, {in_force.fingerprint[:15]}): "
                  f"{'; '.join(named)}. A status says what the scan it came "
                  f"from concluded; export() writes the graph as it holds "
                  f"it. To apply the policy in force, run audit() and then "
                  f"anonymize().")
        detail = " ".join(detail.split()).replace("|", "\\|")
        get_logger().warning(detail)
        if self.store_backend is not None:
            # `log_audit`, one call, and the action word spelled at the
            # call: the frozen-vocabulary pin reads the keyword at the site.
            self.store_backend.log_audit(action_type="WARNING",
                                         entity_uid=folder, details=detail)

    def _read_before_export(self, tasks, policy, folder, show_progress,
                            label="DICOM"):
        """`export(check_burned_in=True)`'s read of what it will write (#1108).

        Reads every planned instance in the policy's scope (#1121; one
        out of it is written with no row) with `redact()`'s
        phase-1 worker, after the zones the export applies (zeroed on a
        copy), and decides each from that read alone, never its record:
        text found is written with a row under `report` and withheld with
        a row otherwise; nothing found is written with no row; a read
        that failed is unchecked, withheld under `redact` and `withhold`
        and written under `report`, with a row.

        Never changes the graph, the store or a UID, and writes no
        record: an export is a check here, not a redaction. Under
        `redact` the found-text row names the remedy: `redact()`, or
        `redact(force=True)` for an instance `redact()` has already read
        under this policy, whose record it would not read again. Under
        `withhold` there is none: the instance is withheld while its text
        is found.

        Args:
            tasks (list): The plan's `ExportContext` objects.
            policy (dict): The normalised policy.
            folder (str): The export's folder, for the row text.
            show_progress (bool): Show the read's progress bar.
            label (str): The format's name in the row text (#783).

        Returns:
            tuple: `(tasks, gated)`: the tasks still to write, and
            `(sop_instance_uid, detail, withheld)` per row.
        """
        # The one scope predicate the pass and the plain gate ask (#1121),
        # over the Modality the context carries: a context never carries
        # its `Series`, which would pickle to every export worker.
        candidates = [task for task in tasks if _in_burned_in_text_scope(
            task.instance, task.source_modality, policy)]
        out_of_scope = sum(1 for task in tasks if _holds_pixels(task.instance)) \
            - len(candidates)
        action = policy["action"]
        if not candidates:
            if out_of_scope:
                # Section 5 still says the read ran and what it left out,
                # so a scope that selected nothing is visible (Q-A2).
                self._burned_in_text_passes.append(BurnedInTextSummary(
                    source=BurnedInTextSummary.EXPORT_READ, action=action,
                    attempted=0, read=0, unread=0, skipped=0, with_text=0,
                    regions=0, acted=0, scope=_scope_named(policy),
                    out_of_scope=out_of_scope,
                    target=(_target_named(policy["target"])
                            if policy["target"] != "any" else ""),
                    detector=policy["detector"]))
            return tasks, []
        hold = action != "report"
        verb = "withheld" if hold else "did not withhold"
        # A withheld instance comes with its way out where there is one.
        # `force=True` because an instance whose read after redaction
        # still found text keeps a current record, which a plain
        # `redact()` does not read again.
        remedy = ("; run redact(), or redact(force=True) if redact() has "
                  "already read it under this policy"
                  if action == "redact" else "")
        tesseract_cmd = (_caller_tesseract_cmd()
                         if _reads_with_tesseract(policy) else None)
        # Threads for a `:memory:` store, asked for per call as `redact()`
        # asks. Unlike `redact()`, nothing refuses when worker recycling
        # outranks that request and the read runs in processes: this
        # worker writes nothing to the store (the review of #1110 measured
        # the read there).
        strategy = _resolve_strategy(
            max_workers=_redaction_worker_count(),
            chunksize=1,
            maxtasksperchild=None,
            disable_gc=False,
            force_threads=self.store_backend.db_path == ":memory:",
            show_progress=show_progress,
            desc="Reading burned-in text",
            total=len(candidates))
        print(f"Reading {len(candidates)} image(s) for burned-in text (OCR)...")
        with _one_tesseract_thread():
            # Isolated and bounded (#668, #673): a read that ends its worker
            # alone, or runs past the bound twice, is that instance's
            # "could not read its pixels in full", and the rest are read.
            reads = list(_read_of(run_parallel(
                _burned_in_text_worker,
                [(task.instance, task.redaction_zones, policy["min_confidence"],
                  tesseract_cmd, None, policy["target"], policy["detector"])
                 for task in candidates],
                strategy=strategy, ordered=True, yield_exceptions=True,
                isolate=True, task_timeout=resolve_task_timeout()),
                [task.instance for task in candidates]))
        dropped = set()
        gated = []
        for task, outcome in zip(candidates, reads):
            uid = task.instance.sop_instance_uid
            if outcome.failure is not None:
                # Fail closed, as `redact()` does: a frame not read is a
                # frame not checked. The reason is not quoted: it is
                # `redact()`'s unread row that carries one.
                detail = (f"{label} export to {folder} {verb} instance {uid}: "
                          f"the pre-export read (check_burned_in=True) could "
                          f"not read its pixels in full, so its burned-in "
                          f"text was not checked.")
            elif outcome.boxes:
                detail = (f"{label} export to {folder} {verb} instance {uid}: "
                          f"the pre-export read (check_burned_in=True) found "
                          f"{len(outcome.boxes)} text region(s) on frame(s) "
                          f"{_frames_named(outcome.boxes)} (action: {action})"
                          f"{remedy}.")
            else:
                continue
            gated.append((uid, detail, hold))
            if hold:
                dropped.add(id(task))
        # Section 5's line for this read (review of #1110), so a clean
        # read leaves a trace in the report as a `redact()` pass does. No
        # `REDACTION` row and no `_actions_performed`: the export redacted
        # nothing.
        found = [o for o in reads if o.failure is None and o.boxes]
        target = policy["target"]
        counts = Counter()
        for outcome in reads:
            counts.update(dict(outcome.counts))
        self._burned_in_text_passes.append(BurnedInTextSummary(
            source=BurnedInTextSummary.EXPORT_READ, action=action,
            attempted=len(candidates),
            read=sum(1 for o in reads if o.failure is None and o.read),
            unread=sum(1 for o in reads if o.failure is not None),
            skipped=0, with_text=len(found),
            regions=sum(len(o.boxes) for o in found), acted=len(gated),
            scope=_scope_named(policy), out_of_scope=out_of_scope,
            target=_target_named(target) if target != "any" else "",
            kinds=_kinds_read(target, counts, policy["detector"]),
            detector=policy["detector"],
            oversized=sum(o.oversized for o in reads if o.failure is None)))
        return [task for task in tasks if id(task) not in dropped], gated

    def _build_export_plan(self, options: '_ExportOptions', target_ids,
                           walk=None):
        """Walk the store and build one ExportContext per instance to write.

        Writes nothing. Applies the patient, subset and burned-in filters in
        one place, so the count is known before the parallel batch starts.

        Args:
            options (_ExportOptions): The export's parsed options.
            target_ids (FrozenSet[str]): The Patient IDs to export.

        Returns:
            tuple: `(contexts, patients_visited, withheld, gated,
            not_redacted)`, where
            `withheld` lists `(sop_instance_uid, level)` for every
            instance the subset selected and the pre-export scan held
            back, and `gated` lists `(sop_instance_uid, detail,
            withheld)` for every instance the `burned_in_text` policy
            has a row for (#1108), and `not_redacted` lists
            `(sop_instance_uid, why)` for every instance `redact()` skipped
            while a configured zone covers its series (#668). An instance
            outside the subset is in none of them.

        Args:
            walk (Optional[list]): When given, the plan appends to it, in
                store order, `("held", sop_instance_uid)` for each instance
                a gate withheld and `("task", context)` for each planned
                one (`_ExportRun.walk`, #572).
        """
        tasks = []
        withheld = []
        gated = []
        not_redacted = []
        patient_count = 0
        # Read once, judged by the loader's rule; `_export_dicom` has
        # already refused one that would not load.
        policy = config_manager._burned_in_text_policy(
            self.configuration.burned_in_text, "session.configuration")

        drop_foreign = self._foreign_icon_gate()
        # Here, in the parent, and never in the graph or the worker:
        # the statuses it rests on are not on a process worker's copy, and
        # a stamp in the graph would be a second answer that goes stale.
        deid_markers = self._deid_markers_planner()

        for patient in self.store.patients:
            if patient.patient_id not in target_ids:
                continue
            patient_count += 1

            for study in patient.studies:
                for series in study.series:
                    # Hybrid naming: shared with every other export format
                    # (see `export_folder_names` in io_handlers.py) so trees
                    # stay co-located.
                    series_path = os.path.join(
                        options.folder,
                        *export_folder_names(patient, study, series))
                    # The one stamping helper both write doors call:
                    # `write_tree` gets exactly these.
                    patient_attrs, study_attrs, series_attrs = \
                        export_stamp_attributes(patient, study, series)
                    # What the worker merges over each instance's own,
                    # in its order, for the temporal marker's walk.
                    stamps = {**patient_attrs, **study_attrs, **series_attrs}
                    zones = self._redaction_zones_for(series)
                    # What a plugin's `ExportItem` carries (#783).
                    folder_names = export_folder_names(patient, study,
                                                       series)
                    carried_id = entities.exported_patient_id(patient)
                    policy_hash = (_burned_in_text_policy_hash(policy, zones)
                                   if policy is not None else None)

                    for instance in series.instances:
                        why = _why_excluded(
                            options, patient, study, series, instance)
                        if why not in (None, OUTSIDE_THE_SUBSET):
                            withheld.append((instance.sop_instance_uid, why))
                            if walk is not None:
                                walk.append(("held",
                                             instance.sop_instance_uid))
                        if why is not None:
                            continue

                        # `redact()` skipped it (#668): its redaction ended
                        # a fresh worker alone, ran past the bound twice, or
                        # never ran. Withheld only while a zone covers its
                        # series (owner ruling Q1 on X4): the export worker
                        # would blank the zones itself, but the instance was
                        # never redacted, and a mark whose rule has gone
                        # would otherwise hold it for good, since no
                        # `redact()` targets it again to clear the mark.
                        # Above dispatch, so a plugin format gets it too.
                        not_done = instance.attributes.get(
                            REDACTION_NOT_DONE_ATTR)
                        if not_done is not None and zones:
                            not_redacted.append(
                                (instance.sop_instance_uid, not_done))
                            if walk is not None:
                                walk.append(("held",
                                             instance.sop_instance_uid))
                            continue

                        # The `burned_in_text` gate (#1108), after the
                        # subset and the scan: an instance not asked for,
                        # or already withheld, gets no second row. Only an
                        # instance in the policy's scope (#1121): one out
                        # of it is written with no row, as one holding no
                        # pixels is. The verdict reads its record and runs
                        # no OCR, and loads the frame only for a record
                        # otherwise current, to check its pixel digest.
                        # Under `check_burned_in=True` a fresh read
                        # decides instead.
                        if (policy is not None
                                and not options.read_burned_in_text
                                and _in_burned_in_text_scope(
                                    instance, series.modality, policy)):
                            verdict = _burned_in_text_verdict(
                                instance, policy, policy_hash, zones,
                                options.folder, options.label)
                            if verdict is not None:
                                hold, detail = verdict
                                gated.append((instance.sop_instance_uid,
                                              detail, hold))
                                if hold:
                                    if walk is not None:
                                        walk.append(
                                            ("held",
                                             instance.sop_instance_uid))
                                    continue

                        # The SOP Instance UID names the file: it is
                        # unique where InstanceNumber is not. Through the
                        # one helper both doors call, never formatted
                        # here: a UID that cannot name a file is refused
                        # there (GHSA-2rc2-r9r5-x7hm). The refused
                        # instance is still planned, with nowhere to go
                        # and its refusal, so it is counted in "of N
                        # planned" and fails with its own `ERROR` row
                        # while the rest are written.
                        output_path, refusal = export_output_path(
                            series_path, instance)
                        tasks.append(ExportContext(
                            instance=instance,
                            output_path=output_path,
                            refusal=refusal,
                            patient_attributes=patient_attrs,
                            study_attributes=study_attrs,
                            series_attributes=series_attrs,
                            compression=('j2k' if options.use_compression
                                         else None),
                            redaction_zones=zones,
                            drop_foreign_icons=drop_foreign,
                            verify_readback=options.verify_readback,
                            deid_markers=deid_markers(patient, study,
                                                      instance, stamps),
                            # The source's, which no rule sets (#869):
                            # for the missing-pixel guard, and for the
                            # `check_burned_in=True` read's scope check
                            # (#1121).
                            source_modality=series.modality,
                            # Its place in the plan, which orders the
                            # summary and the rows (#999).
                            position=len(tasks),
                            folder_names=folder_names,
                            exported_patient_id=carried_id))
                        if walk is not None:
                            walk.append(("task", tasks[-1]))

        return tasks, patient_count, withheld, gated, not_redacted

    def _report_documents_not_written(self, tasks, summary, folder, label):
        """One `WARNING` row per written Encapsulated Document instance
        whose graph holds no Encapsulated Document (0042,0011) (#946).

        The element is Type 1 for those classes (PS3.3 C.24.2). Ingest does
        not hold a document over `BINARY_RETENTION_MAX_BYTES` (a STANDARD
        `DATA_LOSS` row says so then), a rule can remove it, and a source
        can carry none; whichever, the file goes out without it. A
        value-less REPLACE writes its dummy only over an element the graph
        holds, so `basic@2026c` does not cover the first case. A value
        holding nothing (None, `b''` or `''`: an `EMPTY` rule, or a source's
        zero-length element under KEEP) is written as a zero-length element
        and is no document either, so it is said too; `basic@2026c`'s
        two-byte dummy is a value and is not. Read from the
        parent's graph, so `write_tree()`, which applies no gate, writes no
        row.

        Args:
            tasks (list): The plan's contexts, in plan order.
            summary (ExportSummary): What the batch wrote, after the
                collision report.
            folder (str): The export folder, for the row text.
            label (str): The format's name in the row text.
        """
        if self.store_backend is None:
            return
        written = set(summary.written_uids)
        for task in tasks:
            instance = task.instance
            uid = instance.sop_instance_uid
            if uid not in written or not _holds_nothing(
                    instance.attributes.get("0042,0011")):
                continue
            # What the file's (0008,0016) is written from (#998): the
            # element when the instance holds one, else the field. A
            # multi-valued class names no one class and is not read.
            sop_class = instance.attributes.get("0008,0016",
                                                instance.sop_class_uid)
            if not isinstance(sop_class, str) or \
                    sop_class.strip() not in ENCAPSULATED_DOCUMENT_CLASSES:
                continue
            detail = (f"{label} export to {folder} wrote instance {uid} "
                      f"without Encapsulated Document (0042,0011), which is "
                      f"Type 1 for its SOP Class (PS3.3 C.24.2): ingest did "
                      f"not hold the document, a rule removed or emptied it, "
                      f"or the source carried none.")
            # Printable, as every export row here; the key is the UID.
            self.store_backend.log_audit(
                action_type="WARNING", entity_uid=uid or "UNKNOWN",
                details=printable(" ".join(detail.split())).replace(
                    "|", "\\|"))

    def _foreign_icon_gate(self) -> bool:
        """Whether to drop every nested icon that is not its carrier's own.

        One boolean for the whole run, computed before the walk over the whole
        store: True when any instance carries a redaction attestation or a
        zones rule matches a series in the store. Each carrier's own depth-1
        icon is decided per instance in the worker.

        Returns:
            bool: True to drop foreign icons.
        """
        # Store-wide and not per instance, because an icon under Referenced
        # Image Sequence is a thumbnail of a different SOP instance and
        # redaction's `regenerate_uid()` makes following the reference fail
        # open. Over `self.store.patients` rather than the export's
        # `target_ids` or subset: a subset that excludes the redacted instances
        # must not turn the gate off for the ones it keeps. A rule for a
        # scanner nobody has is not counted: counting it would strip every icon
        # from every file.
        every_series = [series for patient in self.store.patients
                        for study in patient.studies
                        for series in study.series]
        return redaction_in_effect(
            instance for series in every_series
            for instance in series.instances) or any(
                self._redaction_zones_for(series) for series in every_series)

    def _redaction_zones_for(self, series) -> list:
        """The configured pixel-redaction zones for a series' scanner.

        Every matching rule's zones, exact, `""` or `"*"`, in rule order, each parsed
        to a 4-tuple with the matcher and parser `redact()` uses. Logs nothing
        for an invalid zone.

        Args:
            series (Series): The series whose equipment the rules are
                matched against.

        Returns:
            list: `(y1, y2, x1, x2)` per zone; empty when no rule matches.
        """
        # Not `Configuration.get_rule`, which is exact and first-match and
        # returns raw zones: through it a `"*"` rule or a second rule on the
        # same serial would export unredacted pixels, and a `{"roi": ...}` zone
        # would fail the export. The series' equipment is handed over as
        # held, None included, so `rule_covers` stays the one answer: a
        # serial-less series reads as `""`, the key the index puts it under,
        # and a `match:` rule reads the equipment (#1108).
        return [roi
                for rule in rules_matching(self.configuration.rules, series.equipment)
                for roi in zone_rois(rule.get("redaction_zones", []))]

    @staticmethod
    def _run_export_batch(tasks, show_progress,
                          store_backend=None) -> ExportSummary:
        """Run the export in worker processes and report the outcome.

        Uses `export_batch`'s own pool rather than `self._executor`, recycling
        each worker every 25 tasks, and always runs in processes;
        `ISOCENTER_FORCE_THREADS` is reported, not obeyed. Export losses and
        failed writes come back from the workers and are audited here, in the
        parent. Logs a WARNING when any instance was not written.

        Args:
            tasks (list): The `ExportContext` per instance.
            show_progress (bool): Whether to draw the progress bar.
            store_backend (SqliteStore, optional): Where the audit rows go.

        Returns:
            ExportSummary: What reached disk and what did not.

        Raises:
            Exception: Whatever `export_batch` raised, after logging it.
        """
        # Processes are a decision: workers are recycled so memory leaked by
        # the imaging C libraries is reclaimed, by replacing one-worker
        # processes (`parallel._SlotPool`, #885; `ProcessPoolExecutor`'s own
        # `max_tasks_per_child` deadlocks `map` at the first replacement on
        # 3.12). Asking for
        # `maxtasksperchild` rules threads out in `_resolve_execution_choice`,
        # so this runs in processes even on a free-threaded build. The cost is
        # pickling each `ExportContext` across a pipe. `store_backend` is
        # passed explicitly because this is a static method and the handle
        # cannot cross into a worker.
        try:
            summary = DicomExporter.export_batch(
                tasks,
                show_progress=show_progress,
                total=len(tasks),
                maxtasksperchild=25,
                disable_gc=True,
                store_backend=store_backend,
                # The one reader of a written file's UID, the one #1020's
                # collision arm reads with, read from this module at this
                # call: a test that replaces it reaches both (#673).
                read_back_uid=_sop_instance_uid_in)
        except Exception as exc:
            get_logger().error("Export Failed! Error: %s", describe_exception(exc))
            raise
        finally:
            gc.collect()

        if summary.failures:
            # A partial failure must be said here, not only counted: the
            # per-file errors are in the audit log, and this is the
            # summary that says to go and read them. Keyed on a failure,
            # not on `written < len(tasks)`: a plugin's `write()` that
            # returns None is neither written nor failed (#783), and
            # "finished with failures" over no failure sends the reader
            # to an audit log with no error in it.
            get_logger().warning(
                "Export finished with failures: %d of %d instances exported. "
                "See the audit log for per-instance errors.",
                summary.written, len(tasks))
            print(f"Export finished with failures: "
                  f"{summary.written}/{len(tasks)} instances exported.")
        else:
            get_logger().info("Export complete.")

        return summary

    def export_dataframe(
            self,
            output_path: str,
            expand_metadata: bool = False,
            patient_ids: Optional[List[str]] = None):
        """
        Write the cohort report to CSV or Parquet, and return it.

        The format is chosen from the extension: ``.parquet`` writes
        Parquet, anything else writes CSV.

        `output_path` is required and has no default (#812). The file can
        hold the source identifiers (it does before `anonymize()`), so the
        caller must name where it lands. Use `get_cohort_report()` for the
        frame alone, with no file.

        It reports the session's in-memory graph and does not `save()`
        first, so pending edits are not committed as a side effect.

        Parquet holds a column of sequences (a multi-valued tag such as
        Image Type) as a list column when its values are uniform. Uniform
        means that every non-null cell is a sequence whose non-null
        elements are all of one scalar family. A column that is neither
        that nor scalars of one family is written as text, each value as
        the CSV writes it. Examples of such a column are a tag
        single-valued in one file and multi-valued in another, or a `str`
        beside an `int`. Missing values stay null in both formats. Other
        columns are written as they are.

        Args:
            output_path (str): The output file path (ends with .csv or
                .parquet). Required. Its directory is created if missing.
            expand_metadata (bool): If True, includes all DICOM attributes as columns.
            patient_ids (Iterable[str], optional): Restrict the export to
                these Patient IDs. They are read by `get_cohort_report()`,
                which this method calls. ``None`` means every patient in the
                session, and an ID that no patient holds is counted in a
                `WARNING` log line.

        Returns:
            pd.DataFrame: The frame as built, before any Parquet
            conversion. It is the same frame for either format.

        Raises:
            ImportError: If pandas (or, for Parquet, a Parquet engine) is
                not installed.
            TypeError: For a `patient_ids` that `get_cohort_report()`
                refuses (a bare `str`, bytes-like, not iterable, or a
                non-`str` element). It is raised before the directory is
                created or any file is written.
            Exception: Whatever the Parquet write raised, after it is
                logged.
        """
        try:
            # Guarded here purely for the message. `get_cohort_report`
            # imports pandas unguarded a moment later, so without this
            # the caller gets a bare ModuleNotFoundError naming neither
            # the extra to install nor the Parquet engine they will need
            # next.
            import pandas  # noqa: F401  pylint: disable=unused-import
        except ImportError as e:
            get_logger().error("export_dataframe requires 'pandas' installed.")
            raise ImportError(
                "Please install pandas to use this feature: "
                "pip install pandas pyarrow") from e

        # Before `makedirs` below: a refused `patient_ids` must
        # leave no directory and no file behind.
        df = self.get_cohort_report(
            expand_metadata=expand_metadata, patient_ids=patient_ids)

        # Create the destination directory. pandas raises a bare
        # "Cannot save file into a non-existent directory" otherwise,
        # which names the wrong problem for a caller passing a nested
        # report path.
        parent = os.path.dirname(os.path.abspath(output_path))
        os.makedirs(parent, exist_ok=True)

        get_logger().info(f"Writing {len(df)} rows to {output_path}...")

        if output_path.endswith(".parquet"):
            try:
                # Requires pandas plus pyarrow or fastparquet. Through
                # `_parquet_safe`: a multi-valued tag is a pydicom
                # `MultiValue`, which pyarrow refuses, and a column can mix
                # types a CSV writes as text (#816). The copy is what is
                # written; the frame returned is the one built.
                _parquet_safe(df).to_parquet(output_path, index=False)
            except ImportError as e:
                get_logger().error(
                    "Parquet engine (pyarrow or fastparquet) missing.")
                raise ImportError(
                    "Please install a Parquet engine to write .parquet: "
                    "pip install pyarrow") from e
            except Exception as e:
                get_logger().error(f"Failed to export parquet: {describe_exception(e)}")
                raise
        else:
            df.to_csv(output_path, index=False)

        print(f"Exported metadata to {output_path}")
        return df

    # =========================================================================
    # INTERNAL HELPERS
    # =========================================================================

    def _rehydrate_findings(self, findings):
        """Point findings at the live objects in `self.store`, in place.

        Args:
            findings (List[PhiFinding]): Findings unpickled from workers.
        """
        patient_map = {p.patient_id: p for p in self.store.patients}
        study_map = {}
        series_map = {}
        instance_map = {}

        for p in self.store.patients:
            for s in p.studies:
                study_map[s.study_instance_uid] = s
                for se in s.series:
                    # A Series is a finding entity: it owns `0020,000e`.
                    series_map[se.series_instance_uid] = se
                    for i in se.instances:
                        instance_map[i.sop_instance_uid] = i

        for f in findings:
            if f.entity_type == "Patient":
                if f.entity_uid in patient_map:
                    f.entity = patient_map[f.entity_uid]
            elif f.entity_type == "Study":
                if f.entity_uid in study_map:
                    f.entity = study_map[f.entity_uid]
            elif f.entity_type == "Series":
                if f.entity_uid in series_map:
                    f.entity = series_map[f.entity_uid]
            elif f.entity_type == "Instance":
                live = instance_map.get(f.entity_uid)
                f.entity = self._live_target(live, f)
                # The removals already logged frame this address: one made
                # later is translated through, one made earlier is not
                # (`_translated_path`). Stamped only when there are any.
                logged = len(getattr(live, "_removed_items", None) or ())
                if logged and f.entity_path and f.remediation_proposal is not None:
                    f.remediation_proposal.metadata[self._REMOVALS_SEEN] = logged

    def _instances_by_uid(self) -> dict:
        """Map each UID to the instances of the graph it may address.

        Each instance is filed under its SOP Instance UID and, when `redact()`
        replaced that UID, under the source UID (`SOURCE_SOP_UID_ATTR`),
        because a report raised before the redaction names it.

        Returns:
            dict: `uid -> [Instance, ...]`; a list, because a hand-built graph
            can give two instances one UID, and an ambiguous address must
            stay visible as one.
        """
        # Only the first redaction's UID is recorded (`regenerate_uid`), so a
        # report taken between a first and a `force=True` second one still
        # names nothing.
        by_uid = {}
        for patient in self.store.patients:
            for study in patient.studies:
                for series in study.series:
                    for inst in series.instances:
                        by_uid.setdefault(inst.sop_instance_uid, []).append(inst)
                        source = inst.attributes.get(SOURCE_SOP_UID_ATTR)
                        if source and source != inst.sop_instance_uid:
                            by_uid.setdefault(source, []).append(inst)
        return by_uid

    def _finding_holders(self, findings, owners) -> dict:
        """The live patient holding each finding's entity.

        Read before the pass can replace an ID. What the service checks a
        Patient ID REPLACE and a SHIFT's seed against, so a value that does not
        belong to the holder is not written.

        Args:
            findings (List[PhiFinding]): The findings of the pass.
            owners (dict): From `_nested_finding_owners`.

        Returns:
            dict: `id(entity) -> (patient_id, jitter_scheme)` for every
            patient, study, series and instance, and for an item no owner
            names.
        """
        # A resolved report can reach a patient other than the one it was
        # raised for (another store, another site's IDs, a legacy store's
        # scheme). A nested item is found through `owners` by the service; an
        # item no owner names is filed here by walking the item trees, and only
        # when such a finding is present.
        holders = {}
        for patient in self.store.patients:
            mine = (patient.patient_id, patient._jitter_scheme)
            holders[id(patient)] = mine
            for study in patient.studies:
                holders[id(study)] = mine
                for series in study.series:
                    holders[id(series)] = mine
                    for inst in series.instances:
                        holders[id(inst)] = mine
        loose = {id(f.entity) for f in findings if f.entity is not None
                 and id(f.entity) not in holders and id(f.entity) not in owners}
        if loose:
            for patient in self.store.patients:
                for study in patient.studies:
                    for series in study.series:
                        for inst in series.instances:
                            for item, _ in iter_item_tree(inst):
                                if id(item) in loose:
                                    holders[id(item)] = holders[id(inst)]
        return holders

    def _live_findings(self, findings, secret, by_uid) -> tuple:
        """Resolve each finding against the live graph, and name those a pass
        already settled.

        For each finding with a proposal and an entity, in order: at its
        address (the object at `entity_uid` and `entity_path` is the entity
        itself), it is handed over unchanged; live but not at its address, it
        is handed over unchanged and a REMOVE on it declines; dead, it is
        replaced by a copy bound to the one object its address names. Where the
        address reaches nothing because a pass removed or emptied the sequence,
        a REMOVE is bound to an empty item and a REPLACE or SHIFT is left out
        and its key returned in `gone`. Where the address names no object or
        two, the copy has no entity and declines. Owners are looked up by
        `_owner_candidates`. The caller's findings are never modified.

        Args:
            findings (list): The findings handed to `anonymize()`.
            secret (bytes): This store's project secret, for the pseudonym and
                UID lookups.
            by_uid (dict): `_instances_by_uid()`.

        Returns:
            tuple: `(findings, gone)`: the resolved findings, and a frozenset
            of the remediation keys of those already settled.
        """
        # `anonymize(findings)` does not rehydrate `finding.entity`, and every
        # remediation arm writes to that object, so a report kept across
        # `close()` and a reopen would otherwise write to objects nothing
        # exports and file a success row for each write. Here rather than in
        # the service, because every reader downstream reads `finding.entity`,
        # and because nothing may be added above the service's line-cited
        # `mark_modified()` calls.
        #
        # An instance's path is walked strictly, by `_removal_address` and
        # never by `resolve_item_path`: `-1` and `True` read as positions
        # there, and a misspelt segment as a removed sequence. Copies, never in
        # place: a finding bound to None in place would stay unresolvable in a
        # later session that could resolve it, and a report passed twice would
        # behave differently the second time.
        #
        # Imports are local so no module-level line of this file moves
        # (`tests/test_packaging_contract.py` cites one by number).
        import dataclasses  # pylint: disable=import-outside-toplevel
        from .remediation import _remediation_key  # pylint: disable=import-outside-toplevel

        by_pid, by_study, by_series, instances, top = {}, {}, {}, [], set()
        for patient in self.store.patients:
            by_pid.setdefault(patient.patient_id, []).append(patient)
            top.add(id(patient))
            for study in patient.studies:
                by_study.setdefault(study.study_instance_uid, []).append(study)
                top.add(id(study))
                for series in study.series:
                    by_series.setdefault(series.series_instance_uid, []).append(series)
                    top.add(id(series))
                    for inst in series.instances:
                        top.add(id(inst))
                        instances.append(inst)
        items = None
        uid_roots = None  # read on the first owner finding (#858, R2)
        resolved, gone = [], set()
        for finding in findings:
            proposal, entity = finding.remediation_proposal, finding.entity
            if proposal is None or entity is None:
                resolved.append(finding)
                continue
            uid = finding.entity_uid
            if finding.entity_type == "Instance":
                candidates = by_uid.get(uid, ())
                if any(resolve_item_path(inst, finding.entity_path) is entity
                       for inst in candidates):
                    resolved.append(finding)
                    continue
            else:
                if uid_roots is None:
                    uid_roots = self._uid_roots(secret, by_study, by_series)
                candidates = self._owner_candidates(finding, by_pid, by_study,
                                                    secret, by_series,
                                                    uid_roots)
            unique = {id(c): c for c in candidates}
            if id(entity) in unique:
                resolved.append(finding)
                continue
            if id(entity) not in top and items is None:
                # Built once, and only when a finding's entity is neither
                # at its address nor a top-level object.
                items = {id(item) for inst in instances
                         for item, _ in iter_item_tree(inst)}
            if id(entity) in top or id(entity) in items:
                resolved.append(finding)
                continue
            if len(unique) != 1:
                resolved.append(dataclasses.replace(finding, entity=None))
                continue
            (target,) = unique.values()
            path = finding.entity_path
            if finding.entity_type == "Instance" and path:
                # A content item's removal (#1139) moves the items after it
                # up by one, so an address recorded before it names a
                # sibling afterwards, and the content there cannot tell two
                # items apart (reviews of X13b-2). The instance logs each
                # removal; the address is translated through the removals
                # made since the scan read it. One that names a removed
                # item, or an item inside one, is settled.
                path = self._translated_path(target, finding)
                if path is None:
                    gone.add(_remediation_key(finding))
                    continue
            if (finding.entity_type == "Instance"
                    and proposal.action_type == "REMOVE_ITEM"):
                item = self._strict_item(target, path)
                if item is None or item is target:
                    gone.add(_remediation_key(finding))
                    continue
                resolved.append(dataclasses.replace(finding, entity=item))
                continue
            if finding.entity_type == "Instance":
                item = self._removal_address(target, path,
                                             proposal.target_attr)
                if (item is not None and proposal.action_type != "REMOVE_TAG"
                        and resolve_item_path(target, path) is not item):
                    gone.add(_remediation_key(finding))
                    continue
                target = item
            resolved.append(dataclasses.replace(finding, entity=target))
        return resolved, frozenset(gone)

    #: The key a finding's proposal carries, set when its instance is
    #: rehydrated after a scan: how many content-item removals the
    #: instance had logged when the scan read the finding's address
    #: (`Instance._removed_items`). Absent means none.
    _REMOVALS_SEEN = "removals_seen"

    @staticmethod
    def _translated_path(instance, finding):
        """`finding`'s address as it stands now, translated through the
        content-item removals `instance` logged after the scan read it.

        Each logged removal names the removed item's path as it stood. An
        address through the same sequence of the same item moves up one
        past it, and an address at it, or inside it, names an item that is
        gone. The log is replayed in order, so each step compares paths of
        one moment.

        Args:
            instance (Instance): The instance the finding's UID resolved to.
            finding (PhiFinding): A finding with an `entity_path`.

        Returns:
            Optional[tuple]: The address as it stands now, as steps, or
            None when it names a removed item. An address of another shape
            is returned as given, for the strict walk to refuse.
        """
        log = getattr(instance, "_removed_items", None) or ()
        seen = (finding.remediation_proposal.metadata or {}).get(
            DicomSession._REMOVALS_SEEN, 0)
        if type(seen) is not int or seen < 0:  # pylint: disable=unidiomatic-typecheck
            seen = 0
        given = finding.entity_path
        if not all(isinstance(step, (tuple, list)) and len(step) == 2
                   for step in given):
            return given
        path = [tuple(step) for step in given]
        for entry in log[seen:]:
            depth = len(entry)
            if len(path) < depth or path[:depth - 1] != list(entry[:depth - 1]):
                continue
            (tag, index), (removed_tag, removed) = path[depth - 1], entry[depth - 1]
            if tag != removed_tag or type(index) is not int:  # pylint: disable=unidiomatic-typecheck
                continue
            if index == removed:
                return None
            if index > removed:
                path[depth - 1] = (tag, index - 1)
        return tuple(path)

    @staticmethod
    def _strict_item(instance, path):
        """The item at `path`, walked as `_removal_address` walks it: a
        position is a non-negative `int`, and a sequence key is looked up
        as written.

        Args:
            instance (Instance): The instance the finding's UID resolved to.
            path (Sequence): The finding's `entity_path`.

        Returns:
            Optional[DicomItem]: The item, or None when the path does not
            resolve.
        """
        item = instance
        for step in path or ():
            if not isinstance(step, (tuple, list)) or len(step) != 2:
                return None
            sequence_tag, index = step
            # `type() is int` because `bool` is an `int`.
            if type(index) is not int or index < 0:  # pylint: disable=unidiomatic-typecheck
                return None
            sequence = item.sequences.get(sequence_tag)
            if sequence is None or index >= len(sequence.items):
                return None
            item = sequence.items[index]
        return item

    @staticmethod
    def _owner_candidates(finding, by_pid, by_study, secret, by_series=None,
                          uid_roots=(None,)) -> list:
        """The live `Patient`, `Study` or `Series` objects a finding's address names.

        A patient under its `entity_uid`, under this store's keyed pseudonym
        for that ID, and under the unkeyed one only for a patient its store
        classed legacy. A study or a series under its UID, or under the UID
        this store replaced it with. Any other type names none.

        Args:
            finding (PhiFinding): The finding whose address is read.
            by_pid (dict): Patient ID to patients.
            by_study (dict): Study Instance UID to studies.
            secret (bytes): This store's project secret, for the pseudonym and
                UID lookups.
            by_series (dict, optional): Series Instance UID to series.
            uid_roots (tuple, optional): The roots to look a replaced UID
                up under (#858): None for `2.25.`, the configuration's
                `uid_root`, and every root the store minted under
                (`Session._uid_roots`).

        Returns:
            list: The candidates; empty for any other entity type.
        """
        # Shared by `_live_findings` and `_removal_targets`, so a removal
        # satisfied because the field at its address is gone, and a finding
        # rebound because its entity is dead, agree about which object that
        # address names.
        #
        # Imports are local so no module-level line of this file moves
        # (`tests/test_packaging_contract.py` cites one by number).
        from .entities import JITTER_SCHEME_UNKEYED  # pylint: disable=import-outside-toplevel
        from .privacy import (  # pylint: disable=import-outside-toplevel
            _replacement_id_for, _replacement_uids_for, _unkeyed_replacement_id_for)

        uid = finding.entity_uid
        if finding.entity_type == "Patient":
            candidates = list(by_pid.get(uid, ()))
            if uid and not _is_replacement_id(uid):
                candidates += by_pid.get(_replacement_id_for(uid, secret), ())
                candidates += [
                    p for p in by_pid.get(_unkeyed_replacement_id_for(uid), ())
                    if p._jitter_scheme == JITTER_SCHEME_UNKEYED]
            return candidates
        # A Study or a Series under its UID, and under the UID this store
        # replaced it with: a pass since the report may have replaced the
        # UID the report names. A Series is a finding entity.
        owners = {"Study": by_study, "Series": by_series or {}}.get(finding.entity_type)
        if owners is None:
            return []
        candidates = list(owners.get(uid, ()))
        if uid and secret:
            for replaced in _replacement_uids_for(uid, secret, uid_roots):
                candidates += owners.get(replaced, ())
        return candidates

    def _status_bearers(self):
        """Every patient, study and instance: what a status column holds.

        Yields:
            TrackedEntity: Each patient, then its studies and their
            instances, in graph order.
        """
        for patient in self.store.patients:
            yield patient
            for study in patient.studies:
                yield study
                for series in study.series:
                    yield from series.instances

    def _working_tally(self, report_tally):
        """This session's working copy of a kept report's tally.

        Made on first use, one copy per audit token (`_ScanTally._audit`), so
        successive passes accumulate progress on one copy: a report narrowed to
        everything but one tag and then to that tag completes as it would in
        the scanning session. Not thread-safe; two threads calling
        `anonymize()` on one session is not supported.

        Args:
            report_tally (_ScanTally): The tally the report carries.

        Returns:
            _ScanTally: The session's copy for that audit.
        """
        # Keyed by the token, not per call, per report or per tally object, so
        # the two halves of a `copy.copy` split and tallies that are equal but
        # distinct objects (deep-copied or pickled) share one copy. Two audits
        # carry two tokens, and their reports never complete one another here.
        tally = self._report_tallies.get(report_tally._audit)
        if tally is None:
            tally = self._report_tallies[report_tally._audit] = report_tally.copy()
        return tally

    def _copy_owners(self) -> dict:
        """The owners the export stamps each instance's copies from.

        Returns:
            dict: `id(Instance) -> (Patient, Study, Series)` for every
            instance, for `RemediationService._use_copy_owners`.
        """
        return {id(inst): (patient, study, series)
                for patient in self.store.patients for study in patient.studies
                for series in study.series for inst in series.instances}

    def _named_by(self, tally) -> frozenset:
        """The patients, studies and instances `tally` raised findings under.

        Read before a pass: an instance by its SOP Instance UID, a study by its
        Study Instance UID, a patient by the Patient ID it holds now. An entity
        the scan never saw is not named.

        Args:
            tally (_ScanTally): The report's tally.

        Returns:
            frozenset: The `id` of each entity named.
        """
        named = set()
        for patient in self.store.patients:
            if tally.raised_under(patient.patient_id):
                named.add(id(patient))
            for study in patient.studies:
                if tally.raised_under(study.study_instance_uid):
                    named.add(id(study))
                for series in study.series:
                    for inst in series.instances:
                        if tally.raised_under(inst.sop_instance_uid):
                            named.add(id(inst))
        return frozenset(named)

    def _adopt_the_reports_policy(self, policy, recorded_at, named):
        """Give the report's policy to a status this pass recorded with none.

        Only for an entity in `named` whose status this pass recorded (its
        status revision moved). This gives a reopened store's statuses the
        policy the scanning session's would carry.

        Args:
            policy (ScanPolicy): The policy the report's scan ran under.
            recorded_at (dict): `id(entity) -> status revision` before the
                pass.
            named (frozenset): From `_named_by`.
        """
        # Remediation records a status under the policy the entity was last
        # scanned under. An entity reopened from the store with no scan behind
        # it (its audit never saved, the report kept across `close()`) has
        # none. The pass settled against the report's tally, so what it
        # recorded is what the scanning session's pass would have. An entity
        # the scan never saw keeps no policy, and a status recorded before the
        # pass is not this pass's.
        for entity in self._status_bearers():
            if id(entity) not in named:
                continue
            if recorded_at.get(id(entity)) == entity._phi_status_revision:
                continue
            status, recorded = entity._phi_status_record()
            if status is not PhiStatus.UNSCANNED and recorded is None:
                entity.record_phi_status(status, policy=policy)

    @staticmethod
    def _keep_stale(stale_at_start, recorded_at):
        """Leave stale an entity that was stale when the pass began (#752).

        For each entity in `stale_at_start` whose status this pass recorded
        (its status revision moved), re-record the status and policy the
        scan left and then mark it modified. It reads UNSCANNED again,
        grade condition 8 counts it, the export withholds the
        de-identification markers, and the store keeps the left-behind
        status in `phi_status_edited` (#767). An entity the pass did not
        record a status on is left exactly as it is.

        Args:
            stale_at_start (list): `(entity, status, policy)` for each
                entity `_edited_since_its_status` before the pass.
            recorded_at (dict): `id(entity) -> status revision` before the
                pass.
        """
        # Re-recorded rather than only marked modified: that would leave
        # REMEDIATED as the status "left behind", a claim about content no
        # scan read. Record, then move the revision, is hydration's shape
        # (`_restore_statuses`). Never-scanned entities (raw status None or
        # UNSCANNED) are not stale, so a pass over hand-built findings
        # still stamps them REMEDIATED.
        for entity, status, policy in stale_at_start:
            if recorded_at.get(id(entity)) == entity._phi_status_revision:
                continue
            entity.record_phi_status(status, policy=policy)
            entity.mark_modified()

    def _nested_finding_owners(self, findings, by_uid) -> dict:
        """The instance holding each finding raised inside a sequence.

        Found by the finding's UID in `by_uid` and confirmed by following its
        `entity_path` from the candidate back to the item the finding carries.
        A finding whose item is under no instance names no owner, and is
        remediated on the item alone.

        Args:
            findings (list): The resolved findings.
            by_uid (dict): `_instances_by_uid()`, the map the findings were
                resolved with.

        Returns:
            dict: `id(item) -> Instance`, for
            `RemediationService._use_instance_owners`.
        """
        # Confirmed by path because a hand-built graph can give two instances
        # one UID, and the UID alone would stamp and dirty the wrong one.
        # `by_uid` carries the UID `redact()` replaced; without it a nested
        # finding from before the redaction would have its item written and its
        # instance neither marked modified nor stamped, and the next save would
        # skip the write.
        nested = [f for f in findings
                  if f.entity_path and f.entity is not None
                  and f.entity_type == "Instance"]
        if not nested:
            return {}
        owners = {}
        for f in nested:
            for inst in by_uid.get(f.entity_uid, ()):
                if resolve_item_path(inst, f.entity_path) is f.entity:
                    owners[id(f.entity)] = inst
                    break
        return owners

    def _removal_targets(self, findings, by_uid, secret) -> dict:
        """Where each `REMOVE_TAG` finding's "already gone" is read.

        The object at the finding's `entity_uid` and `entity_path` in this
        session's graph, never the finding's own entity: an `Instance` finding
        among the instances (an empty item where a nested path breaks at what a
        pass removed, per `_removal_address`), a `Patient` or `Study` finding
        among its own collection (`_owner_candidates`). Where two instances
        share a UID, the one whose path leads to the finding's entity wins;
        otherwise a UID only one instance holds is followed. An owner resolves
        to its own entity where that is a candidate, else to the single
        candidate. A `Series` or any other type, and an address naming none or
        two, maps to None and declines.

        Args:
            findings (list): The findings, already resolved by
                `_live_findings`.
            by_uid (dict): `_instances_by_uid()`.
            secret (bytes): This store's project secret, for the owner lookups.

        Returns:
            dict: `id(finding) -> object or None`, for
            `RemediationService._use_removal_targets`.
        """
        # `anonymize(findings)` does not rehydrate `finding.entity`, so a
        # report kept across a reopen points at the first session's objects,
        # which a first pass may have cleaned while the graph `export()` writes
        # still holds each value. By address, never by identity alone: an
        # entity that is itself live but filed under another instance's UID is
        # misaddressed. Never looked up across collections: among the
        # instances, a Study whose UID a hand-built instance shares would read
        # that instance's absence.
        removes = [f for f in findings
                   if f.remediation_proposal is not None and f.entity is not None
                   and f.remediation_proposal.action_type == "REMOVE_TAG"]
        if not removes:
            return {}
        # A Patient's and a Study's own collections, built only when a
        # removal names one: the walk is the graph's patients and their
        # studies, which an instance-only pass has no reason to pay for.
        by_pid, by_study = {}, {}
        if any(f.entity_type in ("Patient", "Study") for f in removes):
            for patient in self.store.patients:
                by_pid.setdefault(patient.patient_id, []).append(patient)
                for study in patient.studies:
                    by_study.setdefault(study.study_instance_uid, []).append(study)
        targets = {}
        uid_roots = (self._uid_roots(secret, by_study) if by_study
                     else (self._uid_root(), None))
        for f in removes:
            target = None
            if f.entity_type in ("Patient", "Study"):
                unique = {id(c): c for c in
                          self._owner_candidates(f, by_pid, by_study, secret,
                                                 uid_roots=uid_roots)}
                if id(f.entity) in unique:
                    target = f.entity
                elif len(unique) == 1:
                    (target,) = unique.values()
                targets[id(f)] = target
                continue
            candidates = by_uid.get(f.entity_uid, ()) if f.entity_type == "Instance" else ()
            for inst in candidates:
                if resolve_item_path(inst, f.entity_path) is f.entity:
                    target = f.entity
                    break
            else:
                if len(candidates) == 1:
                    target = self._removal_address(
                        candidates[0], f.entity_path,
                        f.remediation_proposal.target_attr)
            targets[id(f)] = target
        return targets

    @staticmethod
    def _removal_address(instance, path, tag):
        """The object a removal's absence is read on.

        Used for a finding whose entity is not the item at its address. `path`
        is walked as deep as it resolves. If it resolves, the item at its end.
        If it breaks at a sequence the deepest live parent does not hold, named
        by a well-formed lower-case `gggg,eeee` key, an empty `DicomItem`: the
        removal's end state holds. If it breaks at an index past the items the
        sequence still holds, an empty `DicomItem` only when no remaining item
        holds `tag` anywhere beneath it, and None otherwise. Anything else,
        including a segment spelt another way or an index that is not a
        non-negative `int`, is None. Never the instance itself for a nested
        path.

        Args:
            instance (Instance): The instance the finding's UID resolved to.
            path (Sequence): The finding's `entity_path`.
            tag (str): The tag being removed, as `gggg,eeee`.

        Returns:
            Optional[DicomItem]: The object to read, or None.
        """
        # The walk exists for the clean reuse: the floor's private sweep
        # removes a private sequence after the tags inside it, and a second
        # pass must read the nested removals inside it as done. A shorter
        # sequence is not "gone": an item that shifted into a lower index still
        # carries the value into the export, and an address names a position,
        # not a value. Judged only within the sequence the address names; a
        # value held elsewhere is that element's own finding. Reading the
        # instance's top-level element under the same tag would call a nested
        # removal done, or decline one, over a different element.
        #
        # Imports are local so no module-level line of this file moves
        # (`tests/test_packaging_contract.py` cites one by number).
        from .entities import DicomItem, _canonical_tag  # pylint: disable=import-outside-toplevel

        item = instance
        for sequence_tag, index in path or ():
            # A position is a non-negative int. `-1` would read the last
            # item and `True` the second, each a different element from
            # the one the address was raised on.
            # `type() is int` because `bool` is an `int`.
            if type(index) is not int or index < 0:  # pylint: disable=unidiomatic-typecheck
                return None
            sequence = item.sequences.get(sequence_tag)
            if sequence is None:
                # Removed only if a sequence could ever have been stored
                # under this key: `0040,A730`, `(0008,1140)` or a keyword
                # misses because the graph never uses that spelling, not
                # because a pass removed anything.
                if (isinstance(sequence_tag, str) and _is_tag_key(sequence_tag)
                        and sequence_tag == _canonical_tag(sequence_tag)):
                    return DicomItem()
                return None
            if index >= len(sequence.items):
                key = _canonical_tag(tag)
                for remaining in sequence.items:
                    for nested, _ in iter_item_tree(remaining):
                        if key in nested.attributes or key in nested.sequences:
                            return None
                return DicomItem()
            item = sequence.items[index]
        return item

    @staticmethod
    def _live_target(instance, finding):
        """The live object a finding should be remediated against.

        A finding raised inside a sequence carries the path down to its item,
        the only way to find a sequence item again in this process. Logs a
        WARNING when it cannot be resolved.

        Args:
            instance (Instance): The live instance the finding's UID names, or
                None.
            finding (PhiFinding): The finding.

        Returns:
            Optional[DicomItem]: The live instance or nested item, or None when
            the address cannot be resolved.
        """
        # None rather than the enclosing instance: remediation skips a finding
        # with no entity, whereas writing a nested tag onto the instance
        # fabricates a top-level element that was never in the file and leaves
        # the real value inside the sequence, an export carrying the PHI plus a
        # decoy. The warnings say what happens to the finding, not what
        # remediation will do, because an OCR finding carries no proposal and
        # `auto_remediate_config()` still acts on it through its metadata.
        if instance is None:
            get_logger().warning(
                f"Finding for {finding.entity_uid} has no matching instance "
                "in the session; its entity will be None.")
            return None

        target = resolve_item_path(instance, finding.entity_path)
        if target is None:
            get_logger().warning(
                f"The sequence item behind {finding.field_name} on "
                f"{finding.entity_uid} is gone (path {finding.entity_path}); "
                "its entity will be None.")
        return target

    def _make_lightweight_copy(self, patient: "Patient") -> "Patient":
        """Clone a patient's graph without its pixel data, for a scan worker.

        Each instance keeps its `file_path`, so a worker can reload pixels.

        Args:
            patient (Patient): The live patient.

        Returns:
            Patient: The clone.
        """
        from .entities import Patient, Study, Series, Instance

        # Clone Patient
        p_new = Patient(
            patient_name=patient.patient_name,
            patient_id=patient.patient_id
        )
        # The patient's jitter scheme travels too. `scan_patient` mints
        # the replacement and stamps every SHIFT_DATE proposal from this
        # clone, so without it every worker sees a legacy patient as
        # keyed and gives its dates a second offset -- on both parallel
        # paths at once.
        p_new._jitter_scheme = patient._jitter_scheme

        for s in patient.studies:
            s_new = Study(
                study_instance_uid=s.study_instance_uid,
                study_date=s.study_date
            )
            if hasattr(s, "date_shifted"):
                s_new.date_shifted = s.date_shifted
            # The study's own date record travels too.
            # `_scan_study` runs inside `scan_patient`, which the worker
            # calls on this clone, so without this line every worker
            # sees a shifted study with no shift record, which counts as
            # shifted whatever its date, and raises nothing for it -- on
            # both parallel paths at once.
            s_new._shifted_study_date = s._shifted_study_date

            p_new.studies.append(s_new)

            for se in s.series:
                se_new = Series(
                    series_instance_uid=se.series_instance_uid,
                    modality=se.modality,
                    series_number=se.series_number
                )
                if se.equipment:
                    se_new.equipment = se.equipment
                s_new.series.append(se_new)

                for i in se.instances:
                    # Clone Instance
                    i_new = Instance(
                        sop_instance_uid=i.sop_instance_uid,
                        instance_number=i.instance_number,
                        sop_class_uid=i.sop_class_uid,
                        file_path=i.file_path
                    )
                    # `source_path` is not carried across deliberately.
                    # `__post_init__` derives it from the `file_path`
                    # above, which is what a scan worker would see
                    # anyway; the clone is read by `scan_worker` and
                    # discarded, and no finding carries provenance back.
                    # If a clone is ever written to the store, this is
                    # the line that has to change first.
                    #
                    # Key: Ensure attributes are copied so workers can scan tags
                    if hasattr(i, 'attributes'):
                        i_new.attributes = i.attributes.copy()
                    # The private tags' recorded VRs travel too. The scan
                    # reads them for a private Person Name's words and a
                    # private text element's length limit under SCRUB;
                    # before #1146 the clone carried none, so neither was
                    # ever read in an audit.
                    i_new.attribute_vrs = dict(i.attribute_vrs)

                    # Sequences travel too: without them the worker gets
                    # a top-level-only instance, and the scan reports
                    # clean on every nested tag -- report text,
                    # annotations, anything below the first level.
                    i_new.sequences = clone_sequences(i, i_new)

                    # `Instance` has no `date_shifted`: the scan reads the
                    # per-value records below instead, and the study's
                    # flag rides `s_new.date_shifted` above.
                    #
                    # The per-value date records and the store's own
                    # provenance travel too. `audit()`
                    # scans this clone unconditionally, threads and
                    # processes alike, so without these two lines every
                    # worker sees an instance with no record against any
                    # of its dates, raises them all, and the arm shifts
                    # each a second time. The nested half is
                    # `clone_sequences`, above.
                    if i._shifted_dates:
                        i_new._shifted_dates = dict(i._shifted_dates)
                    i_new._legacy_shift_provenance = i._legacy_shift_provenance

                    se_new.instances.append(i_new)

        return p_new

