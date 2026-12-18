# Configuration Guide

A configuration file is a YAML file that sets the de-identification policy. The policy sets:

* which tags are kept, removed, emptied, replaced or date-shifted
* how far dates move
* whether private tags go
* which pixel zones are redacted on each machine

Keep the file under version control. It is the record of the policy you applied.

Load it with `session.load_config("isocenter_config.yaml")`. The policy in force is then `session.configuration`, an `IsocenterConfiguration` whose fields hold the file's content:

| Field | Holds |
| :--- | :--- |
| `phi_tags` | a dict from `"gggg,eeee"` tag to rule, the profile's rules and the file's merged, for example `{"action": "EMPTY", "name": "Study Date"}` |
| `rules` | the `machines:` list: dicts with `serial_number`, `redaction_zones` (each `[y1, y2, x1, x2]`) and the optional metadata keys |
| `date_jitter` | `{"min_days": int, "max_days": int}` |
| `remove_private_tags` | `True` or `False` |
| `privacy_profile` | `"basic@2026c"`, an external profile's path, or `None` for the floor and for `none` |
| `config_path` | the file `save()` writes: the one `load_config()` read, or `None` |
| `auto_save` | whether each change is written to `config_path` as it is made. `False` by default. |
| `burned_in_text` | the [`burned_in_text`](#burned-in-text) policy, `{"action": ..., "scope": ..., "detector": ..., "min_confidence": ..., "target": ...}` (plus `"modalities"`, sorted, under `scope: modalities`) with the defaults filled in (`"target"` is `"any"` or a sorted list of kinds), or `None` |

A session that loads no file has the defaults in the table below, and applies the [floor policy](#the-floor-policy).

## Quick Reference

| Section | Description | Default when absent |
| :--- | :--- | :--- |
| **[version](#schema-version-2)** | The schema version, `"2.1"`. | `"2.0"` |
| **[privacy_profile](#privacy-profile)** | Base set of rules: `"basic@2026c"` (or its short form `"basic"`), `"none"`, or a path to a YAML profile. | the [floor policy](#the-floor-policy) |
| **[date_jitter](#date-jitter)** | The range of the per-patient date shift, applied to tags whose rule is `SHIFT` or `JITTER`. | `{min_days: -365, max_days: -1}` |
| **[remove_private_tags](#private-tags)** | Removes vendor-specific private tags (odd groups). | `true` |
| **[phi_tags](#phi-tags)** | Overrides or adds tag rules, keyed by quoted `"gggg,eeee"` hex (e.g., `"0010,0010"` for Patient's Name). | none: the profile's rules only |
| **[machines](#pixel-redaction-machines)** | Burned-in text redaction zones for specific equipment. | none: no pixels are redacted |
| **[burned_in_text](#burned-in-text)** | Read the images a `scope` names with OCR and redact, report or withhold the text found on them. | none: nothing is read by OCR |
| **[uid_root](#uid-root)** | The root under which this project's replacement UIDs are written. | none: `2.25.` |
| **[profile_options](#profile-options)** | PS3.15 Annex E options applied over the profile, named in `(0012,0064)`. | none |

---

## Complete Example

Save this as `isocenter_config.yaml`:

```yaml
# 0. Schema version (optional; quoted)
version: "2.1"

# 1. Privacy Profile (Base Rules)
# Options: "basic@2026c" ("basic" is its short form), "none", or path to
# external YAML. Leave the line out for the floor policy.
privacy_profile: "basic@2026c"

# 2. Date Jitter
# Range for the per-patient date shift. It moves only the tags whose rule
# is SHIFT or JITTER (see "0008,0020" below).
date_jitter:
  min_days: -30
  max_days: -10

# 3. Private Tags
# Remove all odd-group tags (vendor specific)
remove_private_tags: true

# 4. Custom PHI Tags (Overrides Profile)
phi_tags:
  "0008,0020":
    action: "JITTER" # basic@2026c empties Study Date; shift it instead
    name: "StudyDate"

  "0008,1030":
    action: "EMPTY"
    name: "StudyDescription"

  "0008,103e":
    action: "REPLACE" # Writes "ANONYMIZED"
    name: "SeriesDescription"

  "0008,0080":
    action: "KEEP" # Exception: Keep InstitutionName

# 5. Pixel Redaction Rules (Machine Specific)
machines:
  - serial_number: "US-12345"
    model_name: "Voluson E10"
    redaction_zones:
      # [row_start, row_end, col_start, col_end]
      - [0, 50, 0, 800]   # Top Banner
      - [900, 1024, 0, 400] # Bottom Left Details
```

`basic@2026c` has no `SHIFT` or `JITTER` rule of its own. Without the `"0008,0020"` line, this file would shift no date, and every exported study would have an empty Study Date.

---

## Schema (version 2)

A configuration is read as exactly what it says. Every key and every value
type is listed below. **An unknown key, a value of the wrong type, or a
`version` this library does not read makes `load_config()` and
`audit(config_path=...)` raise `ValueError`**, naming the key, before
anything is assigned. A file written for 0.9.x may need small changes.

| Level | Key | Type | Default when absent |
| :--- | :--- | :--- | :--- |
| top level | `version` | a quoted `"MAJOR.MINOR"` string with no leading zero: `"2.0"` or `"2.1"` | `"2.0"` |
| top level | `privacy_profile` | `"basic@2026c"` or `"basic"`, `"none"`, or a path to a profile file. `null` (a bare `privacy_profile:`) is absent. | the floor |
| top level | `phi_tags` | a mapping of quoted `"gggg,eeee"` tag, [repeating-group key](#repeating-groups) (`"60xx,xxxx"`), or [private-creator key](#private-elements-by-creator) (`'0009,"GEMS_IDEN_01",27'`), to rule | no overrides |
| top level | `date_jitter` | `{min_days: int, max_days: int}`, with `min_days` not greater than `max_days` | `{min_days: -365, max_days: -1}` |
| top level | `remove_private_tags` | `true` or `false` (unquoted) | `true` |
| top level | `machines` | a list of machine rules | no rules |
| top level | `uid_root` | a quoted UID root of at most 31 characters, not in the `2.25` arc or pydicom's `1.2.826.0.1.3680043.8.498` arc, with or without one trailing `.`; `null` is absent. See [UID root](#uid-root). | `2.25.` |
| top level | `profile_options` | a list of option names, each once: `clean_descriptors`, `retain_long_full_dates`, `retain_patient_characteristics`, `retain_device_identity`. Refused under `privacy_profile: none` and over an external profile. `null` is absent. See [Profile options](#profile-options). | none |
| top level | `burned_in_text` | a mapping of `action` (required: `report`, `redact` or `withhold`), `scope` (required: `flagged`, `modalities` or `all`), `modalities` (a list of upper-case Modality values, required under `scope: modalities` and refused otherwise), `target` (`any`, or a list of `names`, `dates`, `ids`, with default `any`), `detector` (`tesseract` or `db`, with default `tesseract`) and `min_confidence` (a number from 0 to 100). `null` is absent. | no OCR |
| machine rule | `serial_number` | a string, **quoted** if it is all digits. Write `""` (quoted) for the series with no Device Serial Number, and `"*"` for every series. It must not be whitespace only. | required, unless the rule has `match` |
| machine rule | `match` | a mapping of `manufacturer` and/or `model_name`, each a non-blank string. A rule has exactly one of `match` and `serial_number`. | none |
| machine rule | `manufacturer`, `model_name`, `comment` | strings, as metadata. Nothing reads them, and `null` is read as absent. | none |
| machine rule | `redaction_zones` | a list of zones | no zones |
| zone | a list `[y1, y2, x1, x2]`, or a mapping of `roi` and `note` | `roi`: four non-negative integers. `note`: a string, or `null` (absent) | |
| `phi_tags` rule | a string (the tag's name), or a mapping of `action`, `name`, `value`, `target` | `action`: one of the [actions](#phi-tags). `name`: a string, or `null` (absent). `value`: a string, or `null` (absent: `REPLACE` writes its default). `target`: a list of distinct `names`, `dates`, `ids`, `orgs`, `phones`, `addresses`, `sites`, `initials`, which `SCRUB` requires and no other action takes | |

YAML sets three traps here. Isocenter refuses each one rather than read it:

* **An unquoted serial number is a number.** `serial_number: 12345` is the
  integer 12345, and `serial_number: 0123` is the octal integer 83. Neither
  ever equals a Device Serial Number, so the rule would match nothing. Quote it:
  `serial_number: "0123"`.
* **A quoted boolean is a string.** `remove_private_tags: "false"` is a
  non-empty string, which would read as true. A bare `remove_private_tags:` is
  null, which would read as false. Write `true` or `false` unquoted
  (`yes`/`no` also work).
* **An unquoted version is a number.** `version: 2.10` is the number 2.1.
  Quote it.

**`version`.** A file with no `version` line is version 2.0, and always
will be. A present `version` must be a quoted string whose major is `2`, from
`2.0` through this release's own minor. It is written one way: `"2.00"`
and `"02.0"` are refused. A 1.x release raises the `2.x` minor for one of
two reasons. Either it adds a key or a value, or it applies an unchanged
file differently (for example, a value-less `REPLACE` writing a dummy its
VR can hold). Either way, a file of an older `2.x` still loads unchanged in
every later release. A file declaring a newer minor than this release's
is refused, whatever it contains. The reason is that this release cannot
apply such a file the way it was written for: `ValueError: cfg.yaml: version '2.2' is newer
than this isocenter's configuration version 2.1, which may apply it
differently than it was written for; upgrade isocenter, or set version:
'2.1' to apply it as 2.1 does` ([#784](https://github.com/kvnlng/Isocenter/issues/784)).
An external profile file declaring a newer minor is refused the same way.
So are two writes onto a file that declares a newer minor. One is a
`save()` by a session whose `config_path` was assigned rather than loaded,
plainly or under `auto_save`. The other is a `create_config()`. Each
raises `ValueError: cfg.yaml:
declares version '2.2', newer than this isocenter's configuration version
2.1; saving would rewrite it as 2.1. Nothing was written: upgrade
isocenter, or save to another path`. A target that is missing,
cannot be read, or declares no newer minor is written as before.

When the way a file is applied changes, a store scanned under the older
minor is not treated as scanned under the new one. The minor is part of
the policy each PHI status records. 2.1 is such a minor, so every
`(0012,0063)` value moves. So after such an upgrade, run
`audit()` and `anonymize()` before you export. An export made first writes
a `WARNING` row that stays in the store's audit log, and every later
report of that store grades `REVIEW_REQUIRED` (see [What to keep](#what-to-keep)).

---

## Detailed Options

### Privacy Profile

Sets the baseline rules that `phi_tags` then extends or overrides. **Default:** with no `privacy_profile` line, the [floor policy](#the-floor-policy).

```yaml
privacy_profile: "basic@2026c"
```

| Value | Base rules |
| :--- | :--- |
| absent, or a bare `privacy_profile:` | the [floor policy](#the-floor-policy) |
| `"basic@2026c"`, or `"basic"` | the [Basic Profile table](#what-basic2026c-contains) |
| `"none"` | [no base](#none): the file's `phi_tags` are the whole policy |
| a path, such as `"./profiles/my_hospital_standard.yaml"` | an [external profile](#external-profile-file) |

Any other value is refused: `load_config()` raises `ValueError` naming it.

**A built-in profile's name is pinned to the PS3.15 edition its table was taken from.** `basic@2026c` is the name, and a bare `basic` means `basic@2026c` in every 1.x. Both load the same rules. After either, `session.configuration.privacy_profile` holds `"basic@2026c"`, so `save()` writes the pinned name back. `create_config()` writes it. A later PS3.15 edition arrives in a minor release as a new name, under a new configuration schema minor. It never arrives as a new meaning for this name. A name is looked up exactly. `basic@2026C` is refused, and so is `Basic` unless a file of that name exists. If such a file exists, `Basic` loads as an external profile. A value containing `@` that this version does not ship raises `ValueError` saying which names it ships. Such a value is never read as a file path.

#### The floor policy

A session that has loaded no configuration applies the **floor policy**: `basic@2026c` with three of its 649 rules changed to the research defaults `create_config()` writes. Study Date is shifted rather than emptied, and Patient's Sex and Patient's Age are kept. Private tags are removed, as `remove_private_tags` defaults to `true`. The floor is built on `basic@2026c` in every 1.x. The compliance report names it (`None (session defaults: the floor policy over basic@2026c)`). For a session under `privacy_profile: none`, or under an external profile that contributed no rules, the report says `None (no base profile)`.

**Omitting `privacy_profile` means the floor beneath your `phi_tags`.** A file with a few tags and no profile line extends the floor rather than replacing it. So a one-tag configuration cannot disable the floor by accident. A bare `privacy_profile:` line (YAML null) is the same as leaving the line out. To opt a single tag out, give it `action: "KEEP"`. To opt out of the floor entirely, write `privacy_profile: "none"`.

#### none

No base. The file's `phi_tags` are the whole policy. Patient's Name, Patient ID and Study Date are still replaced unless a rule says otherwise (see [below](#patients-name-patient-id-and-study-date)). Any other standard tag the file does not name is exported as ingested. Private tags still follow `remove_private_tags`, which defaults to `true`.

#### External profile file

A path to another YAML file (e.g., `./profiles/my_hospital_standard.yaml`) inherits its rules. That file carries its rules under a `phi_tags:` mapping and nothing else, beside an optional `version`. Any other key raises `ValueError` naming it. A profile file contributes only its `phi_tags`. So a `privacy_profile: basic` or `remove_private_tags:` line inside it would be ignored, and is refused instead: a configuration is not a profile. A bare tag map at its root raises `ValueError` too.

#### What basic@2026c contains

`basic@2026c` (short form `basic`) is the Basic Profile column of *DICOM PS3.15 Annex E, Table E.1-1*, **edition 2026c**, as 649 tag rules. The table has 656 rows, and 647 of them give a rule. The other nine give none:

* the two `X/Z/U*` sequences, Referenced Image Sequence and Source Image Sequence. They are kept, and the UIDs inside them are replaced as rows of their own.
* the private-attribute row `gggg,eeee`, which is the `remove_private_tags` sweep.
* the four sequences listed below as having no rule (Verifying Observer, Flow Identifier, Waveform Annotation and Icon Image).
* Overlay Data and Overlay Comments, which are folded into the overlay group rule.

The other two rules are on keys the table has no row for: the overlay group `60xx,xxxx` and Referenced File ID `(0004,1500)`. A row's code maps to a rule as follows:

* `X` removes the attribute.
* `Z` and `X/Z` empty it, so a Type 2 attribute stays present.
* `D`, and every code with a D arm (`X/D`, `Z/D`, `X/Z/D`), is `REPLACE` with no value, which writes a dummy value consistent with the attribute's VR.

PS3.15 Table E.1-1a defines D as "replace with a non-zero length value that may be a dummy value and consistent with the VR", and Z as "a zero length value, or a non-zero length value that may be a dummy value and consistent with the VR". So the dummy is what the code asks for where it resolves to D (an attribute Type 1 in its IOD, such as Verifying Observer Name in a Structured Report). Where the code resolves to Z, the dummy is a value the code permits. The dummies are the same constant for every instance and carry nothing of the original:

| VR | Dummy written |
| :--- | :--- |
| AE, CS, LO, LT, PN, SH, ST, UC, UR, UT | `ANONYMIZED` |
| DA, DT | `19000101` (a DT at date precision: no time of day) |
| TM | `000000` |
| AS | `000D` |
| OB, OW, UN | two zero bytes |
| OF, OL | four zero bytes |
| OD, OV | eight zero bytes |

The table's `50xx,xxxx` row is a rule, and the whole overlay group is one: see [Repeating groups](#repeating-groups). A rule on a sequence removes the sequence, or empties it to zero items. Identifiers nested inside any sequence are handled wherever they sit.

It is **not** the whole of Annex E. Where it departs from the table:

* **UIDs are replaced by UIDs derived from the project secret.** Each `U` row, and Annotation Group UID's `D`, is `REPLACE` with no value. On a UI attribute, that is UID replacement: the value becomes `2.25.` followed by a UUID derived from the value and the store's [project secret](#what-to-keep). One source UID gets one replacement wherever it appears in the store. For example, the Study Instance UID gets one replacement on every file of the study. A Referenced SOP Instance UID nested in a sequence gets the same replacement as the SOP Instance UID it names. So references between exported files still resolve, and the next pass recognises a replacement and leaves it alone. The replacement names the entity from then on. `export(subset=...)` accepts the UID a study, series or instance had before the pass as well as its replacement. A later `ingest()` of another file of a replaced study or series joins that study or series. With `remove_private_tags: false`, a private element whose value is a UID replaced in the same instance takes the same replacement, in the element's own form. That UID is the instance's Study, Series or SOP Instance UID, or any other UID the policy replaces in it. A private creator, and a private tag the configuration has a rule for, are left to that rule ([#765](https://github.com/kvnlng/Isocenter/issues/765)). There are three limits. A private element holding a UID that only another instance carries is not replaced. A UID written into free text, such as a description or a private text element, is not found. A redacted instance's new SOP Instance UID is derived from its source UID and its zones. So a reference to the redacted instance from another file names the replacement of the source UID, which no exported file carries. The table's two `X/Z/U*` sequences (Referenced Image Sequence and Source Image Sequence) have no rule: they are kept, and the UIDs inside them are replaced. `REPLACE` with a `value:` on a UI attribute writes that value. On SOP Instance UID, it does not move what the export is organised by: a file whose SOP Instance UID is given a value is still named by its source UID. On Study and Series Instance UID, it is refused when it is loaded. Use `REPLACE` with no value on all three.
* `113100` (Basic Application Confidentiality Profile) is never written to De-identification Method Code Sequence `(0012,0064)`. The departures listed here are why `basic@2026c` does not claim that profile. An option's code is written only where the option's column is applied with no departure: see [Profile options](#profile-options). What the export writes is under [What an exported file says about itself](#what-an-exported-file-says-about-itself).
* Patient's Name is `REPLACE` rather than the table's `Z`: it becomes `ANONYMIZED`, a dummy `Z` permits. Patient ID follows its `Z/D` code. `REPLACE` with no value on Patient ID is the keyed `ANON_` pseudonym, which is its dummy. A Patient ID rule may not empty or remove Patient ID. Study Date follows the table and is exported zero-length. The floor shifts it instead.
* **Where an `X/D` or `X/Z/D` attribute is Type 3 in its IOD, the table's code removes it, and Isocenter writes the dummy instead.** This departs from the code's X arm. PS3.15 E.1.1 permits it as protection ("either be removed from the Data Set, or have its value replaced by a different 'replacement value' that does not allow identification of the patient"). Isocenter does not know each attribute's type in each IOD, so it cannot tell which arm applies to an instance ([#558](https://github.com/kvnlng/Isocenter/issues/558)). Isocenter writes the value that is valid under every arm. Series Date and Time, Instance Creation Date and Protocol Name are the ones most image files carry. Each is present in the export holding its dummy.
* Six sequences whose code has a D arm keep `EMPTY` or `REMOVE`. D on a sequence asks for items that are themselves valid. What makes an item valid depends on the IOD, so no dummy item is written:
    * **Emptied to zero items:** Institution Code Sequence and Referenced Performed Procedure Step Sequence (`X/Z/D`), and Person Identification Code Sequence (`D`).
    * **Removed:** Operator Identification Sequence (`X/D`), and Content Sequence and Graphic Annotation Sequence (`D`). Each of the last two must hold one or more items when present: Content Sequence is Type 1C and Graphic Annotation Sequence is Type 1. A zero-item one breaks that rule, and an absent one keeps it. An SR's root content item becomes a leaf, which PS3.3 allows. A presentation state that applies no annotations has no Graphic Annotation Module, which PS3.3 requires only while annotations are applied. 1.0.0rc4 emptied both. They are removed since 1.0.0rc5 ([#848](https://github.com/kvnlng/Isocenter/issues/848)).
    * The rest of the file is not made to fit, under either action. An SR's template can require content items: a Key Object Selection must reference, in its content, every instance its Current Requested Procedure Evidence Sequence names. A presentation state keeps its Graphic Layer Module, which no rule removes. PS3.3 requires that module only while annotations or overlays are applied, and a conditional module whose condition is not met shall not be present.
    * Person Identification Code Sequence is Type 1 inside the Person Identification Macro, so emptying it and removing it both break that rule. It stays emptied.
* **A Structured Report is exported without its content tree, and a presentation state without its annotations.** Content Sequence `(0040,A730)` holds the content items of an SR document (a report, a measurement report, a Key Object Selection). A TEXT item's Text Value `(0040,A160)` is free text that no row of the table reaches. Graphic Annotation Sequence `(0070,0001)` holds a presentation state's text and graphic objects. An object's Tracking ID `(0062,0020)` and a major tick's Tick Label `(0070,0289)` are free text that no row reaches either. The rows nested inside cannot clean such text, so the sequence is removed. To keep either, give its key `action: "KEEP"`. The rows inside a kept sequence still apply: names and dates hold their dummies, Unformatted Text Value is replaced, and UIDs are replaced. The free text no row reaches is exported as written. The table's Clean Graphics option, which would clean a presentation state's, is not implemented. An SR's content tree is kept and cleaned item by item under the [Clean Structured Content option](#clean-structured-content), and a kept SR's Text Values can also be cleaned with [`SCRUB`](#keeping-a-structured-reports-content).
* The table's other sequences coded `D` have no rule: Verifying Observer Sequence and Flow Identifier Sequence. Every identifying attribute their items can hold is a row of its own and is handled where it sits, so the items stay valid. Waveform Annotation Sequence is below.
* Study and Series Description are emptied rather than removed, because the export directory names read them.
* Waveform Annotation Sequence (the Murmur annotation bridge reads it) and Icon Image Sequence have no rule. Attributes inside them are still scanned. An icon is dropped when its pixels may show what redaction removed. There are two tiers:
    * An instance's own Icon Image Sequence is dropped when that instance is redacted or has redaction zones applied at export.
    * Every other nested icon -- a thumbnail under Referenced Image Sequence, of a *different* instance -- is dropped when any instance in the store is redacted or a zones rule matches any series in the store. That holds whether or not that instance is in the export.
* Retired Curve groups `(50xx)` are removed, by the table's own `50xx,xxxx` row. Overlay groups `(60xx)` are removed whole by `60xx,xxxx`, a rule the table does not have. The table removes Overlay Data `(60xx,3000)` and Overlay Comments `(60xx,4000)`. That alone leaves an Overlay Plane module without its Type 1 element (PS3.3 C.9-2), with its free-text Overlay Description and Overlay Label in place. PS3.15 E.1.1 says "If non-pixel data graphics or overlays contain identification, the de-identifier is required to remove them". The two table rows are folded into the group rule, so `"60xx,xxxx": {action: KEEP}` keeps a whole, valid overlay.
    * A presentation state's Bitmap Display Shutter can name an overlay group this rule removes. Shutter Overlay Group `(0018,1623)` is kept as written, and then points at a group the file no longer has. PS3.15 Annex E is the authority on what the profile removes. For the overlay group, the authority is E.1.1's sentence on overlays quoted above. For every other attribute, it is Table E.1-1, which has no row for Shutter Overlay Group. Isocenter does not second-guess either for one object. It neither keeps a group because a shutter names it nor removes the shutter. Removing Overlay Data alone, as the table's own row does, already left that presentation state without a Type 1 element. Where the presentation state must stay valid, keep the overlays: `"60xx,xxxx": {action: KEEP}`.
* **Referenced File ID `(0004,1500)` is removed, a rule the table does not have.** It is a Directory Record element of the Basic Directory IOD (the DICOMDIR, PS3.3 Annex F), not part of any composite instance. So in an image file it is an anomaly. Its value is a file-set path, which sites build from MRNs, accession numbers or dates. Table E.1-1 has no row for it, so through 1.0.0rc20 an image file carrying one exported it as written ([#1133](https://github.com/kvnlng/Isocenter/issues/1133)). The rule is on that element alone, wherever it sits, nested items included, and not on group 0004. Referenced SOP Instance UID in File `(0004,1511)` keeps its `U` row, and the other Directory Structuring elements have no rule. To keep Referenced File ID, give `"0004,1500"` `action: "KEEP"`.
* Isocenter's own redaction note in Derivation Description `(0008,2111)` is kept. Any other Derivation Description is removed.
* Private attributes are the `remove_private_tags` sweep, not a rule.

The table removes, empties or replaces attributes research often wants: Patient's Weight and Size (PET SUV), Patient's Age, Protocol Name, Contrast/Bolus Agent, ROI Name and Channel Label. Give any of them `action: "KEEP"` to retain it.

What `basic@2026c` contains is frozen for every 1.x: the rules 1.0 ships under it, which are the table, this mapping and these departures. The one exception is a row the published 2026c standard shows was transcribed wrongly. A 1.x may correct such a row as a **Breaking** changelog entry quoting the standard's row. Any other change is a new name.

A PHI status records the policy it was recorded under. An `export()` that writes instances whose statuses were recorded under another policy writes one `WARNING` row naming the policies. The row stays: every later report of the store grades `REVIEW_REQUIRED`. After reopening a store, load the configuration it was anonymized under before anything else. A store anonymized by a 0.9.x release has statuses of this kind.

#### UID root

By default each replacement UID is `2.25.` and a number derived from the source UID under the [project secret](#what-to-keep). `uid_root` writes them under your organisation's root instead ([#858](https://github.com/kvnlng/Isocenter/issues/858)):

```yaml
uid_root: "2.999.9999"
```

`2.999` is the example arc of ITU-T X.667 and ISO/IEC 9834: use it only for trying things out, and your organisation's own root for real data.

* **The root.** At most 31 characters, digits and single dots, no component with a leading zero, and not `2.25` or a root under it. Nor pydicom's root `1.2.826.0.1.3680043.8.498` or a root under it, because isocenter 0.9.x drew redacted UIDs there at random and a store cannot tell those from its own. One trailing `.` is accepted and dropped, so `"1.2.3."` is `1.2.3`, and `save()` writes the root without it. Anything else is refused with `ValueError` at `load_config()`, at `save()` and before `audit()`, `anonymize()`, `redact()` or `ingest()` uses a root assigned by hand to `session.configuration.uid_root`.
* **What is written.** The root, a dot, and one number: a keyed digest of the source UID (the UID alone, as under `2.25.`) followed by a 40-bit keyed check. A 31-character root leaves 32 digits, so the digest is 66 bits; a shorter root keeps more, up to 128. Two projects that share a root cannot tell whose UID is whose by anything but the check, so give each project its own root if they must never meet. Within one project, two source UIDs share a replacement only by chance: under a 31-character root, about 7 in 10 million (7e-7) across 10 million UIDs.
* **Recognition.** A UID is this project's when its last component verifies under the project secret, whatever its root. So a second pass, a reopened store and a re-ingest of this project's export replace nothing, and changing `uid_root` does not replace UIDs already replaced under the old root (or under `2.25.`). A UID minted under another store's secret is replaced again.
* **Not in the policy fingerprint.** The root changes no `(0012,0063)` value and no recorded PHI status. Generated UIDs for a source that had none (a missing Study or Series Instance UID) stay under `2.25.`.
* **Changing the root.** A study, series or instance replaced under one root is still found under it after the configuration names another: a file of the same source study ingested later joins that study, and an export subset or a kept report naming a UID from before the change still selects. New replacements are written under the new root.
* **Which root is used.** Every pass mints under the root of the session's loaded configuration. `audit(config_path=...)` reads that file's policy, but not its `uid_root`: its replacements are minted under the session's root.
* **A lost secret.** A store whose secret is lost is refused at `audit()`, `anonymize()` and `redact()` when any instance's SOP Instance UID differs from the source UID it was read under, whatever its root and whatever configuration is loaded. UIDs under pydicom's root, which 0.9.x redaction drew at random, are not counted.

#### Profile options

`profile_options` applies options of the PS3.15 Annex E profile over `basic@2026c` or the floor, and the export names each one it applied in De-identification Method Code Sequence `(0012,0064)` ([#1135](https://github.com/kvnlng/Isocenter/issues/1135)):

```yaml
privacy_profile: basic
profile_options: [retain_patient_characteristics, retain_device_identity]
```

Each option is the option's column of Table E.1-1 (2026c), applied cell by cell. Its rules sit between the profile and your `phi_tags`: your own rule for a tag still wins.

| Option | Code | What its column does |
| :--- | :--- | :--- |
| `clean_structured_content` | `113104` Clean Structured Content Option | Its 4 `C` cells are Content Sequence, Acquisition Context Sequence, Specimen Preparation Sequence and Waveform Annotation Sequence. Each is kept, and each content item in it is cleaned by Table E.3.4-1: see [Clean Structured Content](#clean-structured-content). Text Value `(0040,A160)`, which no row of Table E.1-1 reaches, is scrubbed with `target: [names, dates, ids, phones, addresses]`. |
| `clean_descriptors` | `113105` Clean Descriptors Option | Each of its 140 cells is cleaned. On text (LO, LT, SH, ST, UC, UT, and five text attributes pydicom does not know: `0010,0016`, `0010,0042`, `0010,0045`, `0040,B03B`, `0040,B03F`), the rule is [`SCRUB`](#cleaning-descriptions) with `target: [names, dates, ids, phones, addresses]`. On the 12 cells that are not text (code sequences, Maker Note, Device Setting Description, Reason for the Attribute Modification), the rule is `basic@2026c`'s, which removes or replaces them: E.3.5 says the option "specifies what needs to be removed". Study and Series Description are scrubbed rather than emptied, so the export directory names read the scrubbed text. |
| `retain_long_full_dates` | `113106` Retain Longitudinal Temporal Information Full Dates Option | Its 169 dates and times are kept (`KEEP`), Study Date included. The file carries Longitudinal Temporal Information Modified `(0028,0303)` `UNMODIFIED`, as E.3.6 requires, so a rule of yours on `(0028,0303)`, of any action, withdraws the option. A file holding a date this store shifted, in the column or not (a `JITTER` on Patient's Birth Date, say), says `MODIFIED` and does not carry `113106`. A `date_jitter` other than the default is refused beside it: the range would shift nothing the option names. |
| `retain_patient_characteristics` | `113108` Retain Patient Characteristics Option | Its 14 `K` cells are kept: age, sex, size, weight, ethnic group, pregnancy and smoking status and the sex parameters. Its 5 `C` cells (Allergies, Patient State, Pre-Medication, Special Needs, Sex Parameters for Clinical Use Category Comment) are text, and are scrubbed as above: that is the "manner of cleaning" E.3.7 asks a conformance statement to describe. |
| `retain_device_identity` | `113109` Retain Device Identity Option | Its 48 `K` cells are kept: serial numbers, device and detector IDs, station names, calibration dates. Its 11 `C` cells are Application Entity titles, which keep `basic@2026c`'s rule: E.3.8 retains them cleaned only "if these are to be retained". |

* **A code is written only for an option applied whole.** The rule in force for every cell of the column must be the option's rule. A rule of yours that differs on any one cell, more protective or less, withdraws that option's code, and only that one: the code says the column was applied. A tag is read as the scan reads it, so a key written in upper case, or deleted from `phi_tags`, counts. `load_config()` logs one `WARNING` line naming the option and the first tag that differs.
* **Where the codes go.** Only on a file that carries the other markers, and only when the instance was remediated under exactly the policy in force. A file remediated under a policy this session audited earlier carries `(0012,0063)` but no `(0012,0064)`.
* **What an earlier pass took stays taken.** Retain Full Dates, Patient Characteristics and Device Identity keep elements the profile would remove, but they cannot bring back an element an earlier pass of this store already removed, emptied or replaced, in this session or before a reopen. So each file's code for one of these is withheld when this store's record of that instance names one of the option's `K` cells. Clean Structured Content is withheld the same way when the record names one of its four sequences: an earlier pass under `basic@2026c` removed or emptied it, and the option cannot bring back the items. Clean Descriptors is not withheld for this: a description an earlier pass removed has been cleaned. The record names a top-level sequence an earlier pass removed or emptied while it held items, so seven `K` cells that are sequences (UDI Sequence `(0018,100A)` among them) withhold their option's code too. The record holds top-level elements only, so an element an earlier pass took inside a sequence item is not seen ([#991](https://github.com/kvnlng/Isocenter/issues/991)). A store written before 1.1 recorded no sequence it removed: after a pass under `basic@2026c` that removed an SR's Content Sequence `(0040,A730)`, a later pass with `clean_structured_content` can write `113104` over a tree that was removed rather than cleaned. The log of content items a pass removed has the same limit: 1.0.x opens a 1.1 store and drops the log when it saves an instance again, so a report kept from before such a save, and handed in part after upgrading, can miss an item, and a file can be exported with `(0012,0062)` YES over it. After a 1.0.x release has opened a store, run `audit()` again rather than handing in a kept report. To claim a retain option over a store a stricter policy already ran on, ingest the source files into a new store. The codes are written in code order, each with Coding Scheme Designator `DCM` and the Code Meaning of PS3.16 CID 7050. They replace a source's own items. With no code to write, a source's items pass through.
* **Not offered.** Retain UIDs (Isocenter replaces UIDs), Retain Safe Private, Retain Institution Identity, Clean Pixel Data, Clean Recognizable Visual Features and Clean Graphics are refused by name, as is Retain Longitudinal Temporal Information Modified Dates, which a later version may apply ([#1255](https://github.com/kvnlng/Isocenter/issues/1255)). `113100` is never written.
* **Where options are refused.** Under `privacy_profile: none`, which names no profile for an option to modify, and over an external profile, whose rows are not Table E.1-1's. An unknown name and a name given twice are refused too.
* **The policy fingerprint.** The options' rules are part of the policy, so they move the `(0012,0063)` hex. `save()` and `create_config()` write the `profile_options` line and never the options' rules.

#### Clean Structured Content

`clean_structured_content` ([#1139](https://github.com/kvnlng/Isocenter/issues/1139)) keeps an SR's content tree, which `basic@2026c` removes, and cleans each content item by what it means, by PS3.15 Table E.3.4-1 (2026c):

```yaml
privacy_profile: basic
profile_options: [clean_structured_content, clean_descriptors]
```

* **Which sequences.** Content Sequence `(0040,A730)`, Acquisition Context Sequence `(0040,0555)` and Specimen Preparation Sequence `(0040,0610)`, whose content items sit in Specimen Preparation Step Content Item Sequence `(0040,0612)` of each of its items, at any depth. Waveform Annotation Sequence `(0040,B020)` is walked too. Its items have no Value Type, so they are kept as `basic@2026c` exports them, and the Murmur bridge reads what it read.
* **How an item is matched.** By its Concept Name's Coding Scheme Designator and Code Value and its Value Type, all three exactly. Code Meaning is never read. Seven concepts are listed with more than one Value Type, each with its own action. DCM `111526` is listed as DateTime Started, a DATETIME, so a TEXT item under that code is not listed. An item with no Value Type, with no Concept Name or more than one, or with a Long Code Value or URN Code Value in place of a Code Value, is not listed. A code under one of the retired SNOMED designators E.3.4 names (`SRT`, `SNM3`, `99SDM`) matches the row of its `SCT` equivalent, by PS3.16 Annex O, Table O-1.
* **What a listed item gets.** `X` and `X/D` remove the item and everything in it. `D` writes the dummy over a TEXT, PNAME, DATE, TIME or DATETIME item's value, replaces a UIDREF item's UID with this project's keyed replacement, and keeps an IMAGE, COMPOSITE or WAVEFORM item, whose references the UID rules replace.
* **The options beside it.** Table E.3.4-1 has a column for four of the other options. A chosen option's cell wins over the Basic column: `K` keeps the item and its value as written, Text Value included; Clean Descriptors' `C` scrubs its Text Value. One row, Equipment Identification (DCM `121122`, TEXT), is `C` under Clean Descriptors and `K` under Retain Device Identity. PS3.15 names no order between options. With both chosen, `C` wins (owner ruling): the item is scrubbed, and a file holding such an item does not carry `113109`. That holds while `113104` is withdrawn by a rule of yours on Text Value too. An option's cell keeps or scrubs an item whenever the option is named, but its code is claimed file by file. So a file holding an item kept or scrubbed by an option whose code it does not carry (withdrawn at load by a rule of yours over one of the option's cells, or withheld on that file) does not carry `113104` either. The item is kept as the option keeps it.
* **An item the table does not list is kept**, and the rules of `basic@2026c` apply inside it: names and dates hold their dummies and UIDs are replaced. Its Text Value is scrubbed with `[names, dates, ids, phones, addresses]`, as in [Keeping a structured report's content](#keeping-a-structured-reports-content). Coded and numeric content is kept as written.
* **Rows.** A removed item writes one `REMEDIATION_REMOVE` row naming its concept code, never its content. A value written writes its row as any rule does.
* **A report kept across a reopen.** A removal moves the items after it up by one. The store logs each item a pass removes, so a finding raised before a removal is applied after a reopen to the item it was raised on, wherever that item now stands. A finding on an item that was removed, or on something inside one, is settled. A report handed in again changes nothing.
* **The rule it writes.** The option's four sequences carry the action `CLEAN`, with `with:` naming the other options chosen, so the policy fingerprint changes with them. `CLEAN` is written only by the option. A `CLEAN` in your `phi_tags` is refused at load, naming the option. A rule of yours on any of the four sequences, or on Text Value, withdraws `113104` as for any option.

#### Keeping UIDs

PS3.15's Retain UIDs Option is `KEEP` on the `U` rows. Keep all of them or none. If you keep Study Instance UID while SOP Instance UID is replaced, the export holds references that name nothing in it. The same happens if you keep a Referenced SOP Instance UID while the SOP Instance UID it names is replaced. A kept UID links the export to its source for anyone who can see the source UIDs. A UID that embeds a date carries that date.

```yaml
phi_tags:
  "0000,1001": {action: KEEP}  # Requested SOP Instance UID
  "0002,0003": {action: KEEP}  # Media Storage SOP Instance UID
  "0004,1511": {action: KEEP}  # Referenced SOP Instance UID in File
  "0008,0014": {action: KEEP}  # Instance Creator UID
  "0008,0017": {action: KEEP}  # Acquisition UID
  "0008,0018": {action: KEEP}  # SOP Instance UID
  "0008,0019": {action: KEEP}  # Pyramid UID
  "0008,0058": {action: KEEP}  # Failed SOP Instance UID List
  "0008,1155": {action: KEEP}  # Referenced SOP Instance UID
  "0008,1195": {action: KEEP}  # Transaction UID
  "0008,3010": {action: KEEP}  # Irradiation Event UID
  "0018,1002": {action: KEEP}  # Device UID
  "0018,100b": {action: KEEP}  # Manufacturer's Device Class UID
  "0018,2042": {action: KEEP}  # Target UID
  "0020,000d": {action: KEEP}  # Study Instance UID
  "0020,000e": {action: KEEP}  # Series Instance UID
  "0020,0052": {action: KEEP}  # Frame of Reference UID
  "0020,0200": {action: KEEP}  # Synchronization Frame of Reference UID
  "0020,9161": {action: KEEP}  # Concatenation UID
  "0020,9164": {action: KEEP}  # Dimension Organization UID
  "0028,1199": {action: KEEP}  # Palette Color Lookup Table UID
  "0028,1214": {action: KEEP}  # Large Palette Color Lookup Table UID
  "003a,0310": {action: KEEP}  # Multiplex Group UID
  "0040,0554": {action: KEEP}  # Specimen UID
  "0040,4023": {action: KEEP}  # Referenced General Purpose Scheduled Procedure Step Transaction UID
  "0040,a124": {action: KEEP}  # UID
  "0040,a171": {action: KEEP}  # Observation UID
  "0040,a172": {action: KEEP}  # Referenced Observation UID (Trial)
  "0040,a402": {action: KEEP}  # Observation Subject UID (Trial)
  "0040,db0c": {action: KEEP}  # Template Extension Organization UID
  "0040,db0d": {action: KEEP}  # Template Extension Creator UID
  "0062,0021": {action: KEEP}  # Tracking UID
  "0064,0003": {action: KEEP}  # Source Frame of Reference UID
  "006a,0003": {action: KEEP}  # Annotation Group UID
  "0070,031a": {action: KEEP}  # Fiducial UID
  "0070,1101": {action: KEEP}  # Presentation Display Collection UID
  "0070,1102": {action: KEEP}  # Presentation Sequence Collection UID
  "0088,0140": {action: KEEP}  # Storage Media File-set UID
  "0400,0100": {action: KEEP}  # Digital Signature UID
  "3006,0024": {action: KEEP}  # Referenced Frame of Reference UID
  "3006,00c2": {action: KEEP}  # Related Frame of Reference UID
  "300a,0013": {action: KEEP}  # Dose Reference UID
  "300a,0054": {action: KEEP}  # Table Top Position Alignment UID
  "300a,0083": {action: KEEP}  # Referenced Dose Reference UID
  "300a,0609": {action: KEEP}  # Treatment Position Group UID
  "300a,0650": {action: KEEP}  # Patient Setup UID
  "300a,0700": {action: KEEP}  # Treatment Session UID
  "300a,0785": {action: KEEP}  # Referenced Treatment Position Group UID
  "3010,0006": {action: KEEP}  # Conceptual Volume UID
  "3010,000b": {action: KEEP}  # Referenced Conceptual Volume UID
  "3010,0013": {action: KEEP}  # Constituent Conceptual Volume UID
  "3010,0015": {action: KEEP}  # Source Conceptual Volume UID
  "3010,0031": {action: KEEP}  # Referenced Fiducials UID
  "3010,003b": {action: KEEP}  # RT Treatment Phase UID
  "3010,006e": {action: KEEP}  # Dosimetric Objective UID
  "3010,006f": {action: KEEP}  # Referenced Dosimetric Objective UID
```

#### Patient's Name, Patient ID and Study Date

These three belong to the patient and the study, and the exporter writes the patient's and study's value on every file. Their rule governs that value:

| Rule | Patient's Name | Patient ID | Study Date |
| :--- | :--- | :--- | :--- |
| no rule, or `REPLACE` with no `value:` | `ANONYMIZED` | the keyed `ANON_` pseudonym | the per-patient shift |
| `REPLACE` with `value:` | the value | refused | the value (a valid DA) |
| `KEEP` | kept | kept | kept |
| `EMPTY` | zero-length | refused | zero-length |
| `REMOVE` | zero-length in the file, and removed from the instance's own copy | refused | zero-length in the file, and removed from the instance's own copy |
| `SHIFT` / `JITTER` | refused | refused | the per-patient shift |

`REMOVE` still writes the element, at zero length. Patient's Name and Study Date are both Type 2 in their modules, so a file without them would not conform. A Patient ID rule other than `KEEP` or `REPLACE` with no value raises `ValueError`. The reason is that the ID is what keeps two patients apart, and `anonymize()` merges patients that share one. On Study Date, the string form (`"0008,0020": "Study Date"`) is `REPLACE` with no value, and means the shift.

### Date Jitter

Sets the range of the per-patient date shift. **Default:** `{min_days: -365, max_days: -1}`.

The shift applies only to tags whose rule is `SHIFT` or `JITTER`, and to Study Date when it has no rule or `REPLACE` with no value. `basic@2026c` has no `SHIFT` or `JITTER` rule. It *removes, empties or replaces with a dummy* the dates Table E.1-1 names (Study, Series, Acquisition, Content, Instance Creation and the rest). So under `basic@2026c` alone, `date_jitter` moves nothing. The floor and the file `create_config()` writes give Study Date `JITTER`. To shift another date, give it `action: "JITTER"`. A date tag no rule names is exported as ingested. Under `basic` or the floor, that is a date the table does not name. Under `privacy_profile: none`, it is every date your `phi_tags` leave out. Add a rule for any such date that must not leave the site.

* **Logic**: Isocenter derives each patient's offset from a secret it generates for the project and keeps inside the session store. The offset is the same for every study and series of that patient, so intervals survive. Without that secret, the offset cannot be computed from the exported pseudonym, or from any other value the derivation uses. That is a statement about the offset. It is not a guarantee that no exported date can be recovered. A date tag no rule shifts is exported as it was, a UID the configuration keeps carries any date it embeds, and a whole-day shift keeps the weekday. The offset is not random per run. It hides absolute dates only from someone who holds neither the store nor the secret. A store and its exports must not travel together, because the store holds the secret and the store's audit log records each offset. The log file (`isocenter.log`) records neither original Patient IDs nor offsets. Offsets and pseudonyms belong to the store, and a secret cannot be carried to another store. See [What to keep](#what-to-keep). Within one store, a later batch for a patient already in it, ingested under its original Patient ID, joins that patient's studies when `anonymize()` gives it the same pseudonym, and its dates land on the same offset. A new series of a study already de-identified joins the patient that holds the study when it is ingested. A store de-identified by a release before 0.9.7 used an offset that can be computed from an exported file (advisory GHSA-phg9-vcvc-j4r7).
* **Config**:

    ```yaml
    date_jitter:
      min_days: -10
      max_days: 10
    ```

    For a fixed shift, give both bounds the same value (`{min_days: -5, max_days: -5}`). A bare integer (`date_jitter: -5`) is refused, and so is `min_days` greater than `max_days`, which has at least one bound wrong. A range assigned in code (`session.configuration.date_jitter = ...`) is judged the same way. `audit()`, `anonymize()`, `configuration.save()` and `create_config()` raise the loader's `ValueError` rather than swap the bounds or write a file that does not load ([#731](https://github.com/kvnlng/Isocenter/issues/731)).

### Private Tags

DICOM Private Tags (Odd Group Numbers, e.g., `0009,xxxx`) often contain hidden PHI strings dumped by the machine. **Default:** `true`.

```yaml
remove_private_tags: true
```

* `true`: Removes **ALL** private tags, including private sequences at every depth. (Recommended for safety.)
* `false`: Retains them (Use only if you are sure they are safe or strictly needed for analysis).

A rule does not narrow the sweep. Under `true`, every private element is removed, and a `KEEP` on one, by its tag or by its [creator](#private-elements-by-creator), does not keep it. To keep some private elements and remove others, set `false` and write a rule for each one to remove.

#### The 65534-byte limit

The flag governs the private tags Isocenter *holds*, which is not every
private tag in your source files. Whether a private value is held is
decided by its **size**, not its VR:

| Private tag | `remove_private_tags: true` | `remove_private_tags: false` |
| :--- | :--- | :--- |
| Text or numeric VR the source stated (`LO`, `SH`, `DS`, ...) | Removed | **Kept**, and written to the exported file |
| Binary value (`OB`, `OW`, `OF`, `OD`, `OL`, `OV`, or `UN`) of 65534 bytes or less, and any value of 65534 bytes or less whose VR the source did not state | Removed | **Kept**, and written to the exported file under the VR the source stated (`UN` when it stated none) |
| Such a value over 65534 bytes | Dropped at ingest, `DATA_LOSS` row | Dropped at ingest, `DATA_LOSS` row |

65534 bytes is the largest value an explicit-VR 16-bit length field can
carry. The limit weighs the value rather than the VR it was read with.
So explicit-VR and implicit-VR copies of one study give the same answer.
Under implicit VR, every private tag is held as `UN`, and a `UN` blob
takes exactly the same size rule.

A kept binary value whose bytes are not a whole number of its VR's words
-- an `OL` of six bytes, say -- is written `UN` instead. The instance's
export then draws one `WARNING` row naming the tag, the VR it was read
with and the VR it was written under. Every export states the
VR on the wire: the compressed export is JPEG 2000 and every other file
is Explicit VR Little Endian
([#1107](https://github.com/kvnlng/Isocenter/issues/1107)).

**A private element is written under the VR its source stated, and
`UN` when the source stated none.** A source states no VR for a private
element in two ways. Either the source is Implicit VR, which names none,
or it is Explicit VR and says `UN` ("VR unknown", PS3.5 6.2.2). Such an
element is held as the source's own bytes and written `UN`, text and
numbers included. This holds even when pydicom's private dictionary names
a VR for its creator (a Siemens CSA header `OB`, a Siemens MR header's
`US` and `CS` elements). The dictionary's VR is a guess about the
vendor's software version, not the file's statement. The bytes exported
are the bytes read. Three things follow:

* A file whose bytes do not fit the dictionary's VR is ingested like any
  other.
* A text or numeric value over 65534 bytes from such a source is dropped
  with a `DATA_LOSS` row, as a binary one is. The row is written at
  ingest, before any configuration is loaded. So the run grades
  `REVIEW_REQUIRED` even when `remove_private_tags` would have removed the
  element.
* A rule that needs to read the value -- a date shift on a private key --
  cannot read `UN` bytes. The proposal is declined with a
  `REMEDIATION_DECLINED` row, and the run grades `REVIEW_REQUIRED`.
  `REMOVE`, `EMPTY` and a valued `REPLACE` act on such an element as on
  any private value. The export writes the replacement as `LO` and the
  emptied element as a zero-length `UN`.

An Explicit VR Big Endian source that says `UN` draws one `WARNING`
row per such element at ingest, since the byte order of `UN` words is
unknown. The private creator element itself is always read as `LO`.

**A Person Name holding several values is kept as the source wrote it.**
A `PN` element whose value holds a backslash (`Smith^Ann\Jones^Bo`) holds
two values (PS3.5 6.4), whether or not the attribute allows more than one.
Isocenter holds the element's text as the file wrote it. Where the policy
keeps the element, Isocenter exports the same values: two Operators'
Names stay two, and a Patient's Name the source wrote with two is written
with two. A *private* `PN` holding several values, kept with
`remove_private_tags: false`, is written the same way: `PN`, with the
source's values, and no audit row
([#951](https://github.com/kvnlng/Isocenter/issues/951)). One case is
still written differently: a private `PN` holding a value of more than 64
characters, which `PN` cannot carry. The export writes that element
under `UT`, the same text, with or without compression. The export also
writes one `WARNING` row naming the tag and both VRs, so the run grades
`REVIEW_REQUIRED`
([#937](https://github.com/kvnlng/Isocenter/issues/937)).

**Two values in an element a series is described by.** Manufacturer,
Manufacturer's Model Name, Device Serial Number, Modality and Series
Number each take one value. A file that holds two in one of them
(`ACME\Imaging`) is ingested. `Series.modality` and the three `Equipment`
fields hold the file's text, backslash included, and `Series.series_number`
is 0. A machine rule is compared with that text, as with any one value.
The file's own element is exported
with the values the source wrote, where the policy keeps it, and no row is
written. The series folder is named from one Modality and one number, so
it reads `OT` for two Modalities and `0` for two Series Numbers
([#985](https://github.com/kvnlng/Isocenter/issues/985)). SOP Class UID
`(0008,0016)` is held the same way. A file with two values in it is
ingested, and `Instance.sop_class_uid` holds the file's text
(`1.2.840.10008.5.1.4.1.1.2\1.2.840.10008.5.1.4.1.1.4`). The exported
file carries the source's two values in `(0008,0016)` and in the file
meta's `(0002,0002)`, with no row. That holds too for a file whose
dataset has no `(0008,0016)` and whose file meta holds the two values.
Releases before this one exported that file with one value, the text of
a Python list. Two SOP classes are not a class the
export's [Type 1 check](export-output.md#what-the-export-changes-on-the-way-out)
knows, so such a file is not checked
([#998](https://github.com/kvnlng/Isocenter/issues/998)).

**One `UN` value is resolved rather than kept opaque.** If a private
`UN` value begins with the item tag `(FFFE,E000)` and re-encodes byte
for byte as an implicit-VR sequence, it is ingested as a sequence. That
is the same graph the explicit-VR reading of the same file produces. So
the PHI scan walks inside the sequence, remediation reaches the values
there, and `remove_private_tags: true` removes it. A recovered sequence
is exempt from the size rule. Its items then follow the ordinary rules,
so a large binary child inside it is dropped and reported like any other.
A candidate that does *not* re-encode exactly keeps its bytes untouched
at ingest (if they are within the size limit). It also files a
`SCAN_GAP` entry, which appears in section 3.2 of the compliance report.
The entry's disposition is resolved at report time:

* Under `remove_private_tags: true`, the sweep removes the bytes like any
  other private attribute, and the entry reads `removed before export`
  (grading `PASS`).
* Under `false`, the bytes are retained byte-for-byte, the entry reads
  `retained for export`, and the session grades `REVIEW_REQUIRED`.

:::{admonition} Private binary values over 65534 bytes cannot be retained
:class: warning

A binary value larger than 65534 bytes never enters the object graph,
so `remove_private_tags: false` has nothing left to keep. Setting
`false` does not fail: the exported file simply does not have it.

**The loss is announced, not silent.** Each dropped element is logged
as a warning. It is also written to the audit log as a `DATA_LOSS` entry
naming the tag *and its VR*. The loss reaches you in two places: the
session log, and section 3.1 (*Data Loss*, under *Data Loss & Unscanned
Content*) of the compliance report written by
`session.generate_report(path)`. A dropped *private* element grades the run
`REVIEW_REQUIRED`. Read that section before concluding a vendor block
came through a run intact.

This is how 1.x works, not a gap to be closed. If you need
those bytes, keep your source files -- Isocenter never modifies them,
so the vendor block is still there.
:::

:::{admonition} Standard binary elements follow the same size rule, except the pixel lookup tables
:class: note

Overlay Data `(60xx,3000)` is `OW`. At or below 65534 bytes it is
carried into the export. Above that size, it is dropped and reported.
`PixelData` and `WaveformData` are the only binary elements stored in
the pixel sidecar, and the size rule does not apply to them.

The tables that say how an image's pixels display are kept up to
393216 bytes instead. They are LUT Data `(0028,3006)` (in the Modality and VOI
LUT sequences), the retired Gray LUT Data `(0028,1200)`, the Red, Green
and Blue Palette Color LUT Data `(0028,1201)`–`(0028,1203)`, and their
segmented twins `(0028,1221)`–`(0028,1223)`. A LUT Descriptor declares
at most 65536 entries, so a full 16-bit table is 131072 bytes and is
always kept. 393216 bytes (65536 entries of three 16-bit words) is the
cap for segmented data, whose encoding the standard does not bound.
Dropping one of these left an image that cannot be displayed as its
source was: a colour image with one palette of three, or a VOI LUT
with no data. So these tables are not held to the vendor-blob limit. Above
393216 bytes they are dropped and reported, the row naming that limit.

Under `basic@2026c` and the floor the whole overlay group is removed,
so the size rule matters only where a policy keeps it (`"60xx,xxxx":
{action: KEEP}`, or `privacy_profile: none`). There, an overlay's
*descriptors* (`OverlayRows`, `OverlayColumns`, `OverlayBitPosition`
and friends) are `US`, so they survive. An export from which a large
overlay plane was dropped then declares a plane it does not carry.
The descriptors are not stripped by the size rule. An overlay
declared in the unused high bits of `PixelData` (Overlay Bits
Allocated above 1, no Overlay Data, `OverlayBitPosition` at or above
BitsStored) does not survive ingest. The decode reads BitsStored bits
and clears the rest, so neither the store nor any export holds those
bits, whatever the policy. Ingest writes one `DATA_LOSS` row for such an
instance, scoped `STANDARD`, naming the group and its bit. Under a
policy that keeps `60xx`, the exported descriptors point at bits that
are no longer there. A compressed stream wider than BitsStored is read
at its own width. So its high bits are kept as sample values, and its
own `WARNING` row says so.

A dropped *standard* element is listed in the report's Data Loss
section but does not change the grade.
:::

### PHI Tags

Define specific rules for individual DICOM tags. Keys are `"gggg,eeee"` hex strings (e.g. `"0010,0010"`), [repeating-group keys](#repeating-groups), or [private-creator keys](#private-elements-by-creator) (`'0009,"GEMS_IDEN_01",27'`). Hex case is normalised on load, so either case works. A private creator's case is kept in the key and ignored in matching. **Default:** no overrides. The profile's rules apply.

**Supported Actions:**

| Action | Logic | Example Config |
| :--- | :--- | :--- |
| **`REPLACE`** | Replaces the value with its `value:`. With no `value:` (or `null`), it writes the dummy for the standard tag's VR from the [dummy table](#what-basic2026c-contains): `ANONYMIZED` on a text VR, `19000101` on a DA or DT, `000000` on a TM, `000D` on an AS, zero bytes on a binary VR. On a UI attribute, it is [UID replacement](#what-basic2026c-contains). On a private or unknown tag, it writes `ANONYMIZED`. Patient ID's is the keyed pseudonym, and Study Date's is the shift. It replaces a value that is there: a zero-length value is left zero-length. A tag's string form (`"0008,0080": "Institution Name"`) is `REPLACE` with no value. | `action: "REPLACE"`, `value: "Project-X"` |
| **`REMOVE`** | Completely removes the tag from the dataset. Patient's Name and Study Date are the exception: they are written at zero length (see [Patient's Name, Patient ID and Study Date](#patients-name-patient-id-and-study-date)). | `action: "REMOVE"` |
| **`EMPTY`** | Sets the tag value to an empty string (zero-length bytes for a binary VR). | `action: "EMPTY"` |
| **`SHIFT`** | Applies the per-patient date shift. DA and DT only. A value that is not a date (a time, a six-digit date, a range, a DateTime at hour or minute precision) is left unchanged and recorded as declined. | `action: "SHIFT"` |
| **`JITTER`** | Same as `SHIFT`. The generated scaffold and the floor policy use it for Study Date. | `action: "JITTER"` |
| **`KEEP`** | Explicitly retains the original value (Exception to profile). | `action: "KEEP"` |
| **`SCRUB`** | Keeps a description and removes the identifiers inside it: the kinds its `target` names (`names`, `dates`, `ids`, `orgs`, `phones`, `addresses`, `sites`, `initials`), with a connecting word directly before each. A value left with nothing is written as `ANONYMIZED`. LO, LT, SH, ST, UC and UT only, and private tags. See [Cleaning descriptions](#cleaning-descriptions). | `action: "SCRUB"`, `target: [dates, ids]` |

A rule mapping's keys are `action`, `name`, `value` and `target`. Any other key raises `ValueError` naming it. Any other action makes `load_config()` raise `ValueError` naming the tag. So does a rule Isocenter cannot honour. The check runs on the policy the file resolves to (profile and file merged). `set_phi_tag()` runs it again, and so does `audit()` for a `phi_tags` assigned in code. Isocenter cannot honour these rules:

* a `value:` under any action but `REPLACE`, a `value:` that is not a string, or a `replacement:` key (a 0.9.x spelling: rename it `value:`).
* a Patient ID `(0010,0020)` rule other than `KEEP` or `REPLACE` with no value.
* a Study Instance UID `(0020,000D)` or Series Instance UID `(0020,000E)` rule other than `KEEP` or `REPLACE` with no value: `REMOVE`, `EMPTY`, and `REPLACE` with a `value:` (`''` included) are refused. The study and the series write their UID on every exported file, so none of the three was ever applied: the export carried the source UID. Use `REPLACE` with no `value:` key, which writes this project's [replacement UID](#what-basic2026c-contains), or `KEEP` ([#877](https://github.com/kvnlng/Isocenter/issues/877)).
* `REPLACE` with `value: ''` on any other UI tag (SOP Instance UID, Frame of Reference UID, Referenced SOP Instance UID, ...). On a UI, an empty `value:` is still a value, and no UID is empty. The scan would propose nothing the tag can hold, so the export would carry the source UID. Omit the `value:` key, or write `value: null`, for this project's [replacement UID](#what-basic2026c-contains), or use `EMPTY` or `REMOVE` ([#883](https://github.com/kvnlng/Isocenter/issues/883)). On a tag that is not UI, `value: ''` still loads and means no value. So does `set_phi_tag(tag, "REPLACE", value="")` on any tag: it stores no `value:` key.
* `SHIFT` or `JITTER` on a standard tag that is not DA or DT.
* `REPLACE` on a standard tag whose VR cannot hold what it writes. With no `value:`, that is a VR with no dummy: a numeric VR (US, SS, UL, SL, UV, SV, FL, FD, DS, IS), AT, and a VR the dictionary gives as a choice (`US or SS`). With a `value:`, a value the VR cannot hold, such as text in a DA. Use `EMPTY` or `REMOVE`, `JITTER` for a date, or a `value:` the VR can hold. Study Date's `REPLACE` with no value is the shift and is allowed.
* a [repeating-group key](#repeating-groups) with an action other than `REMOVE` or `KEEP`, or in its string form.
* `SCRUB` with no `target`, or a `target` that is not a list of distinct `names`, `dates`, `ids`, `orgs`, `phones`, `addresses`, `sites` and `initials` (`any`, an empty list, a bare string, a kind twice), or a `target` under any other action.
* `SCRUB` on a standard tag whose VR is not LO, LT, SH, ST, UC or UT (a Person Name, a code string, a UID, a date, a number, a sequence), or on Patient ID.
* a `REPLACE` `value:` holding a range: a `-` in a DA or TM, or in a DT anywhere but its UTC offset at the end (`20230515104822-0500` is one DateTime, and `20230101-20230201` is a range).
* a `REPLACE` `value:` whose count of `\`-separated values the standard tag's value multiplicity does not allow: a `\` on a tag that holds one value, two values on Image Orientation (Patient), which holds six, or three on Patient Orientation, which holds two. Each value is also checked against the VR on its own.

Private tags are not checked against a VR: the exporter writes a private value its VR cannot hold as `LO`.

#### A rule the export refuses

Some rules load and are applied, but their result is not written. On a CT, MR or PET image (CT Image Storage, MR Image Storage or PET Image Storage), a `REMOVE` or `EMPTY` on Image Position (Patient) `(0020,0032)`, Image Orientation (Patient) `(0020,0037)` or Pixel Spacing `(0028,0030)` leaves the file without a Type 1 element, or with it empty. `export()` then withholds that instance, with an `ERROR` row naming the missing tag. On a CT image, the same holds for a `REMOVE` or `EMPTY` on SOP Class UID `(0008,0016)` or SOP Instance UID `(0008,0018)`. A source MR or PET image that lacks one of the three geometry elements, or holds it empty, is withheld the same way with no rule involved ([#879](https://github.com/kvnlng/Isocenter/issues/879)). `load_config()`, `set_phi_tag()`, `audit()` and `anonymize()` do not refuse the rule. `anonymize()` applies it to the instance, and only the export stops. [What the export changes on the way out](export-output.md#what-the-export-changes-on-the-way-out) says what the refusal looks like and how it grades.

A `REMOVE` or `EMPTY` on Modality `(0008,0060)`, also Type 1, is honoured instead. The file is written without Modality, with one `WARNING` row saying the file is not conformant. The difference is deliberate ([#874](https://github.com/kvnlng/Isocenter/issues/874)). Modality is metadata you may choose to hide. The geometry is what makes the pixels usable, and a CT, MR or PET file without the geometry is not written.

A `REMOVE` or `EMPTY` on Study Instance UID `(0020,000D)` or Series Instance UID `(0020,000E)`, or a `REPLACE` with a `value:`, never reaches the export. Such a rule is refused when it is loaded, [above](#phi-tags), with a `ValueError` that names `REPLACE` with no `value:` key ([#877](https://github.com/kvnlng/Isocenter/issues/877)).

Only CT, MR and PET Image Storage are checked. The Enhanced and Legacy Converted Enhanced images (Enhanced MR, for example) keep their geometry in the per-frame functional groups rather than at the top level, so they are not checked. Nor is a SOP class with no Image Plane module, such as Secondary Capture or Ultrasound. For any of these, a rule that removes or empties the three geometry elements is applied and the file is written without them, with no row, and the run can grade `PASS`. Releases before [#879](https://github.com/kvnlng/Isocenter/issues/879) checked CT Image Storage alone, so an MR or PET image was written that way too.

#### Repeating groups

PS3.15 Table E.1-1 spells the retired Curve module and the Overlay Plane module as repeating groups, and `phi_tags` accepts those spellings as keys:

* `"50xx,xxxx"` and `"60xx,xxxx"`: every element of every group.
* `"50xx,eeee"` and `"60xx,eeee"` (for example `"60xx,0022"`, Overlay Description): that element, in every group.

The `x` may be written in either case. A key covers the **even** groups 5000-501E or 6000-601E only (PS3.5 7.6). The odd groups between them are private, and belong to `remove_private_tags`. Such a key takes `REMOVE` or `KEEP` and nothing else, because it names elements of many VRs. Any other action, or the string form, raises `ValueError` naming the key. The most specific key wins: `"6002,0022"` over `"60xx,0022"`, and `"60xx,0022"` over `"60xx,xxxx"`. So under `basic@2026c`, which removes both groups whole:

```yaml
phi_tags:
  "60xx,xxxx": { action: "KEEP" }     # keep every overlay, Overlay Data included
  "60xx,3000": { action: "REMOVE" }   # ...or keep the module and remove its data,
  "60xx,4000": { action: "REMOVE" }   #    as the table's own two rows do
```

An element a key covers is matched only where it holds a value in the graph. An Overlay Data over 65534 bytes never reaches the graph, and has its `DATA_LOSS` row from ingest (see [The 65534-byte limit](#the-65534-byte-limit)). Every element removed has its own `REMEDIATION_REMOVE` row.

#### Cleaning descriptions

A description can carry an identifier inside clinical text a study selects series by: `MR BREAS UNIT for 736-69-8140`. `REMOVE` loses the clinical part with it. `SCRUB` is PS3.15's Clean Descriptors Option (E.3.5, the `C` of Table E.1-1's Clean Desc. column) as a rule: keep the value, remove the identifying information inside it ([#1130](https://github.com/kvnlng/Isocenter/issues/1130)).

```yaml
phi_tags:
  "0008,1030": { action: SCRUB, target: [names, dates, ids], name: Study Description }
  "0008,103e": { action: SCRUB, target: [names, dates, ids], name: Series Description }
```

| Source value | `target: [names, dates, ids]` |
| :--- | :--- |
| `MR BREAS UNIT for 736-69-8140` | `MR BREAS UNIT` |
| `MA SURGICAL SPECIMEN for 7516817726` | `MA SURGICAL SPECIMEN` |
| `MA SURGICAL SPECIMEN 20170707` | `MA SURGICAL SPECIMEN` |
| `Standard Breast Imaging Report for Elena Marsh`, in a file whose Patient's Name is `MARSH^ELENA` (an illustrative example) | `Standard Breast Imaging Report` |

`target` is required, and lists the kinds to remove, in an order that decides only how a span two kinds find is counted:

* **`dates`**: a date shape: `D-M-Y`, `M-D-Y` or `Y-M-D` with one separator (`/`, `.`, `-` or a space) used twice, `YYYYMMDD`, or a month name beside a day or a year. Digits only, unlike burned-in text, which reads OCR's confusables. A dotted triple whose last field has two digits reads as a date: `Version 3.10.21` becomes `Version`, while `0.2.0` and `dcmqi 1.2.4` are kept.
* **`ids`**: a run of 6 or more letters and digits (with `-` or `_` inside) holding 5 or more digits. A shorter accession number, such as `A1234`, is not removed. Two shapes are spared ([#1146](https://github.com/kvnlng/Isocenter/issues/1146)). First, a run joined by `.` to a digit on either side is part of a number (`0.781250`). Second, a protocol token, a run joined by `_` that holds a letter (`t2_tse_tra_320_p2`), is kept unless it holds an SSN shape (`ddd-dd-dddd`) or 7 or more digits in a row. In that case the whole token goes (`SUBJ_4826153907`). So an identifier joined to letters by `_` with fewer than 7 digits in a row, such as `ACC_2024_0001`, is not removed. Neither is a UID or dotted identifier written in free text, nor a run after a version's digit and dot (`v2.739204`). A letter before the dot (`AB.739204`) or a full stop after the run (`ID 1234567.`) does not make a number. A `^` neither joins a run nor makes a token. So an identifier beside a name's `^` is removed (`Doe^482615` loses `482615`), and so is the last part of `P4^P114^S301^I00004` (`I00004`). Burned-in text's `ids` keeps the rule without these exceptions.
* **`names`**: the words of the Person Names the same instance holds, at any depth, and its patient's name. That includes a private element when its source stated `PN` (`audit()` in 1.0.0rc21 read no private one). The words are the family, given and middle components, 2 or more characters each, matched whole-word in any case. A name prefix or suffix (`Dr`, `Jr`) is not a word to remove, and a name already replaced (`ANONYMIZED`) is none. No model is used. spaCy's person finder, measured on header text, emptied clinical descriptions (`SAG T1`, `MAMMO SCREENING BILATERAL`) and missed a mixed-case full name. The cost of `names` is a patient or physician whose name is also a clinical word (`LONG`, `HEAD`, `WHITE`): that word is removed from that patient's descriptions. A value exactly at its VR's maximum length (LO 64, SH 16, ST 1024, LT 10240 characters, while UC and UT have none) may have been cut there. So its last word, 3 or more letters after a space or at the start, is removed when that word is the beginning of one of those names. For example, `ep2d_diff_b50_400_800_tra_p3_TRACEW_DFC_MIX for Christopher Powe`, cut at 64 for a patient `POWERS^CHRISTOPHER`, becomes `ep2d_diff_b50_400_800_tra_p3_TRACEW_DFC_MIX`. A protocol segment (`..._tra`) is not a word. What this cut-off rule wrongly takes: a value exactly at its limit whose last word begins one of the instance's names (a description ending `... SAG` in a file whose patient is `SAGAR^...`). The limit is counted in characters, so a value cut by bytes under a multi-byte character set is not seen as cut.
* **`orgs`**: spaCy's `ORG`, `FAC` and `GPE` entities (organisations, facilities, countries and cities), read on the value title-cased, since `en_core_web_sm` misses most upper-case names. It needs the `nlp` extra and its model (`pip install "isocenter[nlp]"`, `python -m spacy download en_core_web_sm`). Without them, `audit()` raises `NlpUnavailableError` (a `RuntimeError`) before anything is scanned. `load_config()` never raises it. spaCy publishes no free-threaded wheel, so on the free-threaded build `orgs` is unavailable. **It removes text that is not a site.** Measured with en_core_web_sm 3.8.0 and spaCy 3.8.16 on 2026-10-16. Isocenter does not pin the model, and these figures may change as the model changes:
    * of 47 typical clinical descriptions, it changed 14 on the corpus the design was measured on, and 13 on the corpus the tests carry (`tests/support/scrub_corpus.py`). Among them `MR BREAST BILATERAL` became `MR`, `US ABDOMEN COMPLETE` became `ABDOMEN COMPLETE`, and `Nodule 1`, `Brain Tumor Protocol`, `Mayo Protocol`, `Boston Scientific` and `Siemens Somatom Definition` were emptied. Read as written and title-cased together, which does not ship, it changed 28 of 47.
    * it damages text it is not aimed at: `MR BREAS UNIT for 736-69-8140` became `MR UNIT`, reading `Breas` as an organisation, and `MR BREAS, UNIT at MSCH` became `MR, UNIT at MSCH`, missing `MSCH`.
    * it found `Harris Community Clinic` in `LUNG CA ACCRIN 6668 at Harris Community Clinic`, which became `LUNG CA ACCRIN 6668`.

  `orgs` is for text known to carry site names, and keeps the model's mistakes. `REMOVE` remains the exact answer.
* **`phones`**: a North American number with `-` or `.` between its groups, or a bracketed area code, an optional leading `1` or `+1` and an optional extension (`x`, `ext`, `extension`): `(312)555-0147x12`, `312-555-0183`, `312.555.0129 ext 204`. The kind also covers an international number written with its `+`, 8 to 15 digits, spaces allowed (`+44 20 7946 0958`). Spaces do not separate a North American number's groups, so `Matrix 512 256 1024` is kept. It takes a number triple written like a phone number: `Slices 120-240-3600`, `Recon 512.512.0001`, `kernel (512) 256-1024`.
* **`addresses`**: a full street address: a number, one to three title-case words, a street suffix (`St`, `Ave`, `Dr`, `Ct`, `Trl`, `Ln`, `Rd`, `Blvd`, `Way`, `Pl`, `Ter`, `Cir`, `Pkwy`, `Hwy`, `Sq` or a long form, in that case), then a city, a two-letter state and a ZIP: `157 Chisholm Trl Thibodaux, LA 70301`. A street line alone is not removed (`41 Willowbend Ct`), because `4 Phase Abdomen Ct` and `2 View Chest Dr` have the same shape.
* **`sites`**: 4 to 8 capitals, a whole word, directly after a lower-case `at`, with the `at`: `PET-CT STUDY at CHAJH` becomes `PET-CT STUDY`. A word continues through digits and `_`, so `at HASCC_2` is not a site. A 3-letter site (`at FGH`) is missed, so that `Nodule at RUL`, `Lesion at LLL` and `Imaging at MRI` are kept. `PERFUSION AT REST`, whose `AT` is upper-case, is kept too. `sites` is narrow by design, and that is its cost: a 4-letter clinical word in capitals after a lower-case `at` is removed, so `Perfusion at REST` becomes `Perfusion`.
* **`initials`**: a lower-case `by` and 1 to 3 capitals as a whole word (`by SS_2` is not initials), only directly after a span another kind removes from the same value. For example, `Ordered for 2675888487 by SS` becomes `Ordered` under `[ids, initials]`. A free-standing `Ordered by SS` is kept, and so are `Confirmed by CT` and `Seen by ENT`.

What is removed with a span, and what is left:

* **A connecting word** directly before a span goes with it: `for`, `at`, `by`, `per`, `from`, in any case, with an optional `.`. A title (`Dr`, `Mr`, `Mrs`, `Ms`, `Miss`, `Prof`) goes with a `names` span only. A connecting word elsewhere stays: `Report for Breast` is unchanged.
* **The tidy is at a cut only** ([#1146](https://github.com/kvnlng/Isocenter/issues/1146)). The whitespace either side of a cut becomes one space, or the line break it held, or nothing where there was none. Where two of `,;:-/|` would meet at a cut, one is kept (`A - 1234567 - B` becomes `A - B`). Before `,`, `;` or `:`, no whitespace is left (`x 4826153907 , y` becomes `x, y`). An end of the value a cut reached is stripped of whitespace and ` ,;:-/_|.`. Whitespace away from a cut is kept as written: `AP Routine  5.0  B40f 20190901` becomes `AP Routine  5.0  B40f`, its double spaces kept, and `for 4826153907 Brain MRI.` keeps its full stop. Brackets are not balanced: `(1234567) scan` becomes `() scan`. A value nothing is found in is left exactly as it is.
* **A value left with nothing** is written as `ANONYMIZED`, the dummy `REPLACE` writes, never empty: a Type 1C element such as a TEXT item's Text Value cannot be zero-length. A value that is not text (bytes, a number) is replaced by that dummy too, with a row saying `SCRUB could not read the value as text; replaced by its dummy`. A multi-valued element is cleaned value by value.
* SCRUB only deletes characters, so the result is never longer than the value. It is repeated until it finds nothing more, so a second `audit()`, here or after a reopen, finds nothing.

Each element cleaned has one `REMEDIATION_REPLACE` row of counts only: `Scrubbed <uid> (Tag 0008,103e): removed 1 id, 1 date`. Neither the source text nor the cleaned text is written to the audit log or the session's log. The finding's own value is the source, as for every finding.

`SCRUB` applies to a standard tag whose VR is LO, LT, SH, ST, UC or UT, at any depth, and to a private tag, by its tag or its [creator](#private-elements-by-creator). It is refused on any other VR, on Patient ID, on a [repeating-group key](#repeating-groups), and without a `target`. In code, call `set_phi_tag("0008,103e", "SCRUB", target=["dates", "ids"])`, or assign `configuration.phi_tags["0008,103e"] = {"action": "SCRUB", "target": ["dates", "ids"]}`, which `audit()` checks. `auto_save` does not save an assignment.

#### Keeping a structured report's content

`basic@2026c` removes an SR's Content Sequence `(0040,A730)` (see [the departures above](#what-basic2026c-contains)). So a de-identified report keeps its header and nothing it reports: measurements, coded findings, segmentation references and algorithm provenance. With [`SCRUB`](#cleaning-descriptions) on Text Value, a configuration can keep the tree and clean the free text inside it ([#1131](https://github.com/kvnlng/Isocenter/issues/1131)):

```yaml
privacy_profile: basic
phi_tags:
  "0040,a730": { action: KEEP, name: Content Sequence }   # departs from basic@2026c's REMOVE (#848)
  "0040,a160": { action: SCRUB, target: [names, dates, ids], name: Text Value }
  "0040,0555": { action: KEEP, name: Acquisition Context Sequence }   # optional, the same pattern
```

* **The rows nested in content items keep applying inside the kept tree**, as `basic@2026c` defines them. Person Name `(0040,A123)`, Date `(0040,A121)`, Time `(0040,A122)` and DateTime `(0040,A120)` hold their dummies. UID `(0040,A124)`, Observation UID `(0040,A171)` and Referenced SOP Instance UID `(0008,1155)` are replaced. To shift the dates instead, add `"0040,a121": { action: JITTER }` (and `0040,a120`).
* **Coded and numeric content is kept as written**: Code Meaning, concept names, Value Types, Numeric Value, Measurement Units and Template Identifier. No rule reaches them.
* **Text Value is cleaned at every depth.** A TEXT item's Text Value is Type 1C, required whenever Value Type is TEXT (PS3.3, Table 10-2, Content Item Macro). So a Text Value cleaned to nothing is written `ANONYMIZED`, never empty. The `names` kind reads the instance's own Person Names, so an observer's name in a PNAME item is removed from the report's own text.
* Acquisition Context `(0040,0555)` and Specimen Preparation `(0040,0610)` hold content items too, and follow the same pattern: keep the sequence, and the SCRUB on Text Value reaches the items inside.
* **Keeping the tree with no rule on Text Value** keeps every Text Value as written, with no warning. Text Value has no row in Table E.1-1, and what is private beyond the table is the configuration's call.

**This is not PS3.15's Clean Structured Content Option.** E.3.4 cleans content items by what they mean. Table E.3.4-1 gives an action for each Concept Name Code, and marks 67 TEXT concepts `X`. Among them are Accession Number `(121022, DCM)`, Filler Number `(121021, DCM)`, Identifier `(125010, DCM)` and Identifier within Person Observer's Role `(128775, DCM)`. A tag-level `SCRUB` on Text Value cannot tell those items apart. It removes what looks like a date, an ID or the instance's names in any TEXT item, and leaves a 5-character identifier, which `ids` does not reach. For concept-keyed cleaning, name [`clean_structured_content`](#clean-structured-content) in `profile_options`. The recipe above writes no option code, and `(0012,0063)` names the policy's hash, so no exported file claims the option.

#### Private elements by creator

A private element's tag is not its identity. PS3.5 7.8.1 gives each private creator a block: the creator's name sits at `gggg,00BB`, and its elements at `gggg,BBee`. The block is chosen per file. So one vendor's element can sit at `0009,1027` in one file and at `0009,1127` in another, and another vendor's element can sit at `0009,1027` too. A rule keyed by the concrete tag hits whatever is there ([#1132](https://github.com/kvnlng/Isocenter/issues/1132)).

A key `gggg,"CREATOR",ee` names the element by its creator and its offset `ee` in the creator's block, the way PS3.15 Table E.3.10-1 names safe private attributes:

```yaml
remove_private_tags: false
phi_tags:
  '0009,"GEMS_IDEN_01",27': { action: REMOVE, name: GE Image actual date }
```

* It matches the element `gggg,BBee` of a dataset or sequence item whose own `gggg,00BB` holds `CREATOR`. A sequence item has its own creators, and they are the ones read.
* Spaces around the creator's value are padding and are ignored. Its case and the runs of spaces inside it are not compared. The key's creator and the file's are each upper-cased (ASCII `a`-`z` only), and each run of spaces is made one. So `'0009,"GEMS_IDEN_01",27'` matches a file whose creator is `gems_iden_01` or `GEMS_IDEN_01`, and `ACME  IMAGING 01` with two spaces is `ACME IMAGING 01` ([#1147](https://github.com/kvnlng/Isocenter/issues/1147)). PS3.5 7.8.1 has no rule for comparing two creators, and vendors write one creator in more than one case. pydicom's own private dictionary holds `HOLOGIC` and `Hologic`, and `SPI RELEASE 1` and `SPI Release 1`, with the same elements. The key keeps the creator as you wrote it, and the audit row names the creator as the file spells it. A creator that differs in anything else is another creator and is not matched: `GEMS_IDEN_1` is not `GEMS_IDEN_01`, a space taken out (`ACMEIMAGING 01`) is another creator, and a non-ASCII letter's case is compared exactly. The key's hex digits may be written in either case.
* Two keys that name one creator in different case or spacing, at one group and offset, name one element and must have rules that act the same. Otherwise, `ValueError` names both keys, at `load_config()` and every other door. Rules that act the same load: they may differ in `name`, in the case of `action`, in `value: null` against no `value`, and in the order of a `SCRUB` `target` (which kind a span two kinds find is counted for follows the first key's order). The first key in the file names the finding. `set_phi_tag()` on one of two such keys sets its rule on both.
* It never touches another creator's element, whatever tag that element sits at, and an element whose block names no creator matches no creator key.
* For one element, a creator key wins over a concrete-tag key. A concrete-tag key keeps its meaning for every other element at that tag.
* Every action loads on it that loads on a concrete private tag. A private sequence can be named this way too.
* The audit row names the creator: `Removed Tag 0009,1127 (creator GEMS_IDEN_01) from <uid>`. A creator is a vendor's block name, not PHI.
* The group must be odd and not `0001`, `0003`, `0005`, `0007` or `ffff`. The creator must be 1 to 64 characters, with no backslash or control character, in double quotes. The offset must be two hex digits. Anything else raises `ValueError` naming the key, at `load_config()` and at every other door (`set_phi_tag()`, `configuration.phi_tags` assigned in code, `audit()`).
* It applies only while private tags are kept: under `remove_private_tags: true` the sweep removes every private element first (see [Private Tags](#private-tags)).

**Example:**

```yaml
phi_tags:
  "0008,1030": { "action": "EMPTY", "name": "StudyDescription" }
  "0010,0030": { "action": "SHIFT", "name": "PatientBirthDate" }
  "0008,0080": { "action": "REPLACE", "value": "Project-X", "name": "InstitutionName" }
```

### What an exported file says about itself

`export(format="dicom")` writes up to four elements that say how the file was de-identified. They state which software ran and which policy it applied. They do not say whether that policy is enough: that is your configuration's call.

**When.** The export writes the markers only on an instance whose patient, study and own PHI status all read `REMEDIATED` or `CLEARED`, recorded under one policy. That policy must be the one in force or one this session ran `audit()` under. That is the condition under which the export writes no "recorded under a policy other than the one in force" notice. The markers are not written on:

* an instance never audited
* an instance with a finding left open, whether declined, not handed to `anonymize()`, or a Series finding
* an instance whose own attributes were edited after its pass
* a patient restored with `recover_patient_identity(restore=True)`
* a store reopened under another policy and not audited again
* a store written before 1.0

The markers rest on the same status the report's grade reads. So any edit after the pass withholds the markers until a scan reads the edit. That covers an instance's own attributes. It also covers an owner field assigned directly, such as `patient.patient_name = ...`, a Series field, such as `series.series_instance_uid = ...`, and a value set inside a nested sequence item.

**Attributes, not pixels.** `YES` records that the attribute policy was applied in full and that the file declares no burned-in text. Isocenter does not read the pixels to decide it. PS3.3 defines `YES` as identity removed from the Pixel Data as well. So a file whose Burned In Annotation `(0028,0301)` says `YES` does not get `YES`. The source's own `(0012,0062)`, if any, stays, and the De-identification Method value and the temporal marker are still written. Text drawn into the pixels is `redact()`'s to clear (see [Pixel Redaction](#pixel-redaction-machines)). `redact()` writes Burned In Annotation `NO` on the pixels it clears, and that file then says `YES`. A `(0012,0062)` already in the source is kept as the source wrote it, `YES` included, beside a Burned In Annotation `YES`. The kept `(0012,0062)` is the source's claim, not Isocenter's, and the hold-back governs only the `YES` Isocenter writes. The file is read as it is written. So a rule of yours that removes Burned In Annotation removes the declaration too, and the file then says `YES`: that is your policy's call.

**What.**

* **Patient Identity Removed `(0012,0062)`: `YES`.** A source value of `NO` is replaced, and a source `YES` stays.
* **De-identification Method `(0012,0063)`** gains one value, after any values the source carried, which are kept in order: `isocenter/<version>; <policy>; v1:<8 hex>`.
    * `<policy>` is `basic@2026c`, `floor over basic@2026c` or `none`. An external profile is `external profile`, never its path.
    * The hex is the first 32 bits of the policy's fingerprint (`phi_status_policy`). It tells two policies under one label apart, such as the floor and the floor with overrides. The fingerprint includes the configuration schema version. So a release that raises that version's minor moves the hex in every file it writes, under an unchanged configuration.
    * No value is added if the last value is already this one. So re-exporting an ingested Isocenter export under the same policy and release adds nothing.
* **Longitudinal Temporal Information Modified `(0028,0303)`**, read from the file's own dates. Every DA and DT element is read, including nested ones and private ones whose VR is recorded. A private element whose VR the source did not state (an Implicit VR source, or an Explicit VR one that says `UN`) has no recorded VR, whether or not pydicom's private dictionary knows its creator. So a date in such an element is not read and does not stop `REMOVED`. The element is exported as `UN`, and `remove_private_tags` (on by default) removes it.
    * `MODIFIED` when at least one date is a shift this store wrote, whatever the others are. It replaces the source's value, a source `UNMODIFIED` included. It says that a date in the file was modified, not that every date was: a date beside it may be as it was ingested.
    * `REMOVED` when no date is shifted and every date is empty or the dummy `19000101`.
    * Nothing when no date is shifted and any date is as it was ingested. The source's value, if any, then stays, with one exception.
    * A source's `UNMODIFIED` is not carried into such a file when this store's own record shows that it emptied, removed, wrote the dummy to, or replaced a top-level date of that instance, and the file still lacks that date or holds the value this store wrote. A replacement value that is not the dummy counts too ([#1044](https://github.com/kvnlng/Isocenter/issues/1044)): the source's date is gone from the file. The element is then absent: no enumerated value says "some removed, none shifted, some kept", and a replacement is not a shift. A source's `MODIFIED` or `REMOVED` stays, and so does an `UNMODIFIED` in a file none of whose dates this store took. A date whose element the source left empty is not a date this store took: a `REMOVE`, an `EMPTY` or a value-less `REPLACE` on it leaves a source's `UNMODIFIED` ([#1044](https://github.com/kvnlng/Isocenter/issues/1044)). A store saved by an earlier release does not record that the element was empty, so for a `REMOVE` it already applied, an export from that store still withdraws the `UNMODIFIED`. Nothing is back-filled. Two things the record does not show, beside each of which a source's `UNMODIFIED` still stays: a date removed inside a sequence, and a private date removed by `remove_private_tags`. A source that already says `UNMODIFIED` beside dates an earlier tool emptied is that tool's claim, and stays too.
    * TM is not read: a time of day beside a shifted date does not place the patient in time. An emptied or removed time does not withdraw a source's `UNMODIFIED` either.
    * `UNMODIFIED` is written only on a file that carries the Retain Longitudinal Temporal Information Full Dates code `113106` (see [Profile options](#profile-options)), replacing the source's value. Otherwise it is never written, because a date kept on purpose cannot be told from one no rule named.

    Worked on a CT whose source holds Study Date, Series Date, Acquisition Date, Content Date, Instance Creation Date and an empty Birth Date:

    | Policy | Study Date | The other dates | `(0028,0303)` |
    |---|---|---|---|
    | the floor | shifted | empty or `19000101` | `MODIFIED` |
    | `basic@2026c` | empty | empty or `19000101` | `REMOVED` |
    | `privacy_profile: none` | shifted (the default for Study Date with no rule) | as ingested | `MODIFIED` |
    | `none` plus `0008,0020: KEEP` | as ingested | as ingested | nothing. A source's value stays. |
    | the floor plus `0008,0021: KEEP` | shifted | Series Date as ingested, the rest empty or `19000101` | `MODIFIED` |
    | `basic@2026c` plus `0008,0021: KEEP` | empty | Series Date as ingested, the rest empty or `19000101` | nothing. A source's `MODIFIED` or `REMOVED` stays, and a source's `UNMODIFIED` does not. |
* **De-identification Method Code Sequence `(0012,0064)`**: the code of each [profile option](#profile-options) the policy in force applies whole, on a file remediated under exactly that policy. The source's items are replaced then. With no option, no code is written and a source's items pass through. `113100` is never written (see the departures above).

**Your rules decide.** Table E.1-1 has no row for any of the four elements. A rule you write on one, of any action, `KEEP` included, means the export writes no marker to that element: `KEEP` over a source `NO` exports `NO`. The other markers are still written.

**Where not.** `DicomExporter.write_tree()` writes none of them: it is the serializer without the pipeline. It also keeps a source's `(0028,0303)` as the graph holds it, a source `UNMODIFIED` included, beside a date this store shifted or removed ([#1040](https://github.com/kvnlng/Isocenter/issues/1040)). Use `session.export()` for a file that says how it was de-identified. A WFDB header has no such field. The markers are never written into the store.

### Pixel Redaction (Machines)

Redacts burned-in text (pixels) on specific devices. Isocenter identifies the machine by the Device Serial Number `(0018,1000)` of each series. **Default:** no rules, so no pixels are redacted.

Worked example: [Redact burned-in text for one machine](tutorials/redact-burned-in-pixels.md).

```yaml
machines:
  - serial_number: "SN-9999"
    model_name: "Documentation Only"
    redaction_zones:
      - [0, 100, 0, 500]
```

* **`serial_number`**: one of three forms. A bare `serial_number:` is null, and is refused as missing.
  * An exact match for `0018,1000`.
  * `""` (quoted) for every series with no Device Serial Number. That includes a series whose files name no manufacturer, no model and no serial (it has no equipment). A series whose files carry a serial and nothing else is matched by that serial, not by `""`.
  * `"*"` for every series, with a serial or without.
* **`match`**: select by device instead of serial, for a machine whose files carry no serial number:

    ```yaml
    machines:
      - match:
          manufacturer: "FUJI PHOTO FILM CO. LTD."
          model_name: IRS
        redaction_zones:
          - [60, 90, 60, 380]
    ```

    Give `manufacturer`, `model_name`, or both. Each is compared exactly with Manufacturer `(0008,0070)` and Manufacturer's Model Name `(0008,1090)` as the files spell them, case and spaces included. The rule covers every series of that device whatever its serial, with one or without. A series whose files name neither is never matched. A rule has exactly one selector: `serial_number` or `match`, never both. The `manufacturer` and `model_name` keys beside `serial_number` are still labels, read by nothing, because `add_rule()` writes `Unknown` for both by default. `get_rule()`, `update_rule()` and `delete_rule()` find a rule by its serial and do not see a `match` rule. Write a `match` rule in the file, or append it to `configuration.rules`.
* **Every matching rule applies**, in `redact()` and at export alike: an exact rule, a `match` rule, a `""` rule and a `"*"` rule, or two rules for one serial, each zero their zones. No rule takes precedence over another for what is zeroed. `redact()` redacts such an image once, with every matching rule's zones, and derives its new SOP Instance UID from all of them, whatever order the work runs in ([#908](https://github.com/kvnlng/Isocenter/issues/908)). The export applies them whether or not `redact()` has run.
* **`redaction_zones`**: List of zones to zero out.
  * Format: `[y1, y2, x1, x2]` (Row Start, Row End, Col Start, Col End), or `{"roi": [y1, y2, x1, x2]}`, the shape the shipped knowledge base uses and `create_config()` copies for a machine it recognises.
  * Coordinates are 0-indexed.
  * End must be strictly greater than start on both axes. `load_config()` accepts a zone whose start equals its end. Such a zone selects no pixels, and `redact()` fails every instance the zone applies to with `RedactionError`.

To find where a machine draws its text, see [Zone Discovery](ocr.md#setting-up-new-machines-zone-discovery).

### Burned-in Text

Reads the images its `scope` names with OCR and acts on the text it finds, image by image. It is for text that moves from one image to the next, which no zone describes, and for series with no Device Serial Number ([#1108](https://github.com/kvnlng/Isocenter/issues/1108), [#1121](https://github.com/kvnlng/Isocenter/issues/1121)). **Default:** absent, so nothing is read by OCR and nothing below happens. It needs the `ocr` extra and the `tesseract` binary ([OCR prerequisites](ocr.md#prerequisites)). Under `detector: db`, it needs the `textdetect` extra instead, which the free-threaded build cannot install ([Detecting text with a model](ocr.md#detecting-text-with-a-model-detector-db)).

```yaml
burned_in_text:
  action: redact        # report | redact | withhold (required)
  scope: modalities     # flagged | modalities | all (required)
  modalities: [CR, DX, MG]   # required under scope: modalities, refused otherwise
  target: [names, dates, ids]   # any | a list of kinds; default any
  detector: tesseract   # tesseract | db; default tesseract
  min_confidence: 80    # 0 to 100; default 80
```

* **`scope`** (required, spelled exactly): which images the policy reads and gates. Every scope reads only images that hold pixels.
  * `flagged`: an image whose Burned In Annotation `(0028,0301)` says `YES` (in any letter case, padding ignored, and a value held as bytes is not read), **or** an image this store has redacted, **or** one whose record from an earlier read holds a text box. The last two are there because a zone redaction writes Burned In Annotation `NO`. Read by the flag alone, an image `withhold` kept out, or an image a zone redacted before the policy was loaded, would leave the scope and be written with its text. A record with no box does not keep an image in scope. So an image read under `all` and found clean is not read again under `flagged`. The flag is read from the image as it stands when `redact()` runs. A `phi_tags` rule of your own that removes or replaces `(0028,0301)` takes the `YES` away in `anonymize()`, before `redact()` reads it. `flagged` then does not read that image.
  * `modalities`: what `flagged` reads, and every image of a series one of whose Modality values is in `modalities`.
  * `all`: every image that holds pixels.

    An image out of scope is not read, and the export writes it with no row, as it writes an image with no pixels. A pass that selects nothing costs no PASS. The `REDACTION` row and section 5 of the report say how many images were out of scope. On MIDI-B no file of 53,581 says `YES`, so `flagged` reads nothing there. `modalities: [CR, DX, MG, US]` reads 258 of the Validation set's 23,921 instances, where `all` reads about 24,000 (nearly all CT, MR and PET slices).
* **`modalities`**: a list of Modality values as DICOM writes them: upper case (`CR`, not `cr`), letters, digits, underscore and space, at most 16 characters. A repeat is dropped. Required under `scope: modalities` and refused under any other scope. The list itself must be upper case, but a source's Modality is matched upper-cased: a file that writes `cr` falls in `modalities: [CR]`.
* **`target`** (optional, default `any`): which text found is acted on. `any` is every box, as described below. A list of kinds, `[names, dates, ids]` or any of them, acts only on the words read as one of those kinds and leaves the rest of the text in place ([Redacting only some kinds of text](ocr.md#redacting-only-some-kinds-of-text)):
  * `names`: what spaCy's `en_core_web_sm` model reads as a person (`PERSON`, not an organisation), on the line as read and title-cased, plus a word holding `^` between letters (`DOE^JANE`). It needs the `nlp` extra **and** the model: `pip install "isocenter[nlp]"` then `python -m spacy download en_core_web_sm`. Without them, `redact()` and `export(check_burned_in=True)` raise `NlpUnavailableError` (an `OcrUnavailableError`) before anything. `load_config()`, `save()`, `create_config()` and plain `export()` do not need the model. There is no fallback. spaCy publishes no free-threaded wheel, so `names` cannot be used on the free-threaded build (3.14t). CI runs this arm's name finder with the model on every entry that is not free-threaded. The `redact()` and `export(check_burned_in=True)` paths through it are tested with a stand-in model.
  * `dates`: three date shapes. The first is day, month and year with one separator (`/`, `.`, `-` or a space) in either day-month order or year first, with a 2- or 4-digit year (1800 to 2199) and a day/month pair that reads as a date. The second is `YYYYMMDD`. The third is an English month name, full or three letters, beside a day or a year (`01 JAN 1970`, `Jan 1, 1970`). OCR's digit look-alikes (`O`, `I`, `l`, `|`, `S`, `B`) are read as digits inside a candidate. A time of day is not a date.
  * `ids`: a run of letters and digits (`-` or `_` allowed inside) of at least 6 characters holding at least 5 digits: `MRN0012345`, `A1234567`, `00123456`. It does not take `120kV`, `1024`, `L5-S1` or `12345`.

    Nothing is compared with the patient's own values: a burned-in name may be misspelled, and the source is not read again. A narrowed target never redacts a box `any` would not. The kinds are read over the boxes `any` keeps, so `min_confidence` and the two-letters-or-digits rule mean the same under every target. Only the words a match overlaps are redacted, never the whole line. An image with text left in place gets one `RISK` audit row naming the target's kinds and the frames. That row does not grade. Spelled exactly: `[names]`, never a bare `names`, and `any` alone, never inside a list.
* **`action`** (required, spelled exactly):
  * `redact`: `redact()` blanks each box OCR finds, on its own frame, widened on every side by 15% of its height (at least 2 pixels). The image takes a new SOP Instance UID, derived from its source UID, the zones and the boxes. The image also takes `DERIVED` and the derivation code. Burned In Annotation `(0028,0301)` is left as the source had it, because OCR alone does not show the image holds no text (see [What OCR misses](ocr.md#what-ocr-misses)). Each redacted image is read once more, and text still found writes a `WARNING` audit row.
  * `report`: `redact()` changes no pixel and writes one `WARNING` row per image with text. The export writes the image and one more `WARNING` row for it.
  * `withhold`: `redact()` changes no pixel. The export withholds every image with text, with one `WARNING` row each.
* **`min_confidence`**: a box is kept when tesseract's confidence is this or more **and** its text holds at least two letters or digits. Two (`JT`, `A1`, `12`) are text. One (`a`, `4`, a lone side marker `L`) is not, and punctuation does not count. Every false box measured on MIDI-B was one character, and the rule lost no burned-in text there ([#1121](https://github.com/kvnlng/Isocenter/issues/1121)). The two is fixed. There is no key for it.
* **`detector`** (optional, spelled exactly, default `tesseract`): what decides "is this text?". `tesseract` reads each word, as above. `db` is the PP-OCRv3 DB text-detection model shipped with the package, run by OpenCV (the `textdetect` extra, `pip install "isocenter[textdetect]"`), which finds where text is without reading it ([#1121](https://github.com/kvnlng/Isocenter/issues/1121)). Under `db`, `min_confidence` is the detector's box score times 100 (default 80). Under `db`, a box whose short side is more than a quarter of the frame's short side is dropped and counted, so text that tall is not redacted. Under `target: any` tesseract is not needed and the two-letters rule does not apply, so a lone `L` or `R` side marker the detector finds is blanked. Under a narrowed target, each box is cut out, levelled and enlarged and read by tesseract as one line, so tesseract is needed too. That reading is classified as the target's kinds are. A box whose reading holds fewer than two letters or digits cannot be classified, and is redacted, counted as unread. `redact()` and `export(check_burned_in=True)` raise `TextDetectorUnavailableError`, an `OcrUnavailableError`, before anything when OpenCV or the shipped model is unavailable. That is always the case on the free-threaded build. [OCR](ocr.md#detecting-text-with-a-model-detector-db) has the measurement and what it misses.
* `null` (a bare `burned_in_text:`) is the same as no key. A `scope: null` is refused as a value, not read as absent. Each of these is also refused when the file loads, with a sentence naming the values:
  * an unknown key or a missing `scope`
  * an action or scope spelled any other way
  * a `modalities` list where the scope takes none, or a malformed one
  * a `target` that is not `any` or a list of known kinds
  * a `detector` other than `tesseract` or `db`
  * a `min_confidence` that is not a number from 0 to 100
* **Side markers.** A radiograph's lead `L`/`R` marker is imaged with the patient, and technologist initials on it are text. Under `action: redact` the box over the initials usually blanks the `L` or `R` beside it, which is laterality, clinical information. A lone `L` or `R` is one letter and is not a box. An `L` read as one word with the initials is a box. See [What OCR misses](ocr.md#what-ocr-misses).

**`redact()` reads pixels and records what it read. `export(check_burned_in=True)` reads them too and records nothing** ([`check_burned_in=True`](export-output.md#check_burned_intrue)). `redact()` reads every image in the policy's scope, serial or not. It reads after zeroing, on a copy, the zones its machine rules hold, so text a zone covers is not found again. On each image, `redact()` records:

* the boxes it found (never the text)
* the tesseract version (under `detector: db`, the model's sha256 and the OpenCV version, and the tesseract version beside them under a narrowed target)
* the detector, threshold, zones, box rule and target it read under. The scope is not in the record: the scope chooses images, not boxes.

Under a narrowed target, the record also holds how many regions were read as each kind and how many were left. Under `names`, the record also holds the spaCy and model versions. A record another model read is read again by the next `redact()`, while plain `export()` takes it as current without loading any model. Under `db`, likewise, an image read by another OpenCV or model is read again by the next `redact()`. A plain `export()` does not compare them, and needs no OpenCV to trust a record. An image already read under the same detector, threshold, zones, box rule and target, whose pixels are still the ones it read, is not read again by OCR. `redact(force=True)` reads every image again and keeps the boxes recorded before. `redact()` with this key present and OCR unavailable raises `OcrUnavailableError` before anything, the zones included. `redact_by_machine()` does not run it.

**The record names the pixels it read.** Each image's record holds a sha256 digest of the pixels the read saw, after the zones (so a zone's own redaction leaves the record current). The read after redaction moves a redacted image's digest to its redacted pixels. Pixels set on an image afterwards, by `set_pixel_data()` or anything else, are pixels no read saw. The export treats such an image as never checked, and the next `redact()` reads it again without `force`.

**The export reads the record and runs no OCR**, unless `check_burned_in=True`, which reads the pixels with OCR instead ([`check_burned_in=True`](export-output.md#check_burned_intrue)). It loads each image's frame once to check the record's digest. That check runs one image at a time in the calling process, while the export is planned and before any export worker starts. Under `redact` and `withhold`, an image in the policy's scope that was never read under the policy's threshold and zones (`redact()` not called since `load_config()`, an image it could not read in full, or pixels changed since the read) is withheld, with a `WARNING` row saying to run `redact()`. Under `report`, such an image is not withheld, and the same row is written. Under `redact`, an image with text is withheld until a redaction carrying its boxes has landed. The `EXPORT` row counts the images the policy withheld apart from the ones the pre-export scan withheld. An image out of scope, and an image with no pixels (an SR, an RT object, a waveform), is never read, gated or counted. Not seen: an `Instance` built by hand with only a `file_path`, never ingested or loaded, reads as holding no pixels.

**The grade.** A `redact` pass that blanked text does not cost the PASS by itself. The rows that do are text still found after redaction, images OCR could not read, and images the export gated as unchecked. A scope that selects no image costs nothing either. Each pass writes one `REDACTION` row with its scope, its target, its counts (the images out of scope among them, and, under a narrowed target, the regions read as each kind and left in place) and the tesseract version (and the spaCy and model versions under `names`). Section 5 of the report says what the passes of the session did.

The key is not part of the [policy fingerprint](#what-an-exported-file-says-about-itself): adding it moves no `(0012,0063)` value and no recorded PHI status.


### Generating Configuration Templates

You can generate a starter `isocenter_config.yaml` from the session's inventory. If the session has loaded no configuration (the floor), the generated file:

* names `basic@2026c`
* gives Study Date `JITTER` and keeps Patient's Sex and Age (the floor's three research defaults)
* lists each machine the inventory holds

If the session loaded a configuration, the file names that configuration's base as `save()` does (the pinned profile, an external profile's path, or `none`). The file then holds every `phi_tags` rule that differs from the base's, value and name included, so the file loads to the policy the session holds ([#741](https://github.com/kvnlng/Isocenter/issues/741)). The file also copies the session's current `date_jitter`, `remove_private_tags` and machine rules.

A series with no Device Serial Number gets no scaffolded rule. Write `serial_number: ""` for it yourself. A policy missing a rule its base supplies is refused with `save()`'s `ValueError`. A failed write raises its `OSError`. Each machine's `redaction_zones` is empty unless the machine is one Isocenter's shipped knowledge base recognises. Add the zones yourself. If you do not add them, `redact()` changes nothing for that machine.

```python
# Inspects data, finds all unique machine serials, and writes a config file
session.create_config("my_new_policy.yaml")
```

---

## Programmatic Configuration

Besides YAML files, you can manage the configuration in Python code, through the `session.configuration` property.

### Accessing Configuration

```python
import isocenter

session = isocenter.Session("my_project.db")
session.load_config("isocenter_config.yaml")

config = session.configuration

print(config.rules)    # machine redaction rules
print(config.phi_tags) # the full tag policy in force, floor included
```

### Methods

These methods change the configuration **in memory**. They do not write the file `load_config()` read. The first change after a load or a save prints one line saying the file is unchanged. To write the file, call `session.configuration.save()`. Or enable auto-save for the session with `session.configuration.auto_save = True`. After that, every change is written as it is made, to whichever file the session loaded last. If there is no file to write, `save()` raises `ValueError` (a session that loaded none: set `session.configuration.config_path` first). If a write fails, `save()` raises the error of that write. With auto-save on, a change whose write fails or is refused is undone. With auto-save on and no file to write, each method raises that `ValueError` before changing anything.

`save()` writes a new file. It names the profile rather than copying it. It writes `privacy_profile: basic@2026c` (or the external file's path, `none`, or no line for the floor). Under `phi_tags`, it writes only the rules that differ from the profile's and its [options'](#profile-options). Then it writes `date_jitter`, `remove_private_tags` and every machine rule. It always writes a `version` line, `"2.1"`, a `uid_root` line when one is set, without a trailing period, and a `profile_options` line when options are set. **Comments and layout in the loaded file are not kept.** Keep a hand-edited file under version control. If its comments matter, edit it by hand rather than through these methods. `save()` refuses a policy that has lost a rule its profile supplies (by deleting from `phi_tags` directly), because the file would restore that rule. Give the tag `action: KEEP` instead. An external profile is read again when `save()` runs, so the saved file reloads to what the session holds. If the profile file has gained a rule since the load, `save()` refuses and asks you to load it again. `auto_remediate_config()` changes the rules in memory. Call `save()` afterwards to keep them.

#### add_rule()

`add_rule(serial_number, manufacturer="Unknown", model_name="Unknown", redaction_zones=None)`

Add a new machine redaction rule dynamically.

```python
# Add a rule for a specific ultrasound machine
session.configuration.add_rule(
    serial_number="US-5555",
    manufacturer="GE",
    model_name="Voluson",
    redaction_zones=[[0, 50, 0, 800]] # [y1, y2, x1, x2]
)
session.configuration.save()  # write it to the loaded file
```

#### delete_rule()

`delete_rule(serial_number)`

Remove a rule by serial number. Returns `True` if a rule was removed, `False` if none had that serial.

```python
removed = session.configuration.delete_rule("US-5555")
```

#### update_rule()
`update_rule(serial_number, updates)`

Update a rule by serial number. `updates` is a dict of the rule's keys and their new values. The serial number itself cannot be changed. If no rule has that serial, `update_rule()` raises `ValueError`.

```python
session.configuration.update_rule(
    "US-5555",
    {"redaction_zones": [[0, 60, 0, 800]], "comment": "banner is taller on v2 firmware"},
)
```

`add_rule()` and `update_rule()` refuse, with `ValueError`, a rule `load_config()` would refuse: an unknown key such as `redaction_zone`, a serial that is not a string, or a malformed zone. They then leave the rules and the file unchanged, so the file `save()` writes always loads again.

#### set_phi_tag()

`set_phi_tag(tag, action, value=None, target=None)`

Update the policy for a specific DICOM tag. `action` is one of the [actions](#phi-tags). `value` is stored as the rule's `value:`, which `REPLACE` writes. `target` is stored as the rule's `target:`, the kinds [`SCRUB`](#cleaning-descriptions) removes, as a list or tuple kept in its order. `SCRUB` requires `target`, and no other action takes it. An unknown action, or a rule Isocenter cannot honour (see [PHI Tags](#phi-tags)), raises `ValueError` and leaves the policy and its file unchanged.

```python
# Remove Manufacturer's Model Name, which basic@2026c keeps
session.configuration.set_phi_tag("0008,1090", "REMOVE")

# Keep Study Description, which basic@2026c empties
session.configuration.set_phi_tag("0008,1030", "KEEP")

# Keep Series Description, and remove the dates and IDs inside it
session.configuration.set_phi_tag("0008,103e", "SCRUB", target=["dates", "ids"])
```

## What to keep

A de-identification run depends on three things, and the configuration file is only one of them.

| | What it decides | Where it is | If you lose it |
| :--- | :--- | :--- | :--- |
| **The configuration file** | Which tags are kept, removed, emptied, replaced or date-shifted. The date-shift *range*. Whether private tags go. The pixel zones for each machine. | A YAML file you keep, under version control. | Nothing you cannot write again. A 1.0 file loads unchanged in every 1.x, and `privacy_profile: basic@2026c` names one fixed table. A release that applies an unchanged file differently raises the schema minor (see [Schema (version 2)](#schema-version-2)). But a store remembers the policy each PHI status was scanned under, as a fingerprint of the rules. A rewritten file must be the same policy, or an export from the reopened store writes a `WARNING` row. The same policy means the same fingerprint. The fingerprint covers every rule key but `name` (a `value: null` line and no `value` line differ), `remove_private_tags`, and the configuration schema version this isocenter applies the file under. The row stays in the store's audit log, so every later report of the store grades `REVIEW_REQUIRED`. Running `audit()` and `anonymize()` under the right configuration stops further warnings but does not remove the row. The same happens after an upgrade that raises the minor. After reopening a store, load its configuration before anything else. |
| **The store** (`Session("my_project.db")`) and its **project secret** | Each patient's `ANON_` pseudonym and date offset, and every replacement UID. All are derived from a secret the store generates the first time `audit()`, `anonymize()` or `redact()` needs one, and keeps inside itself. | Two files that belong together: the session file (`my_project.db`) and the pixel sidecar beside it, named after it (`my_project_pixels.bin`), on a local disk ([why](quickstart.md#1-initialize-a-session)). | The pseudonyms, offsets and UIDs it made. The same configuration over a new store gives every patient a **new** pseudonym and a **new** offset, and every study, series and instance **new** UIDs. Files already exported keep theirs. But data exported later will not link to them, and the intervals between a patient's old and new studies are lost. |
| **`isocenter.key`** (only with [reversible anonymization](quickstart.md#4-backup-identity-optional)) | Whether original identities written into exported files can be recovered. | The file `enable_reversible_anonymization()` names. | Recovery. Identities in files exported under that key cannot be recovered by anyone. |

**The configuration does not reproduce pseudonyms or date shifts.** They belong to the store they were made in. A later batch for the same patients goes into the same store. `ingest()` adds to the store, and a patient ingested under the same original Patient ID gets the same pseudonym and the same offset.

**A project secret cannot be moved to another store.** Isocenter has no way to export one or to load one. Every session that opens a store uses that store's secret. A session on a different store uses a different one.

**A copy of the store is the same store, secret included.** The store is both files. Copy `my_project.db` and `my_project_pixels.bin` together, and keep them under the same basename, because the session finds its sidecar by the `.db` file's name. A copy of the `.db` alone keeps the pseudonyms and offsets. The instances ingested before the copy have no pixels in such a copy, and export fails for them. Isocenter does not detect copies or refuse them. Treat every copy as the project itself. Back it up as you back up `isocenter.key`, and never send it, or any copy of it, with an export. Whoever holds the store can recover every shifted date, and the store's audit log records each offset.

**Replacement UIDs belong to the store as well.** A source UID gets the same replacement in every export from the store and from any copy of it, and a different one from any other store. A redacted instance's new SOP Instance UID is derived from the same secret, its source UID and the zones of every rule that matches it. So redacting the instance again with the same zones gives the same UID. A store that holds replaced UIDs but has lost its secret refuses `audit()`, `anonymize()`, `redact()` and `export(check_burned_in=True)`. It refuses them because a new secret would not recognise those UIDs and would replace them a second time.

## Auto-Discovery of Redaction Zones

`discover_redaction_zones()` finds where a machine draws its burned-in text. It runs OCR over a sample of that machine's images and reports where text was found. It needs the `ocr` extra and the Tesseract binary. See [Burned-in text (OCR)](ocr.md#prerequisites).

`discover_redaction_zones()` returns a `DiscoveryResult` holding the raw text
candidates, not zones. `to_zones()` groups them, and each group's `zone` entry
is the `[y1, y2, x1, x2]` list a rule stores. For filtering and tuning the
grouping, see [Zone Discovery](ocr.md#setting-up-new-machines-zone-discovery).

```python
# Discover potential redaction zones for a machine
result = session.discover_redaction_zones(
    serial_number="US-12345",
    sample_size=50
)
zones = [z["zone"] for z in result.to_zones()]

print(f"Discovered {len(zones)} zones: {zones}")

# Apply these zones to your configuration
if zones:
    session.configuration.add_rule(
        serial_number="US-12345",
        redaction_zones=zones
    )
```