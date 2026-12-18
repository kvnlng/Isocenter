"""The in-memory DICOM object graph.

`Patient`, `Study`, `Series` and `Instance`, the `DicomItem` and
`DicomSequence` nesting beneath an instance, `Equipment`, and the
persistence (`TrackedEntity`) and PHI-status (`PhiStatus`, `ScanPolicy`)
bookkeeping every graph entity carries.
"""
import contextvars
import hashlib
import os
import threading
from datetime import date, datetime
from typing import List, Dict, Any, Optional, Callable, ClassVar
from dataclasses import dataclass, field
from enum import Enum
import numpy as np
import pydicom
from pydicom.pixels import get_decoder
import isocenter.imagecodecs_handler as h
from .logger import describe_exception_without_paths, get_logger
from .pixel_geometry import (
    SIDECAR_DTYPE_NAMES,
    _cs_spelling,
    GeometryEvidence,
    PIXEL_DTYPE_ATTR,
    declared_int,
    planar_configuration_default,
    resolve_photometric_interpretation,
    resolve_pixel_geometry,
)


def _canonical_tag(tag: str) -> str:
    """The one spelling of a `"gggg,eeee"` key: lowercase hex.

    Non-strings pass through untouched.

    Args:
        tag (str): A tag key, or any other value.

    Returns:
        str: `tag` lowercased when it is a string, else `tag` unchanged.
    """
    # Normalises casing and nothing else, so a caller off the string-tag
    # convention still gets the error their own key causes, not an
    # AttributeError from here.
    return tag.lower() if isinstance(tag, str) else tag


#: The numpy dtype kinds that are numbers: bool, signed and unsigned
#: integer, float. Not `M`/`m` (a timestamp, a duration), `c` (complex),
#: `U`/`S` (text, already a `str` or `bytes`), `V` or `O`.
_NUMPY_NUMBER_KINDS = "biuf"

#: The Python types a numpy number may become in the graph. `type(...)
#: in`, so a subclass is never one of them.
_NUMPY_TWIN_TYPES = (bool, int, float)

#: The member types of a list that `_python_value` and the exporter's
#: `_export_value` have nothing to do for: the plain Python ones, and
#: pydicom's `DSfloat` and `IS`, which is what a reopened store hands back
#: for every multi-valued DS and IS and which are never converted. Exact
#: types, never `isinstance`: `Decimal` and a numpy number must not be in
#: it, and a `DSdecimal` is rare enough to take the slow path, which
#: returns it untouched as well. One spelling: `io_handlers` reads this
#: one (#1004).
_PLAIN_TYPES = frozenset({int, float, str, bool, type(None),
                          pydicom.valuerep.DSfloat, pydicom.valuerep.IS})

#: The largest group or element number: a tag is two 16-bit halves.
_TAG_HALF_MAX = 0xFFFF


def _one_tag_of(value):
    """The one tag a 2-tuple names under `AT`, as an `int`, or None.

    A `tuple` of exactly two parts names one tag when both parts are
    integers from 0 to 0xFFFF (numpy ones as their Python twins; a `bool`
    and an `IntEnum` are integers) or both are `str` that pydicom reads as
    one tag (`("0018", "1063")`). Anything else names no one tag: a list,
    another length, a float, `None`, and a pair of full tags such as
    `(BaseTag(0x00181063), BaseTag(0x00181064))`.

    Args:
        value: An attribute value, as the graph holds it.

    Returns:
        Optional[int]: The tag, or None.
    """
    # #1016, owner ruling Q5a (2026-11-22). The exporter (`_one_tag`) and
    # the store (`SqliteStore._serialize_item`) both ask this, so the two
    # cannot disagree: a pair the live export writes as one tag is saved
    # as that tag, and a reopened store writes it the same.
    #
    # - **Exactly `tuple`**, never `isinstance`: a list of two integers
    #   is pydicom's spelling of two group-0000 tags (owner ruling Q4),
    #   and a namedtuple is not this shape.
    # - **The 16-bit bound** is pydicom's own: its `Tag` refuses a pair
    #   whose half is past 0xFFFF (`OverflowError`). Without it a pair of
    #   full tags was taken for one and dropped under a row, where its
    #   list wrote two tags (#1026).
    # - **`isinstance(part, int)`** for the halves, as #1009's delta
    #   ruling said: `(True, 7)` and `(IntEnum, int)` are one tag each.
    if type(value) is not tuple or len(value) != 2:
        return None
    parts = _python_value(value)
    if all(isinstance(part, int) for part in parts):
        if all(0 <= part <= _TAG_HALF_MAX for part in parts):
            return (int(parts[0]) << 16) | int(parts[1])
        return None
    if all(isinstance(part, str) for part in parts):
        try:
            return int(pydicom.tag.Tag(parts))
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def _python_value(value):
    """`value`, with a numpy number replaced by the Python number it equals.

    A numpy bool, integer or float, as a scalar (`np.int64(7)`, what
    indexing an array or `pixel_array.max()` returns) or a 0-d array,
    becomes the Python `bool`, `int` or `float` it equals. A `list` or
    `tuple` that directly holds a numpy value becomes a new container of
    the same type (a `list` stays a `list`, a `tuple` a `tuple`) with
    each such number replaced. Everything else is returned **as the same
    object**: a masked value, a `datetime64`, a `timedelta64`, a complex
    number, `np.str_` and `np.bytes_` among them.

    Args:
        value: Any attribute value.

    Returns:
        The Python twin, a new list or tuple, or `value` itself.
    """
    # #926. `set_attr` calls this so the graph holds one representation,
    # and the scan, a live export and a reopened export read one value;
    # the store calls it again (`IsocenterJSONEncoder.default`,
    # `_vertical_atom_text`) for a value written around the entity.
    #
    # - **The kind decides, never what `.item()` returns** (review of
    #   #947). `.item()` of a nanosecond `datetime64` or `timedelta64` is
    #   an `int`, and of a masked value the data under the mask, so a
    #   gate on the returned type stored 1577934245123456789 for a
    #   timestamp and 0.0 for `np.ma.masked`. Those stay as given and
    #   the save refuses them by the name the caller used.
    # - **The `type(twin) in` test stays as well**: `.item()` of a
    #   `longdouble` may be a `longdouble`.
    # - **`np.str_` and `np.bytes_` are not numbers** and are left alone;
    #   they are a `str` and `bytes` already and save as they always did.
    # - **An array of one or more dimensions is not converted**,
    #   `np.array([7])` included. It could mean numbers or bytes, and the
    #   caller says which (`.tolist()`, `.tobytes()`). Listing it here or
    #   at the store alone would make a reopened export differ from the
    #   live one, which drops it with a row.
    # - **`type(value) in (list, tuple)`, never `isinstance`.** A
    #   `MultiValue` is what pydicom hands ingest for every multi-valued
    #   element and holds no numpy member; scanning it would charge every
    #   such element of every file. One level deep for the same reason:
    #   this runs once per element at ingest.
    # - **A list with no numpy member is returned itself.** `set_attr`
    #   has never copied the value it is given.
    # - **A tuple stays a tuple** (#1173, owner ruling 2026-10-20). Until
    #   then a tuple came back as a list, so `attributes[tag]` did not
    #   equal what was set, and under `AT` the exporter's `_one_tag`,
    #   which reads one tag only from an exact `tuple`, saw a list of two
    #   integers and wrote two group-0000 tags with no row. The store
    #   still holds a list (JSON has no tuple), so under `AT` a reopened
    #   export writes two tags where the live one writes one. #1016: the
    #   store now saves such a pair under a standard `AT` as the one tag
    #   it names (`_one_tag_of`), and leaves the graph's tuple alone.
    # - **The first test is only a fast path** (#1004), and nothing can
    #   show it go: a plain list is returned as itself either way. A
    #   reopened store or a LUT hands a list of 65,536 plain members,
    #   and the scan below cost 4.6 ms on 3.12 and 5.1 ms on 3.14t per
    #   such list, where one C-level pass over its types costs 0.5 and
    #   0.6 ms. `type(value) is list`: a tuple must still be scanned
    #   (#1173), and a `MultiValue` never is.
    if type(value) is list and set(map(type, value)) <= _PLAIN_TYPES:
        return value
    if isinstance(value, np.generic) or (
            isinstance(value, np.ndarray) and value.ndim == 0):
        if (value.dtype.kind not in _NUMPY_NUMBER_KINDS
                or isinstance(value, np.ma.MaskedArray)):
            return value
        twin = value.item()
        return twin if type(twin) in _NUMPY_TWIN_TYPES else value
    if type(value) in (list, tuple) and any(
            isinstance(member, (np.generic, np.ndarray)) for member in value):
        converted = [_python_value(member) for member in value]
        return tuple(converted) if type(value) is tuple else converted
    return value


def normalize_study_date(value):
    """The one spelling of "text that names a day becomes a `date`".

    It reads the extended form `2024-01-15`, which the store writes. It
    also reads the DICOM basic form `20240115`, which a hand-built graph or
    a `DicomBuilder.add_study` call supplies. `Study` applies the same rule
    when `study_date` is assigned.

    Args:
        value (Any): A date string, a `date`, or None.

    Returns:
        Any: The `date` that it names, or None for None. Anything that it
        cannot read comes back exactly as it was given, neither invented
        nor discarded.
    """
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return value


#: Attribute key under which an instance records the SOP Instance UID it
#: was ingested under, before UID replacement or redaction first moved it
#: (`Instance._take_sop_uid`).
#:
#: It is assigned into `attributes` **directly**, never through `set_attr`.
#: `set_attr` runs the key through `_canonical_tag`, which lowercases it,
#: and every reader spells it upper-case. `services.py` writes
#: `_ISOCENTER_REDACTION_HASH` the same way, for the same reason.
SOURCE_SOP_UID_ATTR = "_ISOCENTER_SOURCE_SOP_UID"


@dataclass(slots=True)
class DicomSequence:
    """
    Represents a DICOM Sequence (SQ) containing multiple DicomItems.

    Attributes:
        tag (str): The DICOM tag for this sequence (e.g., "0008,1111").
        items (List[DicomItem]): A list of DicomItem objects contained in this sequence.
    """
    tag: str
    items: List['DicomItem'] = field(default_factory=list)


class PhiStatus(Enum):
    """What the last scan concluded about an entity, and when.

    It answers a different question from `has_unsaved_changes`, which is
    persistence bookkeeping.

    A status is only valid for the revision that it was computed at. After
    an edit to the entity, the status reads UNSCANNED, because a conclusion
    about earlier content says nothing about the current content.

    **One exception: pixel redaction.** Redaction records an instance's
    REMEDIATED, CLEARED or IDENTIFIED again after its own writes, when that
    status was current before them (#896). The comparison leaves out the
    pixels, their descriptors, the new SOP Instance UID and its bookkeeping.
    It accepts the flags that redaction writes (ImageType, BurnedInAnnotation,
    DerivationDescription, the Derivation Code Sequence) only as they were or
    at exactly what redaction writes. Every other attribute and nested item
    must be exactly as before the pass. If anything else changed, the status
    is left UNSCANNED. So the anonymize, redact, export order keeps the
    redacted instances' statuses.

    Attributes:
        UNSCANNED: Never inspected, or inspected before the entity's
            current revision.
        IDENTIFIED: The scan found identifiers here, and nothing has acted
            on them.
        REMEDIATED: Identifiers were found and remediation was applied.
        CLEARED: The tag scan found no identifiers. Burned-in pixel text is
            a separate scan, and CLEARED does not approve the entity for
            release.
    """

    #: Never inspected, or inspected before the entity's current revision.
    UNSCANNED = "unscanned"

    #: The scan found identifiers here, and nothing has acted on them.
    IDENTIFIED = "identified"

    #: Identifiers were found and remediation was applied.
    REMEDIATED = "remediated"

    #: The scan found no identifiers. It means that the configured *tag* scan
    #: found nothing. It does not mean that burned-in pixel text was checked,
    #: which is a separate scan, or that the entity is approved for release.
    CLEARED = "cleared"


@dataclass(frozen=True, slots=True)
class ScanPolicy:
    """The policy a PHI status was recorded under.

    A status says what a scan concluded, and a scan concludes under the
    rules it ran with. The store keeps the policy beside each status, so a
    store scanned under one configuration and exported under another says
    so.

    `fingerprint` decides whether two policies are the same. It is `"v1:"`
    and the sha256 of the policy's canonical form, which covers what a scan
    reads: every rule key but `name`, `remove_private_tags` and the
    configuration version. `base` is what a person reads: `basic@2026c`,
    `floor over basic@2026c`, `none`, or an external profile's path. Two
    policies with one fingerprint and different bases scan identically (for
    example, a scaffold and the bare floor). So compare fingerprints, never
    bases.

    It is frozen, so a slot that holds one is replaced whole. It is compared
    by value, so each audit's fresh object equals the last one's.

    Attributes:
        fingerprint (str): `"v1:"` and a sha256 hex digest. Equal
            fingerprints scan identically.
        base (str): The profile the policy was built on, for a reader.
    """
    fingerprint: str
    base: str


#: `record_phi_status()`'s default: keep the policy the entity's status
#: was last recorded under. A sentinel rather than None, because None is
#: a policy a caller can mean ("no policy is known").
_KEEP = object()


# `eq=False` on this base and on every graph entity below it is
# load-bearing. The trap is that `eq=True` is the dataclass
# DEFAULT, so "a dataclass that defines no `__eq__`" is not what it
# reads as: the decorator generates a field-by-field `__eq__` and sets
# `__hash__ = None`, leaving graph entities unhashable and comparing two
# distinct records as equal whenever their fields happen to match --
# which is the ordinary case here, since fixture builders and
# `_make_lightweight_copy` produce field-equal siblings by design.
#
# It must be spelled on the BASES, not just the leaves. A subclass
# carrying `eq=False` inherits the base's value `__eq__` *and* its
# `__hash__ = None` through the MRO, so it stays unhashable *and* starts
# comparing on the base's fields ONLY -- the leaf's own identifiers drop
# out of the comparison entirely: with `eq=False` on the leaves only,
# `Series("S1", "CT", 1) == Series("S2", "MR", 9)` is True, because
# `TrackedEntity` holds nothing but revision counters. (`Instance`
# happens to escape that particular collapse only because its
# `__post_init__` mirrors the UID into `attributes`, which *is* a base
# field -- an accident, not a defence.) Spelling `eq=False` on the four
# leaves alone is therefore strictly worse than leaving the default.
#
# `Equipment` is deliberately excluded: it is `frozen=True` precisely so
# that value-hashing works, which is how unique equipment sets are built.
@dataclass(slots=True, eq=False)
class TrackedEntity:
    """Tracks whether an entity holds changes the session store does not have.

    This is persistence bookkeeping and nothing else. It says whether the
    object in memory has been written to the session store. It does not
    say whether the object still carries identifiers, which is a separate
    question with its own vocabulary (`phi_status`).

    Read the state through `has_unsaved_changes`, and move it through
    `mark_modified()` and `mark_persisted()`. There is no setter: an entity
    can be told what happened to it, but not told what it is.
    """
    # No "declare this saved" setter: it would let a rolled-back save leave
    # instances claiming they had been written. The revision counter is
    # what makes a concurrent edit survive: a save records the revision it
    # wrote, and an edit made while it was in flight leaves the entity
    # ahead of it, so it stays unsaved.

    # Starts at 1 against 0 persisted: anything built in memory is
    # unwritten until a store says otherwise.
    _revision: int = field(init=False, default=1)
    _persisted_revision: int = field(init=False, default=0)

    # -1 matches no revision, so an entity that has never been scanned
    # reports UNSCANNED without needing a separate "was it scanned" flag.
    _phi_status: 'PhiStatus' = field(init=False, default=None)
    _phi_status_revision: int = field(init=False, default=-1)
    # The policy `_phi_status` was recorded under, valid exactly
    # when the status is: read through `phi_status_policy`, which applies
    # the same revision check. None is "no policy known": never scanned,
    # a nested item (never scanned either), or a row written before 1.0.
    _phi_status_policy: Optional['ScanPolicy'] = field(init=False, default=None)

    @property
    def has_unsaved_changes(self) -> bool:
        """Whether this entity holds changes the store does not have."""
        return self._revision > self._persisted_revision

    def mark_modified(self):
        """Records that this entity changed and needs writing again."""
        self._revision += 1

    def mark_persisted(self, revision: Optional[int] = None):
        """Records that a revision of this entity reached the store.

        Never moves backwards: a revision older than one already recorded
        changes nothing.

        Args:
            revision (int, optional): The revision that was written.
                Defaults to the current one, which is only correct when
                nothing can have changed since the write. A save that
                takes time should capture the revision before it starts
                and pass that here.
        """
        if revision is None:
            revision = self._revision
        # Never move backwards: an out-of-order or retried save must not
        # un-persist a revision that already reached the store.
        self._persisted_revision = max(self._persisted_revision, revision)

    @property
    def phi_status(self) -> 'PhiStatus':
        """What the last scan concluded, if it still applies.

        It reads UNSCANNED once the entity has changed since the scan ran, because no
        status can describe content that the entity no longer holds. A status is
        recorded under a policy, which `phi_status_policy` names. This property reads
        the status as recorded and never consults the policy in force. A nested
        `DicomItem` takes a status from remediation only (`audit()` records none on
        it), and the store keeps that status across a reopen.
        """
        return self._phi_status_record()[0]

    @property
    def phi_status_policy(self) -> Optional['ScanPolicy']:
        """The `ScanPolicy` the current `phi_status` was recorded under.

        It is None when the status is UNSCANNED, when the status was recorded
        by a store written before 1.0, and on a nested item, which is never
        scanned. It is stale exactly when the status is, by the same revision check.
        """
        return self._phi_status_record()[1]

    def _phi_status_record(self):
        """`(phi_status, phi_status_policy)`, read as one pair.

        Returns:
            tuple: `(PhiStatus, Optional[ScanPolicy])`; `(UNSCANNED, None)`
            when the status is stale, unset, or being written.
        """
        # The save thread reads both halves for one row and must never pair
        # a status with another status's policy. `record_phi_status` writes
        # the revision first and `_phi_status_revision` last; this reads
        # `_phi_status_revision` first and `_revision` last, so a read that
        # overlaps a write sees the revisions disagree and reports
        # `(UNSCANNED, None)` rather than a torn pair.
        recorded_at = self._phi_status_revision
        status = self._phi_status
        policy = self._phi_status_policy
        if status is None or recorded_at != self._revision:
            return PhiStatus.UNSCANNED, None
        if status is PhiStatus.UNSCANNED:
            return status, None
        return status, policy

    def record_phi_status(self, status: 'PhiStatus', policy=_KEEP):
        """Records what a scan concluded about this entity's current state.

        Call this *after* any change that the status describes. Remediation
        changes the entity, so a REMEDIATED recorded first would stamp a
        revision that the entity leaves behind at once.

        A new status, or the same status under a different policy (compared
        by value), advances the revision and leaves the entity with unsaved
        changes. A call with the status that the entity already carries, under
        the same policy, changes nothing. So an entity loaded at REMEDIATED and
        remediated again records nothing here. The remediation must then call
        `mark_modified()` itself, so that the next save writes the entity.

        Args:
            status (PhiStatus): What the scan concluded.
            policy (Optional[ScanPolicy]): The policy that the status is
                recorded under. Omit it to keep the policy already recorded,
                even when that status has gone stale. `None` is a value, not
                an omission: it records "no policy". The default is a private
                sentinel because `None` is taken (#815). Five callers pass a
                policy: a scan, hydration, the patient merge, a pass that
                settles its statuses against a report carried from another
                session (which records the report's policy), and a pass that
                puts back the status of an entity that was already stale when
                the pass began (`Session._keep_stale`, #752).
        """
        if policy is _KEEP:
            policy = self._phi_status_policy
        if self.phi_status is status and self._phi_status_policy == policy:
            return
        # Written in this order for `_phi_status_record`: the revision
        # first, the status and policy, then the revision they belong to.
        self._revision += 1
        self._phi_status = status
        self._phi_status_policy = policy
        self._phi_status_revision = self._revision

    def mark_subtree_persisted(self):
        """Marks this entity and everything beneath it as stored.

        Use it for hydration only, where a whole graph comes from the store
        and the claim is true of every node at once. After you commit a
        single row, call `mark_persisted()` instead: it speaks for one entity
        and does not vouch for unsaved siblings.
        """
        self._persisted_revision = self._revision


@dataclass(slots=True, eq=False)
class DicomItem(TrackedEntity):
    """
    Base class for any entity that holds DICOM attributes and sequences.

    This class gives a dictionary-like interface to manage DICOM attributes.
    Persistence state comes from TrackedEntity. Items nested in
    sequences are not stored separately, so the subtree form below reaches
    them.

    Attributes:
        attributes (Dict[str, Any]): A dictionary mapping generic DICOM tags to values.
        sequences (Dict[str, DicomSequence]): A dictionary mapping tags to nested DicomSequences.
        attribute_vrs (Dict[str, str]): The source Value Representation of
            private tags, where one was known.
    """
    # init=False to avoid constructor conflicts during inheritance
    attributes: Dict[str, Any] = field(init=False)
    sequences: Dict[str, DicomSequence] = field(init=False)
    attribute_vrs: Dict[str, str] = field(init=False)

    # What the `SHIFT_DATE` arm wrote, per tag: `{tag: the date string it
    # produced}`. Read through `date_shift_vouches_for` and
    # written through `record_date_shift`; never as a raw dict.
    #
    # **Why it is here and not on `Instance`.** A shifted date and an
    # original are the same bytes, so "has this value already been
    # shifted" is not answerable from the graph -- it has to be recorded
    # when the shift happens, per value. One flag per instance would speak
    # for every date on it and in its sequences at once: it would suppress
    # a valid date under a rule added in a later pass, and could not stop a
    # nested date being re-shifted every pass. The scan's decision point
    # holds the item and the tag, and the arm's write point holds the item,
    # so a record on `DicomItem` answers both depths with one mechanism
    # and needs nothing plumbed.
    #
    # The `_nested_pixel_refs` comment below argues a nested concern
    # belongs on the `Instance`, and **its own stated reason inverts
    # here**: it says "the PHI-scan copies must not carry sidecar
    # references at all", whereas the scan copies *must* carry this
    # record or the scan cannot make its decision. `clone_sequences` and
    # `_make_lightweight_copy` therefore both copy it on purpose.
    #
    # **Keyed on the value, which is what makes it self-invalidating.**
    # The record vouches for a tag only while that tag still holds the
    # string the shift produced, so overwriting the tag stops it being
    # vouched for structurally -- no invalidation pass, no convention to
    # remember. Same species as `phi_status` keyed on
    # `_phi_status_revision`; disagreement is the signal, not a bug.
    #
    # `default=None` and **not** `default_factory=dict`: an empty dict is
    # 64 bytes and a fourth slot is 8, so a dict default would cost 64 B
    # and an allocation on every one of the sequence items that hold no
    # date, which is nearly all of them.
    #
    # Not initialised in `__post_init__`, unlike the three fields above:
    # those are `init=False` with *no* default, so only `__post_init__`
    # can set them, while a defaulted `init=False` field is assigned by
    # the generated `__init__` before `__post_init__` runs: a subclass
    # whose `__post_init__` does not mention such a
    # field still reads `None` from it, so there is nothing here for the
    # inlined copy in `Instance.__post_init__` to fall out of step with.
    _shifted_dates: Optional[Dict[str, str]] = field(
        default=None, init=False, repr=False)

    def __post_init__(self):
        self.attributes = {}
        self.sequences = {}
        self.attribute_vrs = {}

    def record_date_shift(self, tag: str, value) -> None:
        """Records that the `SHIFT_DATE` arm wrote `value` at `tag`.

        There is no way to mark a tag shifted without its value. The tag is
        canonicalised as `set_attr` canonicalises it, so a record made under
        `0008,103E` vouches for `0008,103e`.

        It does not call `mark_modified()`. Call it immediately before the
        `set_attr` that writes the value, because that `set_attr` advances
        the revision for both.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            value (Any): The value the shift is about to write.
        """
        if self._shifted_dates is None:
            self._shifted_dates = {}
        self._shifted_dates[_canonical_tag(tag)] = value

    def date_shift_vouches_for(self, tag: str, value) -> bool:
        """Whether `value` at `tag` is the value a shift on this item
        produced.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            value (Any): The value the tag holds now.

        Returns:
            bool: True only when a shift recorded exactly `value` at `tag`.
            False for a tag with no record, and for a value replaced
            after the shift, so that value is raised again.
        """
        if not self._shifted_dates:
            return False
        return self._shifted_dates.get(_canonical_tag(tag)) == value

    def set_attr(self, tag: str, value: Any):
        """
        Sets a generic attribute by its hex tag (e.g., '0010,0010').

        The tag is lowercased first, so `0008,103E` and `0008,103e` name
        one attribute. Ingested keys are always lowercase, and a key in
        another casing would read as absent rather than raise.

        The value is stored as the object given, except that a numpy bool,
        integer or float becomes the Python number it equals (`np.int64(7)`
        becomes 7). A `list` or `tuple` that directly holds any numpy value,
        `np.str_` included, becomes a new container of the same type (a
        `list` stays a `list`, a `tuple` a `tuple`, #1173) in which each
        numpy number is converted. So a live export writes the numbers that
        a reopened session writes. A subclass of `list` or `tuple` is not
        converted. An array of one or more dimensions is not converted:
        pass a list or bytes.

        Nothing is refused here. The store holds `None`, `str`, `bytes`,
        `bool`, `int`, `float`, pydicom's DS and IS values, and lists of
        those. For any other value, the next `save(sync=True)`, `export()`
        or `compact()` raises a `TypeError` that names the instance, the tag
        and the type.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            value (Any): The value to set.
        """
        self._write_attr(_canonical_tag(tag), _python_value(value))

    def _write_attr(self, tag: str, value: Any):
        """Store `value` under `tag` as given, and mark the edit.

        Args:
            tag (str): The tag, already lowercase.
            value (Any): The value, already what `_python_value` returns.
        """
        # The write half of `set_attr`, for a caller that has converted
        # the value already: `Instance.set_attr` converts once, judges a
        # descriptor edit by the result, and writes it here. Delegating
        # to `set_attr` scanned a list a second time (review of #947).
        self.attributes[tag] = value
        self.mark_modified()

    def record_attr_vr(self, tag: str, vr: str):
        """Remembers the Value Representation a private tag arrived with.

        The data dictionary has no entry for an odd-group tag, so this is
        where the source file's VR is kept. The DICOM export writes the tag
        under that VR, and does not guess one from the value's Python type.

        **Odd group only, and never** `UN`. An even-group tag takes its VR from
        the dictionary. `UN` is the absence of an answer, so it is not
        recorded. An Implicit VR source, whose private elements all arrive
        `UN`, records nothing.

        It records what an existing value already was, so it does not call
        `mark_modified()`. `set_attr` already advanced the revision.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            vr (str): The two-letter VR from the source element.
        """
        self.attribute_vrs[_canonical_tag(tag)] = vr

    def add_sequence(self, tag: str) -> 'DicomSequence':
        """The sequence at `tag`, created empty if it is not there yet.

        A sequence with no items is kept as one. Ingest and hydration call
        this before they add items, so a zero-item `SQ` survives both.

        It calls `mark_modified()` **only when it creates** the sequence. A call
        on a tag that already has one changes nothing that the store must hold.

        Args:
            tag (str): The DICOM tag for the sequence. Case-insensitive.

        Returns:
            DicomSequence: the sequence now at `tag`, existing or new.
        """
        tag = _canonical_tag(tag)
        sequence = self.sequences.get(tag)
        if sequence is None:
            sequence = self.sequences[tag] = DicomSequence(tag=tag)
            self.mark_modified()
        return sequence

    def add_sequence_item(self, tag: str, item: 'DicomItem'):
        """
        Appends a new item to a sequence, creating the sequence if needed.

        Sets the item's `_parent` to this item and marks this item modified.

        Args:
            tag (str): The DICOM tag for the sequence.
            item (DicomItem): The item to append.
        """
        # The creating half is `add_sequence()`'s, so there is one spelling
        # of "a sequence comes into existence". The first item on a new
        # sequence therefore advances `_revision` twice -- harmless, since
        # `has_unsaved_changes` is a comparison, not arithmetic.
        item._parent = self
        self.add_sequence(tag).items.append(item)
        self.mark_modified()

    def clear_sequence_items(self, tag: str) -> bool:
        """Empties the sequence at `tag` to zero items, keeping it present.

        This is what an `EMPTY` rule on a sequence does, because a zero-item
        sequence is how a Type 2 sequence carries no value. It calls
        `mark_modified()` only when items were removed. So a call on an empty
        or absent sequence changes nothing that the store must hold.

        Args:
            tag (str): The DICOM tag for the sequence. Case-insensitive.

        Returns:
            bool: True when items were removed.
        """
        sequence = self.sequences.get(_canonical_tag(tag))
        if sequence is None or not sequence.items:
            return False
        sequence.items.clear()
        self.mark_modified()
        return True

    def _remove_sequence_item(self, tag: str, item: 'DicomItem') -> bool:
        """Removes `item` from the sequence at `tag`, found by identity.

        This is what Clean Structured Content does to a content item its
        table cell removes (#1139). It calls `mark_modified()` only when
        the item was there, and it is the only writer that takes one item
        out: a write to `items` directly bumps no revision, so the next
        save would skip the instance (#173's shape).

        Args:
            tag (str): The DICOM tag for the sequence. Case-insensitive.
            item (DicomItem): The item, compared with `is`, never `==`:
                two items holding the same values are two items.

        Returns:
            bool: True when the item was removed.
        """
        sequence = self.sequences.get(_canonical_tag(tag))
        if sequence is None:
            return False
        for index, held in enumerate(sequence.items):
            if held is item:
                del sequence.items[index]
                self.mark_modified()
                item._parent = None
                return True
        return False

    def mark_subtree_persisted(self):
        """Marks this item and every item nested in its sequences as stored."""
        self._persisted_revision = self._revision
        for seq in self.sequences.values():
            for item in seq.items:
                item.mark_subtree_persisted()

    # The container holding this item in one of its sequences: a
    # `DicomItem` or the `Instance` at the top; None for an instance, and
    # for an item not yet attached. Declared down here, not
    # beside the fields above, so no line above it moves: `reversibility.py`
    # cites a line of `add_sequence` by number.
    #
    # Set by every place an item is attached -- `add_sequence_item` (ingest
    # and hydration), `clone_sequences` and whoever assigns its result, and
    # the direct writers (the lock's token item, the pass's method code, the
    # redaction's derivation code). A new attach site must set it too.
    #
    # **`repr=False, compare=False`, and it must stay so.** The generated
    # `__repr__` would recurse item -> instance -> sequences -> item.
    # **Pickled and deep-copied**, deliberately: a whole instance copied
    # carries its items linked to the copy (the memo sees the cycle), which
    # is what a worker needs. A lone item copied would drag its instance
    # along; nothing copies one.
    _parent: Optional['DicomItem'] = field(
        default=None, init=False, repr=False, compare=False)

    def mark_modified(self):
        """Records that this item changed, and so the instance holding it.

        It advances the revision of this item and of the root instance, never
        the revisions of the items between. Every mutator (`set_attr`,
        `add_sequence`, `add_sequence_item`, `clear_sequence_items`) comes
        through here. A status recorded on an item with `record_phi_status`
        does not come through here, and is not a change to its instance.
        """
        # An item is stored inside its instance's row, and the instance's
        # status says whether a scan read it, so the root must move. The
        # items between keep their revision: their own status is
        # remediation's record of what it wrote in them.
        self._revision += 1
        root = self._parent
        if root is None:
            return
        while root._parent is not None:
            root = root._parent
        root._revision += 1


@dataclass(frozen=True, slots=True)
class Equipment:
    """
    Immutable Equipment definition.
    It is frozen, so it can be hashed, and sets of unique equipment can be
    built from it.

    Attributes:
        manufacturer (str): The manufacturer of the equipment.
        model_name (str): The model name of the equipment.
        device_serial_number (str): The serial number (optional).
    """
    manufacturer: str
    model_name: str
    device_serial_number: str = ""

    @classmethod
    def from_parts(cls, manufacturer, model_name,
                   device_serial_number) -> Optional["Equipment"]:
        """Builds an `Equipment` from a file's or a row's three fields, or nothing.

        A series has equipment if and only if it has a manufacturer, a model
        name or a Device Serial Number. A serial alone is equipment (review
        of #1111, owner ruling of 2026-10-14). Every `serial_number` rule
        matches on the serial. A series that held a serial but no equipment
        was reached by no exact rule, and was reached by `serial_number: ""`
        although it had a serial. A store saved before that ruling held such
        a series with no equipment and wrote `""` for its serial. So that
        series reloads as a series with no serial.

        The arguments are positional, in field order, and all three are
        required. **No normalisation:** `None` stays `None`, so
        `from_parts("ACME", None, None)` equals
        `Equipment("ACME", None, None)`.

        Args:
            manufacturer (Optional[str]): Manufacturer (0008,0070).
            model_name (Optional[str]): Manufacturer's Model Name (0008,1090).
            device_serial_number (Optional[str]): Device Serial Number
                (0018,1000).

        Returns:
            Optional[Equipment]: the equipment, or `None` when none of the
            three is present.
        """
        if not (manufacturer or model_name or device_serial_number):
            return None
        return cls(manufacturer, model_name, device_serial_number)


# --- Core Hierarchy ---

def iter_item_tree(item: 'DicomItem', path: tuple = ()):
    """Yields `(item, path)` for `item` and every item nested below it.

    The walk is depth-first and in declaration order, so two copies of the
    same graph are walked identically. A path matches a sequence item back
    to the same item in another copy of the graph. Nested items carry no
    UID, so position is their only identity.

    Args:
        item (DicomItem): The root of the walk.
        path (tuple): The root's own path, or `()` for a top-level walk.

    Yields:
        tuple: `(DicomItem, path)`, where `path` is a tuple of
        `(sequence_tag, index)` steps from the root, empty for the root
        itself.
    """
    yield item, path
    for tag, sequence in item.sequences.items():
        for index, nested in enumerate(sequence.items):
            yield from iter_item_tree(nested, path + ((tag, index),))


def _live_item_path(item) -> Optional[tuple]:
    """The path of `item` in the instance holding it, as the graph stands,
    walked up through `_parent`.

    Args:
        item (DicomItem): A nested item.

    Returns:
        Optional[tuple]: `(root, ((sequence tag, index), ...))`, or None
        when a parent does not hold the item it is named for.
    """
    steps = []
    while item._parent is not None:  # pylint: disable=protected-access
        parent = item._parent  # pylint: disable=protected-access
        for tag, sequence in parent.sequences.items():
            index = next((n for n, held in enumerate(sequence.items)
                          if held is item), None)
            if index is not None:
                steps.append((tag, index))
                break
        else:
            return None
        item = parent
    return item, tuple(reversed(steps))


def resolve_item_path(root: 'DicomItem', path: tuple) -> Optional['DicomItem']:
    """Follows a path from `iter_item_tree` back to an item, or None.

    The caller must treat None as "this item is gone", never as "use the
    root instead". A nested tag written onto the root fabricates a
    top-level element that was never in the file, and leaves the real value
    in place.

    Args:
        root (DicomItem): The item the path starts from.
        path (tuple): `(sequence_tag, index)` steps. Empty or None means the
            root itself.

    Returns:
        Optional[DicomItem]: The item at `path`, or None when the graph
        changed after the path was recorded (an item removed, or a
        sequence shortened).
    """
    item = root
    for tag, index in path or ():
        sequence = item.sequences.get(tag)
        if sequence is None or index >= len(sequence.items):
            return None
        item = sequence.items[index]
    return item


def clone_sequences(item: 'DicomItem', into: 'DicomItem') -> dict:
    """Deep-copies an item's sequences, for `into` to hold.

    Each copied item carries its attributes and its date-shift record, and
    is linked to its copied container as its parent. A worker's copy shares
    no sequence item with the session. Match items between copies by the
    `iter_item_tree` path, not by identity.

    Args:
        item (DicomItem): The item whose sequences are copied.
        into (DicomItem): The container the copies will sit in. The caller
            assigns the result to `into.sequences`.

    Returns:
        dict: `{tag: DicomSequence}` of the copies.
    """
    clones = {}
    for tag, sequence in item.sequences.items():
        clone = DicomSequence(tag=tag)
        for nested in sequence.items:
            nested_clone = DicomItem()
            nested_clone.attributes = dict(nested.attributes)
            # The per-value date record travels with the item. Without
            # it a worker sees a nested date with no record against it,
            # raises it, and the arm shifts it a second time.
            if nested._shifted_dates:
                nested_clone._shifted_dates = dict(nested._shifted_dates)
            # The private tags' recorded VRs travel too: the scan reads
            # them for a private Person Name and a private text element's
            # length limit (#1146).
            nested_clone.attribute_vrs = dict(nested.attribute_vrs)
            nested_clone.sequences = clone_sequences(nested, nested_clone)
            nested_clone._parent = into
            clone.items.append(nested_clone)
        clones[tag] = clone
    return clones


_ABSENT = object()


# The pixel-state leaf lock. It makes one step of each of these
# atomic against the others: `set_pixel_data()` (the record, the array,
# the unwritten flag, the descriptors and the revision bump),
# `discard_pixel_data()` and `unload_pixel_data()` (the check, the null,
# the restore and the bump), and the four places that publish a resident
# array as the stored frame -- `SqliteStore._swap_pixels_under_gate`,
# both arms of `SqliteStore._persist_pixels`, and the redaction rebind in
# `Session._apply_redaction_outcomes` -- each of which checks what it read
# still stands, rebinds the loader and clears the flag and the record.
# `get_pixel_data()`'s two read arms (the loader and the file) fill the
# array and clear the flag through
# `Instance._publish_loaded_frame`, which takes it after the load,
# holding nothing, and publishes only while the slot is still empty, so a
# set landing during a load keeps its pixels.
#
# Without it a publish could interleave with a mutator. A discard landing
# after `_persist_pixels`' revision guard and before its clears would
# restore the pre-set descriptors over the frame just published; a set
# landing there would have its unwritten flag cleared by a save that wrote
# the previous array, so `unload_pixel_data()` would then drop the only
# copy.
#
# **A leaf, innermost:** pass-lock -> `_sidecar_gate` -> `_pixel_swap_lock`
# -> this. It is never held while taking any other lock -- no frame write,
# no sqlite, and no logging either (a handler takes its own lock), which
# is why `set_pixel_data` and the refusals log after releasing it.
# `tests/test_sidecar_gate_order.py` pins the order, and fails on any
# write of the flag or the record that is neither under this lock nor
# listed there.
#
# **Module-level, not per instance.** `Instance` is a slots dataclass
# whose generated `__getstate__` pickles every field to a worker; a
# `threading.Lock` field would need a hand-written `__getstate__` on a
# frozen-surface class. A module lock is created by each process's
# import, so no pickle carries or inherits it. It is taken for
# microseconds (no array copy happens under it), so serialising those
# steps across instances costs nothing measurable.
PIXEL_STATE_LOCK = threading.Lock()


def _defer(notes, level, message, *args):
    """Queue a log call until `PIXEL_STATE_LOCK` is released."""
    notes.append((level, message, args))


def _holds_a_pixel_element(ds) -> bool:
    """Whether a dataset holds Pixel Data, Float or Double Float Pixel Data.

    The one spelling of "does this file have pixels" at the read door
    (#1093). Presence, never the value: a zero-length Pixel Data is a
    pixel element that will not decode, which is a failure to report and
    not an instance without pixels.

    Args:
        ds (pydicom.Dataset): The source file's dataset, as read.

    Returns:
        bool: True when (7FE0,0010), (7FE0,0008) or (7FE0,0009) is in it.
    """
    return any(tag in ds for tag in (0x7FE00010, 0x7FE00008, 0x7FE00009))


#: The transfer syntaxes whose pixels are on a JPIP server and never in
#: the file: JPIP Referenced and JPIP Referenced Deflate, and their HTJ2K
#: twins. Written here, not read from pydicom, whose names for them
#: differ between releases.
_JPIP_REFERENCED_SYNTAXES = frozenset({
    "1.2.840.10008.1.2.4.94", "1.2.840.10008.1.2.4.95",
    "1.2.840.10008.1.2.4.204", "1.2.840.10008.1.2.4.205"})


#: The names `pixels_elsewhere_words` gives the JPIP Referenced syntaxes.
_JPIP_NAMES = {
    "1.2.840.10008.1.2.4.94": "JPIP Referenced",
    "1.2.840.10008.1.2.4.95": "JPIP Referenced Deflate",
    "1.2.840.10008.1.2.4.204": "JPIP HTJ2K Referenced",
    "1.2.840.10008.1.2.4.205": "JPIP HTJ2K Referenced Deflate"}


def pixels_elsewhere_words(*, has_url: bool, syntax: Optional[str]) -> str:
    """The refusal for an image whose pixels are held elsewhere (#1097).

    One sentence for ingest's refusal and the export's: ingest refuses a
    file with no pixel element that names a Pixel Data Provider URL
    (0028,7FE0) at the top level or is under a JPIP Referenced syntax,
    and the export fails such an instance a 1.0.x ingest admitted.

    **Never the URL.** A JPIP URL's query carries the image's UIDs, and
    the row this becomes is kept; the element and the syntax are named
    by tag and UID only.

    Args:
        has_url (bool): Whether (0028,7FE0) is present at the top level.
        syntax (Optional[str]): The transfer syntax UID, or None.

    Returns:
        str: The sentence.
    """
    facts = []
    if has_url:
        facts.append("names a Pixel Data Provider URL (0028,7FE0)")
    name = _JPIP_NAMES.get(str(syntax)) if syntax is not None else None
    if name is not None:
        facts.append(f"is under {name} ({syntax})")
    return (f"Its pixels are held elsewhere: the file has no pixel element "
            f"and {' and '.join(facts)}, which this library does not fetch, "
            f"so its pixels cannot be read, redacted or exported.")


def _pixels_are_elsewhere(ds) -> bool:
    """Whether a dataset says its pixels exist and are not in the file.

    Two facts, either one enough: it holds Pixel Data Provider URL
    (0028,7FE0) at the top level, or its file meta names a JPIP
    Referenced transfer syntax. The top level only, by owner ruling of
    2026-10-12: PS3.5 8.2 puts the URL in the top-level data set, and
    `_holds_a_pixel_element` asks there too. A URL inside a sequence
    item says nothing of this data set's pixels and is not looked for.

    A file of which either is true has no pixel element and is not an
    instance without pixels: read as one, it would be exported with the URL and
    no pixels as though whole, and `redact()` would pass over an image
    whose zones were never applied (owner ruling of 2026-10-12, review
    of #1096).

    Args:
        ds (pydicom.Dataset): The source file's dataset, as read.

    Returns:
        bool: True for either fact. Presence of the element, never its
        value: an empty URL still says the pixels are elsewhere.
    """
    if 0x00287FE0 in ds:
        return True
    tsyntax = (getattr(ds, "file_meta", None) or {}).get("TransferSyntaxUID")
    return str(tsyntax) in _JPIP_REFERENCED_SYNTAXES


def _decode_from_file(ds):
    """A file's pixels through ingest's own decode, and their colour space.

    Decodes through `io_handlers._decode_pixels`, so it refuses what ingest
    refuses, in the same words, and reads what ingest reads. Where no
    decoder applies (no Transfer Syntax UID, or one no decoder implements)
    it reads `ds.pixel_array`, which refuses in pydicom's own words.

    Args:
        ds (pydicom.Dataset): The source file's dataset.

    Returns:
        tuple: `(array, photometric)`, where `photometric` is the colour
        space the decoder produced, which can differ from the file's
        label (an 8-bit YBR source comes back RGB). The
        `ds.pixel_array` branch puts None beside its array in form
        only: every case that reaches it raises.

    Raises:
        AttributeError: Propagated from `ds.pixel_array` for a file with
            no Transfer Syntax UID, or from `_decode_pixels` for a header
            pydicom's validation refuses for a missing element.
        NotImplementedError: Propagated from `ds.pixel_array`, for a
            syntax no decoder implements.
        RuntimeError: Propagated from `_decode_pixels`: a signed JPEG 2000
            codestream under PixelRepresentation 0, encapsulated fragments
            with no frame boundary, or a decode neither pydicom nor the
            imagecodecs fallback accepts.
        ValueError: Propagated from `_decode_pixels`: a header pydicom's
            validation refuses, a pydicom `ValueError` for a syntax with
            no fallback, or one the fallback could not read either.
    """
    # Do not give this a decode path of its own: `_decode_pixels` is the
    # function ingest, the export readback and an icon decode go through.
    # Imported at call time, because `io_handlers` imports this module.
    # pydicom's refusal words reach the caller through `get_pixel_data()`'s
    # `Lazy load failed for instance <uid>: <Type>: ...`; `_decode_pixels`
    # would raise differently, reading `ds.file_meta.TransferSyntaxUID` as
    # an attribute.
    tsyntax = (getattr(ds, "file_meta", None) or {}).get("TransferSyntaxUID")
    try:
        decoder = get_decoder(tsyntax) if tsyntax else None
    except NotImplementedError:
        decoder = None
    if decoder is None:
        return ds.pixel_array, None
    from .io_handlers import _decode_pixels  # pylint: disable=import-outside-toplevel
    return _decode_pixels(ds)


def _missing_decoder_words(error, ds) -> Optional[str]:
    """What is missing from this installation, when that is why a decode failed.

    Decided from state, never from the failure's message (#623). Two
    cases, and nothing else:

    1. The imagecodecs fallback was asked and imagecodecs did not
       import, or imported and the codec module the syntax needs did not
       load (#1092): an `imagecodecs_handler.ImagecodecsUnavailable` in
       the failure's cause chain. The advice names the module where the
       refusal does (`codec_module`).
    2. The failure is a `RuntimeError`, the file's transfer syntax is not
       one the fallback reads, and pydicom's decoder for it reports no
       usable plugin.

    Args:
        error (BaseException): The failure `_decode_from_file` raised.
        ds: The dataset that was being decoded, or None.

    Returns:
        Optional[str]: One or two sentences naming what is missing and
        the remedy, or None when nothing is known to be missing -- a
        refusal on what the file holds, a `TypeError`, a transfer syntax
        no decoder implements.
    """
    # The cause chain is walked in this process, between the raise and
    # this read: `__cause__` does not survive a pickle, and no process
    # boundary sits between `_decode_pixels` and `get_pixel_data`.
    cause, seen = error, set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, h.ImagecodecsUnavailable):
            # No word of the import failure here: its message can hold
            # an install path (`imagecodecs_handler._unavailable`). The
            # command is how a user reads it.
            #
            # imagecodecs imported and one of its codec modules did not
            # (#1092): the module is named, from the handler's own table
            # by syntax, and checked as `_unavailable` checks
            # `ImportError.name`, so only a dotted identifier reaches the
            # sentence and the command.
            module = getattr(cause, "codec_module", None)
            if isinstance(module, str) and module and all(
                    part.isidentifier() for part in module.split(".")):
                return (f"imagecodecs imported, and its codec module "
                        f"imagecodecs.{module} did not load. This library "
                        f"reads this transfer syntax with it where pydicom "
                        f"cannot; reinstall imagecodecs. Running `python -c "
                        f"\"import imagecodecs.{module}\"` shows the "
                        f"import's own error.")
            return ("imagecodecs did not import. This library installs it "
                    "and reads this transfer syntax with it where pydicom "
                    "cannot; reinstall imagecodecs. Running `python -c "
                    "\"import imagecodecs\"` shows the import's own error.")
        seen.add(id(cause))
        cause = cause.__cause__
    if not isinstance(error, RuntimeError) or ds is None:
        return None
    # Imported at call time, because `io_handlers` imports this module.
    from .io_handlers import _IMAGECODECS_FALLBACK_SYNTAXES  # pylint: disable=import-outside-toplevel
    try:
        # The lookup is inside the `try` because this runs in an `except`:
        # `get_decoder` raises `NotImplementedError` for a syntax no
        # decoder implements, and an exception escaping here would
        # replace the failure being reported. That file is not this
        # case's: no plugin would read it.
        tsyntax = ds.file_meta.TransferSyntaxUID
        if str(tsyntax) in _IMAGECODECS_FALLBACK_SYNTAXES:
            # The fallback reads this syntax, and it was asked or would
            # have been: a refusal here is on what the file holds.
            return None
        decoder = get_decoder(tsyntax)
        if decoder.is_available:
            return None
        # `_decode_pixels` refuses three shapes before it asks pydicom
        # anything, and the caller's `decoder_asked` is set before that
        # call, so it does not tell them apart. Such a file is refused on
        # what it holds whatever is installed.
        if h.refusal_before_decode(ds) is not None:
            return None
        listed = "; ".join(str(item) for item in decoder.missing_dependencies)
    except Exception:  # pylint: disable=broad-except
        return None
    words = "no installed pydicom plugin reads this transfer syntax."
    if listed:
        words += f" pydicom lists: {listed}."
    return words


def _log_memory_only_refusal(uid):
    # Refusing is the guard working: pixel data held only in memory
    # (edited but not yet saved) cannot be re-loaded, so clearing it would
    # be a silent discard rather than a free. Logged at DEBUG, never
    # printed: a correct refusal is not a fault, and `release_memory()`
    # over a store with unsaved edits refuses once per instance.
    # `unload_waveform_data` declines silently; match it.
    get_logger().debug(
        "Not unloading pixels for %s: held in memory only, with no "
        "file path or loader to restore them.", uid)


# Every attribute `Instance.set_pixel_data()` can write, and so every one
# `discard_pixel_data()` puts back. **A new descriptor write in
# `set_pixel_data` must join this tuple**, or a discard leaves that
# descriptor describing pixels that no longer exist (BitsAllocated 8 over
# a stored 16-bit frame, and a read that raises until a save makes it
# permanent). The carrier is uppercase and
# `set_attr` lowercases, which is why the restore writes `attributes`
# directly.
_SET_PIXEL_DATA_TAGS = (
    "0028,0010",        # Rows
    "0028,0011",        # Columns
    "0028,0002",        # SamplesPerPixel
    "0028,0008",        # NumberOfFrames
    "0028,0004",        # PhotometricInterpretation
    "0028,0006",        # PlanarConfiguration
    "0028,0100",        # BitsAllocated
    "0028,0103",        # PixelRepresentation
    PIXEL_DTYPE_ATTR,   # the float/bool dtype carrier
)

# Every attribute `SidecarPixelLoader` reads a stored frame by, which is
# every one whose edit can change how a resident array's bytes read back
# after a save. `Instance.set_attr` reconciles a resident array on
# an edit to any of these. A tag the loader reads and this set misses is
# written without a word over pixels a save then reloads another way, or
# cannot reload at all; keep this set equal to what
# `SidecarPixelLoader` reads. The carrier is here for that comparison only:
# `set_attr` lowercases its key, so an edit through it can never name the
# uppercase carrier, and the float/bool dtype enters the reconciliation
# through the loader's reading of the attributes instead.
_LOADER_DESCRIBED_TAGS = frozenset({
    "0028,0010",        # Rows
    "0028,0011",        # Columns
    "0028,0002",        # SamplesPerPixel
    "0028,0008",        # NumberOfFrames
    "0028,0100",        # BitsAllocated
    "0028,0103",        # PixelRepresentation
    PIXEL_DTYPE_ATTR,   # the float/bool dtype carrier
})

# The keyword a refusal names each described tag by: a tag number alone
# tells a caller nothing they can act on.
_DESCRIBED_TAG_KEYWORDS = {
    "0028,0010": "Rows",
    "0028,0011": "Columns",
    "0028,0002": "SamplesPerPixel",
    "0028,0008": "NumberOfFrames",
    "0028,0100": "BitsAllocated",
    "0028,0103": "PixelRepresentation",
}


# The frame a read loaded was read through a capture the instance has
# since left: `_publish_loaded_frame` returns this instead of publishing,
# and the loader arm of `get_pixel_data` re-reads.
_STALE_CAPTURE = object()


def _reading_or_none(reading_of, attributes):
    """The loader's `(dtype, shape)` for `attributes`, or None if it has none."""
    try:
        return reading_of(attributes)
    except (TypeError, ValueError):
        return None


#: The six descriptors a frame is read by, and the file's keyword for each:
#: `_LOADER_DESCRIBED_TAGS` without the carrier, which no file declares.
_FILE_DESCRIBED_KEYWORDS = (
    ("0028,0010", "Rows"),
    ("0028,0011", "Columns"),
    ("0028,0002", "SamplesPerPixel"),
    ("0028,0008", "NumberOfFrames"),
    ("0028,0100", "BitsAllocated"),
    ("0028,0103", "PixelRepresentation"),
)


class _FileReadCapture:
    """What a file-arm read was shaped by, for `_publish_loaded_frame`.

    The file arm's twin of the sidecar loader's capture. `descriptors` is
    `SidecarPixelLoader._descriptors_of` over the file's six descriptors
    overlaid with the instance's own, which win where the instance holds
    one; `file_descriptors` the same over the file's alone. Equal, and the
    decode is the frame; different, and the decoded samples are read under
    `descriptors`.

    Both carry the dtype carrier: the instance's `_ISOCENTER_PIXEL_DTYPE`
    if it holds one, else the decoded array's dtype name when the sidecar
    could carry it.
    """
    # No descriptor says "float", so without the carrier an edited float
    # frame would be read back as integers. `describes()` is asked under
    # `PIXEL_STATE_LOCK`, so it keeps the leaf a leaf: one `dict()` copy of
    # the attributes and six `int()`s, no log, no sqlite, no lock.

    __slots__ = ("_descriptors_of", "_file", "_carrier", "descriptors",
                 "file_descriptors")

    def __init__(self, descriptors_of, file_attrs, decoded_carrier, attrs):
        self._descriptors_of = descriptors_of
        self._file = file_attrs
        self._carrier = decoded_carrier
        self.descriptors = self._of(attrs, overlay=True)
        self.file_descriptors = self._of(attrs, overlay=False)

    def _of(self, attrs, overlay):
        merged = dict(self._file)
        if overlay:
            for tag, _ in _FILE_DESCRIBED_KEYWORDS:
                if tag in attrs:
                    merged[tag] = attrs[tag]
        merged[PIXEL_DTYPE_ATTR] = attrs.get(PIXEL_DTYPE_ATTR) or self._carrier
        return self._descriptors_of(merged)

    def describes(self, instance) -> bool:
        """Whether the instance still declares what this read was shaped by.

        Args:
            instance (Instance): The instance the read is for.

        Returns:
            bool: True when its descriptors, with the carrier, are those
            this read was shaped by.

        Raises:
            ValueError: Propagated from the `descriptors_of` callable this
                capture was built with, for a descriptor that does not
                parse as an integer.
            TypeError: Propagated from the same callable, for a descriptor
                of a type `int()` does not take.
        """
        return self._of(dict(instance.attributes), overlay=True) == self.descriptors


def _unparseable_descriptors(descriptors_of, attributes) -> list:
    """The keywords of the described tags `attributes` holds that do not parse.

    Each is parsed on its own, by the loader's own rule.

    Args:
        descriptors_of (Callable): `SidecarPixelLoader._descriptors_of`.
        attributes (dict): The attributes to check.

    Returns:
        list: Keywords (`"Rows"`, ...) of the tags that do not parse.
    """
    # `descriptors_of` with a one-tag mapping applies its defaults to the
    # other five, so this cannot drift from what the loader refuses.
    failed = []
    for tag, keyword in _DESCRIBED_TAG_KEYWORDS.items():
        if tag in attributes:
            try:
                descriptors_of({tag: attributes[tag]})
            except (TypeError, ValueError):
                failed.append(keyword)
    return failed


def _element_count(shape) -> int:
    """How many samples a shape holds, as a Python int."""
    count = 1
    for axis in shape:
        count *= axis
    return count


def _unsatisfiable_edit_message(tag, value, array, reading, unparseable,
                                descriptors_of):
    """Why an edit over an unsaved array was refused, in tags and sizes only.

    No value the caller passed is echoed: an unparseable value is named
    only as unparseable, and a parsed one only by what it would read the
    bytes as (sample count, itemsize, byte total). An empty value, or a
    zero where the loader's default is not zero, is said to read as the
    loader's default.

    Args:
        tag (str): The described tag the edit wrote.
        value (Any): The value the edit wrote. Used only to tell an empty
            or zero value from another.
        array (np.ndarray): The unsaved array `set_pixel_data()` set.
        reading (Optional[tuple]): The loader's `(dtype, shape)` for the
            attributes with the edit applied, or None when they have none.
        unparseable (list): Keywords of the described tags that do not
            parse with the edit applied. When the edit's own tag is not
            among them, the message names those instead of the edit.
        descriptors_of (Callable): `SidecarPixelLoader._descriptors_of`.

    Returns:
        str: The refusal message.
    """
    # No value is echoed because this text reaches audit rows through a
    # raising remediation, and a `REPLACE` rule can carry a config- or
    # patient-derived value to a descriptor. `descriptors_of` is passed in
    # because `io_handlers` imports this module; the defaults the "reads
    # as" clause names come from `descriptors_of({})` rather than a table
    # here, which would be a second statement of the loader's rule.
    keyword = _DESCRIBED_TAG_KEYWORDS[tag]
    held = (f"the unsaved {array.dtype.name} {tuple(array.shape)} array "
            f"set by set_pixel_data()")
    way_out = ("Pass the array you mean to set_pixel_data(), which writes "
               "its own descriptors.")
    if reading is None:
        if keyword in unparseable or not unparseable:
            return (f"{keyword} does not parse as an integer, so {held} "
                    f"has no reading under it. {way_out}")
        return (f"{' and '.join(unparseable)} "
                f"{'do' if len(unparseable) > 1 else 'does'} not parse as "
                f"an integer as it stands, so {held} has no reading under "
                f"the {keyword} edit. {way_out}")
    dtype, shape = reading
    samples = _element_count(shape)
    # `descriptors_of({})` returns the descriptors with nothing set, in
    # `_DESCRIBED_TAG_KEYWORDS` order (`zip` drops its trailing dtype
    # carrier): reorder that dict and the refusal names the wrong defaults.
    reads_as = dict(zip(_DESCRIBED_TAG_KEYWORDS, descriptors_of({})))
    subject = keyword
    if value is None or (isinstance(value, (str, bytes)) and not value):
        subject = f"An empty {keyword} reads as {reads_as[tag]}, and"
    elif not value and reads_as[tag]:
        subject = f"A zero {keyword} reads as {reads_as[tag]}, and"
    return (f"{subject} would read {held} as {samples} {dtype.itemsize}-byte "
            f"{dtype.name} samples, {samples * dtype.itemsize} bytes, and "
            f"the array holds {array.nbytes}. {way_out}")


@dataclass(slots=True, eq=False)
class Instance(DicomItem):
    """
    One DICOM file's worth of data (an SOP Instance), with its pixels
    loaded on demand.

    `attributes`, `sequences` and `attribute_vrs` come from `DicomItem`.

    Attributes:
        sop_instance_uid (str): SOP Instance UID (0008,0018). `anonymize()`
            and `redact()` can replace it.
        sop_class_uid (str): SOP Class UID (0008,0016).
        instance_number (int): Instance Number (0020,0013). It is not
            unique within a series. It is 0 for an ingested file that has
            none, and `0020,0013` is then absent from `attributes` (#870).
        file_path (Optional[str]): A file whose pixels match this instance
            now. It is read when the store holds no frame for the instance.
            It is None after redaction.
        source_path (Optional[str]): The file this instance was read from.
            Redaction does not change it.
        pixel_array (Optional[np.ndarray]): The pixels while resident, else
            None. Read them with `get_pixel_data()`.
        waveform_array (Optional[np.ndarray]): The waveform samples while
            resident, else None. Read them with `get_waveform_data()`.
    """
    sop_instance_uid: str = ""
    sop_class_uid: str = ""
    instance_number: int = 0

    # Persistence: Link to original file for lazy loading
    file_path: Optional[str] = None

    # Persistence: the file this instance was *read from*, which stays
    # true after redaction detaches `file_path`.
    #
    # `file_path` answers "where are bytes that match this instance now",
    # and `regenerate_uid()` must clear it -- `get_pixel_data()` falls
    # back to it, and a redacted instance that still pointed at its
    # source would silently reload the un-redacted frame. `source_path`
    # answers "which file did this come from", which redaction does not
    # change. Ingest de-duplication keys on this one.
    #
    # Never read to load pixels. Nothing may assign `file_path` from it.
    source_path: Optional[str] = None

    # Transient: Actual pixel data (NOT persisted to pickle)
    pixel_array: Optional[np.ndarray] = field(default=None, repr=False)

    # Transient: Lazy Loader (Callable that returns np.ndarray)
    # Used for Sidecar or deferred logic
    _pixel_loader: Optional[Callable[[], np.ndarray]] = field(default=None, repr=False)

    # Transient: Hash for Integrity Check
    _pixel_hash: Optional[str] = field(default=None, repr=False)

    # Transient: True when `pixel_array` was replaced through
    # `set_pixel_data()` and has not since been written anywhere. It is
    # what `unload_pixel_data()` consults to tell "this frame can be
    # brought back" from "there is *a* frame that can be brought back",
    # which is all `file_path or _pixel_loader` answers.
    #
    # NOT called `_pixel_dirty`: persistence state (`_revision` vs
    # `_persisted_revision`) and PHI state (`phi_status`) are separate
    # vocabularies, and "dirty" would blur this with both. This is
    # narrower than either: it tracks one specific divergence, not a
    # general state of unsavedness.
    _pixel_array_unwritten: bool = field(default=False, repr=False)

    # Transient: what `set_pixel_data()` found in each descriptor it can
    # write (`_SET_PIXEL_DATA_TAGS`), from before the first unwritten
    # replacement -- so `discard_pixel_data()` can undo the whole set, the
    # descriptors as well as the pixels. Without it a discard would leave
    # the replacement's Rows, BitsAllocated or PixelRepresentation
    # describing the stored frame it reloads, and the next save would
    # write them to the store.
    #
    # **Invariant: set => `pixel_array` resident and
    # `_pixel_array_unwritten` True.** Every site that nulls the array or
    # publishes it keeps that: discard restores and clears; unload
    # refuses while unwritten; the redaction rebind in
    # `Session._apply_redaction_outcomes` clears (its loader reads the
    # worker's frame, which the *current* descriptors describe); and the
    # three persistence sites that make the resident array the stored
    # frame clear it beside the flag. `get_pixel_data()`'s two read
    # arms publish only into an empty slot, under the leaf, so a set that
    # landed during the load keeps its array, its flag and this record
    # together.
    #
    # On the instance, not the loader: the loader's capture is not
    # authoritative, and the loader is rebuilt per read, replaced by
    # every save and shared with worker results. Present tags only -- an
    # absent tag is simply not a key -- so no sentinel has to survive a
    # pickle to a worker. `init=False`: it is state, not an argument, and
    # an `init=True` field would add a positional.
    _pixel_descriptors_replaced: Optional[Dict[str, Any]] = field(
        default=None, init=False, repr=False)

    # Transient: Decoded waveform samples, shape (num_samples, num_channels)
    waveform_array: Optional[np.ndarray] = field(default=None, repr=False)

    # Transient: Lazy loader for waveform samples (sidecar-backed)
    _waveform_loader: Optional[Callable[[], np.ndarray]] = field(default=None, repr=False)

    # Transient: Integrity hash for the raw waveform bytes
    _waveform_hash: Optional[str] = field(default=None, repr=False)

    # Transient: sidecar references for pixel payloads that live inside a
    # sequence item -- an Icon Image Sequence item's own (7fe0,0010) and the
    # like -- keyed by `(path, terminal_tag)`, where `path` is the
    # `iter_item_tree` route to the enclosing item.
    #
    # **On the instance, not on `DicomItem`, and that is deliberate.**
    # `Instance` already holds `_pixel_loader`, `_pixel_hash` and
    # `_waveform_loader`, so one place answers "what binary does this
    # instance carry" and the save walk, the compaction rewire and the
    # export transport all iterate one dict. A field on `DicomItem` would
    # be a class-shape change that `clone_sequences` and
    # `_make_lightweight_copy` would both have to learn about -- and the
    # PHI-scan copies must not carry sidecar references at all.
    #
    # References rather than loaders: see `io_handlers.NestedPixelRef` for
    # why storing the geometry here would disarm the shift guard.
    _nested_pixel_refs: Dict[tuple, Any] = field(
        default_factory=dict, repr=False)

    # There is deliberately **no `date_shifted` here.** One boolean per
    # instance cannot say which date shifted, cannot speak for a date
    # inside a sequence, and has no column in the `instances` table.
    # `_shifted_dates` on `DicomItem` answers "was *this value* shifted";
    # `date_shifted` lives on `Study`, where it answers the entity-level
    # question ("did a de-identifying shift run on this study") for its
    # reader (`exporters/wfdb.py`). Do not add one here.

    # Whether this instance came out of a store written before per-value
    # date records existed. `False` for a freshly constructed or
    # ingested instance -- it has no history to be ignorant of -- and set
    # only by hydration, which reads it off the row.
    #
    # Reading "no record" as "not shifted" on such an instance would make
    # the next `audit()` raise every already-shifted date and `anonymize()`
    # shift each one a second time. Such an instance keeps the entity-level
    # rule for the values nobody can name, permanently; its records are
    # still written and still vouch, so a new shift is exact.
    #
    # `init=False`: it is state, not an argument, and an `init=True`
    # field would add a positional to a frozen constructor order.
    _legacy_shift_provenance: bool = field(default=False, init=False, repr=False)

    # What a remediation left at each of this instance's top-level tags,
    # for `lock_identities()`, which must not stash a value a pass
    # wrote as though the source had held it. `_remediated_values` maps a
    # tag to the non-blank value written (bytes as hex);
    # `_remediated_blank` is a space-separated list of the tags a
    # remediation emptied or removed. The two are disjoint per tag.
    #
    # Why a record and not the policy: "which rule wrote this?" cannot be
    # answered from session state, because the session's policy is gone
    # after a reopen and replaced by a re-audit or a `load_config()`.
    # This is `_shifted_dates`' mechanism, for
    # REPLACE, EMPTY and REMOVE, and keyed on the value the same way, so
    # a tag written over since -- by hand or by
    # `recover_patient_identity(restore=True)` -- stops vouching with no
    # invalidation pass.
    #
    # Why the one word `private` for every odd-group tag: the floor
    # removes about 180 private tags per CT, and one entry each would
    # outweigh the instance's own attributes. Every private tag the source
    # lacked then reads as removed, which only refuses.
    #
    # On `Instance` only: the lock reads top-level values, and a nested
    # item must not pay a slot it never fills. **Not copied into the scan
    # clones** (`_make_lightweight_copy`, `clone_sequences`), unlike
    # `_shifted_dates` above, which the scan reads: nothing in a scan
    # reads this, and the clones are discarded.
    _remediated_values: Optional[Dict[str, str]] = field(
        default=None, init=False, repr=False)
    _remediated_blank: Optional[str] = field(default=None, init=False, repr=False)
    # The tags of `_remediated_blank` whose element held nothing
    # (zero-length or whitespace) when a remediation emptied or removed it,
    # and which this store had not taken before (#1044). Every such
    # even-group tag, not only dates: the floor marks many empty Type 2
    # elements. Its one reader is `(0028,0303)`: a date the source left
    # empty is not a date this store took
    # (`session._a_date_this_store_took`). Even-group tags only,
    # so the word `private` is never in it. Space-separated, reassigned and
    # never mutated, as `_remediated_blank` is. Set only when the tag is
    # not already taken (a pass that empties a date and a later pass that
    # removes the `''` left is still a date taken); cleared by every other
    # record at the tag, so a value written back by hand and removed again
    # is a date taken. The #594 lock does not read it: a removed empty
    # element is blank either way.
    _remediated_held_nothing: Optional[str] = field(
        default=None, init=False, repr=False)
    # Each content item a pass removed (#1139), in the order removed: the
    # item's path as it stood at that moment, a tuple of
    # `(sequence tag, index)` steps. A removal moves every later item of
    # its sequence up by one, so an address a report recorded before it
    # names a sibling afterwards; this log is what translates such an
    # address, exactly (`Session._translated_path`), where the content at
    # the address cannot tell two items apart (re-review of X13b-2).
    # Persisted as `__remediated__["removed_items"]` only when set, so
    # `_STORE_FORMAT` does not move; nothing is back-filled, and a row
    # without it held no removal, since no release before it wrote one.
    # Reassigned, never mutated, as the records above are.
    _removed_items: Optional[tuple] = field(default=None, init=False, repr=False)

    # The sha256 hex digest of the identity token this store embedded
    # here, or None. The record's sibling for the lock: the two
    # above say what a *pass* left, this says which *token* the lock
    # wrote. A token that arrived inside a file -- an export of a locked
    # patient, ingested by another store -- carries no record of what
    # its pass wrote (a record is never a written byte), so a re-lock
    # over it cannot tell a pass's output from an original and must not
    # replace a value the token holds. A token this store wrote is
    # replaced by a re-lock as usual. Keyed on the token bytes, so a different token is a
    # different digest and nothing needs clearing; persisted as
    # `__locked__` in `attributes_json` beside `__remediated__`, popped
    # at hydration, never a tag. Assigned directly, never through
    # `set_attr`. **Not copied into the scan clones**
    # (`_make_lightweight_copy`, `clone_sequences`), like the record
    # above and unlike `_shifted_dates`: nothing in a scan reads it.
    _locked_token: Optional[str] = field(default=None, init=False, repr=False)

    @staticmethod
    def _as_recorded(value) -> Optional[str]:
        """The string a record keeps for `value`: None for a removal, hex
        for bytes (an empty bytes value is blank), `str()` otherwise."""
        if value is None:
            return None
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).hex()
        return value if isinstance(value, str) else str(value)

    @staticmethod
    def _blank_word(tag: str) -> str:
        """The blank list's word for `tag`: `private` for an odd group."""
        try:
            return "private" if int(tag[:4], 16) % 2 else tag
        except ValueError:
            return tag

    def record_remediation(self, tag: str, value, *,
                           held_a_value: bool = True) -> None:
        """Records that a remediation is about to leave `value` at `tag`.

        Call it **immediately before** the write. It does not call
        `mark_modified()`: the write that follows advances the revision for
        both.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            value (Any): The value that the remediation is about to write,
                or None when it is about to remove the tag.
            held_a_value (bool): Whether the element held a value just
                before this write. False only for a blank or None `value`
                written over an element that held nothing; read only for
                an even-group tag this store has not already taken.
        """
        # Before the write, not after: a record stored without its value is
        # harmless (it is keyed on the value), while a value stored without
        # its record is a replacement the next lock stashes as an original.
        tag = _canonical_tag(tag)
        recorded = self._as_recorded(value)
        words = self._remediated_blank.split() if self._remediated_blank else []
        self._note_held_nothing(tag, recorded, words, held_a_value)
        if recorded is not None and recorded.strip():
            if self._remediated_values is None:
                self._remediated_values = {}
            self._remediated_values[tag] = recorded
            if tag in words:
                words.remove(tag)
                self._remediated_blank = " ".join(words) or None
            return
        if self._remediated_values:
            self._remediated_values.pop(tag, None)
        word = self._blank_word(tag)
        if word not in words:
            # Reassigned, never mutated: a background save reads it whole.
            self._remediated_blank = " ".join(words + [word])

    def _record_item_removed(self, path) -> None:
        """Records that the content item at `path` is about to be removed.

        Call it immediately before the removal, which advances the
        revision.

        Args:
            path (tuple): The item's path in this instance as it stands,
                `((sequence tag, index), ...)`.
        """
        entry = tuple((str(tag), int(index)) for tag, index in path)
        self._removed_items = (self._removed_items or ()) + (entry,)

    def _note_held_nothing(self, tag: str, recorded, words, held_a_value) -> None:
        """`record_remediation`'s half for `_remediated_held_nothing`
        (#1044), read before the blank record changes."""
        noted = (self._remediated_held_nothing.split()
                 if self._remediated_held_nothing else [])
        blank = recorded is None or not recorded.strip()
        if blank and not held_a_value and self._blank_word(tag) == tag:
            # Already taken: a value this store wrote, or a blank it left
            # over a value. A pass that empties a date and a later one
            # that removes the `''` left took the date in the first.
            taken = (tag in (self._remediated_values or {})
                     or (tag in words and tag not in noted))
            if not taken and tag not in noted:
                self._remediated_held_nothing = " ".join(noted + [tag])
            return
        if tag in noted:
            # Any other write at the tag: a value, or a blank over a value.
            # Left set, a value written back by hand and removed by a later
            # pass would read as never taken.
            noted.remove(tag)
            self._remediated_held_nothing = " ".join(noted) or None

    @staticmethod
    def _token_digest(token) -> str:
        """The stamp's spelling of `token`: sha256 hex of its bytes, a
        `str` token encoded as UTF-8 first."""
        if isinstance(token, str):
            token = token.encode("utf-8")
        return hashlib.sha256(bytes(token)).hexdigest()

    def record_identity_token(self, token) -> None:
        """Records that this store is about to embed `token` here.

        Call it immediately before the embed. It does not call
        `mark_modified()`: the embed that follows advances the revision for
        both.

        Args:
            token (Union[str, bytes]): The identity token about to be
                embedded.
        """
        # Before the embed, not after: a token stored without its record
        # reads as one that arrived in a file, and a later re-lock that
        # changes a value it holds is refused. A single string, assigned and
        # never mutated, so a background save reads one value or the other.
        self._locked_token = self._token_digest(token)

    def identity_token_is_this_stores(self, token) -> bool:
        """Whether `token` is the identity token this store embedded here.

        Args:
            token (Union[str, bytes]): The token found on the instance.

        Returns:
            bool: False before any record, and for any other token.
        """
        return bool(self._locked_token) and self._locked_token == self._token_digest(token)

    def remediation_vouches_for(self, tag: str, value) -> bool:
        """Whether a remediation left `value` at `tag`.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            value (Any): The value that the tag holds now, or None when the
                tag is absent.

        Returns:
            bool: For a non-blank value, whether a remediation wrote exactly
            that value. For a blank value or None, whether a remediation
            emptied or removed the tag.
        """
        tag = _canonical_tag(tag)
        recorded = self._as_recorded(value)
        if recorded is not None and recorded.strip():
            return bool(self._remediated_values) and \
                self._remediated_values.get(tag) == recorded
        return bool(self._remediated_blank) and \
            self._blank_word(tag) in self._remediated_blank.split()

    def __post_init__(self):
        # Inlined from DicomItem to avoid super() mismatch issues with slots/reloads
        self.attributes = {}
        self.sequences = {}
        # Must stay in step with `DicomItem.__post_init__`: an inlined
        # copy is exactly the kind of duplicate that goes one field out
        # of date and fails as an AttributeError deep inside ingest.
        self.attribute_vrs = {}

        # An instance constructed from a file records that file as its
        # origin, structurally rather than by convention: every
        # construction site that knows a path passes `file_path`, and a
        # site that had to remember a second argument is a site that can
        # forget one. `and not self.source_path` is what lets an
        # explicit value win -- passed here, or assigned straight
        # afterwards, which is how the store's load path restores the
        # origin of an instance whose `file_path` redaction cleared.
        if self.file_path and not self.source_path:
            self.source_path = self.file_path

        self.set_attr("0008,0018", self.sop_instance_uid)
        self.set_attr("0008,0016", self.sop_class_uid)
        self.set_attr("0020,0013", self.instance_number)

    def regenerate_uid(self, new_uid: str):
        """Gives this instance the SOP Instance UID its redacted pixels take.

        Call this whenever the pixel data changes, so that the changed image
        is never mistaken for the original. `new_uid` is **required**. The
        redaction pass derives it from the source SOP Instance UID, the
        redaction's zones and the project secret. So the same redaction gives
        the same UID, and no worker process holds the secret.

        This method does three things:

        - It sets the property and the `0008,0018` element together.
        - The first time the instance's UID moves, it records the UID that
          the instance held before in `SOURCE_SOP_UID_ATTR`.
        - It detaches the instance from its source file (`file_path = None`),
          because the instance no longer matches that file's pixels.

        Args:
            new_uid (str): The derived SOP Instance UID.
        """
        self._take_sop_uid(new_uid, pixels_changed=True)
        get_logger().debug(f"  -> Identity regenerated: {new_uid}")

    def _take_sop_uid(self, new_uid: str, *, pixels_changed: bool) -> None:
        """Move this instance to `new_uid`: the property and the
        `0008,0018` element together, and `SOURCE_SOP_UID_ATTR` the first
        time only.

        The one path for UID replacement at `anonymize()` and for
        redaction (through `regenerate_uid`), so "the UID this instance was
        ingested under" has one record. A later move never overwrites it.
        `source_path` is never touched.

        Args:
            new_uid (str): The UID to move to.
            pixels_changed (bool): True for redaction: detaches the instance
                from its source file (`file_path = None`), whose pixels it
                no longer matches. False for UID replacement, which leaves
                the pixels as the file serves them.
        """
        # Only the first UID is recorded: the UIDs written here exist in no
        # source file, so recording a later one would replace the single
        # value a re-ingested source file could carry. Direct assignment,
        # not `set_attr`, which lowercases the key; the revision already
        # moved on the `set_attr`. Without the detach, `get_pixel_data()`
        # would fall back to the unredacted frame in the file.
        previous_uid = self.sop_instance_uid
        self.sop_instance_uid = new_uid
        self.set_attr("0008,0018", new_uid)
        if previous_uid and SOURCE_SOP_UID_ATTR not in self.attributes:
            self.attributes[SOURCE_SOP_UID_ATTR] = previous_uid
        if pixels_changed:
            self.file_path = None

    def __setattr__(self, name, value):
        """Assigns a field; changing `sop_instance_uid` also sets the
        `0008,0018` element and marks the instance modified.

        A changed `sop_instance_uid` is an edit, as an owner's tracked field
        is (`_assign_tracked_field`), so a PHI status recorded before it
        goes stale; and the element follows the field, so the export writes
        the file under the assigned UID, in its name, in `(0008,0018)` and
        in Media Storage SOP Instance UID. Assigning the value already held
        changes nothing, the element included: an element written around
        the entity (`attributes["0008,0018"] = ...`) is not brought back by
        it. `SOURCE_SOP_UID_ATTR` is not written. Every other field is
        assigned as a plain slot.

        Args:
            name (str): The field name.
            value (Any): The value to assign.
        """
        # The export names the file by the UID and writes `0008,0018` from
        # `attributes`, so a UID set back after the pass is a value no scan
        # read. The pixel and loader bookkeeping moves the revision where it
        # means to; the check here is one string comparison on those paths.
        if name == "sop_instance_uid":
            # **The element follows the field (#936).** The export fills the
            # dataset from `attributes`, and pydicom's writer then sets Media
            # Storage SOP Instance UID from the dataset's own `0008,0018`.
            # Left behind, the element made `inst.sop_instance_uid =
            # '1.2.3.4'` export `1.2.3.4.dcm` carrying the earlier UID
            # inside, and `= ''` the dotfile `.dcm`. An emptied UID is now
            # refused at export by the file-name rule
            # (`io_handlers.export_file_name`, GHSA-2rc2-r9r5-x7hm), keyed
            # UNKNOWN; with the element following, nothing behind that
            # rule still holds the earlier UID.
            #
            # **The element first, then the field, then the revision**
            # (`_assign_tracked_field` says why a value precedes its
            # revision; the element is content too). A direct write, not
            # `set_attr`: one assignment moves the revision once.
            #
            # Only a change, and only once the slot holds a value: the
            # dataclass `__init__` assigns into an unset slot before
            # `attributes` exists, and `__post_init__` writes the element
            # then. Pickle and deepcopy never come here. Do not add "only
            # when the element equals the old field": that would leave a
            # caller who assigned twice, or after a write around the
            # entity, with the two apart again.
            try:
                old = object.__getattribute__(self, name)
                attributes = object.__getattribute__(self, "attributes")
            except AttributeError:
                attributes = None
            if attributes is not None and old != value:
                attributes["0008,0018"] = value
            _assign_tracked_field(self, name, value)
        else:
            object.__setattr__(self, name, value)

    def set_attr(self, tag: str, value: Any):
        """
        Sets an attribute, and keeps resident pixels reading as it declares.

        Every tag is written as `DicomItem.set_attr` writes it. Some
        descriptors control how a frame is read: Rows, Columns,
        SamplesPerPixel, NumberOfFrames, BitsAllocated and
        PixelRepresentation. An edit to one of them while pixels are
        resident also settles the resident array. This is because a save
        writes the array's bytes, and every later read takes those bytes
        under the edit. **The declaration wins:**

        - An edit under which the bytes read as they read now (the same
          dtype and shape) is a plain write.
        - An array that a save wrote is released after the write. The next
          read then rebuilds it under the edit: from the store, or from the
          source file for an instance read from its source file. Its bytes
          are stored, so nothing is lost. A memory-only array has nowhere to
          be reloaded from, so it stays, as `unload_pixel_data` refuses to
          drop it.
        - An array set through `set_pixel_data()` and not yet written is
          published again as the edit reads its bytes. That is a view under
          the new dtype, in the new shape, published together with the
          write, so no read sees the new declaration beside the old array.
          The array stays unwritten, and `discard_pixel_data()` still
          restores what the set replaced.

        Each edit is judged alone. Suppose that you change a geometry in two
        steps, and the bytes fit the end state (BitsAllocated 8, then
        Columns 8, over a 4x4 uint16 set). Then the first step is refused.
        Instead, set the array that you mean, which writes its own
        descriptors.

        A read in flight when the edit lands is not published under the old
        declaration. It reads again under the new descriptors.

        Args:
            tag (str): The DICOM tag string. Case-insensitive.
            value (Any): The value to set.

        Raises:
            ValueError: If all of these are true: the edit is to a described
                tag, the resident array was set through `set_pixel_data()`
                and not written since, and the edit reads its bytes as a
                different number of bytes or does not parse as an integer.
                The message reads, for example: "BitsAllocated
                would read the unsaved uint16 (4, 4) array set by
                set_pixel_data() as 16 1-byte uint8 samples, 16 bytes, and
                the array holds 32. Pass the array you mean to
                set_pixel_data(), which writes its own descriptors." The
                value is never in the message. It is raised before anything
                is written, so the attribute and the revision are unchanged.
        """
        tag = _canonical_tag(tag)
        # Converted once, here (#926): the descriptor arm below judges the
        # edit by `value` before it writes, and it judges the number the
        # graph will hold. Every arm then writes through `_write_attr`,
        # never `DicomItem.set_attr`, which would convert a second time.
        value = _python_value(value)
        if tag not in _LOADER_DESCRIBED_TAGS:
            self._write_attr(tag, value)
            return
        # Local: `io_handlers` imports this module. Taken before the lock,
        # never under it -- an import can take the import lock, and the
        # leaf takes nothing.
        from .io_handlers import SidecarPixelLoader  # pylint: disable=import-outside-toplevel
        reading_of = SidecarPixelLoader.reading_of
        written, refused = False, None
        while True:
            array = self.pixel_array
            # The one step that can copy, so outside the leaf: a view
            # under another itemsize needs contiguous bytes.
            contiguous = None if array is None else np.ascontiguousarray(array)
            with PIXEL_STATE_LOCK:
                # The slot is judged as it is under the lock. A set, a
                # discard or a read publish that landed since the read
                # above is a different array, and the edit is judged
                # against that one on the next pass. Not the revision:
                # it moves on every PHI status and every other edit, none
                # of which changes what is resident.
                if self.pixel_array is not array:
                    continue
                if array is None:
                    self._write_attr(tag, value)
                    return
                edited = dict(self.attributes)
                before = _reading_or_none(reading_of, edited)
                edited[tag] = value
                after = _reading_or_none(reading_of, edited)
                if before is not None and before == after:
                    self._write_attr(tag, value)
                    return
                written = not self._pixel_array_unwritten
                if written:
                    self._write_attr(tag, value)
                elif after is None or array.nbytes != (
                        _element_count(after[1]) * after[0].itemsize):
                    # Judged here; worded after the hold. The message
                    # parses the six descriptors again to name the one
                    # that failed, and nothing that can wait belongs
                    # under the leaf.
                    refused = (edited, after)
                else:
                    self._write_attr(tag, value)
                    self.pixel_array = (contiguous.reshape(-1)
                                        .view(after[0]).reshape(after[1]))
                    return
            break
        if written:
            # Written first, released second, and outside the leaf, which
            # `unload_pixel_data` takes itself. Released first, a read
            # landing before the write loads under the old declaration and
            # publishes that, and the edit then leaves it resident.
            self.unload_pixel_data()
            return
        edited, after = refused
        descriptors_of = SidecarPixelLoader._descriptors_of  # pylint: disable=protected-access
        raise ValueError(_unsatisfiable_edit_message(
            tag, value, array, after,
            _unparseable_descriptors(descriptors_of, edited), descriptors_of))

    def unload_pixel_data(self) -> bool:
        """
        Frees the cached pixel_array, but only when it can be brought back.

        Two things must both be true:

        - There is somewhere to reload from (the source file, or the
          store's sidecar).
        - The resident array was not replaced through `set_pixel_data()`
          since it was last written.

        Otherwise the array is the only copy of those pixels, and it is kept.

        An array changed **in place** is not detected. Only a writeable
        array can be changed in place, and a frame read from a file or from
        the store is read-only (an assignment into it raises). The case that
        can occur is a replacement that a save has since written. That array
        is writeable, so `arr = inst.get_pixel_data(); arr[...] = 0` on it
        diverges from the stored frame, and an unload then drops the change.

        Use `discard_pixel_data()` when you mean to drop unsaved pixels.

        Returns:
            bool: True if unloaded (or already absent), False if it was
            unsafe to unload: either the data is in memory only and
            nothing could bring it back, or it has diverged from what
            is stored.
        """
        # The check and the drop under one hold of `PIXEL_STATE_LOCK`:
        # checked outside it, a `set_pixel_data()` landing between the
        # check and the drop would be dropped, unwritten.
        with PIXEL_STATE_LOCK:
            if self.pixel_array is None:
                return True
            unwritten = self._pixel_array_unwritten
            if not unwritten and self._drop_resident_array():
                return True

        if unwritten:
            # Same refusal path as the no-loader case, and silent for the
            # same reason: this is the guard working. A loader may well be
            # present -- it just points at the wrong frame.
            get_logger().debug(
                "Not unloading pixels for %s: the array was replaced and "
                "has not been written, so clearing it would discard the "
                "only copy.", self.sop_instance_uid)
        else:
            _log_memory_only_refusal(self.sop_instance_uid)
        return False

    def discard_pixel_data(self) -> bool:
        """
        Frees the cached pixel_array even if it has unwritten changes.

        Use it to throw the resident array away, so that the next
        `get_pixel_data()` reloads the stored frame, read under the
        instance's current descriptors.

        **It undoes the whole** `set_pixel_data()` **it discards**. The pixels
        go back to what they were before the first unwritten replacement. So
        does every descriptor that call wrote (Rows, Columns,
        SamplesPerPixel, NumberOfFrames, PhotometricInterpretation,
        PlanarConfiguration, BitsAllocated, PixelRepresentation and the
        float/bool dtype carrier), absent ones included. A pixel descriptor
        edited between the set and the discard goes back with them, because
        while the replacement is resident, that edit describes the
        replacement. So the next read is the stored frame as it was stored.

        Once the replacement is written (by a save or by redaction), it *is*
        the stored frame, and there is nothing to undo. The array is
        dropped, and the descriptors, which describe it, stay. A refusal
        (below) keeps both the array and the descriptors that describe it.
        A discard of an unwritten replacement leaves the instance dirty, as
        the set did.

        `unload_pixel_data()` answers "free this if it is safe". This method
        answers "throw this away".

        Returns:
            bool: True if discarded (or already absent), False if there
            is nowhere to reload from at all.
        """
        with PIXEL_STATE_LOCK:
            if self.pixel_array is None:
                return True
            if self._drop_resident_array():
                return True
        _log_memory_only_refusal(self.sop_instance_uid)
        return False

    def _drop_resident_array(self) -> bool:
        """Discard's drop, for a caller holding `PIXEL_STATE_LOCK`.

        Drops the array, restores the descriptors `set_pixel_data()`
        replaced, and marks the instance modified when the dropped array
        was unwritten.

        Returns:
            bool: True when dropped; False, touching nothing, when there is
            nowhere to reload from.
        """
        if self.file_path or self._pixel_loader:
            dropped_unwritten = self._pixel_array_unwritten
            self.pixel_array = None
            self._restore_replaced_descriptors()
            if dropped_unwritten:
                # A change, and one a save already under way must see.
                # `_persist_pixels` reads the array, writes it, and then
                # publishes only if the revision it captured still
                # stands; a discard landing in between is caught
                # there by this bump and nothing else. Taken whenever an
                # unwritten array is dropped, not only when the restore
                # changed a descriptor: a replacement with the same
                # geometry and dtype changes none, and without the bump
                # the save would publish the discarded pixels and mark the
                # instance persisted. Single-threaded it changes nothing
                # visible -- the set already dirtied the instance.
                self.mark_modified()
            return True
        return False

    def _restore_replaced_descriptors(self) -> None:
        """Put back what `set_pixel_data()` recorded, and forget the record.

        A tag the set introduced is removed again. Does not move the
        revision; the caller does.
        """
        # Direct writes and deletes into `attributes`, not `set_attr`:
        # `set_attr` lowercases its key, and the dtype carrier is
        # `_ISOCENTER_PIXEL_DTYPE` -- a `set_attr` restore would write a
        # lowercase ghost nothing reads and leave the float frame decoding
        # as integers. There is no remove-attribute method, hence the `del`.
        record = self._pixel_descriptors_replaced
        if record is None:
            return
        self._pixel_descriptors_replaced = None
        for tag in _SET_PIXEL_DATA_TAGS:
            if tag in record:
                if self.attributes.get(tag, _ABSENT) != record[tag]:
                    self.attributes[tag] = record[tag]
            elif tag in self.attributes:
                del self.attributes[tag]

    # Disabled because pylint cannot see which exceptions escape the
    # rewrap: the inner raises are caught and re-raised as RuntimeError,
    # and FileNotFoundError is raised directly. Raises documents both.
    def get_pixel_data(self) -> Optional[np.ndarray]:  # pylint: disable=missing-raises-doc
        """
        Returns pixel_array, loading it if it is not in memory.

        In order, it:

        1. Returns the cached `pixel_array`.
        2. Loads the frame from the store's sidecar, if it holds one.
        3. Reads `file_path` with the decode that `ingest()` uses: pydicom,
           then imagecodecs where pydicom has no plugin. A file that ingest
           refuses is refused here, in the same words. The decoded samples
           are read under the instance's pixel descriptors where the
           instance holds them, as the sidecar's samples are. The file
           supplies the samples and any descriptor that the instance lacks.

        A read whose decoder returns RGB from a YBR-labelled file says so.
        These sources come back converted to RGB:

        - an 8-bit `YBR_FULL` JPEG-LS file read through the imagecodecs
          fallback, as `ingest()` stores it
        - a JPEG 2000 `YBR_RCT`/`YBR_ICT` file, whose codec undoes the
          colour transform
        - any 8-bit YBR source that pydicom decodes, which pydicom returns
          as RGB by default

        An instance that carries a PhotometricInterpretation is then
        relabelled `RGB` to match, and that advances its revision. This is
        the one write that a read makes, and it is made only when the decode
        converted.

        Returns:
            Optional[np.ndarray]: The pixel data as a numpy array, or None
            when the instance carries no pixel element. From a file, the
            dataset alone decides that. The result is None when the file
            was read and holds none of Pixel Data (7FE0,0010), Float
            Pixel Data (7FE0,0008) and Double Float Pixel Data
            (7FE0,0009), whatever its transfer syntax. It is never None
            because of what a failure's message says. A frame that
            could not be decoded is not None: it raises. A file with no
            pixel element whose pixels are elsewhere also raises, when
            pydicom has no decoder for its transfer syntax. Such a file
            holds Pixel Data Provider URL (0028,7FE0) at the top level,
            or is under a JPIP Referenced syntax.

        Raises:
            RuntimeError: If loading fails because of transfer syntax
                issues, missing codecs, or a pixel element that the reader
                could not decode. Also from a file, when an encapsulated
                pixel element's offset table names a different number of
                frames from NumberOfFrames: `Lazy load failed for instance
                <uid>: RuntimeError: <table> names N frame(s);
                NumberOfFrames declares M`. The message names the
                instance, never the source file. Also from a file that
                ingest would refuse, in ingest's words. Such a file has a
                header that pydicom's validation rejects, whether or not
                pydicom has a plugin for its syntax
                (`Missing required element: (0028,0101) 'Bits
                Stored'`), or a 16-bit YBR_FULL frame.
                Also from the sidecar, when a descriptor written since the
                frame was stored asks for a reading that the stored bytes
                cannot satisfy (BitsAllocated 16 -> 8, or Rows x Columns
                smaller than the stored samples): `Pixel Loader failed
                for <uid>: Integrity Error: ...`. A reopened session
                gives the same refusal. A file gives the same refusal for
                the same edit, as `Lazy load failed for instance <uid>:
                RuntimeError: Integrity Error: frame for <uid> holds N
                samples; geometry (R, C) needs M (one trailing pad byte is
                tolerated, nothing else)`.
            FileNotFoundError: If the file path does not exist.
        """
        if self.pixel_array is not None:
            return self.pixel_array

        # One read of the slot. `_apply_redaction_outcomes` rebinds it
        # under the store's `_pixel_swap_lock`; this arm never writes it.
        loader = self._pixel_loader
        if loader:
            try:
                # A loader captures the pixel descriptors once, when it is
                # built, and reads every frame from that capture. A
                # descriptor written since -- by `set_attr` or by any of
                # the writers that go straight to `attributes` -- would
                # leave the live session reading the old way while the same
                # store, reopened, reads the new way or refuses. So compare
                # on every read and, when the capture is stale, read the
                # same stored, hash-checked bytes through a loader built
                # from the instance as it is now.
                #
                # Here rather than in `_persist_pixels`, which a read
                # before any save never passes through. And on the
                # read rather than refusing the write: `set_attr` is
                # generic, a two-step edit (Rows, then Columns) passes
                # through a state with no valid reading, and eight writers
                # bypass `set_attr` altogether. A comparison where the
                # bytes are read catches every one of them.
                #
                # **Not stored back.** The rebuilt loader serves this read
                # and is dropped; the next read compares again (one tuple
                # compare, and one small object when stale). Writing it to
                # `_pixel_loader` here, outside `_pixel_swap_lock`, could
                # publish a stale loader over the one
                # `_apply_redaction_outcomes` just bound to the redacted
                # frame: unredacted pixels under a full redaction
                # attestation.
                #
                # **Not gated on `_pixel_array_unwritten`.** The flag
                # stays set after a `discard_pixel_data()`, so a descriptor
                # edited after the discard -- PixelRepresentation 0 -> 1,
                # say -- is read under a set flag. A gate would read it
                # the old way here and on the next read, and the new way
                # after a save and a reopen: two answers to one question.
                # Ungated, every read agrees with the reopened store.
                # The publish below is not gated on the
                # flag either, for the same reason: it asks whether the
                # slot is still empty (`_publish_loaded_frame`).
                #
                # Duck-typed: tests install a bare lambda as the loader,
                # and a loader with no `describes` has no capture to go
                # stale.
                #
                # **Read, then publish only if the capture still holds.**
                # A descriptor edit landing while this read is inside
                # `loader()` -- after `describes()` said the capture was
                # current -- would otherwise publish the frame read the
                # old way into the slot the edit found empty, and it would
                # stick: every later read returns it and a save dedups the
                # same bytes under the new descriptors, so the reopened
                # store reads them the other way. `set_attr` over written pixels
                # opens exactly this window on purpose, by releasing the
                # array so the next read rebuilds. So the publish is
                # handed the capture this read went through, refuses a
                # frame whose capture the instance has since left, and
                # this arm reads again under the descriptors as they are
                # now. Each pass costs one sidecar read; it ends when a
                # read and no edit overlap, as `set_attr`'s own retry does.
                while True:
                    describes = getattr(loader, "describes", None)
                    if describes is not None and not describes(self):
                        loader = loader.for_instance(self)
                    # Invoke callback (e.g. sidecar read)
                    arr = loader()
                    published = self._publish_loaded_frame(arr, capture=loader)
                    if published is not _STALE_CAPTURE:
                        break
                    # From the slot again, in case a redaction rebound it
                    # meanwhile; the same loader otherwise, which the next
                    # pass rebuilds from the instance as it is now.
                    loader = self._pixel_loader or loader
                # A read must not write: do not call set_pixel_data here
                # to "sync" the descriptors. SidecarPixelLoader reshaped
                # this array *from* those same attributes, so re-deriving
                # them from the result can only overwrite the input with a
                # guess about which axis is which, and set_pixel_data's
                # mark_modified() would have the next save() store it.
                # Published only into an empty slot: a set that landed
                # during the load keeps its pixels.
                return published
            except Exception as e:
                raise RuntimeError(f"Pixel Loader failed for {self.sop_instance_uid}: {e}") from e

        if self.file_path and os.path.exists(self.file_path):
            try:
                # Read pixel data on demand
                ds = None
                # Whether a decoder was asked at all. A refusal this door
                # makes before that is about the file, and gets no advice
                # about a decoder (`_missing_decoder_words`).
                decoder_asked = False
                try:
                    # `force=True`, and it must stay: the eager read and
                    # this lazy re-read are two reads of the *same*
                    # source file, so they have to accept the same
                    # files. `ingest_worker` forces, so a header-less file
                    # -- no preamble, no `DICM` prefix, the ordinary shape
                    # of a raw vendor dump -- is indexed at ingest, and
                    # without `force` here could not produce its own
                    # pixels. A file accepted at one boundary must not be
                    # refused at the next.
                    #
                    # The cost: if `file_path` has since been replaced by
                    # a file that is not DICOM at all, forcing parses it
                    # to a dataset with no pixel element, so the
                    # `_holds_a_pixel_element` guard below returns None rather
                    # than raising -- no decode is ever attempted. That is
                    # the one exception to "could not decode is not None",
                    # for a population a forcing ingest had already
                    # accepted.
                    ds = pydicom.dcmread(self.file_path, force=True)

                    # Before the decode: pydicom returns every frame the
                    # offset table names -- (2, 4, 4) under a one-frame
                    # header -- and `_decode_pixels` refuses an excess only
                    # on its imagecodecs route, so this door would read
                    # one where ingest keeps the declared frames and writes
                    # a row. A read door has no row to write, so it
                    # refuses both directions here.
                    #
                    # This rides the outer `except` into "Lazy load
                    # failed for instance <uid>: RuntimeError: ...". No
                    # word of it is load-bearing on the way: "no pixels"
                    # is decided by asking the dataset since #1093, and
                    # the codecs-missing message from state since #623, so
                    # a refusal made here, before any decoder is asked,
                    # never gets that advice.
                    mismatch = h.frame_count_mismatch(ds)
                    if mismatch is not None:
                        raise RuntimeError(mismatch)

                    # pydicom returns an 8-bit YBR source as RGB and says
                    # so only in its decoder's meta, leaving `ds` labelled
                    # YBR; the imagecodecs fallback returns the label it
                    # measured, RGB for a JPEG-LS YBR_FULL frame it
                    # converted. Follow it. Compared
                    # with the file's label, not the instance's: only a
                    # conversion is a statement this read makes about
                    # colour, and a hand-built label that disagrees with
                    # the file for any other reason is not this read's to
                    # correct.
                    declared = str(getattr(
                        ds, "PhotometricInterpretation", "") or "")
                    # The instance's descriptors as they stood **before**
                    # the decode: an edit that lands during it (seconds,
                    # for a JPEG 2000 frame) is what the capture below
                    # exists to catch, and a snapshot taken after would
                    # already contain it and never be tested.
                    snapshot = dict(self.attributes)
                    decoder_asked = True
                    arr, decoded = _decode_from_file(ds)
                    relabel = (str(decoded) if decoded is not None
                               and str(decoded) != declared else None)
                    # **Read under the instance's descriptors.**
                    # pydicom shaped `arr` from the file's; the instance's
                    # own win where it holds one, as they do on the sidecar
                    # arm, by the one reading rule
                    # (`_frame_from_samples`) and in its words. Otherwise a
                    # `set_attr` of PixelRepresentation or Rows would change
                    # nothing this arm reads, and `write_tree()` would write
                    # the file's geometry back over the edit. Local import, taken
                    # outside the leaf: `io_handlers` imports this module.
                    from .io_handlers import (  # pylint: disable=import-outside-toplevel
                        SidecarPixelLoader, _frame_from_samples)
                    file_attrs = {tag: getattr(ds, keyword, None)
                                  for tag, keyword in _FILE_DESCRIBED_KEYWORDS}
                    carrier = (arr.dtype.name
                               if arr.dtype.name in SIDECAR_DTYPE_NAMES else None)
                    samples = None
                    # Published, relabel and all, only into an empty slot,
                    # and only while the instance still declares
                    # what the frame was read by (the capture, on this
                    # arm too). On a stale capture the **decode is not
                    # repeated**: it did not depend on the instance, so it
                    # is still right, and only its reading is redone.
                    # Assigned, not set through set_pixel_data: a read must
                    # not write the descriptors it was read by.
                    while True:
                        capture = _FileReadCapture(
                            SidecarPixelLoader._descriptors_of,  # pylint: disable=protected-access
                            file_attrs, carrier, snapshot)
                        if capture.descriptors == capture.file_descriptors:
                            frame = arr
                        else:
                            if samples is None:
                                native = np.ascontiguousarray(arr)
                                # Defence only: `_decode_from_file` hands
                                # back native order even for Explicit VR
                                # Big Endian. A decoder that did not would
                                # have its bytes read swapped by
                                # `_frame_from_samples`.
                                if native.dtype.byteorder not in ('=', '|'):
                                    native = native.astype(
                                        native.dtype.newbyteorder('='))
                                samples = native.tobytes()
                            frame = _frame_from_samples(
                                samples, capture.descriptors,
                                self.sop_instance_uid)
                        published = self._publish_loaded_frame(
                            frame, relabel, capture=capture)
                        if published is not _STALE_CAPTURE:
                            return published
                        snapshot = dict(self.attributes)
                except (AttributeError, TypeError):
                    # "No pixel data element" is one reason, but
                    # `.pixel_array` raises AttributeError for a whole
                    # family of reasons that are not that: a Parametric Map
                    # declaring SamplesPerPixel 3 with no Planar
                    # Configuration raises `AttributeError: Missing required
                    # element: (0028,0006) 'Planar Configuration'`. Read as
                    # "no pixels", the export would write the image with no
                    # pixel element at all -- a missing Type 1.
                    #
                    # Ask the dataset, not the message. If the file holds
                    # one of the three pixel elements and the decode still
                    # failed, this is "pixels this library cannot decode",
                    # which is a different outcome from "no pixels" and one
                    # the caller is entitled to hear about.
                    # Matching on the message instead would be a fourth
                    # spelling of "is there pixel data" in this file.
                    #
                    # A bare `raise`, deliberately: the outer `except
                    # Exception` below ends in `RuntimeError(f"Lazy load
                    # failed for instance {self.sop_instance_uid}: ...")`,
                    # which interpolates pydicom's own words into the message.
                    # That is what survives -- `ExportOutcome.error` crosses
                    # a process boundary (`session.export()` is always
                    # processes) and `__cause__` does not survive
                    # pickling, while the message does. A second
                    # RuntimeError raised here would either duplicate that
                    # message or bypass the codecs-missing message.
                    #
                    # **What this arm does that the next does not**, now
                    # that both ask the dataset. With a dataset read, the
                    # two differ in one thing: this one does not ask
                    # `_pixels_are_elsewhere`, so a dataset with no pixel
                    # element that names a Pixel Data Provider URL under a
                    # syntax pydicom decodes reads as None here, as it did
                    # before #1093. Since #1097 ingest refuses such a file
                    # (`io_handlers._refuse_pixels_held_elsewhere`), and
                    # the export fails one an older store holds, after
                    # this read answers None; the read itself is kept.
                    # With no dataset -- `dcmread` itself raised one of
                    # these two classes -- this one returns None and the
                    # next raises. That too is as it was, deliberately at
                    # the time: a different failure from a failed decode.
                    # No file is known to reach it; a patched `dcmread`
                    # pins it.
                    if ds is not None and _holds_a_pixel_element(ds):
                        raise
                    return None
                except Exception:
                    # The same question, for every other class (#1093). A
                    # dataset that was read and holds no pixel element has
                    # no pixels whatever was raised on the way to finding
                    # that out: under a transfer syntax no decoder
                    # implements pydicom raises `NotImplementedError`
                    # before it looks for the element, and a report in
                    # such a file failed its export over pixels it does
                    # not hold.
                    #
                    # **Unless its pixels are elsewhere.** A JPIP
                    # Referenced image has no pixel element either, and
                    # pydicom has no decoder for its syntax, so it arrives
                    # here looking like that report. It is refused as it
                    # was before #1093, by two facts about the dataset
                    # (`_pixels_are_elsewhere`): nothing about a file that
                    # names a provider URL or a JPIP Referenced syntax
                    # moved with this arm.
                    #
                    # Never the message. Until #1093 this arm returned None
                    # for any failure whose text held "no pixel data", and
                    # a file can write its own text there: pydicom quotes
                    # the Photometric Interpretation and the Transfer
                    # Syntax UID it refuses, and an `OSError` repeats the
                    # path. A file holding Pixel Data that failed to decode
                    # read as an instance without pixels.
                    #
                    # `ds is None` raises here, unlike the arm above: no
                    # dataset was read, so there is nothing to ask, and a
                    # source that is there and cannot be opened is a
                    # failure the caller hears about.
                    if (ds is not None and not _holds_a_pixel_element(ds)
                            and not _pixels_are_elsewhere(ds)):
                        return None
                    raise

            except Exception as e:
                # No second decoder here: a fallback at this point would
                # read files ingest refuses. The file arm decodes through
                # `io_handlers._decode_pixels`, which asks imagecodecs
                # itself, after pydicom and after pydicom's validation,
                # and refuses in words that already carry "imagecodecs
                # could not decode it either: <why>".
                # Try to get Transfer Syntax UID for better debugging
                ts_uid = "Unknown"
                if ds is not None and hasattr(ds, "file_meta"):
                    ts_uid = getattr(ds.file_meta, "TransferSyntaxUID", "Unknown")

                # The advice names a remedy for a decoder that is missing,
                # so it is decided from what is missing and never from the
                # failure's words (#623): a message that says "decompress"
                # is not an installation with a decoder absent, and a file
                # refused on what it holds is not helped by installing
                # anything.
                missing = (_missing_decoder_words(e, ds) if decoder_asked
                           else None)
                if missing is not None:
                    raise RuntimeError(
                        f"Failed to decompress pixel data for instance {self.sop_instance_uid} "
                        f"(Transfer Syntax: {ts_uid}).\n"
                        f"Underlying Error: {describe_exception_without_paths(e)}\n"
                        f"Missing image codecs: {missing}"
                    ) from e

                # Everything that is left: `dcmread` failed, or a file
                # holding a pixel element did not decode.
                #
                # Both messages here name the instance, never the source
                # file, and spell `e` without paths. They reach the
                # export's `ERROR` row, the compliance report and
                # `ExportError` whole, a source tree is often named for
                # the patient, and an `OSError` from the read repeats the
                # path in its own `str()` -- so a path in the message
                # would name the patient in an anonymized session's report.
                # `Pixel Loader failed for <uid>` above does the same.
                raise RuntimeError(
                    f"Lazy load failed for instance {self.sop_instance_uid}: "
                    f"{describe_exception_without_paths(e)}"
                ) from e

        raise FileNotFoundError(f"Pixels missing and file not found: {self.file_path}")

    def unload_waveform_data(self) -> bool:
        """Clear cached waveform samples to free memory.

        It unloads only when the store holds the samples to read them back
        from. Unlike for `unload_pixel_data`, a source file alone is not
        enough.

        Returns:
            bool: True if unloaded (or already absent). False if unsafe,
            that is, if the samples are in memory only and nothing could
            reload them.
        """
        # Narrower than `unload_pixel_data` on purpose: `get_waveform_data`
        # has no file fallback (cached array, else loader, else None), so
        # accepting `file_path` would report a safe unload and then hand
        # back None forever.
        if self.waveform_array is None:
            return True

        if self._waveform_loader:
            self.waveform_array = None
            return True
        return False

    def get_waveform_bytes(self) -> Optional[bytes]:
        """Return the original Waveform Data (5400,1010) bytes, undecoded.

        The DICOM export writes these back verbatim, so a DICOM to DICOM round
        trip is byte-exact. They are not cached, so an instance does not hold
        both the bytes and the decoded array.

        Returns:
            Optional[bytes]: Raw sample bytes, or None when this instance
            has no waveform or its samples are not backed by the sidecar.
        """
        loader = self._waveform_loader
        if loader is None or not hasattr(loader, "read_raw"):
            return None
        return loader.read_raw()

    def get_waveform_data(self) -> Optional[np.ndarray]:
        """Return decoded waveform samples, loading from the sidecar if needed.

        Returns:
            Optional[np.ndarray]: int16 array of shape
            (num_samples, num_channels), or None if this instance has no
            waveform.
        """
        if self.waveform_array is not None:
            return self.waveform_array

        if self._waveform_loader is not None:
            self.waveform_array = self._waveform_loader()
            return self.waveform_array

        return None

    def _write_int_if_changed(self, tag: str, value: int) -> bool:
        """Write an integer descriptor only when it actually differs.

        The stored value is parsed the way the geometry resolver parses it,
        so `"3"` equals `3`. Call only while holding `PIXEL_STATE_LOCK`.

        Args:
            tag (str): The descriptor's tag.
            value (int): The value it should hold.

        Returns:
            bool: True when it wrote.
        """
        # Not an optimisation: `set_attr` bumps `_revision`, so an
        # idempotent write would dirty the instance and have the next
        # `save()` rewrite an unchanged row.
        if declared_int(self.attributes, tag) == value:
            return False
        # `DicomItem.set_attr`, never `self.set_attr`. Both helpers run
        # under `PIXEL_STATE_LOCK` -- `set_pixel_data` holds it across its
        # descriptor writes, `_publish_loaded_frame` across the relabel --
        # and `Instance.set_attr` takes that plain lock for a described
        # tag, so reaching it here deadlocks on our own hold. The
        # descriptors a set writes describe the array it is setting;
        # there is nothing to reconcile.
        DicomItem.set_attr(self, tag, value)
        return True

    def _write_str_if_changed(self, tag: str, value: str) -> bool:
        """Write a string descriptor only when it actually differs.

        Compared by `pixel_geometry._cs_spelling` (#1084). Call only while holding
        `PIXEL_STATE_LOCK`.

        Args:
            tag (str): The descriptor's tag.
            value (str): The value it should hold.

        Returns:
            bool: True when it wrote.
        """
        raw = self.attributes.get(tag)
        # The one Code String spelling (`pixel_geometry._cs_spelling`,
        # #1084), never a second one: `str.upper()` folds `ß` to `SS`, so
        # it read two labels the spelling tells apart as one. Text only.
        # A `bytes` label held compares unequal on purpose: the callers
        # write the decoder's label because the samples changed, and a
        # relabel after a conversion is a new label, not a respelling of
        # one written as held (owner ruling of 2026-10-11).
        if (isinstance(raw, str) and isinstance(value, str)
                and _cs_spelling(raw) == _cs_spelling(value)):
            return False
        # `DicomItem.set_attr`: see `_write_int_if_changed`.
        DicomItem.set_attr(self, tag, value)
        return True

    def _relabel_to_decoded_colour(self, label: str) -> None:
        """Relabel the instance after `get_pixel_data()`'s decode converted.

        Only when the instance already carries a PhotometricInterpretation:
        sets it to `label`, advancing the revision if the value changes, so
        converted bytes are not returned or exported under the label they
        were converted from. A bare `Instance(file_path=...)` gets no label
        added. Call only from
        `_publish_loaded_frame`, under `PIXEL_STATE_LOCK`, on its publishing
        branch.

        Args:
            label (str): The colour space the decoder converted to.
        """
        # The decoder says it converted: the handler by relabelling its
        # dataset (8-bit YBR_FULL JPEG-LS, J2K YBR_RCT/ICT), pydicom in its
        # decoder's meta (8-bit YBR sources). Every read arm relabels
        # through here, and `_apply_redaction_outcomes` is the one other
        # writer of this label beside a new frame, under the same lock.
        # After `ingest()` the label is RGB already, so this matters for
        # hand-built graphs. A lone PhotometricInterpretation beside no
        # Rows would be a write no read makes. Takes no lock of its own: the
        # caller holds a plain `threading.Lock`, which a second acquire
        # would deadlock. A `set_pixel_data()` that landed during the load
        # has filled the slot, so the caller does not relabel and the set
        # keeps its label.
        if "0028,0004" in self.attributes:
            self._write_str_if_changed("0028,0004", label)

    def _publish_loaded_frame(self, arr: np.ndarray,
                              relabel: Optional[str] = None,
                              capture=None) -> np.ndarray:
        """Cache the frame a read arm loaded, unless a set got there first.

        Under `PIXEL_STATE_LOCK`: publishes `arr` only while `pixel_array`
        is still empty and the capture still describes the instance, and
        otherwise returns what is resident. Publishing relabels to
        `relabel` when given and clears the unwritten flag, since the
        resident array is then what is stored.

        Args:
            arr (np.ndarray): The frame the read arm loaded.
            relabel (Optional[str]): The colour space the decode converted
                to, written only when this read publishes.
            capture (Any): The loader the sidecar arm read `arr` through,
                or the file arm's `_FileReadCapture`; anything with a
                `describes(instance)` method, or None.

        Returns:
            np.ndarray: The published frame, the resident array a set put
            there first, or `_STALE_CAPTURE` when a descriptor edit
            landed during the read (the sidecar arm reads again, the
            file arm reinterprets its decode under the new
            descriptors).
        """
        # The read arms load with no lock held, since a decode can take
        # seconds and `PIXEL_STATE_LOCK` is a leaf held for microseconds.
        # Publishing unconditionally would let a `set_pixel_data()` that
        # landed during the load be overwritten by the stale stored frame
        # and marked written, so a later `unload_pixel_data()` would drop
        # the only copy.
        #
        # **The predicate is the slot**, not the unwritten flag and not the
        # revision. The flag stays set after a `discard_pixel_data()`, and
        # the read that follows must publish. The revision moves on every
        # `set_attr`, every PHI status and the relabel, none of which makes
        # the loaded frame wrong, so a revision guard would refuse to cache
        # under an audit running on another thread. The capture is the one
        # other predicate: a descriptor edit during the read is the only
        # change that makes the frame wrong, and nothing else moves it. It
        # is asked under the leaf, since asked outside it an edit between
        # the answer and the publish is the same window.
        with PIXEL_STATE_LOCK:
            if self.pixel_array is None:
                # The capture guard, under the leaf: one `dict()`
                # copy and six `int()`s -- no log, no sqlite, no frame
                # write, no lock -- so the leaf stays a leaf. It asks
                # whether the six descriptors the frame was read by are
                # still the instance's, which nothing but a descriptor
                # edit moves; that is why it is not the revision guard
                # the docstring rejects. `describes()` can raise here --
                # a bypass wrote a descriptor that does not parse -- and
                # that refusal surfaces as the caller's `RuntimeError`
                # with the slot still empty and the lock released by the
                # `with`.
                describes = getattr(capture, "describes", None)
                if describes is not None and not describes(self):  # pylint: disable=not-callable
                    return _STALE_CAPTURE
                if relabel is not None:
                    self._relabel_to_decoded_colour(relabel)
                self.pixel_array = arr
                # A fresh read from the store or the file: the resident
                # array now IS what is stored, so it is freeable again.
                self._pixel_array_unwritten = False
                return arr
            return self.pixel_array

    @staticmethod
    def _accepted_pixel_array(array: np.ndarray) -> np.ndarray:
        """The array as the sidecar will hold it, or a `ValueError`.

        Accepts unsigned and signed integers of 1, 2, 4 or 8 bytes, `bool`,
        and the float dtypes named in `SIDECAR_DTYPE_NAMES`. A non-native
        byte order is converted to native: the result is then a **copy**,
        so a caller who later mutates the big-endian original in place no
        longer reaches the frame the instance holds.

        Args:
            array (np.ndarray): The array a caller handed to
                `set_pixel_data()`.

        Returns:
            np.ndarray: `array`, or a native-byte-order copy of it.

        Raises:
            ValueError: For any other dtype (`complex64`, `object`,
                strings, structured and void dtypes, datetimes, `float128`).
        """
        # The accepted set is stated positively, never as a deny-list: a
        # deny-list is wrong the moment numpy adds a kind, in the direction
        # that stores a frame nothing can decode. So `float128` needs no
        # clause: it is kind 'f' and absent from `SIDECAR_DTYPE_NAMES`.
        # The three clauses are the three channels the sidecar decodes by:
        # 'u'/'i' at 1, 2, 4 or 8 bytes is the domain of
        # `_INTEGER_DTYPE_BY_BITS` (one statement, not two that drift);
        # 'b' and the float names ride the dtype carrier. Anything else
        # round-trips wrongly (`complex64` would record no carrier, declare
        # BitsAllocated 128 and reload as uint16). Byte order is normalised
        # rather than refused because the sidecar stores raw bytes and the
        # loader reads them native-order.
        dtype = array.dtype
        accepted = (
            (dtype.kind in ('u', 'i') and dtype.itemsize in (1, 2, 4, 8))
            or dtype.kind == 'b'
            or (dtype.kind == 'f' and dtype.name in SIDECAR_DTYPE_NAMES))
        if not accepted:
            raise ValueError(
                f"set_pixel_data() cannot take a {dtype.name} array: the "
                f"sidecar stores raw bytes and decodes them from "
                f"BitsAllocated, PixelRepresentation and the dtype carrier, "
                f"which between them name unsigned and signed integers of 1, "
                f"2, 4 or 8 bytes, bool, and float16/float32/float64 -- and "
                f"nothing else. Accepting this array would have stored bytes "
                f"no reload could name, and handed back a different array "
                f"than the one given. Convert to one of those dtypes first, "
                f"deliberately, so the conversion is yours rather than this "
                f"library's.")

        # Byte order last, and only for what passed: `astype` copies the
        # whole frame, so normalising first would copy a large refused
        # array before rejecting it.
        if dtype.byteorder not in ('=', '|'):
            array = array.astype(dtype.newbyteorder('='))
        return array

    def set_pixel_data(self, array: np.ndarray):
        """
        Sets the pixel array and updates the descriptors that describe it.

        The instance's own attributes decide what each axis of the array
        means, not the array's shape, because `(frames, rows, cols)` and
        `(rows, cols, samples)` are the same rank. The array decides how
        *large* each axis is.

        It updates these tags, each only when the value actually changes:

        - Rows (0028,0010)
        - Columns (0028,0011)
        - SamplesPerPixel (0028,0002)
        - NumberOfFrames (0028,0008), if > 1 or already declared
        - PhotometricInterpretation (0028,0004), only to correct an
          outright contradiction -- YBR_FULL and MONOCHROME1 survive
        - PlanarConfiguration (0028,0006), only when colour and undeclared
        - BitsAllocated (0028,0100), from the array's itemsize
        - PixelRepresentation (0028,0103), from the array's dtype kind:
          1 for signed integers, 0 for unsigned and bool. Left alone
          for a float array, because PS3.5 Section 8.2 forbids it
          beside a float pixel element and the export deletes it
          there.

        A genuinely ambiguous shape is **accepted** with a WARNING, so a
        hand-built graph can take pixels before its attributes (for
        `DicomExporter.write_tree()`). The export worker refuses the same
        geometry.

        The prior value, or absence, of each descriptor that it can write is
        recorded once, at the first replacement since the array was last
        written. A later set keeps that first record. The record is kept
        until the array is written (by a save or by redaction), or until
        `discard_pixel_data()` puts it back. Until the array is written,
        `unload_pixel_data()` refuses to drop it.

        Args:
            array (np.ndarray): The pixel data to set. It can be 1D, 2D, 3D,
                or 4D.

        Raises:
            ValueError: If the sidecar cannot round-trip `array.dtype`. The
                accepted set is unsigned and signed integers of 1, 2, 4 or
                8 bytes, `bool`, and `float16`/`float32`/`float64`.
                `complex64`, `object`, strings, structured and void dtypes,
                datetimes and `float128` are refused. Byte order is
                **normalised, not refused**, so a big-endian array is
                accepted and stored native-order. This check runs before
                any change, so a caught `ValueError` leaves the instance
                exactly as it was.
            ValueError: If the instance declares a SamplesPerPixel that no
                axis of `array` can carry, or if the rank is unsupported.
                **This one raises after** `pixel_array` **has been assigned.**
        """
        # **Before any mutation, and that is the whole of it.** The
        # assignment below is this method's first side effect and the
        # descriptor writes follow it, so a refusal raised part-way would
        # leave an instance describing an array it does not hold. Keep the
        # guard above the assignment: a refused dtype must leave the frame
        # as well as the attributes exactly as they were.
        #
        # The dtype check runs before the byte-order normalisation
        # deliberately, even though the normalisation reads as the
        # earlier step: the check is O(1) on `dtype`, and `astype` copies
        # the whole frame -- normalising first would fully copy a large
        # `complex64` array immediately before rejecting it.
        array = self._accepted_pixel_array(array)

        # From the record to the revision bump under `PIXEL_STATE_LOCK`,
        # so a save publishing the previous array sees this set whole or
        # not at all. The dtype guard and its copy stay
        # outside. Logged after release: the lock is a leaf, and a
        # logging handler takes its own.
        notes = []
        try:
            with PIXEL_STATE_LOCK:
                self._replace_pixel_array(array, notes)
        finally:
            for level, message, args in notes:
                getattr(get_logger(), level)(message, *args)

    def _replace_pixel_array(self, array: np.ndarray, notes: list) -> None:
        """`set_pixel_data()` from the record on; the caller holds the lock.

        Args:
            array (np.ndarray): The accepted array.
            notes (list): Collects log calls to make after the lock is
                released (`_defer`).
        """
        # What the descriptors held before this replacement, for
        # `discard_pixel_data()` to put back. After the dtype
        # guard, so a refused dtype records nothing and still leaves the
        # instance exactly as it was; before the assignment and every
        # descriptor write, so the SamplesPerPixel `ValueError` below --
        # raised after the assignment -- finds the record already in
        # place, and a write moved above it cannot slip in unrecorded.
        # Only when there is none: a second set before the array is
        # written keeps the first record, since the second set's "prior"
        # values describe pixels that were never stored.
        if self._pixel_descriptors_replaced is None:
            self._pixel_descriptors_replaced = {
                tag: self.attributes[tag] for tag in _SET_PIXEL_DATA_TAGS
                if tag in self.attributes}

        self.pixel_array = array
        # The resident array no longer matches anything on disk or in the
        # sidecar, and `_pixel_loader` is deliberately left pointing at
        # the frame it replaced -- so from here until something writes
        # these bytes, dropping the array would lose them.
        self._pixel_array_unwritten = True
        shape = array.shape

        geom = resolve_pixel_geometry(shape, self.attributes)

        if len(shape) == 1 and geom.evidence is GeometryEvidence.DECLARED:
            # A flat buffer the declared descriptors already describe:
            # reshape to them and write nothing back. The attributes are the
            # input to this reshape, so they need no correcting.
            expected = geom.frames * geom.rows * geom.cols * geom.samples
            if array.size > expected:
                # DICOM alignment padding.
                array = array[:expected]
            if geom.frames > 1:
                array = (array.reshape((geom.frames, geom.rows, geom.cols, geom.samples))
                         if geom.samples > 1
                         else array.reshape((geom.frames, geom.rows, geom.cols)))
            elif geom.samples > 1:
                array = array.reshape((geom.rows, geom.cols, geom.samples))
            else:
                array = array.reshape((geom.rows, geom.cols))
            self.pixel_array = array
            # Writes nothing back, but is still a change. This branch
            # returns before reaching any descriptor write, so without this
            # call no descriptor change dirties the instance, while
            # `self.pixel_array` has been replaced and the store's copy is
            # stale: an incremental `save_all` would skip the instance.
            # The declared descriptors are the *input* to this reshape, so
            # nothing else here can notice.
            self.mark_modified()
            return

        if geom.evidence is GeometryEvidence.GUESSED:
            _defer(
                notes, "warning",
                "Pixel array shape %s for %s is ambiguous: it is equally a "
                "%d-frame %dx%d image and a %dx%d image with %d samples per "
                "pixel, and the instance declares neither SamplesPerPixel "
                "(0028,0002) nor NumberOfFrames (0028,0008) nor Rows/Columns "
                "to settle it. Reading it as %d samples per pixel. Set "
                "SamplesPerPixel before set_pixel_data() to make this "
                "explicit -- this call writes the guess into the instance's "
                "own descriptors, so a later export sees a declared geometry "
                "and writes it rather than refusing it.",
                tuple(shape), self.sop_instance_uid,
                shape[0], shape[1], shape[2],
                shape[0], shape[1], shape[2],
                geom.samples)

        self._write_int_if_changed("0028,0010", geom.rows)
        self._write_int_if_changed("0028,0011", geom.cols)
        self._write_int_if_changed("0028,0002", geom.samples)

        # An int, matching what `ingest_worker` stores, so the store holds
        # one spelling of the descriptor. A declared NumberOfFrames of 1 is not
        # the same as an absent one, so it is written back rather than
        # dropped once it exists.
        if geom.frames > 1 or "0028,0008" in self.attributes:
            self._write_int_if_changed("0028,0008", geom.frames)

        photometric = resolve_photometric_interpretation(
            self.attributes, geom.samples)
        if photometric is not None:
            self._write_str_if_changed("0028,0004", photometric)

        if planar_configuration_default(self.attributes, geom.samples):
            self._write_int_if_changed("0028,0006", 0)

        # The dtype of the frame now held, kept true here because the
        # sidecar decodes by it and no DICOM descriptor can tell a
        # 32-bit float frame from a 32-bit integer one. Written
        # for every floating-point array, float16 included -- the
        # sidecar is ours and holds what DICOM has no element for, and a
        # float16 array that reloads as `uint16` takes the export's
        # integer path and never files the DATA_LOSS row that says its
        # pixels could not be written.
        #
        # Kind `'b'` joins them, and is the only integer-kind dtype that
        # ever will. With the block below recording PixelRepresentation,
        # BitsAllocated and PixelRepresentation
        # together name every integer dtype the sidecar can hold exactly,
        # so a carrier for one of those would be a second answer to a
        # question the descriptors already answer -- and the
        # authoritative one, so a graph whose descriptors were later
        # corrected would decode against a stale carrier. `bool` is the
        # exception because no descriptor pair can name it: numpy
        # `bool_` and `uint8` both declare 8 and 0, so without the carrier
        # a mask set in memory would come back as `uint8`.
        #
        # It DELETES as well as writes. Replacing a float instance's
        # pixels with an integer array and leaving the carrier behind
        # would have the loader read those integers back as floats --
        # the same silent corruption arriving from the other direction.
        name = array.dtype.name if array.dtype.kind in ('f', 'b') else None
        if name in SIDECAR_DTYPE_NAMES:
            self.attributes[PIXEL_DTYPE_ATTR] = name
        else:
            self.attributes.pop(PIXEL_DTYPE_ATTR, None)

        # BitsAllocated stays derived from the array, deliberately, and is
        # not the same case as the geometry. The frames-vs-samples
        # question has no attribute-free answer; the storage width does --
        # `array.itemsize * 8` is exact. And the export writes
        # `arr.tobytes()`, so a BitsAllocated disagreeing with the array's
        # itemsize produces a file that cannot be decoded at all: "the
        # attributes win" is not an option here, because the attribute
        # cannot be honoured. SidecarPixelLoader also relies on this to
        # tell uint8 from uint16.
        bits = array.itemsize * 8
        previous = declared_int(self.attributes, "0028,0100")
        if self._write_int_if_changed("0028,0100", bits) and previous is not None:
            _defer(
                notes, "debug",
                "BitsAllocated for %s corrected from %s to %d by a %s pixel "
                "array.", self.sop_instance_uid, previous, bits, array.dtype)

        # PixelRepresentation, on exactly the argument the BitsAllocated
        # block above already makes. Without it `set_pixel_data(int16_array)`
        # would record a width of 16 and nothing about the sign, and the
        # sidecar would reload the frame as `uint16` (`-8` as `65528`).
        # The export writes `arr.tobytes()`, so a PixelRepresentation
        # disagreeing with the array cannot be honoured; "the attributes
        # win" is not one of the options here either. The writer derives
        # the element from `arr.dtype.kind` exactly as this does, and hands
        # a disagreeing declaration back on `ExportOutcome.corrections`.
        # This block is still not redundant: it is what keeps the *graph*
        # and the sidecar coherent, which is what decides the dtype a
        # reload returns.
        #
        # **Floats are deliberately excluded**, and left alone rather
        # than popped. PS3.5 Section 8.2 says Bits Stored, High Bit and
        # Pixel Representation *shall not be present* beside a float
        # pixel element, and the export's float arm already deletes all
        # three -- so writing a 0 here would be a write the export
        # immediately undoes, and the carrier (not this descriptor) is
        # what decodes a float frame on the way back in.
        if array.dtype.kind in ('i', 'u', 'b'):
            representation = 1 if array.dtype.kind == 'i' else 0
            previous = declared_int(self.attributes, "0028,0103")
            if (self._write_int_if_changed("0028,0103", representation)
                    and previous is not None):
                _defer(
                    notes, "debug",
                    "PixelRepresentation for %s corrected from %s to %d by a "
                    "%s pixel array.", self.sop_instance_uid, previous,
                    representation, array.dtype)

        # Unconditional, and separate from the conditional descriptor writes
        # above. The array's *contents* are part of what the store holds, and
        # they are invisible to every comparison in this method: a redacted
        # frame has exactly the Rows, Columns, SamplesPerPixel and
        # BitsAllocated of the frame it replaced, so "no descriptor changed"
        # is not "nothing changed". Dirtying only on a descriptor change
        # leaves an incremental `save_all` skipping the instance and the
        # redacted pixels never reaching the sidecar, so a compaction can
        # bring the pre-redaction pixels back. Setting pixel data is a mutation of what the
        # store holds, full stop; do not make that conditional on anything,
        # including object identity -- callers mutate arrays in place
        # (`RedactionService._redact_instance_pixels`), so identity does not
        # track content.
        self.mark_modified()


@dataclass(slots=True, eq=False)
class Series(TrackedEntity):
    """
    Groups Instances by Series Instance UID.
    Typically represents a single scan or reconstruction.

    Attributes:
        series_instance_uid (str): The unique identifier for the series.
        modality (str): The source's Modality as ingested (e.g., 'CT',
            'MR'). The export writes each instance's own `0008,0060`, after
            the configuration's rules, not this value (#869).
        series_number (int): The source's Series Number as ingested. The
            export writes each instance's own `0020,0011`, after the
            configuration's rules, not this value. The folder and WFDB
            record names read the same instance attribute (#869). An
            assignment to it changes no file and does not mark the
            instances edited.
        equipment (Optional[Equipment]): The equipment used for this series.
        instances (List[Instance]): List of instances belonging to this series.
    """
    series_instance_uid: str
    modality: str
    series_number: int
    equipment: Optional[Equipment] = None
    instances: List[Instance] = field(default_factory=list)

    #: The fields an assignment of which is a change: the fields the save
    #: writes to the series row. That is the Series UID, which the export
    #: stamps and the scan reads; `modality` and `series_number`, the
    #: source's values; and its equipment, which redaction matches on.
    #: Structure (`instances`) is not a value.
    _TRACKED_FIELDS: ClassVar[frozenset] = frozenset({
        "series_instance_uid", "modality", "series_number", "equipment"})

    #: The tracked fields whose change also marks every instance of the
    #: series modified (`_assign_tracked_field`). Not `series_number`
    #: (#869, owner ruling Q2): since the export writes each instance's
    #: own `0020,0011`, an edit of the Series' number changes nothing in
    #: any file and nothing a scan read, so staling the instances would
    #: send a run to REVIEW_REQUIRED (grade condition 8) over nothing.
    #: `modality` stays, although the export no longer writes it either
    #: (owner ruling M1 on #869); `equipment` stays because redaction
    #: matches on it.
    _CASCADING_FIELDS: ClassVar[frozenset] = frozenset({
        "series_instance_uid", "modality", "equipment"})

    def __setattr__(self, name, value):
        # `object.__setattr__`, never zero-argument `super()`: see
        # `Study.__setattr__` for why a slots dataclass cannot use it.
        if name in Series._TRACKED_FIELDS:
            _assign_tracked_field(self, name, value)
        else:
            object.__setattr__(self, name, value)

    def mark_subtree_persisted(self):
        """Marks this series and every instance beneath it as stored."""
        self._persisted_revision = self._revision
        for instance in self.instances:
            instance.mark_subtree_persisted()


@dataclass(slots=True, eq=False)
class Study(TrackedEntity):
    """
    Groups Series by Study Instance UID.
    Represents a single patient visit or examination.

    Attributes:
        study_instance_uid (str): The unique identifier for the study.
        study_date (Any): The date of the study.
        series (List[Series]): List of series belonging to this study.
        date_shifted (bool): Whether dates in this study have been shifted.
            `date_shift_vouches_for` answers whether *this* study date is
            one that the shift produced.
        study_time (Optional[str]): A time of the study that a caller may
            hold here. Ingest never sets it. The store has no column for it
            (it reads None after a reopen). No export writes it: each file
            carries its own instance's Study Time `(0008,0030)` (#953), as
            it carries its own Series Number and Modality. Assigning it
            is not a change to the study (#988): it moves no revision and
            leaves a recorded PHI status current.
    """
    study_instance_uid: str
    study_date: Any
    series: List[Series] = field(default_factory=list)
    date_shifted: bool = False
    study_time: Optional[str] = None

    # What a `SHIFT_DATE` on this study's own date produced, as the DA
    # string. The same self-invalidating shape as
    # `DicomItem._shifted_dates`, sized for the one value a `Study`
    # owns, and reached through the same two method names -- two
    # entities, one question, one vocabulary.
    #
    # `date_shifted` beside it is **not** redundant, and neither is
    # enough alone. The flag says a de-identifying shift ran on this
    # study, which is the honest entity-level question and the one
    # `exporters/wfdb.py` asks before letting the header say
    # "de-identified start date"; the record says *what the shift
    # produced*, which is what tells a fresh original written into
    # `study_date` from the shift's own output. Together they are
    # unambiguous, and that is why the study half needs no
    # `shift_provenance` column of its own the way the instance half
    # does: `True` with no record means "shifted by a store written
    # before per-value records, value unknowable".
    #
    # Private, and `init=False`, so no frozen-surface pin moves and the
    # positional constructor order is untouched.
    _shifted_study_date: Optional[str] = field(
        default=None, init=False, repr=False)

    #: The fields an assignment of which is a change: what the
    #: export writes from the study and a scan reads on it. Not
    #: `date_shifted` or `_shifted_study_date`, which only remediation
    #: writes, beside its own `mark_modified()`; not `series`, structure.
    #: Not `study_time` either (#988, owner ruling X10-Q7): no export
    #: writes it (since #953), no scan reads it and no save stores it.
    #: Tracked, assigning it staled the Study and graded
    #: REVIEW_REQUIRED under condition 8 over an export it never
    #: reached, and the `audit()` that line asks for read nothing new.
    #: Put it back here only with a reader or a writer that makes it
    #: content.
    _TRACKED_FIELDS: ClassVar[frozenset] = frozenset({
        "study_instance_uid", "study_date"})

    def __setattr__(self, name, value):
        # The datetime boundary, and it is one spelling on purpose: the
        # dataclass __init__ assigns through here too, so the
        # constructor and a later `study.study_date = ...` refuse
        # identically, and nothing needs a second check downstream.
        # `isinstance` alone would not do -- `datetime` *is* a `date` --
        # which is also why every legitimate value still passes.
        #
        # Refused rather than truncated to `.date()`: a silently
        # discarded time-of-day is a quiet lossy normalisation, and the
        # half being discarded has a home of its own. A `datetime` let in
        # would round-trip through the store as the ISO string
        # `isoformat()` writes -- `date.fromisoformat` rejects the 'T' --
        # and export as a ten-plus-character (0008,0020), which PS3.5
        # Table 6.2-1 fixes at eight digits.
        if name == "study_date" and isinstance(value, datetime):
            raise TypeError(
                "Study.study_date holds a date, not a datetime: call "
                ".date() on it, and put the time of day in Study Time "
                "(0008,0030) on each of the study's instances instead. A datetime "
                "here comes back from the store as an ISO string and "
                "exports as an illegal DA value.")
        # ...and the DA-string boundary, for the same reason. Hydration
        # turns a DA value into a `date`, so a DA-spelled string left as a
        # string here would make `export_folder_names` -- which builds the
        # directory with `str(study.study_date or "NoDate")`, not
        # `format_study_date` -- file one study under `Study_20240115_`
        # fresh and `Study_2024-01-15_` reloaded. The *element* would not
        # diverge, because both export paths render a `date` as
        # `YYYYMMDD`; only the folder would.
        #
        # Normalised at assignment rather than at the folder: routing
        # `export_folder_names` through `format_study_date` would rename
        # every *ingested* study's directory. Refusing the string instead would break
        # `DicomBuilder.add_study`'s own documented example. This is the
        # one option that leaves `study_date` a single type everywhere,
        # which is `_as_loaded_date`'s stated goal for the other half of
        # the same round trip.
        if name == "study_date":
            value = normalize_study_date(value)
        # `object.__setattr__`, not zero-argument `super()`:
        # `@dataclass(slots=True)` builds a *new* class, so the closure
        # cell zero-arg super() reads still names the discarded one and
        # every assignment raises "obj must be an instance or subtype".
        # Compared after normalising, so the DA string of the date a
        # study holds is not an edit of it.
        if name in Study._TRACKED_FIELDS:
            _assign_tracked_field(self, name, value)
        else:
            object.__setattr__(self, name, value)

    def record_date_shift(self, value) -> None:
        """Records that a `SHIFT_DATE` on this study produced `value`.

        It is stored as the DA string, which is the form in which the graph
        compares a Study's date. So a `date` and its string cannot disagree.
        Unlike `DicomItem.record_date_shift`, it takes one value and no tag,
        because a `Study` owns exactly one date.

        Args:
            value (Any): The shifted date, as a `date` or a DA string.
        """
        from .io_handlers import format_study_date  # pylint: disable=import-outside-toplevel
        self._shifted_study_date = format_study_date(value) or None

    def date_shift_vouches_for(self, value) -> bool:
        """Whether `value` is the date a shift on this study produced.

        Args:
            value (Any): The date the study holds now, as a `date` or a DA
                string.

        Returns:
            bool: False with no record. Also False as soon as `study_date`
            stops holding what the shift wrote, so a new original date
            assigned to `study_date` is scanned again.
        """
        if not self._shifted_study_date:
            return False
        from .io_handlers import format_study_date  # pylint: disable=import-outside-toplevel
        return format_study_date(value) == self._shifted_study_date

    def mark_subtree_persisted(self):
        """Marks this study and every series beneath it as stored."""
        self._persisted_revision = self._revision
        for series in self.series:
            series.mark_subtree_persisted()


#: The two ways a patient's pseudonym and date offset can be derived,
#: stored verbatim in `patients.jitter_scheme`. Spelled here rather than
#: in `privacy.py`, which derives them, because `Patient` carries one as
#: its default and `privacy` imports this module. The strings are a store
#: format: renaming one reclassifies every row that holds it.
JITTER_SCHEME_KEYED = "keyed-hmac-v1"
JITTER_SCHEME_UNKEYED = "unkeyed-sha256"


#: The prefix of the `patient_id` that ingest gives a subject whose files
#: carry no usable Patient ID: `NO_PATIENT_ID_PREFIX + <StudyInstanceUID>`.
#:
#: **The backslash is the point.** It is DICOM's value delimiter, so
#: pydicom reads a Patient ID that holds one as a `MultiValue`, and ingest
#: refuses a multi-valued Patient ID. So no single-valued Patient ID read
#: from a file can equal a key built on this prefix. No placeholder string
#: (`UnknownPatient`, `''`) could promise that, because a real Patient ID
#: `UnknownPatient` can exist, and it would merge with every ID-less file.
#:
#: The key is not `ANON_`-shaped, so `_is_replacement_id` and
#: `canonical_patient_key` treat it as an original. Its date offset is the
#: pseudonym it would be replaced by, under the project secret, and the key
#: is never replaced. The key never leaves the store, because every writer
#: reads `exported_patient_id`. It embeds the **source** Study Instance UID,
#: and it stays anchored there whatever a later UID replacement does to the
#: study.
#:
#: `is_synthetic_patient_id` is the only test for it. Do not spell the
#: prefix anywhere else.
NO_PATIENT_ID_PREFIX = "\\no-patient-id\\"


def is_synthetic_patient_id(value) -> bool:
    """Whether `value` is the key ingest gave a subject with no Patient ID.

    Args:
        value (Any): A `patient_id`.

    Returns:
        bool: True for a string that starts with `NO_PATIENT_ID_PREFIX`.
    """
    return isinstance(value, str) and value.startswith(NO_PATIENT_ID_PREFIX)


def exported_patient_id(patient) -> str:
    """The Patient ID a writer puts in a file for `patient`.

    It is `''` for a subject whose files carried no Patient ID (what the
    source had, under `KEEP` and `REPLACE` alike). Otherwise it is
    `patient.patient_id`. Every output path reads the Patient ID through
    this function: the stamp, the folder name, the WFDB record name and the
    instance copies. So the synthetic key, and the source Study Instance UID
    inside it, never reach an exported file or path.

    A plugin exporter (`exporters.register`) does not call it. Since 1.1
    (#783) the export applies this rule before a plugin's `write` gets the
    dataset, and `ExportItem.patient_id` holds what this function returns.
    This function is documented but internal (tier 2).

    Args:
        patient (Patient): The patient being written.

    Returns:
        str: The Patient ID to write, or `''` for a synthetic key.
    """
    pid = patient.patient_id
    return "" if is_synthetic_patient_id(pid) else pid


@dataclass(slots=True, eq=False)
class Patient(TrackedEntity):
    """
    Root of the object hierarchy. Groups Studies by Patient ID.

    Attributes:
        patient_id (str): The primary patient identifier.
        patient_name (str): The patient's name.
        studies (List[Study]): List of studies belonging to this patient.
    """
    patient_id: str
    patient_name: str
    studies: List[Study] = field(default_factory=list)
    # How this patient's pseudonym and date offset are derived. Keyed
    # (under the store's project secret) unless the store classed the
    # patient as de-identified under the earlier unkeyed scheme when it
    # was opened, in which case the patient keeps that scheme so its
    # dates never carry two offsets. Fixed at open by `SqliteStore`, never re-derived from
    # the entity: once a keyed shift is saved, "has a shifted date" is
    # true of keyed patients too, so only a class fixed before any keyed
    # work can tell the two apart.
    #
    # Every clone of a Patient has to copy it -- `_make_lightweight_copy`
    # above all, or every scan worker sees a legacy patient as keyed and
    # gives it a second offset. Private and `init=False`, so no
    # frozen-surface pin moves and the positional constructor is intact.
    _jitter_scheme: str = field(
        default=JITTER_SCHEME_KEYED, init=False, repr=False)

    #: The fields an assignment of which is a change: what the
    #: export writes from the patient and a scan reads on it. Not
    #: `_jitter_scheme`, fixed by the store at open; not `studies`.
    _TRACKED_FIELDS: ClassVar[frozenset] = frozenset({
        "patient_id", "patient_name"})

    def __setattr__(self, name, value):
        # `object.__setattr__`, never zero-argument `super()`: see
        # `Study.__setattr__` for why a slots dataclass cannot use it.
        if name in Patient._TRACKED_FIELDS:
            _assign_tracked_field(self, name, value)
        else:
            object.__setattr__(self, name, value)

    def mark_subtree_persisted(self):
        """Marks this patient and every study beneath it as stored."""
        self._persisted_revision = self._revision
        for study in self.studies:
            study.mark_subtree_persisted()


def _assign_tracked_field(entity, name, value) -> None:
    """Assign a tracked field, and record the change when it is one.

    `Patient`, `Study` and `Series` route the fields the save writes for
    them through here (their `_TRACKED_FIELDS`), and `Instance` its
    `sop_instance_uid`. A change advances `_revision`, so a PHI status
    recorded before it goes stale and the next save writes the row. A
    change to a field in `Series._CASCADING_FIELDS` also marks each of the
    series' instances modified, except while `PASS_WRITING` is set. The first assignment into an empty slot, and an assignment of
    the value already held, are not changes.

    Args:
        entity (TrackedEntity): The entity being assigned to.
        name (str): The field name.
        value (Any): The value to assign.
    """
    # **The value first, then the revision.** A background `save()`
    # captures the revision before it reads the fields. Moved first, a save
    # between the two statements would capture the new revision, read the
    # old value and mark it persisted: the edit lost. Written first, a
    # racing save writes the new value at the old revision and the entity
    # stays unsaved -- `record_phi_status`'s order, for the same reason.
    # The dataclass `__init__` assigns each field once, into an unset slot;
    # pickle and deepcopy never come here (a slots dataclass restores with
    # `object.__setattr__`). Forward only, through `mark_modified()`: the
    # entity is never told it is saved or scanned.
    try:
        old = object.__getattribute__(entity, name)
    except AttributeError:
        object.__setattr__(entity, name, value)
        return
    object.__setattr__(entity, name, value)
    if old != value:
        entity.mark_modified()
        # A Series holds no PHI status of its own that survives a reopen,
        # and its instances bear it: an edit of a field in
        # `Series._CASCADING_FIELDS` makes their status stale. Not
        # `series_number`, which no file carries since #869 (see
        # `_CASCADING_FIELDS`). Patient and Study hold their own status and
        # grade on it. Not while a pass writes (`PASS_WRITING`): the pass
        # records what it wrote in each instance itself, and a cascade from
        # its own Series write would stale instances it had already
        # stamped, tripping grade condition 8.
        if (isinstance(entity, Series) and name in Series._CASCADING_FIELDS
                and not PASS_WRITING.get()):
            for instance in entity.instances:
                instance.mark_modified()


#: True while `Session.anonymize` applies a pass. The one
#: thing it changes: a Series field the pass writes does not mark the
#: series' instances changed, because the pass records each instance's
#: status after writing it (`_owner_stamps_copy` for the UID copies, the
#: stamp for its own findings) and a cascade landing after that would make
#: a status it had just recorded stale, tripping grade condition 8 on the
#: pass's own write. A user's edit after the pass is outside it and cascades.
#:
#: A `ContextVar`, not a module flag or a session attribute: the pass runs
#: in the thread that called `anonymize()`, and a concurrent edit from
#: another thread must still cascade. `apply_remediation` spawns no thread.
PASS_WRITING = contextvars.ContextVar("isocenter_pass_writing", default=False)
