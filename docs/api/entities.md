# Entities API

The object graph `session.store` holds: `session.store.patients` is a
list of `Patient`, and each holds `Study` → `Series` → `Instance`.
`attributes` on every entity is keyed by lowercase `"gggg,eeee"` tag
strings, not keywords. This page renders the names of
`isocenter.entities` that [API stability](stability.md) places in tier 1
or tier 2.

<!-- The blocks below follow stability.md's classification of this
     module, copied by hand: tier 1 from "Frozen at 1.0", tier 2 from
     "Documented but internal". A name added to either tier there is added
     here too. The filters on the tier-1 classes hide the recording
     helpers and persistence bookkeeping (tier 2, listed on stability.md
     and not rendered): they are what the scan, remediation and the lock
     call, not what a user calls. -->

## Frozen (tier 1)

The entity classes as reached from `session.store`, and the key a subject
with no Patient ID is held under, with its test. A class in this section
does not make every method rendered under it tier 1. The frozen methods
are `Instance.get_pixel_data()`, `set_pixel_data()`, `unload_pixel_data()`,
`discard_pixel_data()`, `get_waveform_data()` and `set_attr()`. The other
methods shown, such as `Instance.regenerate_uid()` and the sequence
methods, are tier 2. So are `pixel_array` and `waveform_array` in
`Instance`'s attribute table.

**What `set_attr()` stores.** It stores the value it is given, with one
exception. It stores a numpy bool, integer or float (a scalar or a 0-d
array) as the Python number it equals. It stores a `list` or `tuple`
that directly holds a numpy value as a new container of the same type,
with each numpy number in it replaced in the same way. So
`set_attr("0018,1150", np.int64(7))` leaves the `int` 7 in
`attributes`, and `set_attr("0018,1150", (np.int64(7),))` leaves the
`tuple` `(7,)`. A live export writes the numbers that a reopened
session writes. An array of one or more dimensions is not converted.
Pass `.tolist()` or `.tobytes()` instead. No other numpy value is
converted either. A `datetime64`, a `timedelta64`, a complex number and a masked
value stay as given, and the save refuses them.

The entity does not see a value written straight into `attributes`
(call `mark_modified()`). A numpy number written that way is converted
when it is saved. `export()` writes such a number as the Python number
it equals, whether or not it was saved. So the file is the same before
and after a save and a reopen. `export()` also writes a `tuple` as the
list it equals, and a finite `Decimal` that a float can hold as the
`float` it equals. Under an element whose VR is `AT` (a standard
element, or a private element whose source stated `AT`), there is one
exception. `export()` writes a `tuple` of exactly two integers, or
of exactly two `str`, as one tag, as pydicom reads it (#1009). The pair
must still be a `tuple` when the export reads it. After `set_attr()`, a
`tuple` that holds a numpy number is still a `tuple` (above), so a pair
of numpy integers set that way is one tag. Each half must be from 0 to
0xFFFF. A pair of full tags, or a pair with a half past 0xFFFF, is two
tags, as the `list` it equals is. A `list` of two integers is
two tags. A store that was saved and opened again holds every other
`tuple` as a `list`
([#1003](https://github.com/kvnlng/Isocenter/issues/1003)). The pair
under an `AT` element, standard or private, is the one exception: the
save stores it as the one tag it names, as an `int`, so the export after
a reopen writes the same tag
([#1016](https://github.com/kvnlng/Isocenter/issues/1016),
[#1201](https://github.com/kvnlng/Isocenter/issues/1201)). The
save refuses a `Decimal`, and only a value written straight into
`attributes`, or a graph built by hand, can hold one. `export()` writes
a `bytearray` as the `bytes` it equals. `export()` changes none of these
values in `attributes`.

A Code String, date, time, UID or URL (AE, AS, CS, DA, DT, TM, UI or UR)
is written one byte to a character, in ISO 8859-1, whatever Specific
Character Set the file states. So a `str` with a character above U+00FF
(`set_attr("0008,0060", "\uff23\uff34")`) is not written. The file is
exported without that element, under one `DATA_LOSS` row
([#1063](https://github.com/kvnlng/Isocenter/issues/1063)).

A number under a standard element whose VR holds text
(`set_attr("0008,1090", 7)`) is not written. The file is exported
without that element, under one `DATA_LOSS` row that names the tag, the
type and the VR. Pass the text instead. This includes a subclass of
`int` or `float`, such as an `IntEnum`. A list member that holds a
backslash (`["A\\B", "C"]`) is several values, and is not written
either. A value that a source file wrote under IS or DS for a text
element is written as the file's own text, and so is pydicom's IS or
DS value made from a `str` in code (`IS("7")`), which holds that text
too. One made from a number (`IS(7)`) is not written.

The same holds for the other standard VRs. Each value below is not
written, and the file is exported without that element under one
`DATA_LOSS` row:

- under OB, OW, OF, OD, OL or OV, a value that is not `bytes`. A number,
  text, a list and a numpy array are not written. Pass `.tobytes()`;
- under US, SS, UL, SL, UV or SV, a value that is not an integer in the
  VR's range;
- under FL or FD, a value that is not a number, or a number too large
  for FL;
- under AT, a value that is not a tag. A float, a `bool` and `None` are
  not tags. An integer from 0 to 0xFFFFFFFF is a tag, a group-0000 tag
  included;
- under any of these VRs, and under IS and DS, a numpy value that is
  not a number, such as a `timedelta64`, a `datetime64`, a complex or a
  masked value, or an array.

`None`, `""` and `[]` are written as the element with no value, under
every VR. The store holds `None`, `str`,
`bytes`, `bool`, `int`, `float`, pydicom's DS and IS values, and lists
of those. `set_attr()` does not raise for a value of another type. The
next `save(sync=True)`, `export()` or `compact()` raises `TypeError`
that names the instance, the tag and the type
([API stability](stability.md), Exceptions). `Instance.set_attr()` can
raise `ValueError` for an edit to a pixel descriptor, which is a
different check ([API stability](stability.md)).

**What assigning `Instance.sop_instance_uid` does.** It moves the field
and the `(0008,0018)` element together, and marks the instance edited.
For example, `instance.sop_instance_uid = "1.2.3.4"` leaves `"1.2.3.4"`
in `instance.attributes["0008,0018"]`, and the export writes the file as
`1.2.3.4.dcm` with that UID inside. The export does not write an
instance assigned `''`. Its file-name rule refuses a UID that cannot
name a file, and reports the instance as a failure keyed `UNKNOWN`.
Assigning the value that the field already holds changes nothing.
`series.series_instance_uid`, `study.study_instance_uid` and
`patient.patient_id` need no such step. The export stamps each file's
copy from the owner.

```{eval-rst}
.. automodule:: isocenter.entities
   :members: NO_PATIENT_ID_PREFIX, is_synthetic_patient_id
```

`NO_PATIENT_ID_PREFIX` is the start of the key a subject whose files
carry no Patient ID is held under. The key never reaches an exported
file.

```{eval-rst}
.. autoclass:: isocenter.entities.Patient
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.Study
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.Series
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.Instance
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.DicomItem
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.Equipment
   :members:
```

## Documented but internal (tier 2)

These names are safe to call. They may change in a minor 1.x release,
never in a patch release. The minor release says so in a `Breaking`
CHANGELOG entry that names the old spelling and the new one
([API stability](stability.md#renames-and-removals-after-10)).

```{eval-rst}
.. autoclass:: isocenter.entities.TrackedEntity
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.PhiStatus
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.ScanPolicy
   :members:
```

```{eval-rst}
.. autoclass:: isocenter.entities.DicomSequence
   :members:
```

```{eval-rst}
.. autofunction:: isocenter.entities.clone_sequences
```

```{eval-rst}
.. autofunction:: isocenter.entities.exported_patient_id
```

```{eval-rst}
.. autofunction:: isocenter.entities.iter_item_tree
```

```{eval-rst}
.. autofunction:: isocenter.entities.normalize_study_date
```

```{eval-rst}
.. autofunction:: isocenter.entities.resolve_item_path
```

```{eval-rst}
.. autodata:: isocenter.entities.SOURCE_SOP_UID_ATTR
```
