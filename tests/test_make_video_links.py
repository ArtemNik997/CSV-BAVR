import make_video_links as m

ROWS = [
    {"id": 1, "company_name": "A", "link_token": None},
    {"id": 2, "company_name": "B", "link_token": "abc"},
]


def test_pick_targets_skips_companies_with_a_token():
    todo, skipped = m.pick_targets(ROWS, force=False)
    assert [r["id"] for r in todo] == [1]
    assert [r["id"] for r in skipped] == [2]


def test_pick_targets_force_takes_everything():
    todo, skipped = m.pick_targets(ROWS, force=True)
    assert len(todo) == 2 and skipped == []


def test_build_watch_url_has_no_double_slash_and_no_id():
    url = m.build_watch_url(m.resolve_base_url("http://x:8000/"), "tok")
    assert url == "http://x:8000/watch?id=tok"


def test_resolve_base_url_falls_back_when_env_is_empty(monkeypatch):
    monkeypatch.setenv("VIDEO_BASE_URL", "")
    assert m.resolve_base_url() == m.DEFAULT_BASE_URL


def test_select_query_filters_by_company():
    sql, params = m.build_select_query("ACME")
    assert "c.company_name = %s" in sql and params == ["ACME"]
    assert m.build_select_query()[1] == []
