import pytest
import asyncio
import types


import magento_cart_agent as m


def test_normalize_url():
    assert m.normalize_url("shop.de") == "https://shop.de"
    assert m.normalize_url("http://shop.de") == "http://shop.de"


def test_read_urls(tmp_path):
    f = tmp_path / "u.txt"
    f.write_text("# c\n\nshop.de\nhttps://shop.de\nhttp://a.de\n", encoding="utf-8")
    assert m.read_urls(str(f)) == ["https://shop.de", "http://a.de"]


@pytest.mark.parametrize(
    "page,cur,expected",
    [
        ("https://www.a.de/x", "https://a.de", True),
        ("https://shop.a.de/", "https://a.de", True),
        ("https://b.de", "https://a.de", False),
        ("about:blank", "https://a.de", False),
    ],
)
def test_host_matches(page, cur, expected):
    assert m.host_matches(page, cur) is expected


def test_normalize_cart():
    raw = {
        "cart": {
            "summary_count": 2,
            "subtotalAmount": 19.99,
            "items": [{"product_sku": "A1"}, {"sku": "B2"}],
        }
    }
    assert m.normalize_cart(raw) == {
        "in_cart": True,
        "summary_count": 2,
        "items_count": 2,
        "subtotal": 19.99,
        "skus": ["A1", "B2"],
    }
    assert m.normalize_cart(None)["in_cart"] is False
    assert m.normalize_cart({"cart": {}})["in_cart"] is False


def test_parse_report():
    text = "done\nREPORT: platform=magento; cloudflare=no; in_cart=yes"
    assert m.parse_report(text) == {
        "platform": "magento",
        "cloudflare": "no",
        "in_cart": "yes",
    }
    assert m.parse_report(None) == {}


def test_parse_proxy():
    assert m.parse_proxy("http://u:p%40x@h:8080") == {
        "server": "http://h:8080",
        "username": "u",
        "password": "p@x",
    }
    with pytest.raises(ValueError):
        m.parse_proxy("abc")


def test_classify():
    ok = {"in_cart": True}
    empty = {"in_cart": False}
    assert m.classify(ok, "magento", False, None) == "success"
    assert m.classify(empty, "magento", True, None) == "cloudflare_blocked"
    assert m.classify(empty, "shopify", False, None) == "not_magento"
    assert m.classify(empty, "magento", False, "boom") == "agent_error"
    assert m.classify(empty, "magento", False, None) == "cart_not_verified"


class _FakeResult:
    success, status, steps, duration_s, cost_usd, error, partial = (
        True,
        "completed",
        5,
        10.0,
        0.01,
        None,
        None,
    )

    def final_result(self):
        return "ok\nREPORT: platform=magento; cloudflare=no"


def _run_process_url(monkeypatch, shot):
    async def agent(*a, **k):
        return _FakeResult()

    async def cart(*a, **k):
        return {
            "in_cart": True,
            "summary_count": 1,
            "items_count": 1,
            "subtotal": 1.0,
            "skus": ["A"],
        }

    async def site(*a, **k):
        return {
            "platform": "magento",
            "platform_signals": [],
            "cloudflare_markers": [],
            "cloudflare_challenge": False,
            "pages_checked": 1,
        }

    async def snap(*a, **k):
        return shot

    for name, fn in [
        ("run_agent", agent),
        ("read_cart", cart),
        ("detect_site", site),
        ("take_checkout_screenshot", snap),
    ]:
        monkeypatch.setattr(m, name, fn)
    args = types.SimpleNamespace(screenshot_dir="shots")
    return asyncio.run(m.process_url(None, "x", "https://a.de", args, 1))


def test_process_url_records_screenshot(monkeypatch):
    rec = _run_process_url(monkeypatch, "shots/01_a.de.png")
    assert (rec["status"], rec["screenshot"]) == ("success", "shots/01_a.de.png")


def test_process_url_without_screenshot(monkeypatch):
    rec = _run_process_url(monkeypatch, None)
    assert (rec["status"], rec["screenshot"]) == ("checkout_not_reached", None)
