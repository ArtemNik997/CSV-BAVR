from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError

import cart_checkout as cc


class FakePage:
    """Just enough of a Playwright page for the cart helpers."""

    def __init__(self, carts=None, error=None, title="Shop", dom=0):
        self.carts = list(carts or [])
        self.error = error
        self._title = title
        self._dom = dom
        self.waits = []

    def evaluate(self, script):
        if self.error:
            raise self.error
        return self.carts.pop(0) if len(self.carts) > 1 else self.carts[0]

    def wait_for_timeout(self, ms):
        self.waits.append(ms)

    def title(self):
        return self._title

    def locator(self, selector):
        return SimpleNamespace(count=lambda: self._dom)


FULL_CART = {
    "found": True,
    "cart": {
        "summary_count": 2,
        "items": [{"product_sku": "A1"}],
        "subtotalAmount": 19.9,
    },
}
EMPTY_CART = {"found": False}


# --- cart ----------------------------------------------------------------------------
def test_read_cart_reports_the_items_from_local_storage():
    cart = cc.read_cart(FakePage([FULL_CART]))
    assert cart["in_cart"] is True
    assert cart["summary_count"] == 2
    assert cart["skus"] == ["A1"]


def test_read_cart_without_magento_storage_is_an_empty_cart():
    assert cc.read_cart(FakePage([EMPTY_CART]))["in_cart"] is False


def test_read_cart_survives_a_navigation_in_progress():
    page = FakePage(error=PlaywrightError("Execution context was destroyed"))
    assert cc.read_cart(page)["in_cart"] is False


def test_wait_for_cart_returns_the_cart_once_it_appears():
    page = FakePage([EMPTY_CART, EMPTY_CART, FULL_CART])
    cart = cc.wait_for_cart(page, timeout_s=5)
    assert cart["in_cart"] is True
    assert len(page.waits) == 2  # polled twice before the item showed up


def test_wait_for_cart_gives_up_when_the_time_is_over():
    assert cc.wait_for_cart(FakePage([EMPTY_CART]), timeout_s=0) is None


# --- Cloudflare ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "title",
    ["Just a moment...", "Attention Required! | Cloudflare", "Nur einen Moment…"],
)
def test_cloudflare_titles_are_detected(title):
    assert cc.is_cloudflare_blocked(FakePage(title=title)) is True


def test_challenge_element_is_detected_even_with_a_normal_title():
    assert cc.is_cloudflare_blocked(FakePage(title="Shop", dom=1)) is True


def test_normal_page_is_not_blocked():
    assert cc.is_cloudflare_blocked(FakePage(title="Rupp Onlineshop", dom=0)) is False


# --- button texts and urls -----------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "Alle akzeptieren",
        "Alles akzeptieren",
        "Alle Cookies akzeptieren",
        "Accept all cookies",
        "Akzeptieren",
        "Zustimmen",
    ],
)
def test_cookie_accept_buttons_are_recognised(text):
    assert cc.COOKIE_BUTTON_RE.search(text)


@pytest.mark.parametrize(
    "text", ["Alle ablehnen", "Einstellungen", "Nur notwendige Cookies"]
)
def test_cookie_reject_and_settings_buttons_are_not_clicked(text):
    assert not cc.COOKIE_BUTTON_RE.search(text)


@pytest.mark.parametrize("text", ["In den Warenkorb", "Add to Cart"])
def test_add_to_cart_button_texts(text):
    assert cc.ADD_TO_CART_RE.search(text)


@pytest.mark.parametrize(
    "url",
    [
        "https://shop.de/checkout/#shipping",
        "https://shop.de/checkout/onepage/",
        "https://shop.de/kasse",
    ],
)
def test_checkout_urls_are_recognised(url):
    assert cc.CHECKOUT_URL_RE.search(url)


def test_product_and_home_urls_are_not_checkout_urls():
    assert not cc.CHECKOUT_URL_RE.search("https://shop.de/")
    assert not cc.CHECKOUT_URL_RE.search("https://shop.de/wein/riesling-2022.html")


# --- the entry point -----------------------------------------------------------------
@pytest.mark.parametrize("web", ["", None, "   "])
def test_company_without_a_website_is_not_opened(web):
    result = cc.reach_checkout_address_form(object(), {"web": web})
    assert result["ok"] is False
    assert result["status"] == "checkout_not_reached"
    assert result["page"] is None
