"""A Decimal String or Integer String value the writer will not write is
refused where it comes in, and costs only its element where it is set
(#1217 (b) and (c), #920).

Measured at `main` 52f74724 on 3.12.14 and 3.14.7t (the X13 brief,
premises 1217-1 to 1217-7 and 920-1, and this file's own probe):

- pydicom's `validate_value` takes fullwidth (U+FF11...) and Arabic-Indic
  (U+0660...) digits as DS and IS, so `load_config` and `set_phi_tag`
  loaded `REPLACE '１.５'` on a DS tag, and the export failed every file
  holding the tag (`pydicom's writer refused 0018,0050`). The same value
  set through `set_attr` failed the file the same way.
- An IS text out of range (`'2147483648'`) loaded and was written as is
  (#920); the number 2147483648 was refused at export.
- A non-ASCII DS or IS text at or below U+00FF (`'1.5²'`, `'½'`, `'1²'`)
  set through `set_attr` was already lost with a STANDARD `DATA_LOSS`
  row, but in Python's words, which quote the value ("could not convert
  string to float: '1.5²'"). The fit gates now refuse it first, in this
  library's words, naming the VR and never the value.

Owner ruling of 2026-11-30: (b) the exporter loses such an element under
a STANDARD `DATA_LOSS` row and writes the file; (c) both configuration
doors and both fit gates refuse the text. The configuration's refusal
never quotes the value: a configuration value may be an identifier.
"""
import pytest
import yaml
from pydicom.valuerep import DSfloat, IS

from isocenter import config_manager, io_handlers
from isocenter.config_manager import ConfigLoader, validate_phi_policy
from isocenter.configuration import IsocenterConfiguration
from isocenter.io_handlers import _ds_text_that_fits, _is_value_that_fits
from isocenter.session import DicomSession
from test_the_exporter_writes_the_python_value import (
    DS_TAG, IS_TAG, _PASS, _element, _run, _through_set_attr)

#: Slice Thickness (DS, VM 1) and Instance Number (IS, VM 1).
SLICE, NUMBER = "0018,0050", "0020,0013"
FULLWIDTH_DS = "１.５"        # '１.５'
ARABIC_DS = "١.٥"           # '١.٥'
ARABIC_IS = "١٢"            # '١٢'


@pytest.fixture(autouse=True)
def _two_workers(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")


def _yaml(tmp_path, tags, name="cfg.yaml", profile="none"):
    path = tmp_path / name
    path.write_text(yaml.safe_dump({"privacy_profile": profile,
                                    "phi_tags": tags}), encoding="utf-8")
    return str(path)


def _refused_at_load(tmp_path, tag, value):
    with pytest.raises(ValueError) as caught:
        ConfigLoader.load_unified_config(
            _yaml(tmp_path, {tag: {"action": "REPLACE", "value": value}}))
    return str(caught.value)


def _says_nothing_of(message, value):
    for character in value:
        if not character.isascii() or character.isdigit():
            assert character not in message, message


# -- (c): the configuration doors ---------------------------------------------

@pytest.mark.parametrize("value", [FULLWIDTH_DS, ARABIC_DS])
def test_a_non_ascii_ds_value_is_refused_at_load(tmp_path, value):
    """Red before: the load was accepted (1217-2)."""
    message = _refused_at_load(tmp_path, SLICE, value)
    assert f"phi_tags['{SLICE}']" in message, message
    assert "DS" in message and "ASCII" in message, message
    _says_nothing_of(message, value)


def test_a_non_ascii_is_value_is_refused_by_set_phi_tag():
    """Red before: accepted."""
    configuration = IsocenterConfiguration()
    with pytest.raises(ValueError) as caught:
        configuration.set_phi_tag(NUMBER, "REPLACE", value=ARABIC_IS)
    message = str(caught.value)
    assert f"phi_tags['{NUMBER}']" in message and "IS" in message, message
    _says_nothing_of(message, ARABIC_IS)
    assert NUMBER not in configuration.phi_tags or (
        configuration.phi_tags[NUMBER].get("value") != ARABIC_IS)


@pytest.mark.parametrize("value", ["2147483648", "-2147483649", "+2147483648"])
def test_an_is_text_outside_the_range_is_refused(tmp_path, value):
    """#920, riding 2.1. Red before: accepted and written as is (920-1)."""
    message = _refused_at_load(tmp_path, NUMBER, value)
    assert "outside IS's range, -2147483648 to 2147483647" in message, message


@pytest.mark.parametrize("value", ["2147483647", "-2147483648", " 12", "+7"])
def test_an_is_text_inside_the_range_loads(tmp_path, value):
    """The bounds themselves load. Kills `<` for `<=` at either end."""
    parts = ConfigLoader.load_unified_config(
        _yaml(tmp_path, {NUMBER: {"action": "REPLACE", "value": value}}))
    assert parts[0][NUMBER]["value"] == value


def test_a_ds_text_longer_than_sixteen_bytes_is_refused(tmp_path):
    """A pin: pydicom's `validate_value` already refused it before
    #1217, quoting the value; now the length is this library's refusal,
    which does not quote it."""
    value = "1.23456789012345678"
    message = _refused_at_load(tmp_path, SLICE, value)
    assert "longer than 16 bytes" in message, message
    assert value not in message, message


def test_an_is_text_longer_than_twelve_bytes_is_refused(tmp_path):
    value = "+00000000012"   # 12 bytes: loads
    ConfigLoader.load_unified_config(
        _yaml(tmp_path, {NUMBER: {"action": "REPLACE", "value": value}}))
    message = _refused_at_load(tmp_path, NUMBER, "+000000000012")
    assert "longer than 12 bytes" in message, message


@pytest.mark.parametrize("value", ["+1.5", " 1.5 ", "1e3", "-.5", "1.5\\2.5"])
def test_an_ascii_ds_value_still_loads(tmp_path, value):
    """A pin: legal DS text is untouched. `1.5\\2.5` on Pixel Spacing
    (VM 2), judged one value at a time."""
    tag = "0028,0030" if "\\" in value else SLICE
    parts = ConfigLoader.load_unified_config(
        _yaml(tmp_path, {tag: {"action": "REPLACE", "value": value}}))
    assert parts[0][tag]["value"] == value


def test_a_multi_valued_ds_is_judged_one_value_at_a_time(tmp_path):
    """Pixel Spacing (VM 2): one fullwidth member refuses the rule."""
    message = _refused_at_load(tmp_path, "0028,0030", "1.5\\" + FULLWIDTH_DS)
    assert "ASCII" in message, message


def test_a_private_tag_value_is_not_judged(tmp_path):
    """A pin: a private tag has no dictionary VR, so it is not judged."""
    parts = ConfigLoader.load_unified_config(
        _yaml(tmp_path, {"0009,1001": {"action": "REPLACE",
                                       "value": FULLWIDTH_DS}}))
    assert parts[0]["0009,1001"]["value"] == FULLWIDTH_DS


def _through(door, tmp_path, tag, value):
    rule = {"action": "REPLACE", "value": value}
    if door == "load_config":
        with DicomSession(str(tmp_path / "s.db")) as session:
            session.load_config(_yaml(tmp_path, {tag: rule}))
    elif door == "set_phi_tag":
        IsocenterConfiguration().set_phi_tag(tag, "REPLACE", value=value)
    elif door == "saved_and_reloaded":
        # A file a hand-assigned policy wrote: `save()` writes what memory
        # holds, and the reload refuses it.
        configuration = IsocenterConfiguration()
        configuration.phi_tags[tag] = rule
        configuration.config_path = str(tmp_path / "saved.yaml")
        configuration.save()
        ConfigLoader.load_unified_config(str(tmp_path / "saved.yaml"))
    elif door == "external_profile":
        profile = tmp_path / "profile.yaml"
        profile.write_text(yaml.safe_dump({"phi_tags": {tag: rule}}),
                           encoding="utf-8")
        path = tmp_path / "cfg.yaml"
        path.write_text(f"privacy_profile: {profile}\n", encoding="utf-8")
        ConfigLoader.load_unified_config(str(path))
    elif door == "validate_phi_policy":
        validate_phi_policy({tag: rule}, "here")


DOORS = ("load_config", "set_phi_tag", "saved_and_reloaded",
         "external_profile", "validate_phi_policy")


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("tag, value", [(SLICE, FULLWIDTH_DS),
                                        (NUMBER, "2147483648")],
                         ids=["non-ascii-ds", "is-out-of-range"])
def test_every_door_shares_the_rule(tmp_path, door, tag, value):
    """Red before: every door accepted both. The reason after the source
    prefix is one sentence at every door."""
    with pytest.raises(ValueError) as caught:
        _through(door, tmp_path, tag, value)
    message = str(caught.value)
    reason = config_manager._refused_phi_rule(
        tag, {"action": "REPLACE", "value": value})
    assert reason is not None and message.endswith(reason), message


def test_the_refusal_is_the_one_the_changelog_quotes():
    with pytest.raises(ValueError) as caught:
        validate_phi_policy({SLICE: {"action": "REPLACE",
                                     "value": FULLWIDTH_DS}}, "cfg.yaml")
    assert str(caught.value) == (
        "cfg.yaml: phi_tags['0018,0050'] is REPLACE, and 0018,0050 is DS, "
        "whose text is ASCII only: the value holds a character outside "
        "ASCII, which the file cannot write; give the number in ASCII "
        "digits")
    with pytest.raises(ValueError) as caught:
        validate_phi_policy({NUMBER: {"action": "REPLACE",
                                      "value": "2147483648"}}, "cfg.yaml")
    assert str(caught.value) == (
        "cfg.yaml: phi_tags['0020,0013'] is REPLACE, and 0020,0013 is IS, "
        "whose value is outside IS's range, -2147483648 to 2147483647; give "
        "an integer in that range")


# -- (b): the encode gate ------------------------------------------------------

def _loss_row(tag, vr):
    return ("DATA_LOSS", "STANDARD",
            f"Tag {tag} not exported (data loss): ValueError: a str holding "
            f"a character above U+00FF is not text {vr} can hold")


def test_the_encode_gate_names_ds_and_is():
    """Red before: neither was in the table (owner's call, made)."""
    assert {"DS", "IS"} <= io_handlers._ENCODED_AS_LATIN_1_VRS


@pytest.mark.parametrize("tag, vr, value", [
    (DS_TAG, "DS", FULLWIDTH_DS), (IS_TAG, "IS", ARABIC_IS)],
    ids=["ds-fullwidth", "is-arabic-indic"])
def test_a_non_ascii_number_set_on_an_instance_loses_its_element_and_writes_the_file(
        tmp_path, tag, vr, value):
    """Red before: `ExportError`, "pydicom's writer refused <tag>; the file
    is not written" (1217-3)."""
    result = _run(tmp_path / "out", _through_set_attr(tag, value))
    assert result["written"] == 1, result
    assert _element(result, tag) is None
    assert result["rows"] == [_loss_row(tag, vr)]
    assert result["grade"] == _PASS
    _says_nothing_of(result["rows"][0][2], value)


# -- (c): the fit gates --------------------------------------------------------

def _gate_refuses(gate, value, vr_words):
    with pytest.raises(ValueError) as caught:
        gate(value)
    message = str(caught.value)
    assert message == (f"a str holding a character outside ASCII is not "
                       f"{vr_words} text"), message
    _says_nothing_of(message, value)


@pytest.mark.parametrize("value", ["1.5²", "1\\½", "1.5 ",
                                   ["1.5", "½"]],
                         ids=["superscript", "a-part", "nbsp", "a-member"])
def test_the_ds_fit_gate_refuses_non_ascii_text(value):
    """Red before: returned unchanged (1217-7), and the element was then
    lost in Python's words, quoting the value ("could not convert string
    to float: '1.5²'"); NBSP was written as `1.5`."""
    _gate_refuses(_ds_text_that_fits, value, "Decimal String")


@pytest.mark.parametrize("value", ["1²", ["7", "¹"]],
                         ids=["superscript", "a-member"])
def test_the_is_fit_gate_refuses_non_ascii_text(value):
    """Red before: returned unchanged."""
    _gate_refuses(_is_value_that_fits, value, "Integer String")


@pytest.mark.parametrize("tag, vr, value", [
    (DS_TAG, "Decimal String", "1.5²"),
    (IS_TAG, "Integer String", "1²")], ids=["ds", "is"])
def test_a_latin_1_number_costs_its_element_in_this_librarys_words(
        tmp_path, tag, vr, value):
    """The fit gate's refusal is the element's row, with no value."""
    result = _run(tmp_path / "out", _through_set_attr(tag, value))
    assert result["written"] == 1, result
    assert _element(result, tag) is None
    assert result["rows"] == [
        ("DATA_LOSS", "STANDARD",
         f"Tag {tag} not exported (data loss): ValueError: a str holding a "
         f"character outside ASCII is not {vr} text")]


def test_a_source_ds_with_its_original_string_is_not_refused():
    """A pin (#723): a source value carries its own text."""
    source = DSfloat("1.5", auto_format=False)
    assert _ds_text_that_fits(source) == (source, [])
    number = IS("12")
    assert _is_value_that_fits(number) == (number, [])


@pytest.mark.parametrize("value", ["1.5", "+1.5", "1e3", " 2 ", "1\\2"])
def test_an_ascii_text_under_ds_is_untouched_by_the_fit_gate(value):
    """A pin: ASCII text, a number or not, keeps today's path."""
    assert _ds_text_that_fits(value) == (value, [])
    assert _is_value_that_fits(value) == (value, [])
