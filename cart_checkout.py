"""Cart -> checkout address form on a Magento shop (deterministic Playwright, sync).

Runs in the SAME persistent context as the extension. It never fills the address
form; it only puts a product in the cart and brings the form on screen.
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from impressum import normalize_url
from magento_cart_agent import CART_JS, DETECT_JS, normalize_cart

# --- Selectors / texts: Magento defaults, adjust after the first real run ---------
COOKIE_BUTTON_RE = re.compile(
    r"^(alle|alles) (cookies )?(akzeptieren|zulassen|erlauben)$"
    r"|accept all"
    r"|^(cookies )?akzeptieren$"
    r"|^akzeptieren$|zustimmen|einverstanden",
    re.IGNORECASE,
)
GDPR_BUTTON_SELECTORS = (
    '[data-amgdprcookie-js="allow"]',  # "Alle Cookies zulassen"
    '[data-amgdprcookie-js="accept"]',  # "Cookies akzeptieren"
)

ADD_TO_CART_RE = re.compile(r"in den warenkorb|add to cart", re.IGNORECASE)
PRODUCT_LINK_SELECTOR = "a.product-item-link, .product-item-info a.product-item-photo"
CATEGORY_LINK_SELECTOR = "nav a.level-top, .navigation a.level-top"
ADD_BUTTON_SELECTOR = "#product-addtocart-button"
PROCEED_SELECTOR = (
    '[data-role="proceed-to-checkout"], button:has-text("Zur Kasse"), '
    'a:has-text("Zur Kasse"), button:has-text("Checkout")'
)
CHECKOUT_URL_RE = re.compile(r"checkout|onepage|kasse", re.IGNORECASE)
# One field that exists only when the shipping address form is shown (confirm in DevTools).
ADDRESS_FORM_FIELD = (
    'input[name="postcode"], input[name="zip"], input[autocomplete="postal-code"]'
)

CF_TITLE_RE = re.compile(
    r"just a moment|attention required|nur einen moment", re.IGNORECASE
)
CF_DOM = "#challenge-form, #challenge-running, iframe[src*='challenges.cloudflare.com']"

MAX_PRODUCTS_TO_TRY = 4
PAGE_TIMEOUT_MS = 15_000

GENERIC_PRODUCT_LINKS_JS = """
() => {
  const skip = /impressum|datenschutz|agb|kontakt|versand|widerruf|faq|blog|cookie|login|account|konto|cart|checkout|wishlist|compare|search|newsletter/i;
  const scope = document.querySelector('main, #maincontent, .page-main') || document.body;
  const out = [];
  for (const a of scope.querySelectorAll('a[href]')) {
    const href = a.href;
    if (!href.startsWith(location.origin) || skip.test(href)) continue;
    if (a.closest('nav, header, footer')) continue;
    if (!/\\.html($|\\?)/.test(href)) continue;
    if (!out.includes(href)) out.push(href);
  }
  return out;
}
"""

COUNTRY_SELECT = 'select[name="country_id"]'


def _result(status, error=None, page=None, platform="unknown"):
    return {
        "ok": status == "success",
        "status": status,
        "error": error,
        "page": page,
        "platform": platform,
    }


def _click_first_visible(page, locator, timeout=2000) -> bool:
    loc = locator.first
    try:
        loc.wait_for(state="visible", timeout=timeout)
        loc.click(timeout=3000)
        page.wait_for_timeout(500)
        return True
    except (PlaywrightTimeoutError, PlaywrightError):
        return False


def dismiss_overlays(page) -> bool:
    """Click 'accept all' style buttons. Called after every navigation."""
    clicked = False
    for _ in range(2):  # a second banner may appear after the first one closes
        button = page.get_by_role("button", name=COOKIE_BUTTON_RE).first
        if _click_first_visible(
            page, page.get_by_role("button", name=COOKIE_BUTTON_RE)
        ):
            clicked = True
            continue
        if any(
            _click_first_visible(page, page.locator(sel), timeout=1000)
            for sel in GDPR_BUTTON_SELECTORS
        ):
            clicked = True
            continue
        break
    return clicked


def is_cloudflare_blocked(page) -> bool:
    try:
        if CF_TITLE_RE.search(page.title() or ""):
            return True
        return page.locator(CF_DOM).count() > 0
    except PlaywrightError:
        return False


def read_cart(page) -> dict:
    """Read the Magento cart from localStorage of the CURRENT page's site."""
    try:
        return normalize_cart(page.evaluate(CART_JS))
    except PlaywrightError:  # navigation in progress
        return normalize_cart(None)


def wait_for_cart(page, timeout_s: float = 15.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        cart = read_cart(page)
        if cart["in_cart"]:
            return cart
        page.wait_for_timeout(500)
    return None


def find_product_links(page) -> list:
    """Product page URLs on the current page; if none, open the first category once."""
    for attempt in range(2):
        try:
            page.wait_for_selector(
                PRODUCT_LINK_SELECTOR, state="attached", timeout=8000
            )
        except PlaywrightTimeoutError:
            pass
        hrefs = page.eval_on_selector_all(
            PRODUCT_LINK_SELECTOR, "els => els.map(e => e.href)"
        )
        links = list(dict.fromkeys(h for h in hrefs if h))[:MAX_PRODUCTS_TO_TRY]
        if not links:
            hrefs = page.evaluate(GENERIC_PRODUCT_LINKS_JS)
            links = list(dict.fromkeys(hrefs))[:MAX_PRODUCTS_TO_TRY]
        if links or attempt == 1:
            return links
        category = page.locator(CATEGORY_LINK_SELECTOR).first
        try:
            href = category.get_attribute("href", timeout=3000)
            if not href:
                return []
            page.goto(href, wait_until="domcontentloaded")
            dismiss_overlays(page)
        except PlaywrightError:
            return []
    return []


def choose_options(page) -> None:
    """Pick the first available value of every required option (dropdowns, swatches)."""
    for select in page.locator(
        "select.super-attribute-select, select.product-custom-option"
    ).all():
        try:
            if select.input_value():
                continue
            values = select.locator("option").evaluate_all(
                "os => os.filter(o => o.value).map(o => o.value)"
            )
            if values:
                select.select_option(values[0])
        except PlaywrightError:
            continue
    for attribute in page.locator(".swatch-attribute").all():
        try:
            if attribute.locator(".swatch-option.selected").count():
                continue
            attribute.locator(".swatch-option:not(.disabled)").first.click(timeout=3000)
        except PlaywrightError:
            continue


def click_add_to_cart(page) -> None:
    button = page.locator(ADD_BUTTON_SELECTOR)
    if button.count() == 0:
        button = page.get_by_role("button", name=ADD_TO_CART_RE).first
    button.scroll_into_view_if_needed()
    button.click(timeout=8000)


def add_first_product(page, links: list):
    """Try product pages one by one until the cart is confirmed. Returns the cart or None."""
    for url in links:
        try:
            page.goto(url, wait_until="domcontentloaded")
            dismiss_overlays(page)
            choose_options(page)
            click_add_to_cart(page)
        except PlaywrightError:
            continue
        cart = wait_for_cart(page, 15)
        if cart:
            return cart
    return None


def open_checkout_form(page, origin: str) -> bool:
    """Cart page -> 'Zur Kasse' -> wait for the address form -> scroll it into view."""
    page.goto(origin + "/checkout/cart/", wait_until="domcontentloaded")
    dismiss_overlays(page)
    try:
        page.locator(PROCEED_SELECTOR).first.click(timeout=8000)
        page.wait_for_url(CHECKOUT_URL_RE, timeout=20_000)
    except PlaywrightError:
        page.goto(origin + "/checkout/", wait_until="domcontentloaded")
    dismiss_overlays(page)
    try:
        page.locator(ADDRESS_FORM_FIELD).first.wait_for(state="visible", timeout=30_000)
    except PlaywrightTimeoutError:
        return False
    target = page.locator(COUNTRY_SELECT)
    if target.count() == 0:
        target = page.locator(ADDRESS_FORM_FIELD).first
    target.first.evaluate("el => el.scrollIntoView({block: 'center'})")
    return True


def reach_checkout_address_form(context, company: dict) -> dict:
    """Return {"ok", "status", "error", "page", "platform"}; page is the checkout tab."""
    url = normalize_url(company.get("web"))
    if url is None:
        return _result("checkout_not_reached", "no website")

    context.clear_cookies()  # start from an empty session (cart, consent)
    page = context.new_page()
    page.set_default_timeout(PAGE_TIMEOUT_MS)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        if is_cloudflare_blocked(page):
            return _result("cloudflare_blocked", "Cloudflare challenge", page)
        dismiss_overlays(page)

        page.evaluate("localStorage.clear()")  # drop a stale cart from earlier runs
        info = page.evaluate(DETECT_JS)
        if not info.get("magento"):
            platform = next(
                (
                    n
                    for n in ("shopify", "woocommerce", "shopware", "jtl")
                    if info.get(n)
                ),
                "unknown",
            )
            return _result("not_magento", f"platform: {platform}", page, platform)

        parts = urlsplit(page.url)
        origin = f"{parts.scheme}://{parts.netloc}"

        links = find_product_links(page)
        if not links:
            return _result("cart_not_verified", "no products found", page, "magento")
        if add_first_product(page, links) is None:
            return _result(
                "cart_not_verified", "cart is empty after add-to-cart", page, "magento"
            )

        if not open_checkout_form(page, origin):
            return _result(
                "checkout_not_reached", "address form not visible", page, "magento"
            )
        return _result("success", None, page, "magento")
    except PlaywrightError as err:
        return _result(
            "checkout_not_reached", f"{type(err).__name__}: {str(err)[:200]}", page
        )
