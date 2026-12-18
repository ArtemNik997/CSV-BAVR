from types import SimpleNamespace

import pytest

import address_entry
from address_entry import (
    AUTOFILL_TICK_MS,
    AUTOFILL_WAIT_MS,
    HOUSE_NO_CANDIDATES,
    find_suggestion,
    letter_pause_ms,
    normalize,
    type_and_pick,
    wait_city_autofilled,
)

CUR = {"x": 0.0, "y": 0.0}
ADDRESS = {
    "postcode": "10115",
    "city": "Berlin",
    "street": "Bahnhofstr.",
    "house_no": "101",
}


# --- tiny stand-ins for Playwright objects (no browser needed) -----------------------
class FakeItem:
    def __init__(self, val, text=None, visible=True):
        self.val = val
        self.text = val if text is None else text
        self.visible = visible

    def get_attribute(self, name):
        return self.val if name == "val" else None

    def inner_text(self):
        return self.text

    def is_visible(self):
        return self.visible


class FakeList:
    def __init__(self, nodes):
        self.nodes = nodes

    def count(self):
        return len(self.nodes)

    def nth(self, i):
        return self.nodes[i]


class FakeContainer:
    """One .q-autocomplete-container: `val` is what was typed, `items` the suggestions."""

    def __init__(self, val, items, visible=True):
        self.val = val
        self.items = items
        self.visible = visible

    def is_visible(self):
        return self.visible

    def get_attribute(self, name):
        return self.val if name == "val" else None

    def locator(self, selector):
        return FakeList(self.items)


class FakePage:
    def __init__(self, by_selector=None):
        self.by_selector = by_selector or {}
        self.waits = []

    def locator(self, selector):
        return FakeList(self.by_selector.get(selector, []))

    def wait_for_timeout(self, ms):
        self.waits.append(ms)


def page_with_list(typed, *items, visible=True):
    container = FakeContainer(typed, list(items), visible)
    return FakePage({address_entry.SUGGESTION_CONTAINER: [container]})


# --- normalize -----------------------------------------------------------------------
def test_normalize_ignores_case_spaces_dots_and_hyphens():
    assert normalize("Berlin") == "berlin"
    assert normalize("  Bad Berleburg ") == "badberleburg"
    assert normalize("Erica-Sinauer-Str.") == normalize("Erica-Sinauer-Straße")


def test_normalize_treats_street_spellings_as_equal():
    spellings = ["Bahnhofstraße", "Bahnhofstrasse", "Bahnhofstr.", "bahnhofstr"]
    assert {normalize(s) for s in spellings} == {"bahnhofstr"}


def test_normalize_does_not_touch_strasse_inside_a_word():
    assert normalize("Straßenbahnweg") == "strassenbahnweg"


def test_normalize_keeps_different_names_apart():
    assert normalize("Unter den Linden") != normalize("Unter den Eichen")


def test_normalize_handles_empty_values():
    assert normalize("") == ""
    assert normalize(None) == ""


# --- pause between letters -----------------------------------------------------------
def test_letter_pause_is_between_500_and_700_ms():
    values = [letter_pause_ms() for _ in range(300)]
    assert all(isinstance(v, int) for v in values)
    assert all(500 <= v <= 700 for v in values)


# --- suggestion detector -------------------------------------------------------------
def test_find_suggestion_returns_the_item_with_the_exact_val():
    wanted = FakeItem("Berlin", text="<b>Berl</b>in")
    page = page_with_list("Berl", wanted, FakeItem("Berlingen", text="54570 Berlingen"))
    assert find_suggestion(page, "Berlin", "Berl") is wanted


def test_find_suggestion_matches_val_not_the_visible_text():
    # the visible text has the postcode in front; only `val` is the clean name
    wanted = FakeItem("Berlingen", text="54570 Berlingen")
    page = page_with_list("Berl", FakeItem("Berlin"), wanted)
    assert find_suggestion(page, "Berlingen", "Berl") is wanted


def test_find_suggestion_ignores_a_list_built_for_other_input():
    page = page_with_list("Unt", FakeItem("Berlin"))
    assert find_suggestion(page, "Berlin", "Berl") is None


def test_find_suggestion_ignores_a_hidden_list():
    page = page_with_list("Berl", FakeItem("Berlin"), visible=False)
    assert find_suggestion(page, "Berlin", "Berl") is None


def test_find_suggestion_without_typed_does_not_check_the_list_input():
    item = FakeItem("Berlin")
    page = page_with_list("anything", item)
    assert find_suggestion(page, "Berlin") is item


def test_find_suggestion_matches_abbreviated_street_names():
    item = FakeItem("Bahnhofstr.")
    page = page_with_list("Bahnhofstr", item)
    assert find_suggestion(page, "Bahnhofstraße", "Bahnhofstr") is item


def test_find_suggestion_returns_none_when_the_target_is_not_listed():
    page = page_with_list("Unt", FakeItem("Am Unterholz"), FakeItem("Unter der Rose"))
    assert find_suggestion(page, "Unter den Linden", "Unt") is None


def test_find_suggestion_uses_generic_option_selectors_as_fallback():
    selector = address_entry.SUGGESTION_FALLBACK_SELECTORS[0]
    item = FakeItem("x", text=" Berlin ")
    page = FakePage({selector: [FakeItem("x", text="Hamburg"), item]})
    assert find_suggestion(page, "Berlin", "Berl") is item


def test_find_suggestion_fallback_skips_hidden_options():
    selector = address_entry.SUGGESTION_FALLBACK_SELECTORS[0]
    page = FakePage({selector: [FakeItem("x", text="Berlin", visible=False)]})
    assert find_suggestion(page, "Berlin", "Berl") is None


# --- autofill polling ----------------------------------------------------------------
class SequenceField:
    """input_value() returns the given values one by one, then keeps the last one."""

    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    def input_value(self):
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        return value


def test_wait_city_autofilled_true_as_soon_as_the_value_appears():
    page = FakePage()
    assert wait_city_autofilled(page, SequenceField(["", "", "Berlin"])) is True
    assert page.waits == [AUTOFILL_TICK_MS, AUTOFILL_TICK_MS]


def test_wait_city_autofilled_false_after_the_whole_wait_time():
    page = FakePage()
    assert wait_city_autofilled(page, SequenceField([""])) is False
    assert sum(page.waits) >= AUTOFILL_WAIT_MS


def test_wait_city_autofilled_does_not_count_blank_as_filled():
    assert wait_city_autofilled(FakePage(), SequenceField(["   "])) is False


# --- letter-by-letter typing and the mouse click -------------------------------------
class TypingField:
    def __init__(self):
        self.typed = []

    def press_sequentially(self, text):
        self.typed.append(text)


@pytest.fixture
def clicks(monkeypatch):
    clicked = []
    monkeypatch.setattr(
        address_entry,
        "move_and_click",
        lambda page, cur, locator: clicked.append(locator),
    )
    return clicked


def test_type_and_pick_stops_at_the_first_match_and_clicks_it(monkeypatch, clicks):
    item = object()
    monkeypatch.setattr(
        address_entry,
        "find_suggestion",
        lambda page, target, typed=None: item if typed == "Ber" else None,
    )
    page, field = FakePage(), TypingField()

    assert type_and_pick(page, CUR, field, "Berlin") is True

    assert field.typed == ["B", "e", "r"]  # one letter at a time, stopped at "Ber"
    assert clicks == [field, item]  # the field is clicked first, then the suggestion
    assert len(page.waits) == 3 and all(500 <= w <= 700 for w in page.waits)


def test_type_and_pick_pauses_after_every_letter_when_nothing_is_offered(
    monkeypatch, clicks
):
    monkeypatch.setattr(address_entry, "find_suggestion", lambda *a, **k: None)
    page, field = FakePage(), TypingField()

    assert type_and_pick(page, CUR, field, "Bonn") is False

    assert field.typed == list("Bonn")
    assert len(page.waits) == 4
    assert clicks == [field]  # nothing but the field was clicked


def test_type_and_pick_checks_the_list_for_the_text_typed_so_far(monkeypatch, clicks):
    seen = []
    monkeypatch.setattr(
        address_entry,
        "find_suggestion",
        lambda page, target, typed=None: seen.append((target, typed)),
    )
    type_and_pick(FakePage(), CUR, TypingField(), "Ulm")
    assert seen == [("Ulm", "U"), ("Ulm", "Ul"), ("Ulm", "Ulm")]


# --- the whole scenario, with every browser action replaced --------------------------
class ScenarioField:
    def __init__(self, value=""):
        self.value = value

    def input_value(self):
        return self.value


class MissingField:
    """Stands in for a locator that matches nothing."""

    def count(self):
        return 0

    def is_visible(self):
        return False


@pytest.fixture
def scenario(monkeypatch):
    """Patch the scenario's building blocks; returns a log of what it did."""
    log = SimpleNamespace(typed=[], picked=[], keys=[], clicked=[], waits=[])
    fields = {
        address_entry.POSTCODE_SELECTOR: ScenarioField(),
        address_entry.CITY_SELECTOR: ScenarioField(),
        address_entry.STREET_SELECTOR: ScenarioField("Bahnhofstr."),
    }
    log.fields = fields
    log.country_ok = True
    log.autofilled = False
    log.picks = {"Berlin": True, "Bahnhofstr.": True}

    monkeypatch.setattr(address_entry, "HOUSE_NO_SELECTOR", None)
    monkeypatch.setattr(address_entry, "set_country", lambda page, cur: log.country_ok)
    monkeypatch.setattr(
        address_entry,
        "_field",
        lambda page, selector: fields.get(selector, MissingField()),
    )
    monkeypatch.setattr(
        address_entry, "move_and_click", lambda page, cur, loc: log.clicked.append(loc)
    )
    monkeypatch.setattr(
        address_entry.qscript, "_type_human", lambda page, text: log.typed.append(text)
    )
    monkeypatch.setattr(
        address_entry, "wait_city_autofilled", lambda page, field: log.autofilled
    )

    def fake_pick(page, cur, field, text):
        log.picked.append(text)
        return log.picks[text]

    monkeypatch.setattr(address_entry, "type_and_pick", fake_pick)
    log.page = SimpleNamespace(
        keyboard=SimpleNamespace(press=lambda key: log.keys.append(key)),
        wait_for_timeout=lambda ms: log.waits.append(ms),
    )
    return log


def test_scenario_stops_when_the_country_cannot_be_set(scenario):
    scenario.country_ok = False
    out = address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert out["country_set"] is False
    assert "Deutschland" in out["error"]
    assert scenario.typed == [] and scenario.picked == []  # nothing else was done


def test_scenario_skips_the_city_when_it_was_autofilled(scenario):
    scenario.autofilled = True
    out = address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert out["city_autofilled"] is True
    assert out["city_suggested"] is None
    assert scenario.picked == ["Bahnhofstr."]  # only the street was typed by letters


def test_scenario_types_the_city_when_it_was_not_autofilled(scenario):
    out = address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert out["city_autofilled"] is False
    assert out["city_suggested"] is True
    assert scenario.picked == ["Berlin", "Bahnhofstr."]  # city first, then street


def test_scenario_enters_the_postcode_first_and_the_house_number_last(scenario):
    address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert scenario.typed[0] == "10115"
    assert scenario.typed[-1].strip() == "101"


def test_scenario_adds_one_blank_before_the_house_number(scenario):
    scenario.fields[address_entry.STREET_SELECTOR].value = "Bahnhofstr."
    address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert scenario.typed[-1] == " 101"
    assert scenario.keys == ["End"]  # the chosen street is kept, text is appended


def test_scenario_does_not_double_the_blank_the_extension_already_added(scenario):
    scenario.fields[address_entry.STREET_SELECTOR].value = "Bahnhofstr. "
    address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert scenario.typed[-1] == "101"


def test_scenario_reports_the_final_street_value(scenario):
    out = address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert out["street_value"] == "Bahnhofstr."
    assert out["error"] is None
    assert out["country"] == "Deutschland" and out["country_set"] is True


def test_scenario_records_a_warning_when_nothing_is_offered(scenario):
    scenario.picks = {"Berlin": False, "Bahnhofstr.": False}
    out = address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert out["city_suggested"] is False and out["street_suggested"] is False
    assert len(out["warnings"]) == 2
    assert out["error"] is None  # the recording is not interrupted


def test_scenario_uses_a_separate_house_number_field_when_configured(
    scenario, monkeypatch
):
    field = ScenarioField()
    monkeypatch.setattr(address_entry, "HOUSE_NO_SELECTOR", "input[name='house']")
    scenario.fields["input[name='house']"] = field
    address_entry.run_address_scenario(scenario.page, CUR, ADDRESS)
    assert scenario.typed[-1] == "101"  # no leading blank, no "End" key
    assert scenario.keys == []
    assert field in scenario.clicked
