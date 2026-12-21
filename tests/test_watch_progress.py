import json

import pytest

import web_service


class FakeCursor:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        if self.db.fail:
            raise RuntimeError("boom: secret internals")
        self.db.executed.append((sql, params))

    def fetchone(self):
        return self.db.row


class FakeDb:
    def __init__(self, row):
        self.row = row
        self.fail = False
        self.executed = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def client():
    return web_service.app.test_client()


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb({"video_opened": 12})
    monkeypatch.setattr(web_service, "get_db", lambda: fake)
    return fake


def post(client, body, content_type="application/json"):
    data = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return client.post("/watch_progress", data=data, content_type=content_type)


def test_a_long_view_is_stored_with_greatest(client, db):
    res = post(client, {"token": "t", "seconds": 12.4})
    assert res.status_code == 200 and res.get_json() == {"video_opened": 12}
    sql, params = db.executed[0]
    assert "GREATEST(video_opened, %s)" in sql and "link_token = %s" in sql
    assert params == (12, "t")
    assert db.commits == 1


@pytest.mark.parametrize("seconds", [0, 3, 5, 5.0])
def test_views_of_five_seconds_or_less_store_nothing(client, db, seconds):
    res = post(client, {"token": "t", "seconds": seconds})
    assert res.status_code == 200 and res.get_json() == {"video_opened": 12}
    assert all("UPDATE" not in sql for sql, _ in db.executed)  # only a SELECT ran


@pytest.mark.parametrize("seconds", [0, 3, 5, 12.4])
def test_unknown_token_is_404_even_for_a_short_view(client, db, seconds):
    db.row = None
    res = post(client, {"token": "nope", "seconds": seconds})
    assert res.status_code == 404
    assert res.get_json() == {"error": "Link invalid or unknown"}


def test_unknown_token_is_a_generic_404(client, db):
    db.row = None
    res = post(client, {"token": "nope", "seconds": 30})
    assert res.status_code == 404
    assert res.get_json() == {"error": "Link invalid or unknown"}


def test_text_plain_body_is_accepted_like_sendbeacon_may_send(client, db):
    res = post(client, {"token": "t", "seconds": 9}, content_type="text/plain")
    assert res.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[1, 2]",
        "{}",
        {"token": "t"},
        {"seconds": 9},
        {"token": "t", "seconds": -4},
        {"token": "t", "seconds": "9"},
        '{"token": "t", "seconds": NaN}',
        '{"token": "t", "seconds": Infinity}',
        b"[" * 4000,
    ],
)
def test_bad_bodies_are_400_and_touch_nothing(client, db, body):
    res = post(client, body)
    assert res.status_code == 400
    assert db.executed == []


def test_absurd_seconds_are_clamped_to_one_day(client, db):
    post(client, {"token": "t", "seconds": 10**9})
    assert db.executed[0][1][0] == 24 * 3600


def test_oversized_body_is_413(client, db):
    res = post(client, b"x" * 5000)
    assert res.status_code == 413 and db.executed == []


def test_database_error_is_500_without_internals(client, db):
    db.fail = True
    res = post(client, {"token": "t", "seconds": 30})
    assert res.status_code == 500
    assert "secret" not in res.get_data(as_text=True)
    assert db.rollbacks == 1


def test_get_is_not_allowed(client):
    assert client.get("/watch_progress").status_code == 405
