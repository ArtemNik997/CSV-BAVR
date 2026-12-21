import pytest

import web_service

ROW = {
    "company_name": "ACME <GmbH>",
    "video_url": "http://127.0.0.1:8000/media/ACME.webm",
}


class FakeDb:
    def __init__(self, row):
        self.row = row
        self.queries = []


@pytest.fixture
def client():
    return web_service.app.test_client()


@pytest.fixture
def db_returns(monkeypatch):
    def _set(row):
        monkeypatch.setattr(web_service, "get_db", lambda: object())
        monkeypatch.setattr(web_service, "fetch_one", lambda db, sql, params=(): row)

    return _set


def test_missing_id_is_400(client):
    assert client.get("/watch").status_code == 400
    assert client.get("/watch?id=%20").status_code == 400


def test_unknown_token_is_404_and_generic(client, db_returns):
    db_returns(None)
    res = client.get("/watch?id=nope")
    assert res.status_code == 404
    assert b"token" not in res.data.lower() or b"unknown" in res.data.lower()


def test_valid_token_renders_a_video_player(client, db_returns):
    db_returns(ROW)
    res = client.get("/watch?id=abc")
    html = res.get_data(as_text=True)
    assert res.status_code == 200
    assert "<video" in html and "controls" in html
    assert 'src="/media/ACME.webm"' in html
    assert 'type="video/webm"' in html


def test_company_name_is_escaped(client, db_returns):
    db_returns(ROW)
    html = client.get("/watch?id=abc").get_data(as_text=True)
    assert "ACME &lt;GmbH&gt;" in html and "<GmbH>" not in html


def test_mime_type_follows_the_extension():
    assert web_service.video_src_and_type("http://h/media/a.mp4")[1] == "video/mp4"
    assert web_service.video_src_and_type("http://h/media/a.WEBM")[1] == "video/webm"
    assert web_service.video_src_and_type("http://h/media/a.xyz")[1] == "video/webm"


def test_response_does_not_leak_the_token_to_other_sites(client, db_returns):
    db_returns(ROW)
    res = client.get("/watch?id=abc")
    assert res.headers["Referrer-Policy"] == "no-referrer"
    assert 'rel="noopener noreferrer"' in res.get_data(as_text=True)


def test_page_has_tracking_script_and_end_screen(client, db_returns):
    db_returns(ROW)
    html = client.get("/watch?id=abc").get_data(as_text=True)
    assert 'var TOKEN = "abc";' in html
    assert "/watch_progress" in html
    assert 'id="endscreen" hidden' in html
    assert 'href="https://demo.magento.qaddress.com"' in html
    assert "Try our Demo Shop" in html


def test_hostile_token_cannot_break_out_of_the_script(client, db_returns):
    db_returns(ROW)
    html = client.get("/watch?id=%3C/script%3E").get_data(as_text=True)
    assert html.count("</script>") == 1
    assert "\\u003c/script\\u003e" in html
