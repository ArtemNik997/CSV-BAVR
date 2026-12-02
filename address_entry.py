"""Address entry helpers for the QWFV extension (suggestion list + typing)."""

from __future__ import annotations

import random
import re
import qscript

SUGGESTION_CONTAINER = ".q-autocomplete-container"
SUGGESTION_ITEM = ".q-autocomplete-suggestion"

LETTER_PAUSE = (0.5, 0.7)  # seconds after every typed letter (required by the task)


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
