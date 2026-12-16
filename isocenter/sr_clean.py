"""PS3.15 Table E.3.4-1 as data, and what the Clean Structured Content
Option does to one content item (#1139, CONFIG_VERSION 2.1; X13b-2).

`ROWS` is Table E.3.4-1 (2026c, vendored at
`tests/fixtures/ps3.15-2026c-table-e3-4-1.json`) keyed by (Coding Scheme
Designator, Code Value, Value Type): the Basic cell, and the non-blank
cells of the offered options that have a column in it. `RETIRED` maps a
retired SNOMED-RT style code (SRT, SNM3, 99SDM) to the SCT Code Value of
its row, from PS3.16 Annex O, Table O-1 (2026c, vendored at
`tests/fixtures/ps3.16-2026c-table-o-1-e341.json`; owner ruling Q6 A on
X13b v2): E.3.4 expects a de-identifier to recognise the retired codes.
Both literals are derived by `tests/support/annex_e_options.py` and held
equal to that derivation by `tests/test_sr_clean.py`; regenerate by
pasting `render_rows()` over them, never by hand.

What the walk does to a content item of a sequence the policy rules
`CLEAN` (the v2 brief's points 1-4, owner rulings Q1 A and Q3 A):

- The match key is (scheme, code, value type), each compared exactly:
  seven (scheme, code) pairs repeat with another value type, and Code
  Meaning is never read. An item with no Value Type, with a Concept Name
  Code Sequence of zero or two or more items, or with a Long Code Value
  or URN Code Value instead of a Code Value, is unlisted.
- An unlisted item is kept (Q3 A); the policy's rules apply inside it,
  Text Value's SCRUB among them.
- A listed item gets its cell: a chosen option's cell beats the Basic
  column. `K` keeps the item and its value element as found; `C` (Clean
  Descriptors, on TEXT only) SCRUBs the Text Value with the options'
  kinds; `X` and `X/D` remove the item and everything in it (X/D is X
  unless D is needed for IOD conformance, which the library does not
  judge); `D` writes the value element's dummy, replaces a UIDREF's UID
  with this project's keyed replacement, and keeps an IMAGE, COMPOSITE or
  WAVEFORM item, whose references the policy's UID rules replace.

Frozen with the 2.1 schema: a change here applies the same file
differently, which is a `CONFIG_VERSION` minor.
"""
from typing import Iterator, Optional, Tuple

#: The four sequences Clean Structured Content's column of Table E.1-1
#: marks C. E.3.4 names the first three; Waveform Annotation Sequence's
#: items carry no Value Type, so the walk keeps them and the policy's
#: rules apply inside (the Murmur bridge reads them).
CONTAINERS = ("0040,0555", "0040,0610", "0040,a730", "0040,b020")

#: Content Sequence: the one whose `CLEAN` rule the export reads the
#: options beside the walk from (all four rules name the same).
CONTENT_SEQUENCE = "0040,a730"

#: Specimen Preparation Sequence's items are not content items: each
#: holds its content items in Specimen Preparation Step Content Item
#: Sequence.
CONTENT_IN = {"0040,0610": "0040,0612"}

VALUE_TYPE = "0040,a040"
CONCEPT_NAME = "0040,a043"
CODE_VALUE = "0008,0100"
SCHEME = "0008,0102"

#: The element that holds a content item's value, by value type: what a
#: `D` replaces with its dummy and a `K` keeps as found.
VALUE_TAGS = {"TEXT": "0040,a160", "PNAME": "0040,a123", "DATE": "0040,a121",
              "TIME": "0040,a122", "DATETIME": "0040,a120", "UIDREF": "0040,a124"}

#: The value types whose `D` keeps the item: its references are replaced
#: by the policy's UID rules, which is the dummy a reference has.
KEPT_BY_D = ("IMAGE", "COMPOSITE", "WAVEFORM")

#: Where two chosen options mark one row differently, the cell that wins.
#: Table E.3.4-1 has one such row among the offered options: Equipment
#: Identification (DCM 121122, TEXT), C under Clean Descriptors and K
#: under Retain Device Identity. PS3.15 names no precedence between
#: options. By owner ruling O1 A (2026-12-17) C, the more protective,
#: wins; the option whose cell lost is withheld on a file holding such an
#: item (`cell_options`).
CELL_PRECEDENCE = ("C", "K")

#: What the walk does to an item: remove it; keep it and its value
#: element as found; scrub its Text Value; write its value element's
#: dummy; replace its UID; keep it, its value under the policy's rules.
REMOVE, KEEP, SCRUB, DUMMY, UID, ITEM = ("REMOVE", "KEEP", "SCRUB", "DUMMY",
                                         "UID", "ITEM")


def concept_key(item) -> Optional[Tuple[str, str, str]]:
    """An item's (Coding Scheme Designator, Code Value, Value Type), or
    None when it has no one key: no Value Type, a Concept Name Code
    Sequence of zero or two or more items, or a part that is not a
    string (a Long or URN Code Value in place of the Code Value).

    Args:
        item (DicomItem): A content item.

    Returns:
        Optional[Tuple[str, str, str]]: The key, compared exactly.
    """
    value_type = item.attributes.get(VALUE_TYPE)
    names = item.sequences.get(CONCEPT_NAME)
    if not isinstance(value_type, str) or names is None or len(names.items) != 1:
        return None
    code = names.items[0].attributes.get(CODE_VALUE)
    scheme = names.items[0].attributes.get(SCHEME)
    if not isinstance(code, str) or not isinstance(scheme, str):
        return None
    return scheme, code, value_type


def row_for(key) -> Optional[tuple]:
    """The Table E.3.4-1 row a key names, through a retired SNOMED code
    too (`RETIRED`), or None for an unlisted item.

    Args:
        key (Optional[tuple]): From `concept_key`, or None.

    Returns:
        Optional[tuple]: `(Basic cell, {option: cell})`.
    """
    if key is None:
        return None
    row = ROWS.get(key)
    if row is None and (key[0], key[1]) in RETIRED:
        row = ROWS.get(("SCT", RETIRED[(key[0], key[1])], key[2]))
    return row


def resolve(row, value_type: str, chosen) -> Tuple[str, Tuple[str, ...]]:
    """What the walk does to an item of `row`, and the chosen options whose
    cell on it lost to another option's.

    Args:
        row (tuple): From `row_for`.
        value_type (str): The item's Value Type.
        chosen (Sequence[str]): The options chosen beside Clean Structured
            Content (its rule's `with`).

    Returns:
        Tuple[str, Tuple[str, ...]]: One of `REMOVE`, `KEEP`, `SCRUB`,
        `DUMMY`, `UID`, `ITEM`, and the options that lost.
    """
    basic, cells = row
    held = {option: cells[option] for option in chosen if option in cells}
    for cell in CELL_PRECEDENCE:
        if cell in held.values():
            lost = tuple(option for option, mine in held.items() if mine != cell)
            return (KEEP if cell == "K" else SCRUB), lost
    if basic in ("X", "X/D"):
        return REMOVE, ()
    if value_type == "UIDREF":
        return UID, ()
    if value_type in VALUE_TAGS:
        return DUMMY, ()
    return ITEM, ()


def content_items(owner, sequence_tag: str, path: tuple) -> Iterator[tuple]:
    """The content items of `owner`'s sequence at `sequence_tag`.

    Args:
        owner (DicomItem): The item holding the sequence.
        sequence_tag (str): One of `CONTAINERS`.
        path (tuple): `owner`'s `iter_item_tree` path.

    Yields:
        tuple: `(item, path, tag)`: the content item, its path, and the
        sequence that holds it (`0040,0612` inside Specimen Preparation).
    """
    sequence = owner.sequences.get(sequence_tag)
    if sequence is None:
        return
    inner = CONTENT_IN.get(sequence_tag)
    for index, item in enumerate(sequence.items):
        step = path + ((sequence_tag, index),)
        if inner is None:
            yield item, step, sequence_tag
            continue
        nested = item.sequences.get(inner)
        for position, held in enumerate(nested.items if nested is not None else ()):
            yield held, step + ((inner, position),), inner


def cell_options(instance, chosen) -> Tuple[frozenset, frozenset]:
    """Which chosen options' cells speak for the items `instance` holds in
    one of `CONTAINERS`, at any depth.

    Two answers, both codes its file cannot carry alone: an option whose
    cell lost to another's on an item (`CELL_PRECEDENCE`) cannot carry its
    own code, and an option whose cell decided an item (a `K` kept it, a
    `C` scrubbed it) is one Clean Structured Content's code rests on, so a
    file not carrying that option's code cannot carry `113104` either
    (review of X13b-2, S2).

    Args:
        instance (DicomItem): The instance as it will be exported.
        chosen (Sequence[str]): The options chosen beside Clean Structured
            Content (its rules' `with`).

    Returns:
        Tuple[frozenset, frozenset]: `(lost, decided)`, option names.
    """
    from .entities import iter_item_tree  # pylint: disable=import-outside-toplevel
    lost, decided = set(), set()
    for owner, path in iter_item_tree(instance):
        for tag in CONTAINERS:
            for item, _, _ in content_items(owner, tag, path):
                key = concept_key(item)
                row = row_for(key)
                if row is None:
                    continue
                action, losers = resolve(row, key[2], chosen)
                lost.update(losers)
                if action in (KEEP, SCRUB):
                    cell = "K" if action == KEEP else "C"
                    decided.update(option for option in chosen
                                   if row[1].get(option) == cell)
    return frozenset(lost), frozenset(decided)


#: `ROWS`: Table E.3.4-1's 214 rows, `(scheme, code value, value type):
#: (Basic cell, {offered option: its non-blank cell})`. `RETIRED`: for
#: each of its ten SCT Code Values, the Annex O SNOMED ID under each of
#: the three retired designators E.3.4 names, mapped to the SCT Code
#: Value. Both pasted from `render_rows()`.
ROWS = {
    ("DCM", "109054", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "109056", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "110119", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "110180", "UIDREF"): ("D", {}),
    ("DCM", "110190", "TEXT"): ("X", {}),
    ("DCM", "111018", "DATE"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "111019", "TIME"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "111021", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "111033", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("DCM", "111040", "COMPOSITE"): ("D", {}),
    ("DCM", "111054", "DATE"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "111058", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("DCM", "111060", "DATE"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "111061", "TIME"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "111469", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "111516", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "111526", "DATETIME"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "111527", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "111535", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "111536", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "111700", "TEXT"): ("X", {}),
    ("DCM", "111702", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "111703", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "111705", "TEXT"): ("D", {}),
    ("DCM", "111706", "TEXT"): ("X", {}),
    ("DCM", "111724", "TEXT"): ("X", {}),
    ("DCM", "112002", "UIDREF"): ("D", {}),
    ("DCM", "112040", "UIDREF"): ("D", {}),
    ("DCM", "112050", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "112227", "UIDREF"): ("X/D", {}),
    ("DCM", "112229", "IMAGE"): ("D", {}),
    ("DCM", "112347", "TEXT"): ("D", {}),
    ("DCM", "112351", "TEXT"): ("D", {}),
    ("DCM", "112352", "TEXT"): ("D", {}),
    ("DCM", "112353", "COMPOSITE"): ("X", {}),
    ("DCM", "112354", "IMAGE"): ("X", {}),
    ("DCM", "112356", "UIDREF"): ("D", {}),
    ("DCM", "112357", "UIDREF"): ("D", {}),
    ("DCM", "112359", "COMPOSITE"): ("X", {}),
    ("DCM", "112361", "COMPOSITE"): ("X", {}),
    ("DCM", "112363", "TEXT"): ("D", {}),
    ("DCM", "112364", "COMPOSITE"): ("X", {}),
    ("DCM", "112366", "COMPOSITE"): ("X", {}),
    ("DCM", "112371", "COMPOSITE"): ("D", {}),
    ("DCM", "112372", "COMPOSITE"): ("X", {}),
    ("DCM", "112373", "COMPOSITE"): ("X", {}),
    ("DCM", "113012", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "113503", "UIDREF"): ("D", {}),
    ("DCM", "113511", "TEXT"): ("X", {}),
    ("DCM", "113512", "TEXT"): ("X", {}),
    ("DCM", "113513", "TEXT"): ("X", {}),
    ("DCM", "113514", "TEXT"): ("X", {}),
    ("DCM", "113516", "TEXT"): ("X", {}),
    ("DCM", "113552", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "113605", "TEXT"): ("X", {}),
    ("DCM", "113701", "COMPOSITE"): ("X", {}),
    ("DCM", "113720", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "113723", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "113724", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("DCM", "113769", "UIDREF"): ("D", {}),
    ("DCM", "113795", "IMAGE"): ("D", {}),
    ("DCM", "113809", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "113810", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "113815", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("DCM", "113832", "TEXT"): ("D", {"retain_device_identity": "K"}),
    ("DCM", "113850", "PNAME"): ("D", {}),
    ("DCM", "113870", "PNAME"): ("D", {}),
    ("DCM", "113871", "TEXT"): ("X", {}),
    ("DCM", "113872", "TEXT"): ("X", {}),
    ("DCM", "113873", "TEXT"): ("X", {}),
    ("DCM", "113877", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "113880", "TEXT"): ("X/D", {"retain_device_identity": "K"}),
    ("DCM", "113907", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "113985", "UIDREF"): ("D", {}),
    ("DCM", "120999", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "121000", "CONTAINER"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "121002", "COMPOSITE"): ("D", {}),
    ("DCM", "121008", "PNAME"): ("D", {}),
    ("DCM", "121009", "TEXT"): ("X", {}),
    ("DCM", "121012", "UIDREF"): ("X/D", {"retain_device_identity": "K"}),
    ("DCM", "121013", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "121016", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "121017", "TEXT"): ("X", {}),
    ("DCM", "121018", "UIDREF"): ("X", {}),
    ("DCM", "121019", "UIDREF"): ("X", {}),
    ("DCM", "121020", "TEXT"): ("X", {}),
    ("DCM", "121021", "TEXT"): ("X", {}),
    ("DCM", "121022", "TEXT"): ("X", {}),
    ("DCM", "121028", "UIDREF"): ("X", {}),
    ("DCM", "121029", "PNAME"): ("D", {}),
    ("DCM", "121030", "TEXT"): ("X/D", {}),
    ("DCM", "121031", "DATE"): ("X", {}),
    ("DCM", "121032", "CODE"): ("X", {"retain_patient_characteristics": "K"}),
    ("DCM", "121033", "NUM"): ("X", {"retain_patient_characteristics": "K"}),
    ("DCM", "121036", "PNAME"): ("X", {}),
    ("DCM", "121039", "UIDREF"): ("X", {}),
    ("DCM", "121041", "TEXT"): ("X", {}),
    ("DCM", "121065", "TEXT"): ("X/D", {"clean_descriptors": "C"}),
    ("DCM", "121071", "TEXT"): ("X/D", {"clean_descriptors": "C"}),
    ("DCM", "121075", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121077", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121080", "IMAGE"): ("X", {}),
    ("DCM", "121080", "WAVEFORM"): ("X", {}),
    ("DCM", "121088", "PNAME"): ("X", {}),
    ("DCM", "121106", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121110", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121111", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121112", "IMAGE"): ("D", {}),
    ("DCM", "121112", "WAVEFORM"): ("X", {}),
    ("DCM", "121114", "PNAME"): ("D", {}),
    ("DCM", "121120", "COMPOSITE"): ("X", {}),
    ("DCM", "121121", "TEXT"): ("X", {}),
    ("DCM", "121122", "TEXT"): ("X", {"clean_descriptors": "C", "retain_device_identity": "K"}),
    ("DCM", "121124", "TEXT"): ("X/D", {}),
    ("DCM", "121125", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "121126", "UIDREF"): ("D", {}),
    ("DCM", "121138", "IMAGE"): ("D", {}),
    ("DCM", "121143", "WAVEFORM"): ("D", {}),
    ("DCM", "121145", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121152", "PNAME"): ("X", {}),
    ("DCM", "121154", "TEXT"): ("D", {}),
    ("DCM", "121173", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "121191", "IMAGE"): ("X/D", {}),
    ("DCM", "121193", "TEXT"): ("D", {"retain_device_identity": "K"}),
    ("DCM", "121196", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "121197", "TEXT"): ("X", {}),
    ("DCM", "121198", "UIDREF"): ("X", {"retain_device_identity": "K"}),
    ("DCM", "121200", "IMAGE"): ("X", {}),
    ("DCM", "121214", "IMAGE"): ("D", {}),
    ("DCM", "121232", "UIDREF"): ("D", {}),
    ("DCM", "121233", "IMAGE"): ("D", {}),
    ("DCM", "121342", "IMAGE"): ("X", {}),
    ("DCM", "121431", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "121432", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "121433", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "121434", "TEXT"): ("X", {}),
    ("DCM", "121435", "PNAME"): ("X", {}),
    ("DCM", "121435", "TEXT"): ("X", {}),
    ("DCM", "122073", "COMPOSITE"): ("X", {}),
    ("DCM", "122075", "COMPOSITE"): ("X", {}),
    ("DCM", "122081", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122082", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122083", "TEXT"): ("X/D", {"clean_descriptors": "C"}),
    ("DCM", "122105", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122128", "TEXT"): ("X", {}),
    ("DCM", "122146", "DATETIME"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "122163", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122165", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122173", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122177", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "122701", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "122712", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "123003", "DATETIME"): ("X/D", {"retain_long_full_dates": "K"}),
    ("DCM", "123004", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "125010", "TEXT"): ("X", {}),
    ("DCM", "125201", "IMAGE"): ("X", {}),
    ("DCM", "125203", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "126070", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "126071", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "126100", "COMPOSITE"): ("X", {}),
    ("DCM", "126201", "DATE"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "126202", "TIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "127857", "DATE"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "127858", "TIME"): ("D", {"retain_long_full_dates": "K"}),
    ("DCM", "128230", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "128403", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("DCM", "128414", "COMPOSITE"): ("D", {}),
    ("DCM", "128414", "IMAGE"): ("D", {}),
    ("DCM", "128416", "COMPOSITE"): ("D", {}),
    ("DCM", "128425", "COMPOSITE"): ("X", {}),
    ("DCM", "128425", "IMAGE"): ("X", {}),
    ("DCM", "128425", "UIDREF"): ("X", {}),
    ("DCM", "128426", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "128429", "UIDREF"): ("D", {}),
    ("DCM", "128436", "COMPOSITE"): ("D", {}),
    ("DCM", "128444", "COMPOSITE"): ("D", {}),
    ("DCM", "128447", "COMPOSITE"): ("X", {}),
    ("DCM", "128470", "COMPOSITE"): ("X", {}),
    ("DCM", "128470", "IMAGE"): ("X", {}),
    ("DCM", "128470", "UIDREF"): ("X", {}),
    ("DCM", "128774", "TEXT"): ("X", {}),
    ("DCM", "128775", "TEXT"): ("X", {}),
    ("DCM", "130507", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("DCM", "130527", "TEXT"): ("D", {}),
    ("DCM", "130884", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "130885", "UIDREF"): ("X", {}),
    ("DCM", "131561", "DATE"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "131562", "TIME"): ("X", {"retain_long_full_dates": "K"}),
    ("DCM", "131563", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("LN", "11329-0", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("LN", "11778-8", "DATE"): ("X", {"retain_long_full_dates": "K"}),
    ("LN", "11951-1", "TEXT"): ("D", {}),
    ("LN", "11955-2", "DATE"): ("X", {"retain_long_full_dates": "K"}),
    ("LN", "18118-0", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("LN", "18785-6", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("LN", "74711-3", "TEXT"): ("X", {"retain_device_identity": "K"}),
    ("NCDR [2.0b]", "15", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("NCDR [2.0b]", "52", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("NCDR [2.0b]", "53", "TEXT"): ("X", {}),
    ("NCDR [2.0b]", "76", "PNAME"): ("D", {}),
    ("NCIt", "C54627", "NUM"): ("X", {}),
    ("NCIt", "C67447", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("SCT", "116224001", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("SCT", "160476009", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("SCT", "271921002", "TEXT"): ("X/D", {"clean_descriptors": "C"}),
    ("SCT", "363698007", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("SCT", "371524004", "COMPOSITE"): ("X", {}),
    ("SCT", "371524004", "TEXT"): ("X", {"clean_descriptors": "C"}),
    ("SCT", "397898000", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("SCT", "398164008", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("SCT", "398201009", "DATETIME"): ("D", {"retain_long_full_dates": "K"}),
    ("SCT", "398325003", "DATETIME"): ("X", {"retain_long_full_dates": "K"}),
    ("SCT", "440252007", "TEXT"): ("D", {"clean_descriptors": "C"}),
    ("UMLS", "C2348792", "TEXT"): ("X/D", {"clean_descriptors": "C"}),
}

RETIRED = {
    ("99SDM", "DD-60002"): "116224001",
    ("99SDM", "DF-0068E"): "398325003",
    ("99SDM", "DF-0070B"): "398164008",
    ("99SDM", "F-00033"): "271921002",
    ("99SDM", "F-02455"): "160476009",
    ("99SDM", "G-C0E3"): "363698007",
    ("99SDM", "G-D320"): "397898000",
    ("99SDM", "G-D321"): "398201009",
    ("99SDM", "PA-30029"): "440252007",
    ("99SDM", "R-42B89"): "371524004",
    ("SNM3", "DD-60002"): "116224001",
    ("SNM3", "DF-0068E"): "398325003",
    ("SNM3", "DF-0070B"): "398164008",
    ("SNM3", "F-00033"): "271921002",
    ("SNM3", "F-02455"): "160476009",
    ("SNM3", "G-C0E3"): "363698007",
    ("SNM3", "G-D320"): "397898000",
    ("SNM3", "G-D321"): "398201009",
    ("SNM3", "PA-30029"): "440252007",
    ("SNM3", "R-42B89"): "371524004",
    ("SRT", "DD-60002"): "116224001",
    ("SRT", "DF-0068E"): "398325003",
    ("SRT", "DF-0070B"): "398164008",
    ("SRT", "F-00033"): "271921002",
    ("SRT", "F-02455"): "160476009",
    ("SRT", "G-C0E3"): "363698007",
    ("SRT", "G-D320"): "397898000",
    ("SRT", "G-D321"): "398201009",
    ("SRT", "PA-30029"): "440252007",
    ("SRT", "R-42B89"): "371524004",
}
