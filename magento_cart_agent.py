"""AI browser agent: add a product to the cart on shop sites and capture the checkout form.

For every URL in a text file it launches its own Playwright Chromium (exposed over CDP),
attaches Browser-Use to the same browser, lets the agent add a product to the cart,
verifies the cart independently (Magento 'mage-cache-storage'), detects Cloudflare and
non-Magento platforms, and saves a screenshot of the checkout form.

Run:
    python magento_cart_agent.py --urls urls.txt
    python magento_cart_agent.py --urls urls.txt --channel chrome --stop-on-success
Results: results.json, screenshots: checkout_screenshots/
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from browser_use import Agent, Browser, Tools
from dotenv import load_dotenv
from playwright.async_api import BrowserContext, Playwright, async_playwright

CURRENT_URL: str = ""
CDP_PORT: int = 0

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['de-DE', 'de', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""

_SAMESITE = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None"}

CART_JS = """
(() => {
  const raw = localStorage.getItem('mage-cache-storage');
  if (raw == null) return { found: false };
  const data = JSON.parse(raw);
  return { found: true, cart: (data && data.cart) ? data.cart : null };
})()
"""

EMPTY_CART = {
    "in_cart": False,
    "summary_count": 0,
    "items_count": 0,
    "subtotal": None,
    "skus": [],
}

PROVIDERS = {
    "deepseek": ("DEEPSEEK_API_KEY", "deepseek", "deepseek-flash"),
    "openai": ("OPENAI_API_KEY", "openai", None),
    "anthropic": ("ANTHROPIC_API_KEY", "anthropic", None),
    "google": ("GOOGLE_API_KEY", "google-gla", None),
}

TASK_TEMPLATE = """
You control a real Chromium browser that is already open. Start URL: {url}

Work through the steps below in order. Look at what is really on the screen; do not assume.

1. DETECT AND INSPECT
   - Open the start URL.
   - Determine the shop platform: Magento, Shopify, WooCommerce, Shopware, JTL, or other/unknown.
     Hints: Magento -> /static/version..., /media/, form_key, /checkout/cart/, Magento themes;
     Shopify -> window.Shopify, /cart.js, "Powered by Shopify"; WooCommerce -> /wp-content/, /wp-json/;
     Shopware -> window.shopware; JTL -> "jtl-" artifacts in the HTML.
   - Check whether Cloudflare blocks you: page title "Just a moment..." or "Attention Required",
     a challenge or CAPTCHA interstitial, or an HTTP 403 page from Cloudflare. A Cloudflare cookie
     alone on a page that loads normally is NOT a block.
     If you are blocked: do NOT try to bypass it and do NOT retry; finish immediately and report
     "blocked by Cloudflare".
   - Determine what kind of page you landed on: homepage, category/listing, product page, search,
     CMS page, cart, or error page.

2. OVERLAYS
   - Dismiss everything that covers the page: cookie banners, consent managers (Usercentrics,
     CookieFirst, eRecht24), newsletter popups, age or region gates, chat widgets.
     Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren". Any dismissal method is fine.
   - Check again after EVERY navigation: overlays often come back.
   - A hard CAPTCHA or a login wall is a blocker: report it and finish.

3. ADD TO CART
   - On a product page click "Add to Cart" (German shops: "In den Warenkorb").
   - From a homepage or listing, open a product first.
   - Select required options (size, colour, variant) before adding.

4. VERIFY
   - Call the registered tool verify_magento_cart. It is a TOOL / FUNCTION CALL, not Python code:
     never write verify_magento_cart() inside a Python cell.
   - Continue only after it returns in_cart: true.
   - If the platform is not Magento, it will legitimately return in_cart: false (there is no
     mage-cache-storage). Then report the platform and finish. Do not invent a Magento cart.

5. CHECKOUT
   - Open the cart, click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse".
   - Reach the step that shows the delivery / shipping address form
     (email, name, street, ZIP, city, country, phone).
   - DO NOT fill in the form. Scroll it into view, leave the browser on that page, then finish.

When you finish, your final answer must end with exactly one line in this format:
REPORT: platform=<name>; cloudflare=<blocked|no>; page_type=<type>; in_cart=<yes|no>; checkout_form=<yes|no>
"""

REPORT_RE = re.compile(r"REPORT:\s*(.+)", re.IGNORECASE)

DETECT_JS = r"""
(() => {
  const html = document.documentElement ? document.documentElement.outerHTML : '';
  const text = document.body ? document.body.innerText.slice(0, 5000) : '';
  let mage = false;
  try { mage = localStorage.getItem('mage-cache-storage') !== null; } catch (e) {}
  return {
    title: document.title || '',
    magento: mage || /\/static\/version\d+\//.test(html) || /Magento_[A-Z]/.test(html)
             || /name="form_key"/.test(html),
    shopify: !!window.Shopify || /cdn\.shopify\.com|Powered by Shopify/i.test(html),
    woocommerce: /\/wp-content\//.test(html) && /woocommerce/i.test(html),
    shopware: !!window.shopware || /\/bundles\/storefront\//.test(html),
    jtl: /jtl-/i.test(html),
    cf_challenge: !!document.querySelector(
      '#challenge-form, #challenge-running, #cf-challenge-running, '
      + '.cf-browser-verification, iframe[src*="challenges.cloudflare.com"]'),
    cf_text: /checking your browser|cloudflare ray id|performance & security by cloudflare|sicherheits(ü|ue)berpr(ü|ue)fung|performance und sicherheit von cloudflare|bestätigen sie, dass sie ein mensch sind/i.test(text),
  };
})()
"""

PLATFORM_ORDER = ["magento", "shopify", "woocommerce", "shopware", "jtl"]
CF_TITLE_RE = re.compile(
    r"just a moment|attention required|nur einen moment|un instant|un momento",
    re.IGNORECASE,
)
CF_COOKIES = ("__cf_bm", "cf_clearance")

VERIFY_CALLS = 0

CHECKOUT_RE = re.compile(r"checkout|onepage|kasse|cassa", re.IGNORECASE)
CART_RE = re.compile(r"/cart(/|$|\?)|warenkorb", re.IGNORECASE)

CF_403_HOSTS: set[str] = set()


def _on_response(resp) -> None:
    try:
        if (
            resp.status == 403
            and resp.request.resource_type == "document"
            and resp.headers.get("server", "").lower().startswith("cloudflare")
        ):
            CF_403_HOSTS.add(_host(resp.url))
    except Exception:
        pass


def env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def normalize_url(url: str) -> str:
    return url if "://" in url else "https://" + url


def read_urls(path: str) -> list[str]:
    """One URL per line; skip blanks and '#' comments; keep order, drop duplicates."""
    text = Path(path).read_text(encoding="utf-8-sig")  # utf-8-sig tolerates a BOM
    urls: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url = normalize_url(line)
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _host(url: str) -> str:
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return ""
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def host_matches(page_url: str, current_url: str) -> bool:
    """True if page belongs to the current site (www. and subdomains allowed)."""
    page, cur = _host(page_url), _host(current_url)
    if not page or not cur:  # about:blank, chrome://, empty
        return False
    return page == cur or page.endswith("." + cur) or cur.endswith("." + page)


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def parse_proxy(proxy: str) -> dict:
    """scheme://[user:pass@]host[:port] -> Playwright proxy dict."""
    u = urlparse(proxy)
    if not u.scheme or not u.hostname:
        raise ValueError("proxy must look like scheme://[user:pass@]host[:port]")
    server = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")
    cfg = {"server": server}
    if u.username:
        cfg["username"] = unquote(u.username)
    if u.password:
        cfg["password"] = unquote(u.password)
    return cfg


def load_cookies(path: str) -> list[dict]:
    """Read a cookies JSON file and make it acceptable for context.add_cookies()."""
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(data, dict) and "cookies" in data:  # Playwright storage_state format
        data = data["cookies"]
    if not isinstance(data, list):
        raise ValueError("cookies file must contain a JSON list")
    out = []
    for c in data:
        if (
            not isinstance(c, dict)
            or "name" not in c
            or "value" not in c
            or not ("domain" in c or "url" in c)
        ):
            name = c.get("name") if isinstance(c, dict) else "?"
            raise ValueError(
                f"bad cookie entry (name={name!r}): need name, value, domain/url"
            )
        c = dict(c)
        same_site = c.pop(
            "sameSite", None
        )  # browser-extension exports use other spellings
        if isinstance(same_site, str) and same_site.lower() in _SAMESITE:
            c["sameSite"] = _SAMESITE[same_site.lower()]
        if "expires" not in c and "expirationDate" in c:
            c["expires"] = c["expirationDate"]
        for key in ("expirationDate", "hostOnly", "session", "storeId", "id"):
            c.pop(key, None)
        out.append(c)
    return out


async def wait_for_cdp(port: int, timeout: float = 30.0) -> dict:
    """Poll /json/version until Chromium answers. Returns the parsed JSON."""
    url = f"http://127.0.0.1:{port}/json/version"
    # ignore system/env proxy settings: this is a local address
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def probe() -> dict:
        with opener.open(url, timeout=2) as r:
            return json.load(r)

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return await asyncio.to_thread(probe)
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = e
            await asyncio.sleep(0.5)
    raise RuntimeError(
        f"CDP on port {port} did not answer within {timeout:.0f}s: {last}"
    )


@dataclass
class BrowserHandle:
    playwright: Playwright
    context: BrowserContext
    port: int
    tmp_dir: str | None

    async def close(self) -> None:
        try:
            await self.context.close()
        except Exception:
            pass
        try:
            await self.playwright.stop()
        except Exception:
            pass
        if self.tmp_dir:  # may be briefly locked on Windows; ignore
            shutil.rmtree(self.tmp_dir, ignore_errors=True)


async def maybe_await(value):
    """Browser-Use 1.0 methods may be sync or async; accept both."""
    return await value if inspect.isawaitable(value) else value


def make_browser(port: int) -> Browser:
    # keep_alive=True: one browser shared by many sequential agents
    return Browser(
        cdp_url=f"http://127.0.0.1:{port}",
        keep_alive=True,
    )


def normalize_cart(raw: dict | None) -> dict:
    cart = (raw or {}).get("cart") or {}
    items = cart.get("items") or []
    try:
        summary = int(cart.get("summary_count") or 0)
    except (TypeError, ValueError):
        summary = 0
    try:
        subtotal = (
            float(cart["subtotalAmount"])
            if cart.get("subtotalAmount") is not None
            else None
        )
    except (TypeError, ValueError):
        subtotal = None
    skus = [
        str(it.get("product_sku") or it.get("sku"))
        for it in items
        if isinstance(it, dict) and (it.get("product_sku") or it.get("sku"))
    ]
    return {
        "in_cart": summary > 0 or len(items) > 0,
        "summary_count": summary,
        "items_count": len(items),
        "subtotal": subtotal,
        "skus": skus,
    }


async def read_cart(
    port: int, current_url: str, attempts: int = 1, delay: float = 1.5
) -> dict:
    """Read mage-cache-storage ONLY from tabs of current_url's host (old tabs hold other carts)."""
    best: dict | None = None
    found_any, pages_checked, errors = False, 0, []
    for attempt in range(attempts):
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            try:
                for ctx in browser.contexts:
                    for page in ctx.pages:
                        if not host_matches(page.url, current_url):
                            continue
                        pages_checked += 1
                        try:
                            raw = await page.evaluate(CART_JS)
                        except Exception as e:  # tab navigating/closed, or broken JSON
                            errors.append(f"{type(e).__name__}: {str(e)[:120]}")
                            continue
                        if raw.get("found"):
                            found_any = True
                            cart = normalize_cart(raw)
                            if best is None or (
                                cart["summary_count"],
                                cart["items_count"],
                            ) > (best["summary_count"], best["items_count"]):
                                best = cart
            finally:
                await browser.close()  # only DISCONNECTS; never kills the shared browser
        if best and best["in_cart"]:
            break
        if attempt < attempts - 1:
            await asyncio.sleep(delay)  # cart section is filled by AJAX; give it time

    result = dict(best or EMPTY_CART)
    result["mage_cache_found"] = found_any
    result["pages_checked"] = pages_checked
    if not found_any:
        result["reason"] = (
            "no 'mage-cache-storage' on tabs of this host: not a Magento shop, "
            "no matching tab, or the cart is not loaded yet"
        )
    if errors:
        result["errors"] = errors[:3]
    return result


async def verify_cart_json() -> str:
    return json.dumps(await read_cart(CDP_PORT, CURRENT_URL), ensure_ascii=False)


tools = Tools()


@tools.action(
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
    "page's localStorage and reports whether an item is actually in the cart. Call this "
    "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
    "with 'in_cart', 'summary_count', 'items_count', 'subtotal' and 'skus'."
)
async def verify_magento_cart() -> str:
    global VERIFY_CALLS
    VERIFY_CALLS += 1
    try:
        return await verify_cart_json()
    except Exception as e:  # never crash the agent run
        return json.dumps(
            {**EMPTY_CART, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        )


async def launch_browser(args: argparse.Namespace) -> BrowserHandle:
    # 1) Validate everything cheap BEFORE starting a browser (fail fast)
    proxy_cfg = parse_proxy(args.proxy) if args.proxy else None
    cookies = load_cookies(args.cookies) if args.cookies else None
    stealth = (
        Path(args.stealth_js).read_text(encoding="utf-8")
        if args.stealth_js
        else STEALTH_JS
    )

    port = args.cdp_port or find_free_port()
    tmp_dir: str | None = None
    profile = args.profile_dir
    if profile:
        Path(profile).mkdir(parents=True, exist_ok=True)
    else:  # launch_persistent_context REQUIRES a user_data_dir
        tmp_dir = tempfile.mkdtemp(prefix="mca_profile_")
        profile = tmp_dir

    kwargs: dict = dict(
        headless=args.headless,
        args=[
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--disable-blink-features=AutomationControlled",
        ],
        ignore_default_args=["--enable-automation"],
        viewport={"width": 1366, "height": 768},
        locale="de-DE",
    )
    if args.channel:
        kwargs["channel"] = args.channel
    if args.executable_path:
        kwargs["executable_path"] = args.executable_path
    if proxy_cfg:
        kwargs["proxy"] = proxy_cfg
    if args.user_agent:
        kwargs["user_agent"] = args.user_agent

    pw = await async_playwright().start()
    context = None
    try:
        context = await pw.chromium.launch_persistent_context(profile, **kwargs)
        await context.add_init_script(stealth)
        context.on("response", _on_response)
        if cookies:
            await context.add_cookies(cookies)
        await wait_for_cdp(port)
    except BaseException:
        if context is not None:
            await context.close()
        await pw.stop()
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return BrowserHandle(pw, context, port, tmp_dir)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=os.environ.get("MAGENTO_ENV_FILE", ".env"))
    pre_args, _ = pre.parse_known_args(argv)
    load_dotenv(pre_args.env_file)  # must run BEFORE defaults below are read

    p = argparse.ArgumentParser(
        description="Add a product to cart on shop sites with a Browser-Use agent.",
        parents=[pre],
    )
    g = p.add_argument_group("input / output")
    g.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", "urls.txt"))
    g.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", "results.json"))
    g.add_argument(
        "--screenshot-dir",
        default=os.environ.get("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"),
    )

    g = p.add_argument_group("LLM")
    g.add_argument(
        "--llm",
        choices=["auto", "deepseek", "openai", "anthropic", "google"],
        default=os.environ.get("MAGENTO_LLM", "auto"),
    )
    g.add_argument("--model", default=os.environ.get("MAGENTO_MODEL"))
    g.add_argument("--api-key", default=None, help="prefer DEEPSEEK_API_KEY / .env")

    g = p.add_argument_group("browser")
    g.add_argument(
        "--cdp-port",
        type=int,
        default=env_int("MAGENTO_CDP_PORT", 0),
        help="0 = pick a free port",
    )
    g.add_argument("--profile-dir", default=os.environ.get("MAGENTO_PROFILE_DIR"))
    g.add_argument(
        "--channel",
        choices=["chrome", "msedge"],
        default=os.environ.get("MAGENTO_CHANNEL"),
    )
    g.add_argument(
        "--executable-path", default=os.environ.get("MAGENTO_EXECUTABLE_PATH")
    )
    g.add_argument(
        "--headless", action="store_true", default=env_bool("MAGENTO_HEADLESS")
    )
    g.add_argument(
        "--proxy",
        default=os.environ.get("MAGENTO_PROXY"),
        help="scheme://[user:pass@]host[:port]",
    )
    g.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT"))
    g.add_argument(
        "--cookies",
        default=os.environ.get("MAGENTO_COOKIES"),
        help="path to a JSON file with cookies",
    )
    g.add_argument(
        "--stealth-js",
        default=os.environ.get("MAGENTO_STEALTH_JS"),
        help="path to a custom stealth JS file",
    )

    g = p.add_argument_group("agent")
    g.add_argument("--max-steps", type=int, default=env_int("MAGENTO_MAX_STEPS", 40))
    g.add_argument(
        "--timeout",
        type=int,
        default=env_int("MAGENTO_TIMEOUT", 600),
        help="seconds per URL",
    )
    g.add_argument(
        "--stop-on-success",
        action="store_true",
        default=env_bool("MAGENTO_STOP_ON_SUCCESS"),
    )

    args = p.parse_args(argv)
    if args.max_steps <= 0 or args.timeout <= 0:
        p.error("--max-steps and --timeout must be positive")
    if args.channel and args.executable_path:
        p.error("use either --channel or --executable-path, not both")
    return args


def build_llm(args: argparse.Namespace) -> str:
    """Return a pydantic-ai model string such as 'deepseek:deepseek-flash'. Never logs the key."""
    provider = args.llm
    if provider == "auto":
        if args.api_key:
            provider = "deepseek"
        else:
            provider = next(
                (
                    name
                    for name, (env, _, _) in PROVIDERS.items()
                    if os.environ.get(env)
                ),
                None,
            )
            if provider is None:
                raise ValueError(
                    "no LLM API key found: set DEEPSEEK_API_KEY in .env "
                    "(or pass --api-key)"
                )
    env_var, prefix, default_model = PROVIDERS[provider]
    if args.api_key:
        os.environ[env_var] = args.api_key  # process-local only
    if not os.environ.get(env_var):
        raise ValueError(f"{env_var} is not set (put it in .env or pass --api-key)")
    model = args.model or default_model
    if not model:
        raise ValueError(f"--model is required for provider '{provider}'")
    return model if ":" in model else f"{prefix}:{model}"


def build_task(url: str) -> str:
    return TASK_TEMPLATE.replace("{url}", url)


def parse_report(text: str | None) -> dict:
    """Parse the agent's final 'REPORT: k=v; k=v' line (last one wins)."""
    if not text:
        return {}
    matches = list(REPORT_RE.finditer(text))
    if not matches:
        return {}
    out = {}
    for part in matches[-1].group(1).split(";"):
        key, sep, val = part.partition("=")
        if sep:
            out[key.strip().lower()] = val.strip()
    return out


async def detect_site(port: int, current_url: str) -> dict:
    """Inspect tabs of the current host over CDP: shop platform + Cloudflare markers."""
    platforms: set[str] = set()
    markers: set[str] = set()
    hard = False
    pages_checked = 0
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        try:
            for ctx in browser.contexts:
                try:
                    for c in await ctx.cookies():
                        domain = (c.get("domain") or "").lstrip(".")
                        if c.get("name") in CF_COOKIES and host_matches(
                            "https://" + domain, current_url
                        ):
                            markers.add(f"cookie:{c['name']}")
                except Exception:
                    pass
                for page in ctx.pages:
                    if not host_matches(page.url, current_url):
                        continue
                    pages_checked += 1
                    try:
                        info = await page.evaluate(DETECT_JS)
                    except Exception:
                        continue
                    platforms.update(n for n in PLATFORM_ORDER if info.get(n))
                    if CF_TITLE_RE.search(info.get("title", "")):
                        markers.add(f"title:{info['title'][:60]}")
                        hard = True
                    if info.get("cf_challenge"):
                        markers.add("dom:challenge-element")
                        hard = True
                    if info.get("cf_text"):
                        markers.add("text:cloudflare-page")
                        hard = True
        finally:
            await browser.close()  # disconnect only

    if any(host_matches("https://" + h, current_url) for h in CF_403_HOSTS):
        markers.add("http:403-server-cloudflare")
        hard = True

    platform = next((n for n in PLATFORM_ORDER if n in platforms), "unknown")
    return {
        "platform": platform,
        "platform_signals": sorted(platforms),
        "cloudflare_markers": sorted(markers),
        "cloudflare_challenge": hard,
        "pages_checked": pages_checked,
    }


async def run_agent(browser: Browser, llm: str, url: str, args: argparse.Namespace):
    global CURRENT_URL, VERIFY_CALLS
    VERIFY_CALLS = 0
    CURRENT_URL = url  # scopes verify_magento_cart to this site
    agent = Agent(
        task=build_task(url), llm=llm, browser=browser, tools=tools, judge=False
    )
    # outer wait_for is only a safety net: run() enforces `timeout` itself
    return await asyncio.wait_for(
        agent.run(max_steps=args.max_steps, timeout=args.timeout),
        timeout=args.timeout + 120,
    )


def classify(cart: dict, platform: str, blocked: bool, error: str | None) -> str:
    """Status comes from independent evidence, never from the agent's own verdict."""
    if cart.get("in_cart"):
        return "success"  # ground truth: item is in the cart
    if blocked:
        return "cloudflare_blocked"
    if platform not in ("magento", "unknown"):
        return "not_magento"  # platform mismatch, not a failed add
    if error:
        return "agent_error"
    return "cart_not_verified"


async def process_url(
    browser: Browser, llm: str, url: str, args: argparse.Namespace, index: int
) -> dict:
    result, error = None, None
    try:
        result = await run_agent(browser, llm, url, args)
    except asyncio.TimeoutError:
        error = "agent exceeded the outer safety timeout"
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    text = ""
    if result is not None:
        text = result.final_result() or (str(result.partial) if result.partial else "")
        if result.error:
            error = result.error
    report = parse_report(text)

    try:
        cart = await read_cart(CDP_PORT, url, attempts=3)
    except Exception as e:
        cart = {**EMPTY_CART, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        site = await detect_site(CDP_PORT, url)
    except Exception as e:
        site = {
            "platform": "unknown",
            "platform_signals": [],
            "cloudflare_markers": [],
            "cloudflare_challenge": False,
            "pages_checked": 0,
            "error": f"{type(e).__name__}: {str(e)[:200]}",
        }

    platform = site["platform"]
    if platform == "unknown":
        platform = (report.get("platform") or "unknown").lower()
    agent_says_blocked = (report.get("cloudflare") or "").lower() == "blocked"
    blocked = bool(site["cloudflare_challenge"]) or agent_says_blocked

    status = classify(cart, platform, blocked, error)
    screenshot = None
    if status == "success":
        try:
            screenshot = await take_checkout_screenshot(
                CDP_PORT, url, args.screenshot_dir, index
            )
        except Exception as e:
            print(f"WARNING: screenshot failed: {type(e).__name__}: {e}")
        if (
            screenshot is None
        ):  # cart is verified, but the checkout form was not reached
            status = "checkout_not_reached"

    return {
        "url": url,
        "platform": platform,
        "cloudflare": bool(site["cloudflare_markers"]) or agent_says_blocked,
        "cloudflare_markers": site["cloudflare_markers"],
        "status": status,
        "agent_success": result.success if result is not None else None,
        "agent_status": result.status if result is not None else None,
        "error": error,
        "final_result": text,
        "cart": cart,
        "screenshot": screenshot,  # filled in stage 12
        "verify_calls": VERIFY_CALLS,
        "steps": result.steps if result is not None else None,
        "duration_s": round(result.duration_s, 1) if result is not None else None,
        "cost_usd": result.cost_usd if result is not None else None,
    }


def write_results(path: str, llm: str, records: list[dict]) -> None:
    """Rewrite the file after every URL so a crash never loses finished work."""
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "llm": llm,
        "results": records,
    }
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def print_record(rec: dict) -> None:
    cart = rec["cart"]
    print(
        f"status={rec['status']}  platform={rec['platform']}  cloudflare={rec['cloudflare']} "
        f"{rec['cloudflare_markers'] or ''}"
    )
    print(
        f"agent: status={rec['agent_status']} success={rec['agent_success']} steps={rec['steps']} "
        f"time={rec['duration_s']}s cost_usd={rec['cost_usd']}  verify calls={rec['verify_calls']}"
    )
    print(
        f"cart: in_cart={cart.get('in_cart')} count={cart.get('summary_count')} "
        f"subtotal={cart.get('subtotal')} skus={cart.get('skus')}"
    )
    if rec["error"]:
        print("error:", rec["error"])
    print(
        "final:",
        (
            (rec["final_result"][:400] + "...")
            if len(rec["final_result"]) > 400
            else rec["final_result"]
        ),
    )


def safe_domain(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", _host(url) or "site")


async def take_checkout_screenshot(
    port: int, current_url: str, out_dir: str, index: int
) -> str | None:
    """Screenshot the checkout tab of the CURRENT site. Returns the file path or None."""
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        try:
            candidates = [
                pg
                for ctx in browser.contexts
                for pg in ctx.pages
                if CHECKOUT_RE.search(pg.url)
                and not CART_RE.search(pg.url)
                and host_matches(pg.url, current_url)
            ]
            if not candidates:
                return None
            page = candidates[-1]  # most recently opened checkout tab
            await page.bring_to_front()
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            path = Path(out_dir) / f"{index:02d}_{safe_domain(current_url)}.png"
            try:
                await page.screenshot(path=str(path), full_page=True)
                print(f"Screenshot saved (full page): {path.as_posix()}")
            except (
                Exception
            ) as e:  # very tall page or odd layout: fall back to the visible area
                await page.screenshot(path=str(path))
                print(
                    f"WARNING: full-page screenshot failed ({type(e).name}); "
                    f"saved the visible area only: {path.as_posix()}"
                )
            return path.as_posix()
        finally:
            await browser.close()  # disconnect only


async def amain(args: argparse.Namespace) -> int:
    global CDP_PORT
    try:
        urls = read_urls(args.urls)
    except OSError as e:
        print(f"ERROR: cannot read {args.urls}: {e}", file=sys.stderr)
        return 2
    if not urls:
        print(f"ERROR: no URLs in {args.urls}", file=sys.stderr)
        return 2

    print(f"Loaded {len(urls)} URL(s) from {args.urls}")
    for i, url in enumerate(urls, 1):
        print(f"  [{i:02d}] {url}")

    try:
        llm = build_llm(args)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    print(f"LLM: {llm}")

    try:
        handle = await launch_browser(args)
    except (ValueError, OSError) as e:
        print(f"ERROR: invalid browser option: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        if args.channel:
            hint = (
                f"Hint: the '{args.channel}' browser is not installed in the standard location. "
                f"Install it, pass --executable-path to its executable, try the other --channel "
                f"(chrome / msedge), or drop --channel to use Playwright's Chromium."
            )
        else:
            hint = (
                "Hint: run python -m playwright install chromium "
                "(for --headless also chromium-headless-shell) "
                "or use --channel chrome / msedge."
            )
        print(f"ERROR: cannot start browser: {e}\n{hint}", file=sys.stderr)
        return 3

    CDP_PORT = handle.port
    browser: Browser | None = None
    try:
        browser = make_browser(handle.port)
        info = await wait_for_cdp(handle.port, timeout=5)
        print(f"Browser up: {info.get('Browser')}  CDP: http://127.0.0.1:{handle.port}")

        records: list[dict] = []
        for i, url in enumerate(urls, 1):
            print(f"\n=== [{i}/{len(urls)}] {url} ===")
            rec = await process_url(browser, llm, url, args, i)
            records.append(rec)
            print_record(rec)
            write_results(args.output, llm, records)
            if args.stop_on_success and rec["cart"].get("in_cart"):
                print("--stop-on-success: stopping after the first verified cart")
                break

        print("\n=== Summary ===")
        for rec in records:
            print(f"  {rec['status']:<20} {rec['platform']:<12} {rec['url']}")
        print(f"Results written to {args.output}")

    finally:
        if browser is not None:
            try:
                await maybe_await(browser.stop())
            except Exception as e:
                print(f"WARNING: browser.stop() failed: {e}", file=sys.stderr)
        try:
            await wait_for_cdp(handle.port, timeout=3)
            print("Shared browser still alive after Browser-Use stop: OK")
        except RuntimeError:
            print("WARNING: shared browser is gone after stop()", file=sys.stderr)
        await handle.close()
    return 0


def main() -> None:
    args = parse_args()
    try:
        sys.exit(asyncio.run(amain(args)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
