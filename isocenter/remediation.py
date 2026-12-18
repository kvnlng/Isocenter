"""Apply the remediation proposals an audit raised.

`RemediationService` writes each `PhiFinding`'s proposal (replace, shift
a date, remove) onto the graph in memory, records an audit row per
remediation applied or declined, and settles each entity's PHI status
at the end of the pass. Nothing reaches disk here: the store holds the
result after the next save, and the files after `export()`.
"""
from typing import List, Optional, Tuple
from datetime import datetime, timedelta
from .parallel import progress_bar
from .entities import JITTER_SCHEME_KEYED, Instance, Patient, PhiStatus, Series, Study
from .config_manager import _refused_date_jitter
from .privacy import PhiFinding, PhiRemediation, canonical_patient_key
from .logger import describe_exception, get_logger

#: Every action type `_apply_single_remediation` emits, spelled once for
#: the report's evidence check: a session that anonymized must find at
#: least one of these in its audit summary to grade PASS. A spelling
#: missing here grades a clean run REVIEW_REQUIRED; the frozen-surface
#: tests hold this set equal to the words the arms write, and read it by
#: AST, so keep it a literal `frozenset({...})` of strings.
REMEDIATION_ACTION_TYPES = frozenset({
    "REMEDIATION_REPLACE",
    "REMEDIATION_SHIFT_DATE",
    "REMEDIATION_REMOVE",
})

#: A remediation that was proposed and did not run, so the value it
#: targeted is still in the graph and will reach the exported file.
#: One spelling for every declining path, not one per reason:
#: `audit_summary` counts action types, and a second spelling would split
#: one behaviour across two rows of the report's section 2. The reason
#: lives in the row's `details`.
#:
#: **Deliberately not in** `REMEDIATION_ACTION_TYPES`. That frozenset is
#: the ANONYMIZE evidence set `generate_report` checks; if a decline
#: counted as evidence, a run in which every remediation declined would
#: satisfy the check that exists to catch a run whose remediation rows
#: went missing.
REMEDIATION_DECLINED = "REMEDIATION_DECLINED"


def _count(number: int, singular: str, plural: str = None) -> str:
    """A number and its noun, agreeing: `"1 instance copy"`, `"2 instance
    copies"`.

    Used for every count in a `REMEDIATION_*` row or its log line.

    Args:
        number (int): The count.
        singular (str): The noun for a count of one.
        plural (str, optional): The noun for any other count. Defaults to
            `singular + "s"`; pass it for a noun that does not take `s`.

    Returns:
        str: `"<number> <noun>"`.
    """
    return f"{number} {singular if number == 1 else (plural or singular + 's')}"


class RemediationService:
    """Applies the remediation proposals the `PhiInspector` raised.

    Replaces, removes and date-shifts values on the graph in memory, and
    writes an audit row for each remediation applied or declined.
    `Session.anonymize()` builds one per pass and configures it through
    the private `_use_*` methods; a service used without them (hand-built
    findings) skips the checks that need the live graph.
    """

    def __init__(self, store_backend=None, date_jitter_config: Optional[dict] = None,
                 project_secret: Optional[bytes] = None,
                 uid_root: Optional[str] = None):
        """Initialize the remediation service.

        Args:
            store_backend (optional): The store the audit rows are written
                to (`log_audit`, `log_audit_batch`). None writes no rows.
            date_jitter_config (dict, optional): The date shift range,
                `{"min_days": ..., "max_days": ...}`, `min_days` not greater
                than `max_days`. Defaults to -365 to -1. A range the loader
                would refuse in a file raises `ValueError` (#731).
            project_secret (bytes, optional): The store's project secret,
                which keys the date offset and the UID and Patient ID
                checks. Required at use: a keyed date shift without one
                raises `RuntimeError`. `Session.anonymize()` always passes
                it.
            uid_root (str, optional): The configuration's `uid_root`
                (#858): a UID replacement is this store's only when it is
                minted under it (`_foreign_uid_refused`). None is `2.25.`.
        """
        self.logger = get_logger()
        self.store_backend = store_backend
        self.project_secret = project_secret
        self.uid_root = uid_root
        # Entities `_record_decline` named during the current pass;
        # reset by `apply_remediation` and read at its end.
        self._declined_entities: list = []
        # The copies an entity-level write reached this pass, `(id(instance),
        # tag) -> removed`, and the foldable instance findings waiting on
        # each (a REMOVE folds only where the owner removed).
        # Reset by `apply_remediation`; read by `_folds_into_owner`.
        self._owner_copies: dict = {}
        self._pending_folds: dict = {}
        # Judged here with the loader's words: `_get_date_shift` swapped a
        # reversed range silently, which was the defect (#731).
        reason = _refused_date_jitter(date_jitter_config)
        if reason is not None:
            raise ValueError(f"RemediationService: {reason}")
        self.jitter_config = date_jitter_config or {"min_days": -365, "max_days": -1}

    def apply_remediation(self, findings: List[PhiFinding]):
        """Apply the remediation proposal of each finding, as one pass.

        Findings without a proposal are skipped. Findings on the same
        attribute (`_remediation_key`) are decided once, by the first that
        does not decline: applied, folded or satisfied (#636). Entity-level
        findings (Patient, Study, Series) run first; an instance finding on
        a copy an owner's write already reached is folded into that write
        rather than run. A raise is logged and recorded as a decline.

        Side effects: writes each value onto the graph in memory and marks
        the entities it changed modified; stamps each remediated entity
        REMEDIATED, then at the pass end demotes to IDENTIFIED any entity
        left REMEDIATED over something it declined or was never handed
        (`_settle_statuses`); writes one audit row per remediation applied
        or declined, in one batch at the end, when a store backend is set.

        Args:
            findings (List[PhiFinding]): The findings whose proposals to
                apply.

        Returns:
            int: How many remediations were applied. Failures are logged and
            excluded, so this is a count of what actually changed.
        """
        processed_entities = set()  # To avoid double-processing if multiple findings point to same entity/attr
        audit_buffer = []
        self._declined_entities, self._satisfied_keys = [], set()
        self._owner_copies, self._pending_stamps = {}, {}
        # Entity-level findings first, everything else after in its own
        # relative order. The owner's write has to land before the
        # instance findings on the same copies are judged, or which value
        # an instance keeps depends on the order the caller handed the
        # findings in. Stable, so the deepest-first order of
        # private-sequence removals survives.
        findings = self._entity_findings_first(findings)
        self._pending_folds = self._foldable_instance_findings(findings)
        # Keys of the instance findings folded into an owner's write, so
        # a duplicate folds once.
        folded_keys = set()
        failures = 0
        # How many proposals actually reached
        # `_apply_single_remediation`, which is what the failure warning
        # below means by "of N". Its own counter, not
        # `failures + len(processed_entities)`: a decline is excluded
        # from `processed_entities`, so that sum is not the number
        # attempted.
        attempted = 0

        for finding in progress_bar(findings, desc="Anonymizing Metadata", unit="finding"):
            if not finding.remediation_proposal:
                continue

            # Deduping key: what is being changed, and where it lives.
            # `target_attr` is the attribute the proposal actually writes,
            # which is what "already handled" should mean; not
            # `field_name`, a display string that is "Unknown Tag" for
            # every unnamed config entry. `entity_path` is in the key
            # because a finding inside a sequence carries its instance's
            # UID, so two items holding the same tag would otherwise
            # collide. Shared with the scan tally. A satisfied key is done
            # too (#636); a decline claims no key, so the next one runs.
            key = _remediation_key(finding)
            if key in processed_entities or key in folded_keys or key in self._satisfied_keys:
                continue

            # Folded, not applied: an owner's write in this pass already
            # put its value on this copy, and running the instance's own
            # proposal would put a second one there. Stamped
            # REMEDIATED as its own success would have been, and inside
            # the loop, so the pass-end demotion below still takes an
            # instance that declined something else back to IDENTIFIED.
            # Not in `processed_entities`: that set is the applied count
            # `anonymize()` returns, and this finding applied nothing of
            # its own. The owner's audit row says it was folded.
            if self._folds_into_owner(finding):
                folded_keys.add(key)
                finding.entity.record_phi_status(PhiStatus.REMEDIATED)
                continue

            try:
                # Incremented before the call, not after it: a proposal
                # that raises was still attempted, and the warning below
                # divides failures by this.
                attempted += 1
                # Keyed on the *outcome*, not on "did not raise". A
                # declining path returns False, and adding its key would
                # count a remediation that did not happen as applied --
                # `anonymize()` prints that total -- and would suppress a
                # later finding against the same attribute, which the key
                # cannot tell apart because it carries no action type.
                if self._apply_single_remediation(finding, audit_buffer):
                    processed_entities.add(key)
            except Exception as e:
                failures += 1
                self._record_decline(finding, self._raised(finding, e), audit_buffer)

        if folded_keys:
            self.logger.info(
                f"{_count(len(folded_keys), 'instance-level finding')} folded "
                "into a patient's or study's remediation: the owner's value "
                "is already on the copies it reached.")

        # An entity that declined during this pass does not leave it
        # REMEDIATED, or the manifest would read `"anonymized": true` over
        # the declined value. Demoted here rather than by withholding the
        # stamp, because the success arm cannot know what a later proposal
        # on the same entity will do; the pass is the unit that can. Only
        # an entity the pass left REMEDIATED is touched: one that only
        # declined keeps whatever status it had. The manifest reads the
        # status rather than the audit trail's declines, so there is one
        # source for the answer.
        #
        # The same holds for what the pass was never handed: a raise is a
        # decline, and an entity the last audit raised more against than
        # the passes on it handled is demoted too, settled against the
        # scan tally. `_settle_statuses` says how.
        self._settle_statuses(findings, processed_entities | folded_keys)

        if self.store_backend and audit_buffer:
            self.logger.info(f"Flushing {len(audit_buffer)} audit logs...")
            self.store_backend.log_audit_batch(audit_buffer)

        if failures:
            self.logger.warning(
                f"{failures} of {attempted} "
                "remediations failed and were not applied. The values they "
                "targeted are still present.")

        return len(processed_entities)

    def _apply_single_remediation(self, finding: PhiFinding, audit_buffer: list = None):
        """Apply one finding's remediation proposal to its entity.

        Handles `REPLACE_TAG`, `SHIFT_DATE` (deterministic per patient) and
        `REMOVE_TAG`. On success the entity is marked modified and stamped
        REMEDIATED, a Patient, Study or Series field's new value is written
        to each instance's own copy of the tag, and the audit row is
        written. A proposal that cannot run writes a `REMEDIATION_DECLINED`
        row instead; one whose end state is already there writes no row
        and stamps the entity REMEDIATED.

        Args:
            finding (PhiFinding): The finding containing the proposal.
            audit_buffer (list, optional): Rows are appended here for one
                batched write; None writes each row at once.

        Returns:
            bool: True when the entity was actually changed. False on
            every declining path, and when the end state was already
            there. `apply_remediation` keys its dedup set and its
            returned count on this, so a decline neither counts as
            applied nor suppresses a later finding against the same
            attribute (the dedup key carries no action type).
        """
        proposal = finding.remediation_proposal
        entity = finding.entity

        if not entity:
            self.logger.warning(
                f"Finding for {
                    self._log_subject(finding)} has no entity reference. Skipping.")
            self._record_decline(
                finding,
                "no entity reference; the finding could not be resolved "
                "against the live graph",
                audit_buffer)
            return False

        action_type = ""
        details = ""

        if proposal.action_type == "REPLACE_TAG":
            # 1. A DicomItem: an Instance, or an item inside a sequence.
            # `_replace_on_item` decides what is written and whether the
            # target is still there to write it to. `details` None is a
            # decline, or the end state already there, which `_satisfied`
            # stamps. One call rather than the cases inline, so the
            # line-cited `mark_modified()` calls below do not move.
            if hasattr(entity, "set_attr"):
                details, declined = self._replace_on_item(entity, finding)
                if declined:
                    self._record_decline(finding, declined, audit_buffer)
                if details is None:
                    return self._satisfied(finding, declined)
                action_type = "REMEDIATION_REPLACE"

            # 2. A Python attribute (`Patient.patient_name`, `Study.study_date`).
            elif self._replace_attr_refused(entity, proposal) is None:
                setattr(entity, proposal.target_attr, proposal.new_value)
                # No `mark_modified()` here (#987): every field this arm may
                # write is a tracked one, so the assignment marks the entity.
                details = f"Remediated {
                    finding.entity_uid}: {
                    proposal.target_attr} -> {
                    proposal.new_value}"
                action_type = "REMEDIATION_REPLACE"

            else:
                # Asked again here for the reason rather than bound above
                # the arm: a line there would move the line-cited
                # `mark_modified()` calls.
                reason = self._replace_attr_refused(entity, proposal)
                self._log_refusal(
                    finding, reason)
                self._record_decline(finding, reason, audit_buffer)
                return False

        elif proposal.action_type == "SHIFT_DATE":
            patient_id = self._resolve_patient_id(entity, proposal)
            if not patient_id:
                self.logger.warning(f"Could not resolve PatientID for "
                                    f"{self._log_subject(finding)}. Skipping date shift.")
                self._record_decline(
                    finding, f"could not resolve a PatientID to seed the jitter for "
                    f"{proposal.target_attr}, so the date is unshifted", audit_buffer)
                return False

            # The scheme the scan recorded for this patient; a finding
            # built by hand carries none and is keyed, as every new
            # patient is.
            shift_days = self._get_date_shift(
                patient_id,
                (proposal.metadata or {}).get("jitter_scheme",
                                              JITTER_SCHEME_KEYED))
            new_date = self._shift_date_string(proposal.original_value, shift_days)
            moved = self._shift_target_moved(entity, finding, new_date)
            if moved:
                self._record_decline(finding, moved, audit_buffer)
                return False

            if new_date:
                if hasattr(entity, "set_attr"):
                    # Recorded **before** the write, not after.
                    # `anonymize()` does not drain the persistence manager,
                    # so a background `save()` can serialize this entity
                    # between the two statements. A stored value whose
                    # record did not reach the store is raised again on
                    # the next load and shifted twice; a stored record
                    # whose value did not reach the store is harmless,
                    # because the equality check fails and the old value
                    # is correctly raised. One ordering is recoverable and
                    # the other is not.
                    #
                    # Called bare, where the `else` below guards the same
                    # name with `hasattr`, and the asymmetry is
                    # deliberate: `set_attr` and `record_date_shift` are
                    # both `DicomItem`'s, so anything reaching this branch
                    # has the second method by having the first, and a
                    # guard here would turn a writer that lacked it into a
                    # silently unrecorded shift rather than an error. The
                    # `else` branch is reached by anything *without*
                    # `set_attr` -- `Study` on every shipped path, but any
                    # object carrying the names it writes by this arm's
                    # duck-typing -- so there a missing record skips.
                    entity.record_date_shift(proposal.target_attr, new_date)
                    entity.set_attr(proposal.target_attr, new_date)
                else:
                    # `Study`'s own one-value record, before the write
                    # for the same reason. `new_date` is already
                    # the value the entity will hold -- `Study` only
                    # normalises `study_date`, and `format_study_date`
                    # renders both spellings identically -- so recording
                    # it first is recording what is about to be written.
                    if hasattr(entity, "record_date_shift"):
                        entity.record_date_shift(new_date)
                    setattr(entity, proposal.target_attr, new_date)
                    if hasattr(entity, "mark_modified"):
                        entity.mark_modified()

                # Update tracking flag if it's a Study or Instance (or any entity with the flag)
                if hasattr(entity, "date_shifted"):
                    entity.date_shifted = True

                details = f"Date Shifted {
                    finding.entity_uid}: {
                    proposal.target_attr} ({shift_days} days)"
                action_type = "REMEDIATION_SHIFT_DATE"
            else:
                val_str = str(proposal.original_value).strip(
                ) if proposal.original_value is not None else ""
                if not val_str:
                    # The one non-success path that deliberately writes
                    # no decline row. An empty value is not retained PHI:
                    # there is nothing to shift and nothing left behind,
                    # so a row here would take the run to
                    # REVIEW_REQUIRED over a graph with nothing wrong in
                    # it.
                    self.logger.info(
                        f"Skipping jitter for empty date on {
                            self._log_subject(finding)} (Tag: {
                            proposal.target_attr})")
                    return False

                self.logger.warning(
                    f"Invalid date format for {
                        self._log_subject(finding)} (Tag: {
                        proposal.target_attr}); the value is left "
                    "unchanged")
                self._record_decline(
                    finding,
                    f"invalid date format for {proposal.target_attr}: "
                    f"{proposal.original_value!r}, so the value is "
                    f"unchanged",
                    audit_buffer)
                return False

        elif proposal.action_type == "REMOVE_TAG":
            # 1. A DicomItem.
            if hasattr(entity, "attributes") and isinstance(entity.attributes, dict):
                if self._holds_tag_to_remove(entity, proposal.target_attr):
                    self._record_what_is_left(entity, proposal.target_attr, None)
                    del entity.attributes[_canonical_tag(proposal.target_attr)]
                    # `attributes` is a plain dict, so `del` bumps no revision,
                    # unlike `set_attr`, and after a reload the REMEDIATED
                    # stamp below short-circuits on an unchanged status.
                    # Without this an already-saved instance reports no
                    # unsaved changes after its PHI is stripped, the next
                    # save skips it, and the identifier stays in the store.
                    entity.mark_modified()
                    details = f"Removed Tag {_tag_and_creator(proposal)} from {finding.entity_uid}"
                    action_type = "REMEDIATION_REMOVE"
                elif _canonical_tag(proposal.target_attr) in getattr(entity, "sequences", {}):
                    # A private sequence is a private tag, and the sweep
                    # asks for it by name. Without this arm the finding
                    # is filed, the report says the block was removed,
                    # and the exporter writes it anyway.
                    #
                    # Same `mark_modified()` reasoning as the attribute
                    # arm above: `del` on the dict bumps no revision, so
                    # without it the next save skips an instance whose
                    # private sequence was just stripped and the store
                    # keeps it.
                    #
                    # `action_type` stays `REMEDIATION_REMOVE`:
                    # `audit_summary` counts action types, and a second
                    # spelling would split one behaviour across two rows
                    # of the report's section 2. The `details` text
                    # carries the distinction.
                    self._record_sequence_taken(entity, proposal.target_attr)
                    del entity.sequences[_canonical_tag(proposal.target_attr)]
                    entity.mark_modified()
                    details = (f"Removed Sequence {proposal.target_attr} "
                               f"from {finding.entity_uid}")
                    action_type = "REMEDIATION_REMOVE"
            # 2. A Python attribute (`Patient`/`Study`/`Series` field).
            elif self._holds_attr_to_remove(entity, proposal.target_attr):
                # No `mark_modified()` here (#961): every field this arm may
                # clear is a tracked one, so the assignment marks the entity.
                setattr(entity, proposal.target_attr, None)
                details = f"Cleared Attribute {proposal.target_attr} on {finding.entity_uid}"
                action_type = "REMEDIATION_REMOVE"

        elif proposal.action_type == "REMOVE_ITEM":
            # Clean Structured Content's removal of a content item and all
            # it holds (#1139). `REMEDIATION_REMOVE`, for the reason the
            # private-sequence arm gives; the text names the concept code,
            # never the item's values.
            details, declined = self._remove_item(finding)
            if declined:
                self._record_decline(finding, declined, audit_buffer)
            if details is None:
                return self._satisfied(finding, declined)
            action_type = "REMEDIATION_REMOVE"

        if action_type:
            # A Patient, Study or Series field was written, so the same
            # value goes onto each instance's own copy of the tag. Here
            # and not in the arms above: the arms end in the three
            # line-cited `mark_modified()` calls, and this block sits
            # below all of them. Before the REMEDIATED stamp below, which
            # is only about `entity`; the instances keep their own status.
            wrote = self._write_to_instances(entity, proposal.target_attr)
            if wrote is not None:
                written, folds = wrote
                verb = ("removed from" if action_type == "REMEDIATION_REMOVE"
                        else "written to")
                details += f"; {verb} {_count(written, 'instance copy', 'instance copies')}"
                # Said on this row because the folded findings get no rows
                # of their own. Counted from the pass's pending set before
                # they run, so the row is complete when it is appended: no
                # row already in `audit_buffer` may be rewritten (the
                # frozen-surface Pin A).
                if folds:
                    details += (f"; {_count(folds, 'instance-level finding')} on this "
                                f"tag folded into it")
            # The instance holding a nested item this wrote. An item has
            # no link to its instance, so the instance is marked and
            # stamped here, or it would neither read REMEDIATED nor have
            # anything to save. The owner's `mark_modified()` looks
            # redundant beside the stamp below and is not: an owner
            # already reading REMEDIATED -- loaded that way, or stamped by
            # an earlier call and saved since -- short-circuits the stamp,
            # and then this is the only thing that makes the save write
            # the replacement inside it. Before the stamp, for the reason
            # the next comment gives.
            owner = self._instance_owners.get(id(entity))
            if owner is not None:
                owner.mark_modified()
            # Recorded after the change, never before: remediation modifies
            # the entity, so a status stamped first would name a revision
            # the entity immediately leaves behind and would read as
            # UNSCANNED the moment anyone asked.
            entity.record_phi_status(PhiStatus.REMEDIATED)
            if owner is not None:
                owner.record_phi_status(PhiStatus.REMEDIATED)
            self.logger.info(self._log_line(action_type, finding, wrote))
            if self.store_backend:
                if audit_buffer is not None:
                    # Five elements, including the `loss_scope` and
                    # `element_tag` slots no remediation ever fills:
                    # `log_audit_batch` takes one shape, not one of
                    # several.
                    audit_buffer.append(
                        (action_type, finding.entity_uid, details, None, None))
                else:
                    self.store_backend.log_audit(action_type, finding.entity_uid, details)
            return True
        else:
            # Every other non-success path above `return`s, so reaching
            # here with an empty `action_type` means one of five things:
            # a `REMOVE_TAG` on an instance's top-level copy of a tag the
            # export stamps from its owner, present or not, which is the
            # owner's to decide (handled first, below, and not counted in
            # what follows);
            # a `REMOVE_TAG` whose target is in neither `attributes` nor
            # `sequences`; a `REMOVE_TAG` against an entity with no
            # `attributes` dict *and* no matching Python attribute (the
            # arm at the bottom of that block is an `elif` on the outer
            # `hasattr`, so both fall past it); a `REMOVE_TAG` on a
            # `Patient` or `Study` field the exporter stamps that is
            # already None and on no instance beneath it, which the arm
            # above declines to write (`_holds_attr_to_remove`); or a
            # proposal carrying an action type this method does not
            # implement.
            #
            # Of the other four, the first and the third are the end
            # state REMOVE asks for,
            # already there: satisfied, not a decline, or
            # `anonymize(report)` handed one report twice would write a
            # decline row for every removal the first call made and grade
            # a clean graph REVIEW_REQUIRED. The other two decline.
            # `_remove_is_satisfied` says what "gone" means; any other
            # spelling -- `00080080`, `InstitutionName`, a Python
            # attribute the export never writes -- declines, because its
            # absence says nothing about the value.
            #
            # One `else` here rather than an `else` nested in the
            # `attributes` arm: nested, it would cover only the first of
            # the four, and neither the third, which arrives from the arm
            # below it, nor a fifth if one were ever added above.
            #
            # Absence is read on the object the session holds at the
            # finding's address, not on `entity`: a report kept across a
            # reopen points at objects its first pass cleaned, and read
            # there every removal of an unsaved pass would be satisfied
            # while the live graph still held it. On the session path the
            # findings are already bound to that object, so the two
            # differ only for an entity filed at another address.
            #
            # Before any of that, an instance's top-level copy of a tag
            # the export stamps from its owner (#764). The item arm above
            # left it alone (`_holds_tag_to_remove`), and its absence is
            # no end state either: the file carries the owner's value
            # whatever the instance holds. `_owner_stamps_copy` decides,
            # as it does for REPLACE and SHIFT, and its reason wins;
            # `_record_decline` routes the two that are not declines. Here
            # and not in the arm, which ends in a line-cited
            # `mark_modified()`.
            stamped = self._owner_stamps_removal(entity, finding)
            if stamped is not None:
                self._record_decline(finding, stamped, audit_buffer)
                return False
            subject = self._removal_subject(finding, entity)
            if self._remove_is_satisfied(subject, proposal):
                self.logger.info(
                    f"{proposal.target_attr} is not on "
                    f"{self._log_subject(finding)}; nothing to remove")
                return self._satisfied(finding, None)
            # Named apart only where the address changed the answer: the
            # entity reads the tag gone, and the object at its address
            # does not, or is not there. Every other decline keeps its text.
            if subject is not entity and self._remove_is_satisfied(entity, proposal):
                reason = (f"{proposal.action_type} on {proposal.target_attr}: "
                          f"the finding's {type(entity).__name__} is "
                          f"{self._STALE_REMOVAL} its address, so the tag's "
                          f"absence from it is no evidence the element is gone")
            else:
                reason = (f"{proposal.action_type} on {proposal.target_attr} "
                          f"matched no applicable arm for "
                          f"{type(entity).__name__}")
            self._record_decline(finding, reason, audit_buffer)
            return False

    #: The VRs whose value is bytes, so whose empty value is `b""`.
    #: `UN` included: pydicom accepts a str there without a word, but the
    #: element reads back as `b""` all the same, and the scan has to meet
    #: one spelling of empty. "OB or OW" is how the dictionary names the
    #: overlay and pixel-data tags that may be either.
    _BINARY_VRS = frozenset({"OB", "OD", "OF", "OL", "OV", "OW", "UN",
                             "OB or OW"})

    def _replace_on_item(self, entity, finding: PhiFinding
                         ) -> Tuple[Optional[str], Optional[str]]:
        """Apply a `REPLACE_TAG` proposal to a `DicomItem`.

        Checked in order:

        - **An owner-stamped copy** is decided by `_owner_stamps_copy`,
          whose reason wins; then a UID replacement that is not this
          store's declines (`_foreign_uid_refused`).
        - **EMPTY on a sequence clears its items.** A sequence already at
          zero items is satisfied.
        - **A target the item no longer holds declines**, rather than
          writing an element the graph no longer had. So does a value
          other than `""` aimed at a sequence.
        - **A value the tag's dictionary VR cannot hold declines** (a
          standard tag only; a private value is written as LO).
        - **EMPTY on a binary VR writes** `b""`. The VR is the item's
          recorded one for a private tag, the dictionary's otherwise, and
          the value's type only when neither knows.
        - **The SOP Instance UID under a UID replacement** moves the
          instance (`_take_sop_uid`, pixels unchanged) only while it
          still holds the scanned UID or already holds the replacement.
          At a UID this project minted (replaced or redacted) it is
          satisfied; at any other it declines, so a kept report cannot
          move a redacted instance back onto the unredacted export's UID.
          A `REPLACE` with a value writes the element alone.
        - **An instance's own element that already holds the value, with
          its remediation record to vouch for it, is satisfied**
          (`_replacement_already_there`, #952): the same findings handed
          twice write, count and log once. The SOP Instance UID at its
          replacement is one such element.

        A value write (not a sequence clear) is preceded by
        `_record_what_is_left`. Writes no audit row itself.

        Args:
            entity: The `DicomItem` (an Instance or a nested item).
            finding (PhiFinding): The finding holding the proposal.

        Returns:
            Tuple[Optional[str], Optional[str]]: `(details, decline_reason)`.
            `details` is the audit row's text when the item was changed
            and None when nothing was written; `decline_reason` is set
            when that was a decline. `(None, None)` means the item
            already holds what the rule asks, and the caller stamps the
            entity REMEDIATED on the strength of it.
        """
        # The caller writes both rows, so the action type and
        # `audit_buffer` stay in `_apply_single_remediation`, where the
        # frozen-surface pin (Pin A) reads them. Any path here that writes
        # nothing must return a reason unless the rule is already met:
        # `(None, None)` is stamped REMEDIATED.
        # Local: the dictionary is wanted only on this arm, and `entities`
        # is imported at module scope for other names already.
        from pydicom.datadict import dictionary_VR  # pylint: disable=import-outside-toplevel
        from .entities import _canonical_tag  # pylint: disable=import-outside-toplevel
        from .privacy import SCRUBBED, UID_REPLACEMENT  # pylint: disable=import-outside-toplevel

        proposal = finding.remediation_proposal
        tag = _canonical_tag(proposal.target_attr)
        attributes = getattr(entity, "attributes", None)
        sequences = getattr(entity, "sequences", None) or {}

        # An instance's top-level copy of a tag the export stamps from its
        # owner is written only through the owner: reached here, the
        # owner's write did not reach it (a reach folds, in the loop).
        stamped = self._owner_stamps_copy(entity, finding)
        if stamped is not None:
            return None, stamped or None
        # After the owner's: for a stamped copy the owner's reason wins, as
        # it does over the date shift's seed check.
        foreign = self._foreign_uid_refused(proposal)
        if foreign:
            self.logger.warning(
                f"Remediation declined for {self._log_subject(finding)}: {foreign}")
            return None, foreign

        if tag in sequences and proposal.new_value == "":
            self._record_sequence_taken(entity, tag)
            if not entity.clear_sequence_items(tag):
                self.logger.info(
                    f"Sequence {tag} on {self._log_subject(finding)} is "
                    "already empty; nothing to do")
                return None, None
            return (f"Emptied Sequence {proposal.target_attr} on "
                    f"{finding.entity_uid}"), None

        # A SCRUB's new value is header text, cleaned: a decline names
        # it no more than its row does (#1130).
        written = _written_text(proposal)
        if isinstance(attributes, dict) and tag not in attributes:
            if tag in sequences:
                reason = (f"{tag} is a sequence on the "
                          f"{type(entity).__name__}, and "
                          f"{written} cannot be written to one")
            else:
                reason = (f"{tag} is no longer on the "
                          f"{type(entity).__name__}; writing "
                          f"{written} would create an element "
                          "the graph did not hold")
            self.logger.warning(
                f"Remediation declined for {self._log_subject(finding)}: "
                f"{tag} is not there to replace")
            return None, reason

        value = proposal.new_value
        if value != "":
            # A value the tag's VR cannot hold declines: written, an OB
            # given `ANONYMIZED` fails the export with `TypeError` and a DA
            # exports the literal. The loader refuses such a rule, so this
            # is reached by a finding built by hand. The dictionary VR of
            # a standard tag only, never the recorded one: a private value
            # its VR cannot hold is written as LO, and declining there
            # would keep the identifier. A decline, `(None, reason)`, never
            # `(None, None)`, which says the rule is already met. A dummy
            # the scan built for a value-less REPLACE never reaches this:
            # it is valid for the tag's VR by construction.
            from .config_manager import _dictionary_vr_refuses  # pylint: disable=import-outside-toplevel
            refused_vr = _dictionary_vr_refuses(tag, value)
            if refused_vr is not None:
                reason = (f"{tag} is {refused_vr}, which cannot hold "
                          f"{written}; the value is left unchanged")
                self.logger.warning(
                    f"Remediation declined for {self._log_subject(finding)}: "
                    f"{reason}")
                return None, reason
        if value == "":
            # EMPTY on a binary VR is `b""`, so the export writes a binary
            # empty and the scan meets one spelling of empty. The VR
            # decides before the value's type: a binary slot can already
            # hold a str.
            vr = (getattr(entity, "attribute_vrs", None) or {}).get(tag)
            if vr is None:
                try:
                    vr = dictionary_VR(int(tag.replace(",", ""), 16))
                except (KeyError, ValueError, AttributeError):
                    vr = None
            if vr in self._BINARY_VRS or (
                    vr is None and isinstance(
                        (attributes or {}).get(tag), (bytes, bytearray))):
                value = b""
        sop_move = (tag == "0008,0018" and not finding.entity_path
                    and hasattr(entity, "_take_sop_uid")
                    and (proposal.metadata or {}).get(UID_REPLACEMENT))
        if sop_move and entity.sop_instance_uid not in (proposal.original_value,
                                                        proposal.new_value):
            # The instance left the UID the scan saw for one other than
            # this finding's replacement (at that replacement already, it
            # is satisfied below, as any REPLACE already there is). A kept report
            # still reaches a redacted instance -- `_instances_by_uid`
            # files it under its source on purpose -- and moving it to the
            # source's replacement would give the redacted pixels the UID
            # of the unredacted export. A UID this project minted,
            # redacted or replaced, is what the rule asks for: met.
            # Anything else is not ours to overwrite.
            from .privacy import _uid_is_minted  # pylint: disable=import-outside-toplevel
            if _uid_is_minted(entity.sop_instance_uid, self.project_secret):
                return None, None
            reason = (f"the SOP Instance UID is {entity.sop_instance_uid!r}, "
                      f"not {proposal.original_value!r} as scanned; the "
                      "identity is left as it is")
            self.logger.warning(
                f"Remediation declined for {self._log_subject(finding)}: "
                f"{reason}")
            return None, reason
        if self._replacement_already_there(entity, tag, value):
            # The end state, with the record to say a remediation left it:
            # satisfied, as an owner-stamped copy already holding its
            # owner's vouched value is. Written again it changed nothing
            # in the graph and still wrote its row, counted as applied and
            # dirtied a saved instance: the same findings handed twice
            # made the report count 36 replacements for 19 (#952).
            return None, None
        self._record_what_is_left(entity, proposal.target_attr, value)
        if sop_move:
            # An Instance's own SOP Instance UID under the keyed UID
            # replacement: the property moves with the element, or the
            # export would name the file, write the file meta and key the
            # store by the source UID while the element said another. The
            # pixels are unchanged, so the source file still serves them.
            # A `REPLACE value:` writes the element alone.
            entity._take_sop_uid(value, pixels_changed=False)
        else:
            entity.set_attr(proposal.target_attr, value)
        scrubbed = (proposal.metadata or {}).get(SCRUBBED)
        if scrubbed is not None:
            # Counts only: the cleaned text is header text, and the log of
            # what was removed is the counts (#1130).
            return (f"Scrubbed {finding.entity_uid} (Tag "
                    f"{_tag_and_creator(proposal)}): {_scrub_said(scrubbed)}"), None
        return (f"Remediated {finding.entity_uid} (Tag {_tag_and_creator(proposal)}) "
                f"-> {proposal.new_value}"), None

    @staticmethod
    def _replacement_already_there(entity, tag: str, value) -> bool:
        """Whether a `REPLACE_TAG` about to write `value` at `tag` would
        write what a remediation already left there.

        Args:
            entity: The `DicomItem` the proposal targets.
            tag (str): The canonical tag.
            value: The value the write would leave, after the binary-empty
                spelling is chosen.

        Returns:
            bool: True when `entity` is an `Instance` that holds exactly
            `value` at `tag` and its remediation record vouches for
            it (`remediation_vouches_for`), or a nested item that holds
            exactly `value` (#991). False for a top-level value the
            element holds with no record, a source value that happens to
            equal the rule's, which is written once so that the record
            exists.
        """
        # The record is the gate, not equality: `lock_identities()` reads
        # the record to tell a replacement from an original, so a value
        # equal to the rule's that no remediation wrote still has to be
        # written, recorded and logged once. And the record vouches for
        # what the element holds, whatever this proposal asks, so the
        # equality is asked too: an element a remediation left at one
        # value is not the end state of a proposal that writes another.
        vouches = getattr(entity, "remediation_vouches_for", None)
        attributes = getattr(entity, "attributes", None)
        if not isinstance(attributes, dict) or tag not in attributes:
            return False
        held = attributes[tag]
        if vouches is None:
            # A nested item keeps no record, and by owner ruling (#991, Q2)
            # none is stored for it: equality is the gate there. The scan
            # never raises a REPLACE whose value already equals the rule's
            # (`privacy.py`'s REPLACE arm), so at this depth equality means
            # this pipeline wrote it, or a hand edit after the audit set
            # exactly the rule's value. Either way the item, and the file,
            # already hold it; skipping the write loses a row, not data.
            # The lock, the one reader of the record, reads top-level values
            # only. A UID replacement needs nothing more: the caller checked
            # `new_value` is this store's replacement of `original_value`
            # (`_foreign_uid_refused`) before asking.
            return isinstance(held, (str, bytes)) and held == value
        # Text and bytes only, which is every value a REPLACE writes. The
        # test is defensive and no test turns on it: `set_attr` can leave
        # an n-d array at a tag, and `array == "ANONYMIZED"` is an array,
        # whose truth raises.
        return (isinstance(held, (str, bytes)) and held == value
                and vouches(tag, held))

    @staticmethod
    def _log_subject(finding: PhiFinding) -> str:
        """What a log line calls the finding's entity.

        Args:
            finding (PhiFinding): The finding.

        Returns:
            str: `"a patient"` for a patient finding, never its
            `entity_uid` (the original Patient ID); the `entity_uid`
            otherwise.
        """
        # The audit row keeps the Patient ID, because the store holds the
        # ID-to-pseudonym map and is guarded as the project secret is; the
        # log file is not guarded, and a Patient ID in it beside a
        # pseudonym or an offset would undo the de-identification.
        if finding.entity_type == "Patient":
            return "a patient"
        return str(finding.entity_uid)

    @staticmethod
    def _record_sequence_taken(item, tag: str) -> None:
        """Record on an instance that the write about to run removes or
        empties its top-level standard sequence at `tag`, when it holds an
        item (#1139).

        Clean Structured Content keeps and walks four sequences the
        profile removes or empties, and the retain options keep others
        (Retain Device Identity's UDI Sequence `(0018,100A)`); an option's
        code is withheld from a file whose record names one of its
        sequences (owner ruling D2 A on the review of X13b-1). A sequence
        holding no item is not recorded: nothing an option keeps was
        taken. A private sequence is not recorded, and a nested one cannot
        be (#991). The lock reads its identity tags only, none of them a
        sequence.

        Args:
            item: The entity about to be written.
            tag (str): The sequence's tag.
        """
        tag = _canonical_tag(tag)
        sequence = (getattr(item, "sequences", None) or {}).get(tag)
        if (not hasattr(item, "record_remediation") or sequence is None
                or not sequence.items or int(tag[:4], 16) % 2):
            return
        item.record_remediation(tag, None)

    @staticmethod
    def _record_what_is_left(item, tag: str, value) -> None:
        """Record on `item` what the write about to run leaves at `tag`,
        for `lock_identities()`.

        Call it as the statement **immediately before** each write, never
        after: a background `save()` between the two would otherwise
        store the value without its record, and the next lock would stash
        a replacement as the original. Only an `Instance` records; a
        nested item has no slot, and the lock reads top-level values only.

        Args:
            item: The entity about to be written.
            tag (str): The tag being written.
            value: The value the write leaves; None for a removal.
        """
        # Not a wrapper around `_apply_single_remediation`: that would hand
        # `audit_buffer` to a callee the frozen-surface pin (Pin A) does not
        # list.
        if not hasattr(item, "record_remediation"):
            return
        if _holds_nothing(value):
            # What the element held just before this write (#1044): a
            # removal of a date the source left empty takes no date, and
            # `(0028,0303)` must not say it did. Read here, the one site
            # before every write, on the element being written: on the
            # owner arm that is the instance's copy, which is what the
            # source file held, whatever the owner holds.
            item.record_remediation(tag, value, held_a_value=not _holds_nothing(
                item.attributes.get(_canonical_tag(tag))))
        else:
            item.record_remediation(tag, value)

    def _log_line(self, action_type: str, finding: PhiFinding, wrote) -> str:
        """The log file's line for an applied remediation.

        Names UIDs, the field and counts only: never the original Patient
        ID, the replacement written or a shift's days.

        Args:
            action_type (str): The `REMEDIATION_*` action type written.
            finding (PhiFinding): The finding applied.
            wrote: `(written, folds)` from `_write_to_instances`, or None.

        Returns:
            str: The log line.
        """
        # Deliberately not the audit row's `details`: a log line pairing an
        # identity with an offset hands the offset to whoever reads the log.
        proposal = finding.remediation_proposal
        verb = {"REMEDIATION_REPLACE": "Remediated",
                "REMEDIATION_SHIFT_DATE": "Date Shifted",
                "REMEDIATION_REMOVE": "Removed"}.get(action_type, action_type)
        line = f"{verb} {proposal.target_attr} on {self._log_subject(finding)}"
        if wrote is not None:
            written, folds = wrote
            line += f"; {_count(written, 'instance copy', 'instance copies')}"
            if folds:
                line += f"; {_count(folds, 'instance-level finding')} folded into it"
        return line

    def _record_decline(self, finding: PhiFinding, reason: str,
                        audit_buffer: list = None):
        """Write the `REMEDIATION_DECLINED` audit row for a remediation that
        did not run.

        The row goes beside the caller's own log line; the reason is prose
        in `details`, and `element_tag` stays empty. The entity (and, for a
        nested item, the instance holding it) is named in
        `_declined_entities`, and the pass end demotes every named entity
        that ends the pass REMEDIATED to IDENTIFIED; its status is not
        changed here. It is named even with no store backend, when no row
        is written.

        Three reasons are not declines and write no row. A
        `_CopyLeftEmpty` (from `_owner_stamps_copy`) and an
        `_AlreadyThere` (from `_replace_attr_refused` and
        `_shift_target_moved`) are routed to `_satisfied`. An
        `_OwnerNotHandedIn` leaves the finding unhandled for the scan
        tally and names the entity for the pass-end demotion (#960). Its
        three callers -- REPLACE, SHIFT and, since #764, a
        REMOVE that reached no arm -- all route them here.

        Args:
            finding (PhiFinding): The finding that declined.
            reason (str): Why, as persisted in the row; names no value.
            audit_buffer (list, optional): The row is appended here as a
                five-element tuple (`loss_scope` and `element_tag` None)
                for `log_audit_batch`; None writes it at once through
                `log_audit`.
        """
        # No `record_phi_status` here: a later proposal on the same entity
        # can succeed and stamp REMEDIATED over the decline, so the pass
        # end demotes instead. The entity is named before the no-backend
        # return because the demotion is about the graph, not the audit
        # table. `element_tag` is for `SCAN_GAP` rows only.
        if isinstance(reason, (_CopyLeftEmpty, _AlreadyThere)):
            # Not a decline either: an owner-stamped copy left empty, as
            # its owner holds no value, with nothing handed in to write
            # one -- nothing remains in the graph or the file, so the
            # finding is satisfied; or the end state the proposal asks
            # for is already there with the record to vouch for it (#990,
            # #1196). Routed through here so the arms' line-cited
            # `mark_modified()` calls do not move.
            self._satisfied(finding, None)
            return
        if isinstance(reason, _OwnerNotHandedIn):
            # Not a decline: an owner-stamped copy whose owner this pass
            # was not handed. No row, and the finding stays unhandled for
            # the scan tally. The instance is named for the pass-end
            # demotion all the same (#960, owner ruling Q5 option D): a
            # plain list after a reopen carries no tally, and without this
            # the instance's other successes left it REMEDIATED over a
            # file carrying the source value. With a tally it is what the
            # tally already does. No row, so nothing permanent: the owner
            # handed later, then a re-audit, clears it.
            if finding.entity is not None:
                self._declined_entities.append(finding.entity)
            return
        if finding.entity is not None:
            self._declined_entities.append(finding.entity)
            # A decline inside a sequence leaves the value in the
            # instance, so the instance is demoted with the item.
            owner = self._instance_owners.get(id(finding.entity))
            if owner is not None:
                self._declined_entities.append(owner)
        details = f"Remediation declined for {finding.entity_uid}: {reason}"
        if not self.store_backend:
            return
        if audit_buffer is not None:
            audit_buffer.append(
                (REMEDIATION_DECLINED, finding.entity_uid, details,
                 None, None))
        else:
            self.store_backend.log_audit(
                REMEDIATION_DECLINED, finding.entity_uid, details)

    def _raised(self, finding: PhiFinding, error: Exception) -> str:
        """Log a remediation that raised, and return its decline reason.

        `apply_remediation` records the reason with `_record_decline`, so
        the entity is demoted at the pass end even when a sibling's success
        stamped it REMEDIATED. The log line names the entity through
        `_log_subject`, never a Patient ID.

        Args:
            finding (PhiFinding): The finding whose proposal raised.
            error (Exception): What it raised.

        Returns:
            str: The reason, on one line with `|` escaped, saying the value
            may be unchanged or partly written.
        """
        # Flattened and pipe-escaped: the reason lands in `details`, which
        # the report renders into a markdown table cell, and an exception's
        # text is under nobody's control.
        self.logger.error(
            f"Failed to apply remediation for {self._log_subject(finding)} "
            f"({finding.field_name}): {describe_exception(error)}")
        proposal = finding.remediation_proposal
        reason = (f"{proposal.action_type} on {proposal.target_attr} raised "
                  f"{describe_exception(error)}; the value may be unchanged "
                  "or partly written")
        return " ".join(reason.split()).replace("|", "\\|")

    def _remove_item(self, finding: PhiFinding) -> tuple:
        """Take a content item out of the sequence holding it (#1139).

        Args:
            finding (PhiFinding): A `REMOVE_ITEM` proposal; its entity is
                the item and `target_attr` the sequence holding it.

        Returns:
            tuple: `(details, declined)`. `details` None with no reason is
            the end state already there: the item is held by no sequence,
            because an earlier call removed it (a report handed twice).
            With a reason, the item is not the one the scan read: its
            concept key differs, which a proposal bound to another item
            at the same address would show, so nothing is removed.
        """
        from .privacy import CONTENT_ITEM  # pylint: disable=import-outside-toplevel
        from .sr_clean import concept_key  # pylint: disable=import-outside-toplevel
        item = finding.entity
        tag = _canonical_tag(finding.remediation_proposal.target_attr)
        parent = getattr(item, "_parent", None)
        sequence = parent.sequences.get(tag) if parent is not None else None
        if sequence is None or not any(held is item for held in sequence.items):
            return None, None
        expected = (finding.remediation_proposal.metadata or {}).get(CONTENT_ITEM)
        found = concept_key(item)
        if expected is None or found is None or tuple(expected) != found:
            return None, (f"the content item in {tag} is not the one the scan "
                          f"read, so it is kept")
        # The removal is logged on the instance before it happens, as
        # `record_remediation` is: an address a report holds is translated
        # through the log after a reopen (re-review of X13b-2).
        from .entities import _live_item_path  # pylint: disable=import-outside-toplevel
        located = _live_item_path(item)
        if located is not None and hasattr(located[0], "_record_item_removed"):
            located[0]._record_item_removed(located[1])  # pylint: disable=protected-access
        parent._remove_sequence_item(tag, item)  # pylint: disable=protected-access
        return (f"Removed content item {' '.join(found)} from {tag} "
                f"of {finding.entity_uid}"), None

    def _satisfied(self, finding: PhiFinding, declined) -> bool:
        """Settle a proposal whose end state the item already holds.

        Called for `_replace_on_item`'s `(None, None)` (an `EMPTY` on a
        sequence already at zero items, a SOP UID this project already
        minted, an owner-stamped copy already holding the value the export
        writes), for a `_CopyLeftEmpty`, and for a `REMOVE_TAG` whose
        target is already gone (`_remove_is_satisfied`).

        When `declined` is falsy the entity (and the instance holding a
        nested item) is to be stamped REMEDIATED, and the key is counted
        as handled for the scan tally and **decides the key for the rest
        of the pass** (#636): `apply_remediation` runs no later proposal
        on it. Inside a pass the stamp waits for the pass end
        (`_stamp_at_pass_end`), where `_settle_statuses` records it net
        of the demotions, so an entity whose status does not change is
        not touched (#989). No row is written, nothing is counted as
        applied, and nothing is marked modified. When `declined` is set,
        nothing is stamped and the key is not claimed.

        Args:
            finding (PhiFinding): The finding whose end state is there.
            declined: The decline reason the caller recorded, if any.

        Returns:
            bool: Always False, the caller's value for "nothing written".
        """
        # No `mark_modified()`: nothing changed. The stamp itself advances
        # the revision when the status changes, as a status change should.
        # `_satisfied_keys` is rebound, never mutated: its class default is
        # a `frozenset` shared by every service, and a direct
        # `_apply_single_remediation` call never passes the reset in
        # `apply_remediation`.
        if not declined:
            self._stamp_at_pass_end(finding.entity)
            owner = self._instance_owners.get(id(finding.entity))
            if owner is not None:
                self._stamp_at_pass_end(owner)
            self._satisfied_keys = (self._satisfied_keys
                                    | {_remediation_key(finding)})
        return False

    #: The entities a satisfied finding is to stamp REMEDIATED, by `id()`,
    #: held from `apply_remediation`'s reset to `_settle_statuses` (#989).
    #: None outside a pass: a direct `_apply_single_remediation` call has
    #: no pass end, so it stamps at once. Keyed by `id()` of live entities
    #: for one pass only. No lock: one session's `anonymize()` from two
    #: threads at once is unsupported (`_working_tally` says so).
    _pending_stamps = None

    def _stamp_at_pass_end(self, entity) -> None:
        """Stamp `entity` REMEDIATED at the pass end, or at once outside a
        pass.

        Args:
            entity: The entity a satisfied finding settles.
        """
        # A satisfied finding changed nothing, so stamping at once and then
        # being demoted at the pass end moved the revision twice and left a
        # saved entity with something to save (#989). Takes no
        # `audit_buffer` (the frozen-surface Pin A).
        if self._pending_stamps is None:
            entity.record_phi_status(PhiStatus.REMEDIATED)
        else:
            self._pending_stamps[id(entity)] = entity

    def _log_refusal(self, finding: PhiFinding, reason) -> None:
        """Log why the REPLACE attribute arm wrote nothing.

        Args:
            finding (PhiFinding): The finding.
            reason: `_replace_attr_refused`'s answer.
        """
        # INFO for an end state already there: nothing is wrong. A WARNING
        # otherwise, as before. Takes no `audit_buffer` (Pin A).
        if isinstance(reason, _AlreadyThere):
            self.logger.info(f"{reason} on {self._log_subject(finding)} already "
                             "holds what the proposal writes; nothing to write")
        else:
            self.logger.warning(
                f"Remediation declined for {self._log_subject(finding)}: {reason}")

    def _copies_hold(self, entity, field: str) -> bool:
        """Whether every instance copy an owner's write of `field` would
        reach already holds the owner's value, with the instance's
        remediation record to vouch for it.

        Args:
            entity: The Patient, Study or Series.
            field (str): The owner's field.

        Returns:
            bool: True when each instance beneath `entity`
            (`_instances_beneath`, the walk `_write_to_instances` writes)
            that holds the field's tag at the top level holds the value
            `_write_to_instances` would write there, and
            `remediation_vouches_for` it. True for a field with no
            exported tag, and for an owner with no copies.
        """
        # Why the copies are in the owner's gate: an owner that skips its
        # write no longer reaches its copies, so a copy no remediation wrote
        # (a file ingested into the study after the pass, #894) would be
        # left as ingested. With the copies in the gate, that owner writes,
        # and its row says so. Takes no `audit_buffer` (Pin A).
        tag = self.ENTITY_FIELD_TAGS.get(field)
        if tag is None:
            return True
        value = getattr(entity, field, None)
        if hasattr(value, "strftime"):
            from .io_handlers import format_study_date  # pylint: disable=import-outside-toplevel
            value = format_study_date(value)
        for instance in self._instances_beneath(entity):
            if tag not in instance.attributes:
                continue
            if (instance.attributes[tag] != value
                    or not instance.remediation_vouches_for(tag, value)):
                return False
        return True

    def _shift_target_moved(self, entity, finding: PhiFinding,
                            new_date) -> Optional[str]:
        """Why a `SHIFT_DATE` must not write, or None when it may.

        Checked in order:

        - **A blank original passes** whatever the target holds, to the
          arm's empty-date branch, which writes no row.
        - **An owner-stamped copy**: a non-empty reason from
          `_owner_stamps_copy` is returned as this one.
        - **A seed that is not the holder's declines.** The offset is
          derived from the Patient ID and scheme the finding carries
          (`_resolve_patient_id`, `metadata["jitter_scheme"]`), so in a
          session that seed must key to the patient holding the date as
          the pass began (`_use_holders`, `_belongs_to_holder`): the
          original ID or its pseudonym, keyed or unkeyed, or the real
          Patient ID of another project's export ingested here. A nested
          date's holder is its instance. A finding whose entity has no
          holder declines. A service used without a session checks
          nothing here.
        - **The target** may be written when it still holds the audited
          value **or already holds** `new_date`, so `anonymize(report)`
          handed the same report twice is idempotent. Anything else
          declines, absent included. An unparseable original (`new_date`
          None) on a target still holding it passes, so the arm's own
          invalid-format decline is the one row.
        - **Already there** (#990, #1196): a target that holds `new_date`
          with the record of that shift is satisfied, an `_AlreadyThere`
          (`_shift_already_there`). Equal with no record is written once,
          so that the record exists.

        A `DicomItem` is read at the canonical key; a key holding None is
        gone. A `Study` is compared through `normalize_study_date`, so
        `"2004-01-19"`, `"20040119"` and `date(2004, 1, 19)` are one date,
        and the audited side is stripped first. Every decline logs a
        warning. The reasons name the tag and never a value: they are
        persisted in the decline row.

        Args:
            entity: The entity holding the date (a `DicomItem` or a
                `Study`).
            finding (PhiFinding): The finding holding the proposal.
            new_date: The shifted value the arm would write, or None when
                the original does not parse.

        Returns:
            Optional[str]: The decline reason, or None when the shift may
            be written.
        """
        # The arm's output is a function of `proposal.original_value`, not
        # of what the target holds now, so without this check a date
        # deleted, blanked or edited between `audit()` and `anonymize()`
        # would be re-created or overwritten. The warning is logged here
        # rather than in the arm, so the arm adds no line above the three
        # line-cited `mark_modified()` calls.
        from .entities import _canonical_tag, normalize_study_date  # pylint: disable=import-outside-toplevel

        proposal = finding.remediation_proposal
        # A blank: there was no date to shift, so nothing can have been
        # re-created or overwritten, and a decline would grade
        # REVIEW_REQUIRED over nothing.
        if proposal.original_value is None or not str(proposal.original_value).strip():
            return None
        # Before the seed check: for a copy the export stamps from its
        # owner, "the owner did not write it" is the truer reason.
        stamped = self._owner_stamps_copy(entity, finding)
        if stamped:
            return stamped
        # `Session.anonymize(findings)` resolves a report against the live
        # graph, so a report can reach a patient it was not raised for
        # (another store's report, a legacy unkeyed one, another site's
        # files under the same UIDs) and would write an offset that is not
        # the patient's own.
        if self._holders is not None and not self._belongs_to_holder(
                self._resolve_patient_id(entity, proposal),
                (proposal.metadata or {}).get("jitter_scheme", JITTER_SCHEME_KEYED),
                self._holders.get(id(self._instance_owners.get(id(entity), entity)))):
            reason = (f"{proposal.target_attr}: the Patient ID its offset is seeded "
                      "on is not that of the patient holding the date in this "
                      "store, so the date is not shifted")
            self.logger.warning(
                f"Date shift declined for {self._log_subject(finding)}: {reason}")
            return reason
        attr, admitted = proposal.target_attr, [proposal.original_value]
        if new_date is not None:
            admitted.append(new_date)
        if hasattr(entity, "set_attr"):
            attr = _canonical_tag(attr)
            present = entity.attributes.get(attr) is not None
            held = entity.attributes.get(attr)
        else:
            held = getattr(entity, attr, None)
            present = held is not None
            held = normalize_study_date(held)
            admitted = [normalize_study_date(str(value).strip()) for value in admitted]
        if not present:
            reason = (f"{attr} is no longer on the {type(entity).__name__}, "
                      "so there is no date to shift")
        elif held in admitted:
            return self._shift_already_there(entity, finding, attr, held, new_date)
        else:
            reason = (f"{attr} changed after the finding was raised, so a "
                      "shift of the value it held then is not written over it")
        self.logger.warning(
            f"Date shift declined for {self._log_subject(finding)}: {reason}")
        return reason

    def _shift_already_there(self, entity, finding: PhiFinding, attr: str,
                             held, new_date) -> Optional[str]:
        """`_AlreadyThere` when a date shift's target holds `new_date` with
        the record of the shift, else None.

        On an item the record is its shift record (`date_shift_vouches_for`,
        at any depth) or, on an `Instance`, the remediation record that an
        owner's write onto its copy left (`remediation_vouches_for`). On a
        `Study` it is `date_shifted`, the Study's shift record, and every
        instance copy holding the date with its record (`_copies_hold`).

        Args:
            entity: The `DicomItem` or `Study` holding the date.
            finding (PhiFinding): The finding, for the log line.
            attr (str): The canonical tag, or the Study's field.
            held: The value the target holds (normalised for a Study).
            new_date: The shift the arm would write, or None.

        Returns:
            Optional[str]: An `_AlreadyThere`, or None when the arm may
            write.
        """
        # The record is the gate, never equality: a date set by hand to the
        # shifted value carries no record and is shifted once, so that the
        # record exists (the line-cited `mark_modified()` pin
        # `test_a_shift_onto_a_date_already_there_still_saves_its_record`).
        # Takes no `audit_buffer` (Pin A).
        from .entities import normalize_study_date  # pylint: disable=import-outside-toplevel

        if new_date is None:
            return None
        if hasattr(entity, "set_attr"):
            vouched = held == new_date and (
                entity.date_shift_vouches_for(attr, held)
                # An owner's write onto an instance's `0008,0020` copy leaves
                # a remediation record, not a shift record. Once the Study's
                # own shift is satisfied it no longer writes the copy, so the
                # copy's finding no longer folds and is judged here.
                or (hasattr(entity, "remediation_vouches_for")
                    and entity.remediation_vouches_for(attr, held)))
        else:
            vouched = (held == normalize_study_date(new_date)
                       and getattr(entity, "date_shifted", False)
                       and entity.date_shift_vouches_for(getattr(entity, attr, None))
                       and self._copies_hold(entity, attr))
        if not vouched:
            return None
        self.logger.info(f"{attr} on {self._log_subject(finding)} already holds its shift")
        return _AlreadyThere(attr)

    def _replace_attr_refused(self, entity, proposal) -> Optional[str]:
        """Why a `REPLACE_TAG` must not write a Python attribute, or None
        when it may.

        A name the entity lacks refuses, and so does a name that is not a
        field the export writes from the entity (`ENTITY_FIELD_TAGS`:
        Patient's Name and ID, Study Date, the Study and Series Instance
        UIDs; #987). A slots field holding None (a value the caller
        cleared after `audit()`) refuses a value, so the rule's value is
        not re-created where the caller cleared one; it takes `""`,
        because the exporter writes None and `""` as the same zero-length
        element, and the entity then holds `""` with a row that says so.
        A present but empty value is not a cleared one and is written. The
        reasons name the attribute and the type and never a value: they
        are persisted in the row and rendered into the report.

        **A Patient ID that is not this store's pseudonym for the patient
        refuses.** In a session the value written must be the one this
        store mints for `original_value` under the patient's own scheme,
        as the pass began (`_use_holders`), and `original_value` must key
        to that patient (`_is_holders_pseudonym`). A report from this store
        writes the value its patient already holds or would be given;
        anything else refuses, whatever produced it. A service used without
        a session checks nothing. Finally a UID replacement is checked by
        `_foreign_uid_refused`.

        **Already there, last** (#990): when nothing refuses, a field that
        is not None and already holds `new_value` (a Study Date compared
        as `format_study_date` renders it), every instance copy of which
        holds the value with its record (`_copies_hold`), answers
        `_AlreadyThere`, which `_record_decline` routes to `_satisfied`.
        For `patient_id` and the owned UIDs the refusals have already
        checked that the value is this store's mint; for any other field
        the copies vouch, and an owner with no copies is read on equality:
        the write would assign an equal value, reach no copy and record
        nothing anywhere.

        Pure: changes nothing and writes no row.

        Args:
            entity: The Patient, Study or Series to be written.
            proposal (PhiRemediation): The `REPLACE_TAG` proposal.

        Returns:
            Optional[str]: The refusal reason, or None when the write may
            go ahead.
        """
        # Takes no `audit_buffer`: the frozen-surface pin (Pin A) refuses a
        # new callee that takes one. Called twice from the arm, once as the
        # condition and once for the reason, because binding the answer
        # above the arm adds a line above the line-cited `mark_modified()`
        # calls.
        attr = proposal.target_attr
        if not hasattr(entity, attr):
            return f"{type(entity).__name__} has no attribute or setter for {attr}"
        # Only the fields the export writes from the entity (#987, owner
        # rulings Q1a-Q1c), as #679 made the REMOVE arm do. The arm is a
        # bare `setattr`, so any other name the entity carries was written
        # too: `Patient.studies` set to a string left every later `save()`,
        # `export()` and `generate_report()` raising `AttributeError`, and a
        # private field (`_jitter_scheme`) was written and saved.
        # `Series.modality` reached no exported byte, and `Study.date_shifted`
        # is bookkeeping no scan raises. The three store keys stay allowed:
        # REPLACE writes them (the pseudonym, the keyed UIDs).
        if attr not in self.ENTITY_FIELD_TAGS:
            return (f"{attr} is not a field the export writes from the "
                    f"{type(entity).__name__}, so it is not written")
        if getattr(entity, attr) is None and proposal.new_value not in (None, ""):
            return (f"{attr} is no longer set on the {type(entity).__name__}, "
                    "so the rule's value is not written where the caller "
                    "cleared one")
        # `Session.anonymize(findings)` resolves a report against the live
        # graph, so a report raised in another store over the same files
        # carries that store's pseudonyms: written, they would link the two
        # exports, and this store's next `audit()` does not re-propose an ID
        # already shaped `ANON_`.
        if (attr == "patient_id" and self._holders is not None
                and not self._is_holders_pseudonym(proposal, self._holders.get(id(entity)))):
            return (f"{attr}: the value is not this store's pseudonym for the "
                    "patient it would be written to, so it is not written")
        refused = self._foreign_uid_refused(proposal)
        if refused:
            return refused
        # After every refusal, so a foreign value equal to the held one is
        # still refused with its row. The None test is load-bearing:
        # `format_study_date(None)` is `""`, and an EMPTY on a cleared field
        # writes `""` with its row
        # (`test_empty_on_a_none_attribute_writes_an_empty_value`).
        current = getattr(entity, attr)
        if current is None or proposal.new_value is None:
            return None
        if attr == "study_date":
            from .io_handlers import format_study_date  # pylint: disable=import-outside-toplevel
            same = format_study_date(current) == format_study_date(proposal.new_value)
        else:
            same = current == proposal.new_value
        if same and self._copies_hold(entity, attr):
            return _AlreadyThere(attr)
        return None

    def _foreign_uid_refused(self, proposal) -> Optional[str]:
        """Why a UID replacement must not be written, or None when it may.

        A proposal carrying `UID_REPLACEMENT` is written only when its
        `new_value` is the one this store mints for `original_value`
        (`_replaced_uids`), so another store's replacements never link this
        store's export to that project's by UID. Without a project secret
        nothing is checked.

        Args:
            proposal (PhiRemediation): The proposal to check.

        Returns:
            Optional[str]: The refusal reason, naming no value, or None.
        """
        # A report resolves against the live graph by the UIDs it names, so
        # one raised in another store over the same files reaches this one;
        # this store's next `audit()` would not recognise those UIDs as its
        # own and would replace them a second time.
        from .privacy import (  # pylint: disable=import-outside-toplevel
            UID_REPLACEMENT, _replacement_uid_for, _uid_texts)

        if not (self.project_secret and (proposal.metadata or {}).get(UID_REPLACEMENT)):
            return None

        # Value by value, on the texts both sides hold: a private copy
        # (#765) keeps its own type, so a `bytes` original takes NUL-padded
        # `bytes`, and keeps in place any value that is not a UID this
        # instance replaces. A whole-value comparison with what the
        # standard arm would write declines every such copy. A value left
        # as it was links nothing; only a written value must be this
        # store's replacement of the one it replaces.
        old = _uid_texts(proposal.original_value)
        new = _uid_texts(proposal.new_value)
        if len(old) == len(new) and all(
                n == o or n == _replacement_uid_for(o, self.project_secret,
                                                    self.uid_root)
                for o, n in zip(old, new)):
            return None
        return (f"{proposal.target_attr}: the value is not this store's "
                "replacement for the UID the scan saw, so it is not written")

    def _holds_tag_to_remove(self, entity, tag) -> bool:
        """Whether the `REMOVE_TAG` item arm has an element to remove on
        `entity`.

        False where the item does not hold `tag` in `attributes`, and for
        an instance's top-level copy of a tag the export stamps a value
        over from its owner (`_owner_stamps_a_value`): removing that copy
        would not remove the element from the file (#764). Both fall past
        the arm; the bottom `else` asks `_owner_stamps_copy` about a
        stamped copy before it reads absence as done.

        True for a stamped copy whose owner holds no value (#948): the
        export writes the element empty whatever the copy holds, so the
        removal is true of the file, and the arm removes the copy with its
        row. Left `''` instead (#958, 1.0.0rc14 and rc15), the copy was
        raised again by every audit, because the scan raises a REMOVE on
        anything present.

        Args:
            entity: The `DicomItem` the removal targets.
            tag (str): The proposal's `target_attr`, as given.

        Returns:
            bool: True when the arm should delete the element.
        """
        # Pure, with no `audit_buffer`, and defined below the three
        # line-cited `mark_modified()` calls so the arm's condition stays
        # one same-line call, as `_holds_attr_to_remove` is for the arm
        # below it. The canonical key since #1012 (owner ruling Q3), as
        # REPLACE and SHIFT read it: a tag spelled in upper case is removed
        # as the lower-case spelling is, where it used to fall past to a
        # `matched no applicable arm` decline, or for an owned UID under an
        # emptied owner to a copy left `''` with no row.
        tag = _canonical_tag(tag)
        return tag in entity.attributes and not self._owner_stamps_a_value(entity, tag)

    @classmethod
    def _holds_attr_to_remove(cls, entity, attr) -> bool:
        """Whether the `REMOVE_TAG` Python-attribute arm has something to
        remove on `entity`.

        False where `attr` is not a field the exporter stamps
        (`ENTITY_FIELD_TAGS`), where the entity lacks the attribute, and
        where the field is already gone (`_owner_field_gone`): the removal
        then falls past every arm to the bottom `else`, where it is
        satisfied when the object at its address reads gone too, and
        declines otherwise.

        Args:
            entity: The entity the removal targets.
            attr (str): The attribute name.

        Returns:
            bool: True when the arm should clear the attribute.
        """
        # `hasattr` alone is True of a slots field holding None, so a
        # removal of a field already cleared would write a row and count as
        # applied for work nothing did. Pure, with no `audit_buffer`, as
        # `_replace_attr_refused` is, and defined below the three line-cited
        # `mark_modified()` calls so the arm's condition stays a same-line
        # call.
        #
        # Only the fields the exporter stamps (#679). The arm is
        # `setattr(entity, attr, None)`, so any other name the entity
        # carries was cleared too: a hand-built finding naming
        # `Patient.studies` left the patient with no list, and the next
        # `save()`, `export()` and `generate_report()` raised `TypeError`.
        # Such a name falls to the bottom `else` and its `matched no
        # applicable arm` row.
        #
        # And never a key (#949, owner ruling Q2 A). `patient_id` and the
        # owned UIDs are in the table, because the exporter stamps them,
        # but the store holds each owner's row by that text: cleared, the
        # next `save()`, `export()` and `compact()` could not write the
        # row. The loader refuses a REMOVE on each of the three as a rule,
        # so only a hand-built finding asks; it falls to the same bottom
        # `else` and declines there.
        return (attr in cls.ENTITY_FIELD_TAGS and hasattr(entity, attr)
                and attr not in cls._STORE_KEY_FIELDS
                and not cls._owner_field_gone(entity, attr))

    @classmethod
    def _owner_field_gone(cls, entity, attr) -> bool:
        """Whether the end state a `REMOVE_TAG` asks for on a `Patient` or
        `Study` field is already there.

        True only when all four hold:

        - `attr` is a field the exporter stamps from the entity
          (`ENTITY_FIELD_TAGS`); a removal on any other name is left to
          the arm.
        - The entity is not a `DicomItem` (no `set_attr`).
        - It has the attribute, and the attribute holds None. A `""` is a
          present, empty value, not gone.
        - No instance beneath the entity still holds the field's tag at
          the top level: a field cleared by hand while the copies survive
          is **not** gone, and the removal takes those copies away with
          its row, folding the instance-level findings on the tag into it.

        Args:
            entity: The entity the removal targets.
            attr (str): The attribute name.

        Returns:
            bool: True when nothing is left to remove.
        """
        # The field gate mirrors `_remove_is_satisfied`'s well-formed-tag
        # gate: absence under a name the export never writes is no evidence
        # about an element. `Study.__setattr__`'s `normalize_study_date("")`
        # keeps `""`, so None and `""` never convert behind this reader.
        # The instance walk is `_write_to_instances`' own, reading
        # `attributes` the same raw way, so the writer and this reader
        # cannot disagree about one instance. `getattr` with defaults
        # throughout, because the arm fires for any object carrying the
        # field, test doubles included.
        tag = cls.ENTITY_FIELD_TAGS.get(attr)
        if tag is None or hasattr(entity, "set_attr") or not hasattr(entity, attr):
            return False
        # A key the store holds the row by is never "gone" (#949): None
        # there is not the end state a removal asks for but an owner the
        # save refuses, so a REMOVE naming it declines rather than be
        # counted as satisfied over a session that cannot save.
        if attr in cls._STORE_KEY_FIELDS:
            return False
        if getattr(entity, attr) is not None:
            return False
        # `_write_to_instances`' walk, the same helper.
        for instance in cls._instances_beneath(entity):
            if tag in getattr(instance, "attributes", {}):
                return False
        return True

    def _belongs_to_holder(self, patient_id, scheme, holder) -> bool:
        """Whether `patient_id`, read under `scheme`, names the patient
        `holder`.

        One patient has one canonical key per scheme: the original ID and
        the pseudonym this store gives it key alike, keyed or unkeyed, and
        another patient's ID does not. The schemes must match as well as
        the keys, so a legacy spelling never admits a keyed patient.

        Args:
            patient_id (str): The Patient ID to test; None is False.
            scheme (str): The jitter scheme it is read under.
            holder: A `(patient_id, jitter_scheme)` pair from
                `_use_holders`, or None for an entity with no holder in the
                graph (always False).

        Returns:
            bool: True when both name the same patient.
        """
        if holder is None or patient_id is None:
            return False
        holder_id, holder_scheme = holder
        return (scheme == holder_scheme
                and canonical_patient_key(patient_id, self.project_secret, scheme)
                == canonical_patient_key(holder_id, self.project_secret, holder_scheme))

    def _is_holders_pseudonym(self, proposal, holder) -> bool:
        """Whether a `patient_id` REPLACE writes the pseudonym this store
        mints for its `original_value` under the holder's scheme, and that
        original names the holder.

        Args:
            proposal (PhiRemediation): The `patient_id` REPLACE proposal.
            holder: The `(patient_id, jitter_scheme)` pair of the patient
                it would be written to, or None.

        Returns:
            bool: True when both hold; False with no holder or no
            original.
        """
        from .entities import JITTER_SCHEME_UNKEYED  # pylint: disable=import-outside-toplevel
        from .privacy import (  # pylint: disable=import-outside-toplevel
            _replacement_id_for, _unkeyed_replacement_id_for)

        if holder is None or proposal.original_value is None:
            return False
        scheme = holder[1]
        minted = (_unkeyed_replacement_id_for(proposal.original_value)
                  if scheme == JITTER_SCHEME_UNKEYED
                  else _replacement_id_for(proposal.original_value, self.project_secret))
        return (proposal.new_value == minted
                and self._belongs_to_holder(proposal.original_value, scheme, holder))

    @staticmethod
    def _remove_is_satisfied(entity, proposal) -> bool:
        """Whether a `REMOVE_TAG` that matched no arm is one whose target
        is already gone -- from a `DicomItem`, or from a `Patient` or
        `Study` whose own field it names. False for any action other than
        `REMOVE_TAG`.

        **An item.** True only when all three hold: the entity has an
        `attributes` dict; `target_attr` lower-cased is a well-formed
        `gggg,eeee` tag (`config_manager._is_tag_key`, the check a
        config's tag keys already pass); and neither `attributes` nor
        `sequences` holds that canonical key. Anything else declines.

        **A Patient or a Study** (no `attributes` dict):
        `_owner_field_gone` answers, and says what "gone" means for a
        field the exporter stamps from the entity. A name outside
        `ENTITY_FIELD_TAGS`, a field still holding a value, an instance
        copy still holding the tag, and None (an address that named no
        object) are all False, so those decline with `matched no
        applicable arm`.

        Under a session, pass `_removal_subject`'s answer as `entity`: the
        live object at the finding's `entity_uid` and `entity_path`, not
        `finding.entity`, and None when the address cannot be read as done
        (which is False), so a report kept across a reopen, or a
        hand-built finding filed under another instance's UID, does not
        read absence on an object the export never writes.

        Args:
            entity: The object the removal's absence is read on, or None.
            proposal (PhiRemediation): The proposal.

        Returns:
            bool: True when the target is already gone.
        """
        # Read canonically, as the REMOVE arms above read it since #1012:
        # read raw here, a hand-built upper-case tag the item holds
        # lower-case would count as satisfied over a value still there,
        # should anything let it fall past them. Well-formed because absence
        # under a key is evidence only for the key the graph would store
        # the element under: `00080080`, `(0008,0080)`, `InstitutionName`
        # or `patient_id` lower-case onto keys no item has, and would read
        # as absent over a value still there.
        # pylint: disable=import-outside-toplevel
        from .config_manager import _is_tag_key
        from .entities import _canonical_tag

        if proposal.action_type != "REMOVE_TAG":
            return False
        attributes = getattr(entity, "attributes", None)
        if not isinstance(attributes, dict):
            # A Patient or a Study: its own field, not an element of an
            # item, and read by the fields the exporter stamps.
            return RemediationService._owner_field_gone(
                entity, proposal.target_attr)
        tag = _canonical_tag(proposal.target_attr)
        if not (isinstance(tag, str) and _is_tag_key(tag)):
            return False
        sequences = getattr(entity, "sequences", None) or {}
        return tag not in attributes and tag not in sequences

    def _settle_statuses(self, findings: list, handled: set) -> None:
        """Demote to IDENTIFIED every entity a pass left REMEDIATED over
        something it did not remove.

        Called once at the end of `apply_remediation`. Four sources, one
        demotion:

        - **A decline** -- including a proposal that raised -- names its
          entity in `_declined_entities`.
        - **The scan tally**, when `audit()` built one: every uid this
          pass's findings name is settled against the keys the pass
          handled (applied, folded, already satisfied, or inside a
          sequence a pass removed). An incomplete uid demotes every
          entity the pass's findings under it resolve to, and the
          instance holding a nested one.
        - **A Series held open by the tally** (the tally arm): each
          Series of the session (`_series_at_start`) whose pass-start UID
          the tally settles incomplete -- raised and not handed in, or
          handed and declined -- is demoted with its instances, whether
          or not this pass named it. A uid already settled this pass is
          not asked twice.
        - **A Series still open as it stands** (the live arm), tally or
          none. Each Series is asked the scan's own condition
          (`privacy._owned_uid_is_open`) under `_series_policy`, reading
          its UID at the pass end (one this pass replaced is minted and
          reads closed). An open Series demotes only the instances beneath
          it whose status revision this pass moved
          (`_status_revisions_at_start`): a status recorded before the
          pass is not this pass's to change. Needs a secret and a policy.

        Neither Series arm lifts a demotion: a Series completed later
        completes its instances only when their own findings are handed in
        again or a re-audit runs.

        **One promotion (#777): an instance the audit recorded IDENTIFIED
        by its Series alone** (`_promote_carried_only`). Its stamp is held
        with the satisfied ones (#989), so the demotions above net against
        it. Before it, a Series set back to its source after a pass and
        handed in alone left every instance under it IDENTIFIED until a
        second round.

        **The entity's own UID is settled too.** Each resolved finding's
        live UID (`_live_uid`) is settled beside the uid it names, with the
        keys handled under it, so a hand-built finding naming the wrong uid
        or none cannot leave its entity REMEDIATED over what the audit
        raised under its real UID. A UID the audit did not raise under --
        one `redact()` regenerated since -- gets no opinion. A patient is
        settled under the `patient_id` it held when the pass began.

        Only an entity that ends the pass REMEDIATED is touched: one that
        only declined keeps whatever status it had. A Series in the list
        demotes the instances that bear its status.

        Args:
            findings (list): The pass's findings.
            handled (set): The keys the pass applied or folded.
        """
        # A decline is settled here, not by withholding the success stamp:
        # the success block stamps REMEDIATED per proposal and cannot know
        # what a later proposal on the same entity will do; the pass can.
        # The tally is keyed on scan-time `entity_uid` strings, not live
        # entities, because a patient's `patient_id` changes during the
        # pass. `getattr` on the status, because a hand-built entity need
        # carry no status. The satisfied stamps held for the pass end
        # (#989) are read and cleared first, so a direct
        # `_apply_single_remediation` call after the pass stamps at once.
        pending = self._pending_stamps or {}
        self._pending_stamps = None
        by_uid = {}
        for key in handled | self._satisfied_keys | self._gone_keys:
            by_uid.setdefault(key[0], set()).add(key)
        demote = list(self._declined_entities)
        if self._scan_tally is not None:
            live = {id(f): self._live_uid(f.entity) for f in findings
                    if f.remediation_proposal and f.entity is not None}
            settled = {
                uid: self._scan_tally.settle(uid, by_uid.get(uid, ()))
                for uid in ({f.entity_uid for f in findings
                             if f.remediation_proposal}
                            | set(live.values()))}
            incomplete = {uid for uid, done in settled.items() if done is False}
            for finding in findings:
                if finding.entity is not None and (
                        finding.entity_uid in incomplete
                        or live.get(id(finding)) in incomplete):
                    demote.append(finding.entity)
                    owner = self._instance_owners.get(id(finding.entity))
                    if owner is not None:
                        demote.append(owner)
            # A Series' instances bear its findings: a series whose
            # scan-time UID the tally holds open -- raised and not handed
            # in, or handed and declined -- keeps them from reading
            # REMEDIATED, whether or not this pass named it. Nothing here
            # lifts them when a later pass completes the Series: as for an
            # owner handed in late, the instance findings handed again, or
            # a re-audit, do. A uid this pass already settled is not asked
            # twice.
            completed = []
            for series, uid in self._series_at_start:
                if uid is None:
                    continue
                done = (settled[uid] if uid in settled
                        else self._scan_tally.settle(uid, by_uid.get(uid, ())))
                if done is False:
                    demote.append(series)
                elif done is True:
                    completed.append((series, uid))
            self._promote_carried_only(completed, pending)
        # The same question asked of the Series as it stands, tally or
        # none. A Series has no stored status, so after a reopen its
        # finding survives only in a report, and a pass handed a plain list
        # without it has no tally to hold it open: without this the
        # instances would read REMEDIATED over a file carrying the source
        # Series UID. So at the pass end each Series is asked the scan's
        # own condition (`_owned_uid_is_open`) under the policy the session
        # judges by: its UID *now* -- one this pass replaced is minted and
        # asks nothing -- non-blank, not minted here, under a value-less
        # REPLACE on `0020,000e`. An open Series demotes only the instances
        # beneath it whose status this pass recorded: a status recorded
        # before the pass is not this pass's to change, and the check has
        # no audit behind it, so it speaks only for what the pass itself
        # stamped. Only a demotion: a Series found closed lifts nothing.
        if self._series_at_start and self._series_policy is not None and self.project_secret:
            from .privacy import _owned_uid_is_open  # pylint: disable=import-outside-toplevel
            before = self._status_revisions_at_start
            for series, _ in self._series_at_start:
                # A satisfied stamp still pending counts as one this pass
                # recorded, though its revision has not moved yet (#989) --
                # but only where it would change the status: on an instance
                # already reading REMEDIATED the stamp records nothing, as
                # it short-circuited when it landed at once, and a status
                # recorded before the pass is not this pass's to change.
                stamped = [instance for instance in series.instances
                           if getattr(instance, "_phi_status_revision", None)
                           != before.get(id(instance))
                           or (id(instance) in pending
                               and instance.phi_status is not PhiStatus.REMEDIATED)]
                if stamped and _owned_uid_is_open(
                        self._series_policy, "0020,000e",
                        getattr(series, "series_instance_uid", None),
                        self.project_secret):
                    demote.extend(stamped)
        # A Series in the list demotes itself and the instances that bear
        # its status.
        demote = [bearer for entity in demote
                  for bearer in ([entity, *entity.instances] if isinstance(entity, Series)
                                 else [entity])]
        # The held satisfied stamps land now, net of the demotions: an
        # entity to be demoted is not stamped REMEDIATED first, so one whose
        # status ends where it began records nothing and its revision does
        # not move (#989). A pending entity in the list ends IDENTIFIED, as
        # it did when its stamp landed at once and was then demoted.
        demoted = {id(entity) for entity in demote}
        for key, entity in pending.items():
            if key not in demoted:
                entity.record_phi_status(PhiStatus.REMEDIATED)
        for entity in demote:
            if (getattr(entity, "phi_status", None) is PhiStatus.REMEDIATED
                    or id(entity) in pending):
                entity.record_phi_status(PhiStatus.IDENTIFIED)

    def _promote_carried_only(self, completed, pending) -> None:
        """Hold a REMEDIATED stamp for each instance the audit recorded
        IDENTIFIED by its Series alone, when this pass completed the Series.

        Positive evidence only (#777, owner ruling Q1 A). An instance is
        added to `pending`, the held satisfied stamps (#989), when all of
        these hold:

        - **The tally's carried-only map** (`_ScanTally._carried_only`)
          names the instance's pass-start SOP UID, mapped to its Series'
          pass-start UID. The audit built it from every finding, so an
          instance with any finding of its own is not in it, whatever
          happened to its UID since. No tally, or a tally from before the
          map, promotes nothing.
        - **The Series' pass-start UID settled complete this pass**
          (`completed`).
        - **The Series reads closed now**: `privacy._owned_uid_is_open`
          under `_series_policy` is False for its UID at the pass end.
          Needs a policy and a secret, as the live arm does. Redundant with
          the live arm, which demotes a held stamp under a Series still
          open; reachable when two Series hold one UID and only one is
          handed in (X16 review).
        - **The instance read IDENTIFIED, current, at pass start**, and
          still does.

        Args:
            completed (list): `(series, pass-start UID)` for each Series
                the tally settled True this pass.
            pending (dict): `id(entity) -> entity`, the held stamps; added
                to in place.
        """
        # Why each gate, each failing closed: an instance with its own
        # finding completes only when that finding is handed in again or a
        # re-audit runs (Q-C5), and absence evidence ("nothing raised under
        # this UID") fails open whenever the UID moved after the audit (a
        # pass that minted the SOP UID with findings open, a `redact()`
        # between the audit and the pass, a finding with no proposal). The
        # map is keyed on the audit-time SOP UID, never on the instance
        # object: after a `redact()` the instance is not the one the audit
        # recorded under that UID, and it stays IDENTIFIED until a
        # re-audit. This changes a status the audit recorded, which #750's
        # rule ("a status recorded before the pass is not this pass's to
        # change") forbids elsewhere: Q1 ruled it for this evidence alone.
        carried = getattr(self._scan_tally, "_carried_only", None)
        if (not carried or not completed or self._series_policy is None
                or not self.project_secret):
            return
        from .privacy import _owned_uid_is_open  # pylint: disable=import-outside-toplevel
        for series, uid in completed:
            if _owned_uid_is_open(self._series_policy, "0020,000e",
                                  getattr(series, "series_instance_uid", None),
                                  self.project_secret):
                continue
            for instance in series.instances:
                status, sop = self._instances_at_start.get(
                    id(instance), (None, None))
                if (status is PhiStatus.IDENTIFIED and sop is not None
                        and carried.get(sop) == uid
                        and getattr(instance, "phi_status", None)
                        is PhiStatus.IDENTIFIED):
                    pending[id(instance)] = instance

    def _live_uid(self, entity) -> Optional[str]:
        """The UID the scan files `entity`'s findings under.

        An instance's SOP Instance UID, a study's Study Instance UID or a
        series' Series Instance UID -- the uids `PhiInspector` writes into
        `entity_uid` -- as the pass began (`_pass_start_uids`); read now
        (`_uid_of`) only for an entity the snapshot does not hold. A
        patient's is its `patient_id` as the pass began
        (`_pass_start_ids`), read back through `_scan_time_patient_id`
        when an earlier pass left this store's pseudonym there.

        Args:
            entity: A Patient, Study, Series, Instance or nested item.

        Returns:
            Optional[str]: The UID; None for a patient the snapshot does
            not hold, and for a nested item.
        """
        # A nested item's owner is not consulted because it could add
        # nothing: `Session._nested_finding_owners` finds an owner
        # *through* the finding's `entity_uid`, so an item has one only
        # when that name is already its instance's UID. A patient's ID is
        # read from the snapshot because the pass may already have replaced
        # it with the pseudonym; a pseudonym an earlier pass left is read
        # back to the ID the audit raised under (#582, L-1).
        if isinstance(entity, Patient):
            return self._scan_time_patient_id(
                entity, self._pass_start_ids.get(id(entity)))
        # As the pass began, like a patient's: the pass itself moves an
        # instance's, a study's and a series' UID, and read now
        # it would be the replacement, under which the audit raised
        # nothing. Read now only for an entity the snapshot does not hold.
        if id(entity) in self._pass_start_uids:
            return self._pass_start_uids[id(entity)]
        return self._uid_of(entity)

    #: Per pass, per jitter scheme: this store's pseudonym of each uid the
    #: tally holds -> that uid. Built lazily by `_scan_time_patient_id`,
    #: reset by `_use_scan_tally`, so a re-audit's tally is never read
    #: through an earlier audit's map.
    _pseudonym_map = None

    def _scan_time_patient_id(self, patient, patient_id):
        """The ID the audit raised `patient`'s findings under.

        `patient_id` as the pass began, unless it is this store's
        pseudonym (`privacy._is_replacement_id`) for an ID the tally
        holds and the tally does not hold the pseudonym itself: then that
        ID. The pseudonym is minted under the patient's own scheme, keyed
        (`_replacement_id_for`) or legacy unkeyed
        (`_unkeyed_replacement_id_for`).

        Args:
            patient: The Patient.
            patient_id: Its `patient_id` as the pass began, or None.

        Returns:
            The ID to settle the patient under.
        """
        # Without this a patient whose ID an earlier pass replaced was
        # settled under the pseudonym, under which the audit raised
        # nothing, so a hand-built finding filed under a wrong uid stamped
        # it REMEDIATED over what the audit raised under its real ID. One
        # HMAC per uid the tally holds, once per pass and scheme, and only
        # on a pass that meets such a patient. Takes no `audit_buffer`
        # (Pin A).
        tally = self._scan_tally
        if (tally is None or not isinstance(patient_id, str)
                or tally.raised_under(patient_id)):
            return patient_id
        from .entities import JITTER_SCHEME_UNKEYED  # pylint: disable=import-outside-toplevel
        from .privacy import (  # pylint: disable=import-outside-toplevel
            _is_replacement_id, _replacement_id_for, _unkeyed_replacement_id_for)

        if not _is_replacement_id(patient_id):
            return patient_id
        scheme = getattr(patient, "_jitter_scheme", None)
        unkeyed = scheme == JITTER_SCHEME_UNKEYED
        if not unkeyed and not self.project_secret:
            return patient_id
        if self._pseudonym_map is None:
            self._pseudonym_map = {}
        if unkeyed not in self._pseudonym_map:
            uids = [uid for uid in list(tally._raised)  # pylint: disable=protected-access
                    if isinstance(uid, str)]
            self._pseudonym_map[unkeyed] = {
                (_unkeyed_replacement_id_for(uid) if unkeyed
                 else _replacement_id_for(uid, self.project_secret)): uid
                for uid in uids}
        return self._pseudonym_map[unkeyed].get(patient_id, patient_id)

    @staticmethod
    def _uid_of(entity) -> Optional[str]:
        """The entity's own UID as it stands now.

        Args:
            entity: An Instance, Study, Series or nested item.

        Returns:
            Optional[str]: The SOP, Study or Series Instance UID; None for a
            nested item, which has none.
        """
        # The Series arm feeds only `_live_uid`, and through it
        # `_pass_start_uids`; it is redundant with the Series settle at the
        # pass end only because `_use_series` is always called beside
        # `_use_scan_tally` -- once, in `Session.anonymize()`. A new caller
        # of `_use_scan_tally` that skips `_use_series` makes this arm
        # load-bearing.
        if isinstance(entity, Instance):
            return entity.sop_instance_uid
        if isinstance(entity, Study):
            return entity.study_instance_uid
        return getattr(entity, "series_instance_uid", None)

    #: The `Patient`/`Study`/`Series` fields the exporter stamps onto every
    #: exported instance from the entity, with the tag each is the value
    #: of (`io_handlers.export_stamp_attributes`). That helper also read
    #: `birth_date`, `sex` and `accession_number` through `getattr` until
    #: issue #869 removed those arms: no slots dataclass has such a field, so
    #: none ever fired. A field added later stamps there, where T11 sees it.
    #:
    #: Keyed on the field, not on `PhiFinding.tag`: a hand-built finding
    #: can carry a tag that disagrees with the field its proposal writes,
    #: and it is the field that was written.
    #:
    #: A class attribute this far down the class rather than a module
    #: constant at the top, on purpose: a line added above the success
    #: block of `_apply_single_remediation` moves the three line-cited
    #: `mark_modified()` calls.
    ENTITY_FIELD_TAGS = {
        "patient_name": "0010,0010",
        "patient_id": "0010,0020",
        "study_date": "0008,0020",
        # No `study_time` since #953: the exporter no longer stamps Study
        # Time from the Study, and the rule of this table is "the fields
        # the exporter stamps". Each file carries its own instance's
        # `0008,0030`. This table, `_stamping_owner`'s arms and
        # `export_stamp_attributes` name the same five tags, which
        # `test_the_stamped_tags_the_owner_arms_and_the_removable_fields_are_one_list`
        # pins.
        # The owners' own UIDs: the exporter stamps both from the
        # entity, and the keyed UID replacement moves the entity, so its
        # instances' top-level copies take the same value in the same
        # write. A Series walks its own instances.
        "study_instance_uid": "0020,000d",
        "series_instance_uid": "0020,000e",
    }

    #: The fields of `ENTITY_FIELD_TAGS` the store keys an owner's row by
    #: (`patients.patient_id`, `studies.study_instance_uid`,
    #: `series.series_instance_uid`). A `REMOVE_TAG` naming one declines
    #: (#949): `_holds_attr_to_remove` and `_owner_field_gone` both read
    #: this, so the arm does not clear it and an already-cleared one is
    #: not read as satisfied. Down here for `ENTITY_FIELD_TAGS`' reason.
    _STORE_KEY_FIELDS = frozenset(
        {"patient_id", "study_instance_uid", "series_instance_uid"})

    @staticmethod
    def _instances_beneath(entity):
        """Every instance under a Patient, a Study or a Series.

        Args:
            entity: A Patient, Study or Series, or any object carrying
                `instances`, `studies` or `series`.

        Yields:
            Instance: Each instance beneath `entity`.
        """
        # The walk `_write_to_instances` writes and `_owner_field_gone`
        # reads, spelled once so the writer and the reader cannot disagree
        # about one instance. `getattr` with defaults because the arms fire
        # for any object carrying the field, test doubles included.
        if hasattr(entity, "instances"):
            yield from getattr(entity, "instances", [])
            return
        studies = getattr(entity, "studies", None)
        if studies is None:
            studies = [entity]
        for study in studies:
            for series in getattr(study, "series", []):
                yield from getattr(series, "instances", [])

    #: `id(nested item) -> Instance` holding it, for the findings of this
    #: pass raised inside a sequence. Empty unless
    #: `_use_instance_owners` is called, so a service used without a
    #: session -- the direct tests, hand-built findings -- stamps the item
    #: alone: it has no graph to find an owner in, and a guess from
    #: `entity_uid` could name the wrong one of two instances sharing a
    #: UID. Read-only: it is a class attribute, so an in-place write would
    #: reach every service in the process; the setter replaces it. Here
    #: rather than in `__init__` for `ENTITY_FIELD_TAGS`' reason above:
    #: nothing is added above the three line-cited `mark_modified()` calls
    #: -- which is also why `MappingProxyType` is imported here and not
    #: with the module's imports.
    #: No reset in `apply_remediation` for the same reason, and none is
    #: needed: `Session.anonymize()` builds a fresh service per call.
    from types import MappingProxyType as _MappingProxyType
    _instance_owners = _MappingProxyType({})

    def _use_instance_owners(self, owners) -> None:
        """Name the instance that holds each nested finding's item.

        A nested success then marks that instance modified and stamps it
        REMEDIATED, and a nested decline names it for the pass-end
        demotion, exactly as a top-level finding on the instance would.
        Without it a nested finding stamps the item alone.

        Args:
            owners: A mapping `id(nested item) -> Instance`; copied, so a
                later change to it does not reach this service.
        """
        self._instance_owners = self._MappingProxyType(dict(owners))

    #: `id(finding) -> the object the session holds at its address` for
    #: the `REMOVE_TAG` findings of this pass, None where the address
    #: cannot be read as done
    #: (`Session._removal_targets`). **None as the whole map means no
    #: session**, not "resolved nothing": a service used without one --
    #: the direct tests, hand-built findings -- has no graph to resolve an
    #: address in and reads `finding.entity`. A class attribute for
    #: `_instance_owners`' reason.
    _removal_objects = None
    #: The decline text for a removal read on an object other than the
    #: finding's entity. Carries the uid only, never a value.
    _STALE_REMOVAL = "not the object this session holds at"

    def _use_removal_targets(self, targets) -> None:
        """Name the live object each `REMOVE_TAG` finding addresses.

        A removal is then satisfied only when that object lacks the tag,
        and one whose address resolved to nothing is never satisfied: a
        report kept across `close()` and a reopen, or a hand-built finding
        whose `entity` is not the object at its `entity_uid` and
        `entity_path`, reads as a decline instead of as done.

        Args:
            targets: A mapping `id(finding) -> live object`, None where the
                address cannot be read as done.
        """
        self._removal_objects = self._MappingProxyType(dict(targets))

    #: Keys of the findings `Session._live_findings` did not hand over
    #: because a pass already removed or emptied the sequence their REPLACE
    #: or SHIFT lived in: nothing is at the address to write, and no value
    #: reaches the export. Counted as handled by the scan tally, as a
    #: satisfied proposal is -- without it, an instance whose container an
    #: earlier partial pass emptied would be demoted over nothing.
    #: Rebound, never mutated, so the class default is safe to share.
    _gone_keys = frozenset()

    def _use_gone_keys(self, keys) -> None:
        """Count `keys` as handled when this pass settles its statuses.

        Args:
            keys: The remediation keys of findings not handed over because
                a pass already removed or emptied their sequence.
        """
        self._gone_keys = frozenset(keys)

    #: `id(entity) -> (patient_id, jitter_scheme)` of the live patient
    #: holding it, read before the pass can replace an ID
    #: (`Session._finding_holders`): what a Patient ID REPLACE and a
    #: SHIFT's seed must belong to. **None as the whole map means no
    #: session**, and nothing is checked, as `_removal_objects` reads it.
    #: A class attribute for `_instance_owners`' reason.
    _holders = None

    def _use_holders(self, holders) -> None:
        """Name the patient holding each entity of this pass, as it begins.

        Enables the Patient ID and date-shift seed checks.

        Args:
            holders: A mapping `id(entity) -> (patient_id, jitter_scheme)`.
        """
        self._holders = self._MappingProxyType(dict(holders))

    #: `id(Instance) -> (Patient, Study, Series)` holding it, for every
    #: instance of the graph (`Session._copy_owners`): the owners the
    #: export stamps Patient's Name, Patient ID, Study Date and the Study
    #: and Series Instance UIDs from. Instances only, so a nested item is
    #: never found in it -- the stamp reaches the dataset root only.
    #: **None as the whole map means no
    #: session**, and nothing is checked, as `_holders` reads it. A class
    #: attribute for `_instance_owners`' reason.
    _copy_owners = None
    #: `(id(owner), field)` for each Patient, Study or Series finding this pass was
    #: handed, by the field it writes. A copy whose owner field is not in
    #: it was not declined by its owner: the owner was simply not handed
    #: in. An owner finding that could not be resolved against the live
    #: graph (a reopen after an unsaved audit, say) is keyed
    #: `(None, field)` and counts as handed for every owner of that field:
    #: it was handed in and declined ("could not be resolved"), and which
    #: live owner it meant is exactly what is unknown, so the copy's row
    #: is kept (fail-closed).
    _owners_handed = frozenset()

    def _use_copy_owners(self, owners, handed=()) -> None:
        """Name the Patient, Study and Series the export stamps each
        instance from, and the owner fields this pass was handed.

        Enables the owner-stamped copy rule (`_owner_stamps_copy`).

        Args:
            owners: A mapping `id(Instance) -> (Patient, Study, Series)`.
            handed: `(id(owner), field)` pairs for the owner findings this
                pass was handed; `(None, field)` for one that could not be
                resolved.
        """
        self._copy_owners = self._MappingProxyType(dict(owners))
        self._owners_handed = frozenset(handed)

    def _owner_stamps_copy(self, entity, finding: PhiFinding,
                           removal: bool = False) -> Optional[str]:
        """Why an instance finding on an owner-stamped copy must not run, or
        None when the copy is not one.

        The export writes `0010,0010` and `0010,0020` from the `Patient`,
        `0008,0020` and `0020,000d` from the `Study` and `0020,000e` from
        the `Series` over whatever the instance holds
        (`io_handlers.export_stamp_attributes`), so an instance's
        top-level copy of one of them is never what the file carries, and
        an instance finding on it that reaches an arm (its owner's write
        did not reach it) does not run. None also when there is no session
        (`_copy_owners` unset) or the instance has no entry
        (`_stamping_owner`).

        **Already there**: when the copy holds the owner's value and a
        remediation record vouches for it, returns `""`, which the
        callers read as satisfied (REPLACE) or run their own checks on
        (SHIFT).

        **A removal** (`removal=True`, #764) is never "already there" on
        the strength of a value, so it never returns `""`: a copy holding
        the owner's value is a file carrying it. Its end state is the
        owner holding *no* value. Then the export writes the element
        empty, and a `_CopyLeftEmpty` is returned whether or not the
        owner was handed in: an owner whose removal ran has not declined.
        The copy is absent by then on every scanned path, because the
        `REMOVE_TAG` arm removes a present copy under such an owner
        before this is asked (`_holds_tag_to_remove`, #948), whatever the
        spelling of its tag since #1012. An owner still holding a value
        gives the two answers below, the decline in a sentence of its
        own.

        Otherwise the copy is first set to what the export writes: the
        owner's current value, rendered as the export renders it
        (`exported_patient_id`, `format_study_date`), `''` for an owner
        holding None -- even when that is the source identifier, since
        the graph copy equals the file. A copy no longer there is not
        re-created. The write is recorded with `_record_what_is_left`
        only when another instance under the same owner vouches for the
        value (it is an owner's write, not a source value). The
        instance's status is re-recorded at the new revision (unless it
        read UNSCANNED): kept when vouched or empty, and otherwise set to
        IDENTIFIED and the instance named in `_declined_entities`, with no
        row, so later successes in the pass cannot leave it REMEDIATED.
        A vouched write then returns `""`, as "already there" does: the
        copy holds the owner's value with the record to say so (#894).

        Then, by whether the owner's finding was handed to this pass
        (`_owners_handed`, keyed `(id(owner), field)` or `(None, field)`):

        - **Handed in (and so declined):** returns a decline reason; the
          decline demotes the instance to IDENTIFIED at the pass end, as
          its owner is.
        - **Not handed in, owner and copy both empty:** returns a
          `_CopyLeftEmpty`, which `_record_decline` routes to `_satisfied`.
        - **Not handed in otherwise:** returns an `_OwnerNotHandedIn`,
          which `_record_decline` writes no row for; the finding is left
          unhandled for the scan tally, and the instance is named for the
          pass-end demotion, tally or none (#960), so it stays IDENTIFIED
          until the owner is acted on and a re-audit runs.

        Writes no audit row itself: the callers return the reason and the
        arm records the row. The reason names the tag and the owner's
        type, never a value.

        Args:
            entity: The entity the finding targets.
            finding (PhiFinding): The instance finding.
            removal (bool): True for a `REMOVE_TAG` finding.

        Returns:
            Optional[str]: None when the copy is not owner-stamped; `""`
            when the end state is already there (never for a
            removal); otherwise a reason (a plain str, a
            `_CopyLeftEmpty` or an `_OwnerNotHandedIn`).
        """
        # An owner's write in this pass reaches the copy and the instance
        # finding folds into it before any arm runs, so a finding here is
        # one whose owner did not write; run anyway, it would write a value
        # no file carries and stamp REMEDIATED over it. No `audit_buffer`:
        # the frozen-surface pin (Pin A) refuses a callee that takes one.
        from .entities import _canonical_tag  # pylint: disable=import-outside-toplevel

        tag = _canonical_tag(finding.remediation_proposal.target_attr)
        stamp = self._stamping_owner(entity, tag)
        if stamp is None:
            return None
        owner, value = stamp
        value = "" if value is None else value
        # The copy already holds what an owner's write left on it -- an
        # earlier pass handed the owner and this one the instance: the
        # end state is there, and a decline would be REVIEW_REQUIRED over
        # nothing. `""` tells the callers so: REPLACE reads it as
        # satisfied, SHIFT runs its own checks. Never for a removal: a
        # copy holding the owner's value is a file carrying that value,
        # which is the opposite of what REMOVE asks (#764).
        if (not removal and entity.attributes.get(tag) == value
                and entity.remediation_vouches_for(tag, value)):
            return ""
        if tag in entity.attributes and entity.attributes[tag] != value:
            # The status it had, re-recorded at the revision the write
            # produced, as `_write_to_instances` keeps it: a status at the
            # old revision reads UNSCANNED, which the pass-end demotion
            # would not take to IDENTIFIED.
            status = entity.phi_status
            # Recorded as a remediation's output only when it is one: when
            # the owner's value is what an owner's write left on another
            # of its copies. Usually it is the source value -- the owner
            # declined or was not handed in -- and a record would make the
            # next lock read an original as a replacement, and a later
            # pass read it as already remediated.
            # Every instance under the owner: the walk `_write_to_instances`
            # writes, so "another copy under the same owner" means one thing.
            vouched = any(other.remediation_vouches_for(tag, value)
                          for other in self._instances_beneath(owner) if other is not entity)
            if vouched:
                self._record_what_is_left(entity, tag, value)
            entity.set_attr(tag, value)
            # Not re-recorded when it read UNSCANNED: that would write
            # UNSCANNED over the raw `_phi_status` a stale status leaves,
            # which the pass reads the same, but which the ID-less
            # patient re-key gate (`io_handlers._its_key_is_in_use`) reads
            # as scan evidence, stale included. Equivalent for the pass;
            # not for the gate.
            if status is not PhiStatus.UNSCANNED:
                # Fail-closed: a value no record vouches for, and not
                # empty, is an identifier the policy names -- the source
                # name or date the file carries -- so the instance reads
                # IDENTIFIED, not the REMEDIATED an earlier pass left it,
                # which would grade PASS over a name set back on its
                # Patient after the pass.
                entity.record_phi_status(
                    status if vouched or value == "" else PhiStatus.IDENTIFIED)
            if not (vouched or value == ""):
                # ...and named for the pass-end demotion, as a decline
                # names its entity: the instance's other findings in this
                # pass stamp it REMEDIATED after this, and the scan tally
                # does not demote it -- an earlier pass already acted on
                # this key. Not a decline: no row.
                self._declined_entities.append(entity)
            if vouched and not removal:
                # The copy now holds what an owner's write left on its
                # siblings, with the record to say so: the end state the
                # check above reads as already there, so it is read the
                # same way when this pass has just put it there. Without
                # this, a file of a study an earlier pass renamed, whose
                # patient findings name another patient object (a kept
                # report, or a 1.0.x store's empty patient, #1065), fell
                # to the not-handed branch below and read IDENTIFIED
                # beside a re-audit that raised nothing (#894, #1072).
                return ""
        field = next(f for f, t in self.ENTITY_FIELD_TAGS.items() if t == tag)
        handed = bool({(id(owner), field), (None, field)} & self._owners_handed)
        if removal and value == "":
            # The owner holds no value, so the export writes the element
            # empty, and the copy is absent (the arm removes a present
            # one, #948, at its canonical key since #1012): nothing is
            # left in the graph or the file,
            # which is the end state REMOVE asks for. Whether or not the owner was handed
            # in: an owner whose own removal ran, or was already there,
            # has not declined, and a row here would grade a report
            # handed twice REVIEW_REQUIRED over a clean graph (#567).
            return _CopyLeftEmpty(tag)
        if not handed:
            if value == "" and entity.attributes.get(tag, "") == "":
                # The owner holds no value -- a Study Date the source
                # spelled `1994.11.05`, which no Study holds -- so the
                # export writes the element empty and the copy is empty
                # too: nothing is left to act on, and the finding is
                # satisfied, not left for an owner finding that will
                # never exist; left unhandled, the instance would read
                # IDENTIFIED beside a PASS. A declined owner keeps its
                # row (this is only the not-handed case).
                return _CopyLeftEmpty(tag)
            # The owner was not handed in: no decline row, since nothing
            # declined, and the finding is left unhandled, so the scan
            # tally keeps the instance IDENTIFIED and condition 7 grades
            # the run REVIEW_REQUIRED until the owner is acted on; a
            # later pass handing the owner, then a re-audit, clears it. A
            # row here would be permanent: every decline row ever written
            # grades.
            self.logger.info(
                f"{tag} on {self._log_subject(finding)} follows its "
                f"{type(owner).__name__}, which this pass was not handed")
            return _OwnerNotHandedIn(tag)
        if removal:
            # Its own sentence: #624's "whose value this pass did not
            # write" is false where the owner's REPLACE did write, in the
            # same pass, beside a hand-built instance REMOVE (Q2 A).
            reason = (f"{tag} is written by the export from the "
                      f"{type(owner).__name__}, which still holds a value, so "
                      "removing the instance's copy would not remove it from "
                      "the file; the copy holds the value the export writes")
        else:
            reason = (f"{tag} is written by the export from the "
                      f"{type(owner).__name__}, whose value this pass did not write; "
                      "the instance's copy holds the value the export writes")
        self.logger.warning(
            f"Remediation declined for {self._log_subject(finding)}: {reason}")
        return reason

    def _stamping_owner(self, entity, tag):
        """The owner the export stamps `tag` from on `entity`, and the
        value it stamps.

        The one table of "the tags an owner stamps" on this path:
        `_owner_stamps_copy` reads the value, `_owner_stamps_a_value`
        only whether there is one.

        Args:
            entity: The entity a finding targets.
            tag (str): The canonical `gggg,eeee` tag.

        Returns:
            Optional[tuple]: `(owner, value)` -- the Patient, Study or
            Series, and its value as the export renders it
            (`exported_patient_id`, `format_study_date`), None for a
            field holding none. None as the whole answer when there
            is no session (`_copy_owners` unset), `entity` is not an
            instance of the graph (a nested item never is), or `tag`
            is not one the export stamps from an owner.
        """
        # The same five tags as `ENTITY_FIELD_TAGS`, spelled as arms
        # because each owner's value is rendered its own way.
        from .entities import exported_patient_id  # pylint: disable=import-outside-toplevel

        owners = (self._copy_owners or {}).get(id(entity))
        if owners is None:
            return None
        patient, study, series = owners
        if tag == "0010,0010":
            return patient, patient.patient_name
        if tag == "0010,0020":
            return patient, exported_patient_id(patient)
        if tag == "0008,0020":
            from .io_handlers import format_study_date  # pylint: disable=import-outside-toplevel
            return study, format_study_date(study.study_date)
        # The owned UIDs: the export stamps them from the Study and the
        # Series as they stand, so a copy written as the replacement while
        # its owner kept the source would be a file carrying the source
        # beside a graph and a REMEDIATED stamp that said otherwise.
        if tag == "0020,000d":
            return study, study.study_instance_uid
        if tag == "0020,000e":
            return series, series.series_instance_uid
        return None

    def _owner_stamps_a_value(self, entity, tag) -> bool:
        """Whether the export stamps a value from its owner over `tag` on
        `entity`, an instance's top-level copy.

        Args:
            entity: The entity a finding targets.
            tag (str): The tag, in any case.

        Returns:
            bool: True when `_stamping_owner` names an owner for it and
            that owner holds a value. False when the owner holds None
            or `''` (the export then writes the element empty), with
            no session, for a nested item, and for any other tag.
        """
        from .entities import _canonical_tag  # pylint: disable=import-outside-toplevel

        stamp = self._stamping_owner(entity, _canonical_tag(tag))
        return stamp is not None and stamp[1] not in (None, "")

    def _owner_stamps_removal(self, entity, finding: PhiFinding) -> Optional[str]:
        """`_owner_stamps_copy` for a `REMOVE_TAG` that reached no arm.

        Args:
            entity: The entity the finding targets.
            finding (PhiFinding): The finding.

        Returns:
            Optional[str]: None for any other action, for an entity that
            is not a `DicomItem`, and for a copy no owner stamps;
            otherwise `_owner_stamps_copy`'s answer for a removal,
            which is never `""`.
        """
        if (finding.remediation_proposal.action_type != "REMOVE_TAG"
                or not hasattr(entity, "set_attr")):
            return None
        return self._owner_stamps_copy(entity, finding, removal=True)

    def _removal_subject(self, finding: PhiFinding, entity):
        """What a removal's absence is read on.

        Args:
            finding (PhiFinding): The `REMOVE_TAG` finding.
            entity: The finding's own entity.

        Returns:
            `entity` with no session; otherwise the session's live object
            at the finding's address, or None when it has none.
        """
        if self._removal_objects is None:
            return entity
        return self._removal_objects.get(id(finding))

    #: What the session's last `audit()` raised, per scan-time entity uid:
    #: a `_ScanTally`, or None when there is no audit behind the
    #: pass -- hand-built findings, a reopened session -- which keeps the
    #: pass's own accounting. Set by `_use_scan_tally`; a class attribute
    #: for `_instance_owners`' reason.
    _scan_tally = None
    #: Keys of the proposals whose end state the graph already held this
    #: pass, counted as handled by the tally; each ends its key for the
    #: rest of the pass (#636). Rebound, never mutated, so the class
    #: default is safe to share.
    _satisfied_keys = frozenset()
    #: `id(Patient) -> patient_id` as the pass began, for `_live_uid`.
    #: Set with the tally; read-only for `_instance_owners`' reason.
    _pass_start_ids = _MappingProxyType({})
    #: `id(entity) -> its SOP, Study or Series Instance UID` as the pass
    #: began, for `_live_uid`. Set with the tally; read-only.
    _pass_start_uids = _MappingProxyType({})

    def _use_scan_tally(self, tally, findings=()) -> None:
        """Settle this service's passes against `tally`.

        Pass the session's own tally, not a copy: a partial pass leaves the
        keys it handled in it, so the next pass over the same audit
        completes what this one did not. Call it before
        `apply_remediation`, and beside `_use_series`.

        Each patient the findings resolve to has its `patient_id`
        snapshotted here, before the pass can replace it, so a patient
        finding filed under a wrong uid or none is still settled under the
        patient's real one; each other entity's UID is snapshotted likewise
        (`_pass_start_uids`). A patient whose ID an earlier pass already
        replaced is snapshotted as its pseudonym, which the settle reads
        back to the ID the audit raised under (#582,
        `_scan_time_patient_id`).

        Args:
            tally (_ScanTally): The last audit's tally, or None.
            findings: The pass's findings.
        """
        # Here and not at the top of `apply_remediation`, which would move
        # the three line-cited `mark_modified()` calls.
        self._scan_tally, self._pseudonym_map = tally, None
        self._pass_start_ids = self._MappingProxyType({
            id(f.entity): f.entity.patient_id for f in findings
            if isinstance(f.entity, Patient)})
        # The same for the UIDs the pass may replace.
        self._pass_start_uids = self._MappingProxyType({
            id(f.entity): self._uid_of(f.entity) for f in findings
            if f.entity is not None and not isinstance(f.entity, Patient)})

    #: `(series, its Series Instance UID as the pass began)` for every
    #: series of the session's graph. A Series has
    #: no status; its instances bear its findings, so an incomplete Series
    #: uid demotes them at the pass end. Empty without a session, where a
    #: declined Series still demotes its own instances. Read-only for
    #: `_instance_owners`' reason.
    _series_at_start = ()
    #: The policy the pass end asks each Series under: the one the
    #: session last audited under, else its configuration's.
    _series_policy = None
    #: Each instance's status revision as the pass began, so the pass end
    #: can tell the statuses this pass recorded from the rest.
    _status_revisions_at_start = {}
    #: `id(instance) -> (its status as the pass began, read through the
    #: property, and its SOP Instance UID then)`, for the promotion arm
    #: (#777).
    _instances_at_start = {}

    def _use_series(self, series, phi_tags) -> None:
        """Snapshot each series and its UID before the pass can replace it,
        each instance's status revision, and the policy a Series' UID is
        judged under at the pass end.

        Call it beside `_use_scan_tally`, before `apply_remediation`.
        Each instance's status (read through the property) and SOP UID are
        snapshotted too, for the promotion arm.

        Args:
            series: Every Series of the session's graph.
            phi_tags: The policy the session last audited under, else its
                configuration's.
        """
        self._series_at_start = tuple(
            (s, getattr(s, "series_instance_uid", None)) for s in series)
        self._status_revisions_at_start = self._MappingProxyType({
            id(instance): getattr(instance, "_phi_status_revision", None)
            for s, _ in self._series_at_start for instance in s.instances})
        # Read through the property, so a status an edit left stale reads
        # UNSCANNED, and with the SOP UID the pass may replace (#777).
        self._instances_at_start = self._MappingProxyType({
            id(instance): (getattr(instance, "phi_status", None),
                           getattr(instance, "sop_instance_uid", None))
            for s, _ in self._series_at_start for instance in s.instances})
        self._series_policy = phi_tags

    def _write_to_instances(self, entity, field: str) -> Optional[Tuple[int, int]]:
        """Write the value a Patient, Study or Series field now holds onto
        each instance beneath it that carries the field's tag.

        The value is the entity's own, read after the arm wrote it: a
        replacement, a shifted date rendered as the exporter renders it
        (`format_study_date`, "YYYYMMDD"), or None, which removes the tag
        from the instance. Only a copy that exists is replaced, and only
        at the top level of `attributes`. Each write is preceded by
        `_record_what_is_left`; a removal deletes the key and marks the
        instance modified. Each copy written is recorded in
        `_owner_copies`, so an instance finding on it later in the pass
        folds into this write (see `_folds_into_owner`).

        Each instance keeps the PHI status it had, re-recorded at the
        revision the write produced; it is not stamped REMEDIATED. An
        instance already UNSCANNED stays so.

        Args:
            entity: The entity the arm wrote.
            field (str): The attribute it wrote.

        Returns:
            Optional[Tuple[int, int]]: `(written, folds)` -- how many
            instance copies were written, and how many instance
            findings in this pass are waiting to fold into them -- or
            None when the write does not apply: `entity` has `set_attr`
            (an item, whose tag the arm wrote directly), or `field` is
            not one the exporter stamps.
        """
        # The value is read back off the entity rather than passed in from
        # the arm: that is the one source the exporter reads too
        # (`export_stamp_attributes`), and it makes the three actions one
        # case. Written as the entity's value, not as a relative shift of
        # the instance's copy: `anonymize(findings=[...])` takes findings
        # in any order, so a copy the instance's own SHIFT_DATE already
        # shifted would move twice. An instance without the tag is not
        # given one: a tag fabricated onto the graph would be a decoy
        # element the file never held. Top-level only, because the
        # exporter's stamp (`_merge(ds, ctx.patient_attributes)`) reaches
        # the dataset root only.
        #
        # The status is re-recorded, not stamped REMEDIATED: the values
        # written here are the module's own replacements, which identify
        # nobody, but `anonymize(findings=[...])` with the patient's
        # findings alone would then vouch for an instance whose own
        # IDENTIFIED findings were never applied. Not left alone either:
        # the write moves the revision, and a status at the old revision
        # reads UNSCANNED, which the manifest reads as not anonymized.
        if hasattr(entity, "set_attr"):
            return None
        tag = self.ENTITY_FIELD_TAGS.get(field)
        if tag is None:
            return None

        value = getattr(entity, field, None)
        if hasattr(value, "strftime"):
            # Lazy: io_handlers is the heavy module, and this is the
            # one spelling of "a Study's date as a DA string".
            from .io_handlers import format_study_date
            value = format_study_date(value)

        # A Patient walks its studies; a Study walks its own series and
        # no sibling's; a Series its own instances.
        written = folds = 0
        for instance in self._instances_beneath(entity):
            if tag not in instance.attributes:
                continue
            status = instance.phi_status
            self._record_what_is_left(instance, tag, value)
            if value is None:
                del instance.attributes[tag]
                instance.mark_modified()
            else:
                instance.set_attr(tag, value)
            if status is not PhiStatus.UNSCANNED:
                instance.record_phi_status(status)
            # This copy now holds the owner's value; an instance finding
            # on it later in the pass folds into this write rather than
            # running. Whether the write removed it: a REMOVE folds
            # only into a removal, anything else only into a value.
            removed = value is None
            self._owner_copies[(id(instance), tag)] = removed
            folds += self._pending_folds.get((id(instance), tag, removed), 0)
            written += 1
        return written, folds

    @staticmethod
    def _entity_findings_first(findings) -> list:
        """The findings with every entity-level one first.

        Entity-level means the finding's entity has no `set_attr`: a
        `Patient`, `Study` or `Series`, whose write reaches the instances'
        copies through `_write_to_instances`. Stable, so each half keeps
        the caller's relative order -- the deepest-first order of
        private-sequence removals included. A finding with no entity sorts
        with the entity-level half; it only declines, so where it sits
        changes nothing.

        Args:
            findings: The pass's findings.

        Returns:
            list: The findings, reordered.
        """
        return sorted(findings, key=lambda f: hasattr(f.entity, "set_attr"))

    def _folds_into_owner(self, finding: PhiFinding) -> bool:
        """Whether an instance finding folds into an owner's write.

        True when an entity-level write earlier in this pass reached
        exactly this copy: the finding's own instance, at the top level,
        on the tag the owner wrote. A folded finding does not run.

        A REMOVE folds only into a write that *removed* the copy, and
        anything else only into one that wrote a value (`_owner_copies`
        records which). An owner that wrote a value does not absorb an
        instance REMOVE: that finding reaches `_owner_stamps_copy`, which
        declines it with a row and leaves the copy holding the owner's
        value, since the file carries it (#764). One rule feeds both
        levels on every scanned path, so that pairing only arises from a
        hand-built list.

        Three things never fold:

        - **A mismatch of the two** above.
        - **A nested copy.** The owner's write and the exporter's stamp
          reach the dataset root only; a copy inside a sequence is the
          instance scan's to judge.
        - **A copy the owner's write did not reach** -- the owner's own
          finding declined, or was not handed in. `_owner_stamps_copy`
          then decides the finding.

        Args:
            finding (PhiFinding): The instance finding.

        Returns:
            bool: True when the finding folds and must not run.
        """
        proposal = finding.remediation_proposal
        # No `entity_path` check is needed: a nested finding's entity is
        # its sequence item, and `_owner_copies` holds only the instances
        # the owner wrote, so the lookup cannot find one.
        # No "is this an instance?" check either, for the same reason as
        # the nested case: a Patient, a Study or a None entity is never in
        # `_owner_copies`, which holds only the instances the owner wrote
        # -- so the lookup alone decides. `.get` is None for a copy no
        # owner reached, and `None is True/False` is False.
        removed = self._owner_copies.get((id(finding.entity), proposal.target_attr))
        return removed is (proposal.action_type == "REMOVE_TAG")

    @staticmethod
    def _foldable_instance_findings(findings: list) -> dict:
        """Count the instance findings that fold if an owner's write
        reaches their copy.

        Called before the pass, so an owner's audit row can name its folds
        when it is appended. One count per loop key (`_remediation_key`):
        the copy that holds a value counts the key when its first finding
        is not a REMOVE, and the removed copy counts it when any finding
        on it is a REMOVE.

        Args:
            findings (list): The pass's findings.

        Returns:
            dict: `(id(instance), tag, removed) -> count`, where `removed`
            is whether the owner's write removed the copy.
        """
        # Counted up front so no row is rewritten after it is appended
        # (the frozen-surface Pin A refuses that). Only a copy an owner's
        # write reaches is ever asked for its count, so a finding counted
        # here whose copy no owner reaches costs nothing.
        #
        # Per loop key, because that is what the loop runs: it takes each
        # key at most once, and the key carries no action, so of several
        # findings on one key only one can fold. On a copy holding a value,
        # the key's *first* finding ends it: a non-REMOVE folds, and a
        # REMOVE applies and removes the copy, after which the rest are
        # duplicates. On a removed copy every non-REMOVE declines
        # (`_replace_on_item`, `_shift_target_moved`, the arm's bottom
        # `else`) and a decline claims no key, so the key reaches its first
        # REMOVE, which folds. That relies on `_shift_target_moved`
        # declining an absent target: a SHIFT that re-created the copy
        # would claim the key, and its REMOVE would never fold. Counting
        # per `(key, removed)` instead would over-claim: a REMOVE and a
        # REPLACE on one tag would be two folds waiting.
        #
        # A satisfied proposal claims its key too (#636). That leaves the
        # count as it was because, on every scanned shape, no non-REMOVE
        # is satisfied on a copy an owner's write removed: REPLACE and
        # SHIFT reach `_owner_stamps_copy` there and decline.
        #
        # A finding that raises claims no key. On a value copy a REMOVE
        # that raises leaves the key to a later non-REMOVE, which folds and
        # is not counted, so the row under-claims by one; before the pass a
        # REMOVE that will raise cannot be told from one that will apply.
        # The copy is the first finding's, which is exact while the
        # findings on a key name one entity; two entities sharing a UID can
        # under-claim the same way.
        chains = {}
        for finding in findings:
            proposal = finding.remediation_proposal
            if not proposal or not hasattr(finding.entity, "set_attr"):
                continue
            remove = proposal.action_type == "REMOVE_TAG"
            # `[copy, first is a REMOVE, any is a REMOVE]`; the copy is the
            # first finding's (see the comment above).
            chain = chains.setdefault(_remediation_key(finding), [
                (id(finding.entity), proposal.target_attr), remove, False])
            chain[2] = chain[2] or remove
        pending = {}
        for (instance, tag), first_remove, any_remove in chains.values():
            for removed, counts in ((False, not first_remove), (True, any_remove)):
                if counts:
                    pending[(instance, tag, removed)] = pending.get(
                        (instance, tag, removed), 0) + 1
        return pending

    def _resolve_patient_id(self, entity, proposal: PhiRemediation = None) -> Optional[str]:
        """Resolve the Patient ID a date shift is seeded on.

        The proposal's `metadata["patient_id"]` first, then the entity's
        own non-empty `patient_id`.

        Args:
            entity: The entity being modified.
            proposal (PhiRemediation, optional): The proposal containing
                metadata.

        Returns:
            Optional[str]: The Patient ID, or None when neither holds one.
        """
        # The proposal's metadata first: the scan records the Patient ID
        # the date shift is seeded on there.
        if proposal and proposal.metadata and "patient_id" in proposal.metadata:
            return proposal.metadata["patient_id"]

        if hasattr(entity, "patient_id") and entity.patient_id:
            return entity.patient_id

        return None

    def _get_date_shift(self, patient_id: str, scheme: str) -> int:
        """The deterministic day offset for a patient, within the jitter
        range.

        Seeded on the patient's canonical key
        (`privacy.canonical_patient_key`), so the original Patient ID and
        the pseudonym a pass wrote over it give one offset. For a keyed
        patient the key is derived under the project secret, so the offset
        is the same per patient across stores holding the same secret and
        jitter range, and cannot be computed from anything an export
        carries. With no secret, `canonical_patient_key` raises
        `RuntimeError` for a keyed patient; there is no unkeyed fallback.
        The offset is `key % span + min_days`; a reversed range never
        reaches here (`__init__` refuses it, #731).

        Args:
            patient_id (str): The seed Patient ID, original or pseudonym.
            scheme (str): The patient's jitter scheme; a legacy patient
                (`JITTER_SCHEME_UNKEYED`) keeps the offset its store
                already gave its dates.

        Returns:
            int: The number of days to shift (positive or negative).
        """
        # `scheme` is required rather than guessed: guessing would give a
        # legacy patient a second offset beside the one its dates already
        # carry.
        val = canonical_patient_key(patient_id, self.project_secret, scheme)

        min_days = self.jitter_config.get("min_days", -365)
        max_days = self.jitter_config.get("max_days", -1)

        span = max_days - min_days + 1
        if span < 1:
            span = 1

        offset = (val % span) + min_days
        return offset

    #: The shapes `_shift_date_string` shifts, matched whole and
    #: ASCII-only. A DA, or a DT at second precision (optionally with a
    #: fraction) whose first eight digits are its date; the non-standard
    #: dotted DT; and the ISO date and date-time. Hour- and
    #: minute-precision DT are deliberately absent: see "Do not widen the
    #: accept set" in `_shift_date_string`'s body.
    _DA_OR_DT = (r"([0-9]{4})([0-9]{2})([0-9]{2})"
                 r"(?:([0-9]{2})([0-9]{2})([0-9]{2})(?:\.[0-9]{1,6})?)?")
    _DOTTED_DT = (r"([0-9]{4})([0-9]{2})([0-9]{2})"
                  r"\.([0-9]{2})([0-9]{2})([0-9]{2})(?:\.[0-9]+)?")
    _ISO = (r"([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})"
            r"(?:([ T])([0-9]{1,2}):([0-9]{1,2}):([0-9]{1,2}))?")

    @staticmethod
    def _shift_date_string(date_val, days: int) -> Optional[str]:
        """Shift a date by `days`.

        A None return is what the `SHIFT_DATE` arm records as a decline,
        and `_date_shift_declines` reads as "would decline".

        A `date` or `datetime` is shifted as itself. A string is read by
        shape, and only these shapes shift:

        - `YYYYMMDD` (DA), and a DT that begins with one at second
          precision -- `...HHMMSS`, `...HHMMSS.F` to six fraction digits.
          The date moves; everything after it is re-attached exactly as
          written.
        - The dotted DT `YYYYMMDD.HHMMSS[.F...]`, the same way.
        - ISO `YYYY-MM-DD`, optionally with a space and `HH:MM:SS` or with `THH:MM:SS`,
          rendered zero-padded.

        The time part must be a clock time (hour < 24, minute and second
        < 60), and a shift that leaves years 1-9999 declines. TM-shaped
        values, six- and seven-digit dates, a dotted time that is not six
        digits, and hour- and minute-precision DT (10 or 12 digits) all
        decline.

        Args:
            date_val (Union[str, date, datetime]): The original date value.
            days (int): Delta in days.

        Returns:
            Optional[str]: The shifted value (a `date`/`datetime` for one),
            or None when the value is declined.
        """
        # Matching is by whole-string, length-strict pattern, not
        # `strptime`, whose `%Y%m%d` is not length-strict and would read a
        # TM (`072731`), a six-digit date or an hour-precision DT as a date
        # and fabricate a shifted value.
        #
        # Do not widen the accept set. `_date_shift_declines` answers
        # "would this shift" for the legacy scan branch, which skips what
        # would shift as already shifted, so a wider parser silently skips
        # PHI on a legacy store: a 10- or 12-digit DT such a store can still
        # hold unshifted must keep declining, even though it could be
        # shifted correctly.
        # Local: the patterns are wanted on this path only, and `re`
        # caches their compiled forms.
        import re  # pylint: disable=import-outside-toplevel

        if hasattr(date_val, 'strftime'):
            return date_val + timedelta(days=days)
        if date_val is None:
            return None
        text = str(date_val).strip()

        def moved(year, month, day):
            """Move a calendar date by `days`.

            Args:
                year (str): The year digits.
                month (str): The month digits.
                day (str): The day digits.

            Returns:
                Optional[datetime]: The moved date, or None when the date
                is invalid or the result leaves years 1-9999.
            """
            try:
                return datetime(int(year), int(month), int(day)) + timedelta(days=days)
            except (ValueError, OverflowError):
                return None

        def is_clock_time(hour, minute, second):
            """Whether the parts form a clock time; a missing part passes.

            Args:
                hour (Optional[str]): The hour digits, or None.
                minute (Optional[str]): The minute digits, or None.
                second (Optional[str]): The second digits, or None.

            Returns:
                bool: True when hour < 24 and minute and second < 60.
            """
            return all(part is None or int(part) < limit
                       for part, limit in ((hour, 24), (minute, 60), (second, 60)))

        for pattern in (RemediationService._DA_OR_DT, RemediationService._DOTTED_DT):
            match = re.fullmatch(pattern, text)
            if match is None:
                continue
            shifted = moved(*match.group(1, 2, 3))
            if shifted is None or not is_clock_time(*match.group(4, 5, 6)):
                return None
            return (f"{shifted.year:04d}{shifted.month:02d}{shifted.day:02d}"
                    f"{text[8:]}")

        match = re.fullmatch(RemediationService._ISO, text)
        if match is None:
            return None
        shifted = moved(*match.group(1, 2, 3))
        if shifted is None or not is_clock_time(*match.group(5, 6, 7)):
            return None
        rendered = f"{shifted.year:04d}-{shifted.month:02d}-{shifted.day:02d}"
        if match.group(4):
            hour, minute, second = (int(part) for part in match.group(5, 6, 7))
            rendered += f"{match.group(4)}{hour:02d}:{minute:02d}:{second:02d}"
        return rendered


def _date_shift_declines(value) -> bool:
    """True when the `SHIFT_DATE` arm's parser would leave `value` unshifted.

    Asked by the legacy branch of `PhiInspector._scan_instance`, for an
    instance hydrated from a store with no per-value shift records, which
    keeps the entity-level rule (`Study.date_shifted`): a value the arm
    cannot parse is raised again even while a sibling date on the same
    entity was shifted.

    The answer is the arm's own parser (`_shift_date_string`), so the scan
    re-raises exactly what the arm declines: a DA range, a multi-valued
    DA, a DT with a UTC offset, a TM-shaped value (`072731`) and a
    six-digit date answer True, as `'notadate'` does. Blank (None or
    whitespace) is False, because the arm skips a blank value without a
    decline. The arm's other decline, an unresolvable Patient ID, is not
    modelled: do not rely on this for it.

    Args:
        value: The date value as the scan read it.

    Returns:
        bool: True when the arm would decline to shift `value`.
    """
    # The blank guard stays although the scan's own blank arm sits above
    # the legacy branch: the predicate is also read directly, paired
    # against the arm's blank-value guard, and must agree with it.
    #
    # Not modelling the Patient ID decline is safe. Within one pass one
    # Patient ID seeds every date proposal on a patient, so an
    # unresolvable one declines them all. Across passes, on the legacy
    # path, a Patient ID since emptied makes the arm decline on the ID
    # instead, and the value still ends raised, declined and IDENTIFIED;
    # one replaced rather than emptied seeds the same offset.
    if value is None or not str(value).strip():
        return False
    # The class's own module; the parser is private to it, not to the class.
    return RemediationService._shift_date_string(  # pylint: disable=protected-access
        value, 0) is None


def _remediation_key(finding: PhiFinding) -> tuple:
    """What `apply_remediation` dedupes on, and what the scan tally counts.

    Args:
        finding (PhiFinding): A finding with a remediation proposal.

    Returns:
        tuple: `(entity_uid, entity_path, target_attr)`: the attribute the
        proposal writes, and where it lives.
    """
    # One spelling for both readers, so "already handled" and "what the
    # audit raised" cannot drift apart. See the comment at the dedup in
    # `apply_remediation` for why each part is there.
    return (finding.entity_uid, finding.entity_path,
            finding.remediation_proposal.target_attr)


#: The width of the scan tally's hash-sum.
_TALLY_MASK = (1 << 64) - 1


# Imported here, not at the top: a line added above this module's three
# line-cited `mark_modified()` calls moves them, and each is cited by line
# number.
import hashlib  # pylint: disable=wrong-import-position,wrong-import-order
import json  # pylint: disable=wrong-import-position,wrong-import-order
import uuid  # pylint: disable=wrong-import-position,wrong-import-order
from .entities import _canonical_tag  # pylint: disable=wrong-import-position


#: One encoder for every key: `json.dumps` with non-default arguments
#: builds a new one per call, which is measurably slower per key.
_KEY_ENCODER = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"))


def _canonical_key(value) -> str:
    """A remediation key as text that is the same in every process.

    JSON for a key it can encode, which keeps `1`, `True`, `"1"` and
    `None` four keys; otherwise `"~"` plus `_typed_key`'s spelling (no
    JSON text begins with `~`).

    Args:
        value: The key.

    Returns:
        str: The canonical text.
    """
    # A scan's key is `(str, tuple of (str, int) pairs, str)`, which JSON
    # spells one way, in C (faster than `_typed_key`). A key JSON refuses
    # can only come from a hand-built finding.
    try:
        return _KEY_ENCODER.encode(value)
    except (TypeError, ValueError):
        return "~" + _typed_key(value)


def _typed_key(value) -> str:
    """The fallback spelling of a key: tagged by type, `repr` for anything
    else.

    For an object with a default `repr` the spelling differs between
    processes, and such a key then fails to match, which the tally reads
    as incomplete (fail-closed), never as complete.

    Args:
        value: The key or a part of it.

    Returns:
        str: The type-tagged text.
    """
    if value is None:
        return "n"
    if isinstance(value, bool):
        return "b1" if value else "b0"
    if isinstance(value, int):
        return f"i{value}"
    if isinstance(value, str):
        return "s" + json.dumps(value, ensure_ascii=True)
    if isinstance(value, tuple):
        return "t(" + ",".join(_typed_key(v) for v in value) + ")"
    return f"o{type(value).__qualname__}:{value!r}"


def _key_hash(key) -> int:
    """64 bits of blake2b over `_canonical_key(key)`.

    Args:
        key: A remediation key.

    Returns:
        int: The hash, little-endian.
    """
    return int.from_bytes(hashlib.blake2b(
        _canonical_key(key).encode("utf-8"), digest_size=8).digest(), "little")


def _key_digest(keys) -> int:
    """The 64-bit sum of `_key_hash(key)` over a set of remediation keys.

    The same in every process.

    Args:
        keys: The remediation keys.

    Returns:
        int: The sum, modulo 2**64.
    """
    # Must not be `hash(key)`: that is salted per process, and a report
    # carries its scan's tally into whatever process reopens the store,
    # where a salted hash would settle every uid False.
    return sum(_key_hash(key) for key in keys) & _TALLY_MASK


class _ScanTally:
    """What the most recent `audit()` raised, per scan-time `entity_uid`.

    `anonymize(findings=...)` applies what it is handed, and each success
    stamps its entity REMEDIATED; the tally is how a pass knows what else
    the audit raised against an entity it touched, so one finding handed
    alone does not leave the entity REMEDIATED over the rest. It holds,
    per uid, the count of distinct remediation keys the audit raised and
    their 64-bit hash-sum, not the keys.

    `settle(uid, handled)` is asked once per pass for each uid the pass's
    findings name, with the keys the pass handled under it (applied,
    folded into an owner's write, or already satisfied):

    - **None**: the audit raised nothing under that uid. No opinion; the
      pass accounts for itself, as a pass with no audit behind it does.
      Asked about a finding's named uid *and* its entity's own UID
      (`RemediationService._settle_statuses`), so a wrong or missing name
      reaches None only when that own UID is not one the audit raised
      under either: an instance `redact()` gave a new UID since, a
      hand-built patient whose ID the audit never saw, or a nested item.
      (A patient whose ID an earlier pass replaced is read back to the
      ID the audit raised under, #582.)
    - **True**: the handled keys, merged with those earlier passes since
      the same audit handled, are exactly the raised set. The uid is dropped,
      so a later pass over it has no opinion either.
    - **False**: they are not. The merged set is kept in `_partial` until
      a later pass completes it, so two complementary partial passes end
      complete and the same partial list handed twice does not: the
      comparison is between sets, never a running count.

    A merged set holding a key the audit did not raise under that uid is
    incomplete (fail-closed): such a key can demote an entity and never
    complete one. That includes a finding from an earlier audit, since the
    tally is the most recent `audit()`'s only: an instance with nothing
    left on it then reads IDENTIFIED until the next `audit()`.

    `audit()` puts a copy on its report (`report._scan_tally`), and a
    report kept across `close()` -- pickled, even -- settles in whatever
    session is handed it as it would have in the session that scanned.
    The tally is not persisted with the store: a reopened session without
    the report has no tally and keeps pass accounting.

    A deliberately partial workflow -- a patient-level pass now, the
    instances later -- keeps the handled key set of every uid it left
    incomplete until the uid completes or the next `audit()` replaces
    the tally. A full pass keeps nothing.

    Each tally carries an audit token (`_audit`, a uuid4 hex) naming the
    audit it came from; pickling, `copy.deepcopy` and `copy()` keep it.

    Args:
        findings: The audit's findings; those without a proposal or an
            `entity_uid` are not counted.
    """

    def __init__(self, findings):
        # Two ints per uid, not the keys: a CT instance raises about two
        # hundred, and holding them for every instance of a large cohort
        # for the life of the session is memory the ordinary path, which
        # handles every key, never reads. Count and hash-sum cannot test
        # containment without the keys, so a superset never completes; the
        # hash-sum only stops a stray key from making up the count in place
        # of a raised key that was not handled (a collision between two
        # distinct sets of equal size is about 2^-64). It is not a secret
        # and not an integrity check. blake2b over a canonical spelling
        # (`_key_hash`), not `hash()`, because the tally crosses processes.
        raised = {}
        for finding in findings:
            if finding.remediation_proposal is None or finding.entity_uid is None:
                continue
            raised.setdefault(finding.entity_uid, set()).add(
                _remediation_key(finding))
        self._raised = {uid: (len(keys), _key_digest(keys))
                        for uid, keys in raised.items()}
        self._partial = {}
        # `{audit-time SOP Instance UID: its Series' audit-time UID}` for
        # every instance the audit recorded IDENTIFIED by its Series alone,
        # with no finding of its own (#777). Filled by the session
        # (`Session._record_scan_results`), which sees every finding,
        # including one with no proposal that `_raised` skips; never
        # drained. A plain dict, because a report's tally is pickled.
        # A tally pickled before it existed has no such attribute, and
        # its reader (`RemediationService._settle_statuses`) then promotes
        # nothing.
        self._carried_only = {}
        # Which audit this is: what a session
        # keys its working copy of a kept report's tally by, so every
        # report from one audit -- `copy.copy`, `copy.deepcopy`, pickled,
        # or loaded from the same bytes once per step -- drains one copy,
        # as its passes drain one tally in the session that scanned. An
        # attribute, so pickle and deepcopy carry it; `copy()` carries it
        # by hand. uuid4, not a counter: reports from two processes can
        # reach a third, where two counters' tokens would collide.
        self._audit = uuid.uuid4().hex

    def copy(self) -> "_ScanTally":
        """This tally as the audit left it, with no pass's progress, and
        the same audit token (`_audit`).

        What `audit()` puts on its report (`report._scan_tally`), and how
        a session makes its working copy of a kept report's tally on first
        use (`Session._working_tally`), which that session's passes over
        the audit's reports then drain. A pass handed the whole report
        over a pristine copy still completes what an earlier *saved* pass
        applied, whose end state the graph holds. A pass handed only the
        rest of an entity's findings does not: the keys an earlier
        session's pass handled are not in its list, so the entity stays
        IDENTIFIED.

        Returns:
            _ScanTally: A fresh tally with the same raised counts, token
            and carried-only map, and no partial progress.
        """
        # Never hand out the session's own tally: it is drained as its
        # passes complete uids, and a report sharing it would name nothing
        # after a reopen of a pass that was never saved.
        fresh = _ScanTally(())
        fresh._raised = dict(self._raised)
        fresh._audit = self._audit
        # `getattr`: the tally of a report pickled before #777 has none.
        fresh._carried_only = dict(getattr(self, "_carried_only", None) or {})
        return fresh

    def raised_under(self, uid) -> bool:
        """Whether the audit raised anything under `uid` that no pass has
        yet completed.

        Read by `Session.anonymize` before a pass, to know which entities
        a kept report's scan speaks for.

        Args:
            uid (str): A scan-time `entity_uid`.

        Returns:
            bool: True while `uid` has raised keys not yet completed.
        """
        return uid in self._raised

    def settle(self, uid, handled) -> Optional[bool]:
        """Whether the keys handled under `uid` complete what was raised.

        The handled keys are merged with those earlier passes over the
        same audit handled. On True the uid is dropped, so a later pass
        over it has no opinion; on False the merged set is kept for a
        later pass.

        Args:
            uid (str): A scan-time `entity_uid`.
            handled (Iterable[tuple]): The remediation keys this pass
                handled under `uid`.

        Returns:
            Optional[bool]: None when nothing is raised under `uid`; True
            when the merged set is exactly the raised set; False
            otherwise.
        """
        raised = self._raised.get(uid)
        if raised is None:
            return None
        merged = self._partial.get(uid, frozenset()) | frozenset(handled)
        if (len(merged), _key_digest(merged)) == raised:
            del self._raised[uid]
            self._partial.pop(uid, None)
            return True
        self._partial[uid] = merged
        return False


class _CopyLeftEmpty(str):
    """The reason `RemediationService._owner_stamps_copy` gives for an
    owner-stamped copy left empty under an owner holding no value, with
    no owner finding handed in.

    Truthy, so both arms stop, and routed by type in `_record_decline` to
    `_satisfied`. Carries the tag only.
    """


class _AlreadyThere(str):
    """The reason `_replace_attr_refused` and `_shift_target_moved` give
    when the end state a proposal asks for is already on the entity, with
    the record that a remediation left it there, and on every copy the
    owner's write would reach (#990, #1196).

    Truthy, so the arms stop as at a decline; `_record_decline` routes it
    by type to `_satisfied`: no row, not counted, and the key is decided.
    Carries the attribute or tag only, never a value.
    """


class _OwnerNotHandedIn(str):
    """The reason `RemediationService._owner_stamps_copy` gives for an
    owner-stamped copy whose owner the pass was not handed.

    Truthy, so both arms stop as at a decline, and told apart by type in
    `_record_decline`, which then writes no row but names the instance
    for the pass-end demotion (#960). Carries the tag only.
    """


def _tag_and_creator(proposal: PhiRemediation) -> str:
    """The tag a row names, with its private creator when a creator-scoped
    key matched it (#1132): `0009,1127 (creator GEMS_IDEN_01)`.

    The creator is a vendor's block name, not PHI, and the store already
    holds it. Defined down here so the cited `mark_modified()` calls keep
    their line numbers.

    Args:
        proposal (PhiRemediation): The proposal the row is for.

    Returns:
        str: The text.
    """
    creator = (proposal.metadata or {}).get("private_creator")
    if creator is None:
        return f"{proposal.target_attr}"
    return f"{proposal.target_attr} (creator {creator})"


#: How a `SCRUB` row names each kind it counts (#1130).
_SCRUB_NOUNS = {"names": ("name", "names"), "dates": ("date", "dates"),
                "ids": ("id", "ids"), "orgs": ("organisation or place",
                                               "organisations or places"),
                "phones": ("phone number", "phone numbers"),
                "addresses": ("address", "addresses"),
                "sites": ("site", "sites"),
                "initials": ("set of initials", "sets of initials")}


def _scrub_said(scrubbed) -> str:
    """A `SCRUB` row's account of what it removed: `removed 1 id, 1 date`,
    in the order the counts were taken, or that the value was not text.

    Args:
        scrubbed: The proposal's `SCRUBBED` metadata: `{kind: count}`, or
            `privacy.SCRUB_UNREADABLE`.

    Returns:
        str: The text; it names no value.
    """
    if not isinstance(scrubbed, dict):
        return "SCRUB could not read the value as text; replaced by its dummy"
    said = [_count(number, *_SCRUB_NOUNS.get(kind, (kind, kind)))
            for kind, number in scrubbed.items() if number]
    return "removed " + ", ".join(said) if said else "tidied"


def _written_text(proposal: PhiRemediation) -> str:
    """How a decline names the value a proposal would write: `repr` of it,
    or, for a `SCRUB`, `the cleaned text`, which is header text (#1130).

    Args:
        proposal (PhiRemediation): The proposal.

    Returns:
        str: The words.
    """
    if "scrubbed" in (proposal.metadata or {}):
        return "the cleaned text"
    return repr(proposal.new_value)


def _holds_nothing(value) -> bool:
    """Whether `value` is no value: None, blank text, empty bytes, or a
    list, tuple or `MultiValue` of only those. The VR's dummy is a value
    (#1044): in an element it is an earlier pass's write or the source's
    own text, and a removal of either is reported as a date taken."""
    # At the module's end and importing nothing above it: the line numbers
    # `tests/test_remediation_invariants.py` cites stay where they are.
    from pydicom.multival import MultiValue  # pylint: disable=import-outside-toplevel
    if isinstance(value, (list, tuple, MultiValue)):
        return all(_holds_nothing(v) for v in value)
    if value is None:
        return True
    if isinstance(value, (bytes, bytearray)):
        return not value
    return isinstance(value, str) and not value.strip()
