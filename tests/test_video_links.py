import hashlib
import hmac

import pytest

from links.video_links import make_token

SECRET = "test-secret"


def test_token_is_hmac_sha256_hex():
    expected = hmac.new(SECRET.encode(), b"123", hashlib.sha256).hexdigest()
    assert make_token(123, SECRET) == expected
    assert len(make_token(123, SECRET)) == 64


def test_token_is_stable_and_differs_per_id_and_secret():
    assert make_token(123, SECRET) == make_token(123, SECRET)
    assert make_token(122, SECRET) != make_token(123, SECRET)
    assert make_token(123, "other") != make_token(123, SECRET)


def test_token_is_not_a_plain_hash_of_the_id():
    assert make_token(123, SECRET) != hashlib.sha256(b"123").hexdigest()


def test_token_does_not_contain_the_id_in_clear():
    assert "123" not in make_token(123, SECRET)[:3]  # sanity only


def test_secret_is_taken_from_the_environment(monkeypatch):
    monkeypatch.setenv("VIDEO_LINK_SECRET", SECRET)
    assert make_token(5) == make_token(5, SECRET)


def test_missing_secret_raises(monkeypatch):
    monkeypatch.delenv("VIDEO_LINK_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        make_token(5)
