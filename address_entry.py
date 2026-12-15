"""Address entry helpers for the QWFV extension (suggestion list + typing)."""

from __future__ import annotations

import random
import re
import qscript

SUGGESTION_CONTAINER = ".q-autocomplete-container"
SUGGESTION_ITEM = ".q-autocomplete-suggestion"

SUGGESTION_FALLBACK_SELECTORS = (
    '[role="option"]',
    '[role="listbox"] li',
    ".autocomplete-suggestion",
)

COUNTRY_SELECTOR = 'select[name="country_id"]'
POSTCODE_SELECTOR = 'input[name="postcode"]'
CITY_SELECTOR = 'input[name="city"]'
STREET_SELECTOR = 'input[name="street[0]"]'
HOUSE_NO_SELECTOR = None  # set if the form has a separate house-number field

HOUSE_NO_CANDIDATES = (
    'input[name="street[1]"]',
    'input[name="house_no"]',
    'input[name="houseNo"]',
)


COUNTRY_LABEL = "Deutschland"
AUTOFILL_WAIT_MS = 3000
AUTOFILL_TICK_MS = 200
POSTCODE_LIST_HOLD_MS = 1000

LETTER_PAUSE = (0.5, 0.7)  # seconds after every typed letter (required by the task)


def _house_no_field(page):
    if HOUSE_NO_SELECTOR:
        return _field(page, HOUSE_NO_SELECTOR)
    for sel in HOUSE_NO_CANDIDATES:
        loc = _field(page, sel)
        if loc.count():
            return loc
    return None


def letter_pause_ms() -> int:
    return int(random.uniform(*LETTER_PAUSE) * 1000)


def normalize(text: str) -> str:
    """Compare names loosely: case, spaces, dots, 'straße' / 'strasse' / 'str.'."""
    t = (text or "").strip().casefold().replace("ß", "ss")
    t = re.sub(r"strasse\b", "str", t)
    t = t.replace("str.", "str")
    return re.sub(r"[\s.\-]+", "", t)


def find_suggestion(page, target: str, typed: str | None = None):
    """Return the visible suggestion whose val equals target, else None.

    If typed is given, only the list built for exactly that input is used,
    so a stale list from the previous field is ignored.
    """
    wanted = normalize(target)
    containers = page.locator(SUGGESTION_CONTAINER)
    for c in range(containers.count()):
        container = containers.nth(c)
        if not container.is_visible():
            continue
        if typed is not None and normalize(
            container.get_attribute("val") or ""
        ) != normalize(typed):
            continue
        items = container.locator(SUGGESTION_ITEM)
        for i in range(items.count()):
            item = items.nth(i)
            if normalize(item.get_attribute("val") or item.inner_text()) == wanted:
                return item
        # в конце find_suggestion, вместо голого return None:
    for selector in SUGGESTION_FALLBACK_SELECTORS:
        options = page.locator(selector)
        for i in range(options.count()):
            option = options.nth(i)
            if not option.is_visible():
                continue
            if normalize(option.inner_text()) == wanted:  # текст, а не val
                return option
    return None


def type_and_pick(page, cur, field, text: str) -> bool:
    """Type `text` letter by letter; click the suggestion with the real mouse once it appears."""
    move_and_click(page, cur, field)
    typed = ""
    for ch in text:
        field.press_sequentially(ch)
        typed += ch
        page.wait_for_timeout(letter_pause_ms())  # 500-700 ms, then check the list
        item = find_suggestion(page, text, typed)
        if item is not None:
            move_and_click(page, cur, item)
            return True
    return False


def _field(page, selector: str):
    """The first VISIBLE element for the selector (the form may have hidden copies)."""
    return page.locator(selector).filter(visible=True).first


def _selected_label(select) -> str:
    return select.evaluate("el => el.options[el.selectedIndex]?.text || ''").strip()


def set_country(page, cur, label: str = COUNTRY_LABEL) -> bool:
    """Make sure the country select shows `label`; return True if it does."""
    select = _field(page, COUNTRY_SELECTOR)
    move_to(page, cur, select)  # show the pointer; the native dropdown is not recorded
    if _selected_label(select).casefold() != label.casefold():
        select.select_option(label=label)
        page.wait_for_timeout(1000)  # the form re-renders after a country change
    return _selected_label(select).casefold() == label.casefold()


def wait_city_autofilled(page, city_field) -> bool:
    """The extension fills the city asynchronously: poll for a few hundred ms ticks."""
    waited = 0
    while waited <= AUTOFILL_WAIT_MS:
        if city_field.input_value().strip():
            return True
        page.wait_for_timeout(AUTOFILL_TICK_MS)
        waited += AUTOFILL_TICK_MS
    return False


def run_address_scenario(page, cur, address: dict) -> dict:
    """Enter the address the way the task describes. Never submits the order.

    address: postcode, city, street, house_no (non-empty strings).
    """
    out = {
        "country": COUNTRY_LABEL,
        "country_set": False,
        "city_autofilled": False,
        "city_suggested": None,  # None = not needed (autofilled)
        "street_suggested": False,
        "street_value": "",
        "error": None,
        "warnings": [],
    }

    # 1. Country = Deutschland
    out["country_set"] = set_country(page, cur)
    if not out["country_set"]:
        out["error"] = "country was not set to Deutschland"
        return out

    # 2. Postcode: click, then type
    postcode = _field(page, POSTCODE_SELECTOR)
    move_and_click(page, cur, postcode)
    qscript._type_human(page, address["postcode"])

    # 3. Was the city autofilled?
    city = _field(page, CITY_SELECTOR)
    out["city_autofilled"] = wait_city_autofilled(page, city)
    # Hold a moment so the async postcode suggestion list renders on video
    # before the next mouse click blurs the field and hides the list.
    page.wait_for_timeout(POSTCODE_LIST_HOLD_MS)

    # 4. City by letters, only if it was not autofilled
    if not out["city_autofilled"]:
        out["city_suggested"] = type_and_pick(page, cur, city, address["city"])
        if not out["city_suggested"]:
            out["warnings"].append("city was not offered in the suggestion list")

    # 5. Street by letters, pick from the list with the mouse
    street = _field(page, STREET_SELECTOR)
    out["street_suggested"] = type_and_pick(page, cur, street, address["street"])
    if not out["street_suggested"]:
        out["warnings"].append("street was not offered in the suggestion list")

    # 6. House number after the street, separated by a blank
    house_field = _house_no_field(page)
    if house_field is not None:
        move_and_click(page, cur, house_field)
        qscript._type_human(page, address["house_no"])
        out["house_no_value"] = house_field.input_value().strip()
        out["house_no_separate"] = True
    else:
        move_and_click(page, cur, street)
        page.keyboard.press("End")
        separator = "" if street.input_value().endswith(" ") else " "
        qscript._type_human(page, separator + address["house_no"])
        out["house_no_value"] = (
            address["house_no"]
            if out["street_value"].endswith(address["house_no"])
            else ""
        )
        out["house_no_separate"] = False
    out["street_value"] = street.input_value().strip()

    # 7. Nothing is submitted, no other fields are touched.
    return out


def move_to(page, cur, locator) -> None:
    """Glide the pointer to the center of locator"""
    locator.scroll_into_view_if_needed()
    box = locator.bounding_box()
    if box is None:
        raise RuntimeError("element has no visible box")
    qscript._move_smooth(
        page, cur, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    )


def move_and_click(page, cur, locator) -> None:
    """Glide to locator, then click with the real mouse (arrow, highlight, ripple)."""
    move_to(page, cur, locator)
    qscript._click_here(page)
