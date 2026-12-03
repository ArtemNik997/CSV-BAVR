import json
import os
from types import SimpleNamespace

import pytest

import capture_address_video as cav
from db import CompanyStatus
from impressum import FetchError

FULL = {
    "id": 1,
    "company_name": "ACME GmbH",
    "web": "acme.de",
    "postcode": "10115",
    "city": "Berlin",
    "street": "Hauptstr.",
    "house_no": "5",
}
EMPTY = {
    "id": 2,
    "company_name": "Beta GmbH",
    "web": "beta.de",
    "postcode": None,
    "city": "",
    "street": None,
    "house_no": "  ",
}
ADDR_DB = {"ok": True, "source": "db", "error": None}


# --- which companies need a video ----------------------------------------------------
def test_pending_query_selects_only_companies_without_a_video():
    sql, params = cav.build_pending_query()
    assert "LEFT JOIN videos v ON v.company_name = c.company_name" in sql
    assert "WHERE v.company_name IS NULL" in sql
    assert sql.endswith("ORDER BY c.id")
    assert params == []


def test_pending_query_counts_an_empty_video_url_as_no_video():
    sql, _ = cav.build_pending_query()
    assert "COALESCE(TRIM(v.video_url), '') <> ''" in sql


def test_pending_query_filters_one_company_with_a_placeholder():
    sql, params = cav.build_pending_query(company="O'Neil GmbH")
    assert "c.company_name = %s" in sql
    assert params == ["O'Neil GmbH"]
    assert "O'Neil" not in sql  # values are never put into the SQL text


def test_pending_query_limit_comes_after_company_in_the_parameters():
    sql, params = cav.build_pending_query(company="ACME", limit=3)
    assert sql.endswith("ORDER BY c.id LIMIT %s")
    assert params == ["ACME", 3]


@pytest.mark.parametrize("limit", [None, 0, -1])
def test_pending_query_without_a_useful_limit_has_no_limit(limit):
    sql, params = cav.build_pending_query(limit=limit)
    assert "LIMIT" not in sql and params == []


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.executed = (sql, params)

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows):
        self.cursor_obj = FakeCursor(rows)
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


def test_fetch_pending_companies_runs_the_query_and_returns_dicts(monkeypatch):
    import db

    conn = FakeConnection([dict(FULL), dict(EMPTY)])
    monkeypatch.setattr(db, "connect", lambda: conn)
    rows = cav.fetch_pending_companies("ACME GmbH", 2)
    assert rows == [FULL, EMPTY]
    assert conn.cursor_obj.executed == cav.build_pending_query("ACME GmbH", 2)
    assert conn.closed is True


# --- address helpers -----------------------------------------------------------------
def test_missing_address_fields_lists_empty_blank_and_none():
    assert cav.missing_address_fields(EMPTY) == [
        "postcode",
        "city",
        "street",
        "house_no",
    ]


def test_missing_address_fields_is_empty_for_a_complete_address():
    assert cav.missing_address_fields(FULL) == []


def test_missing_address_fields_accepts_numbers():
    assert cav.missing_address_fields({**FULL, "postcode": 10115, "house_no": 5}) == []


def test_address_fields_are_the_four_columns_of_the_task():
    assert cav.ADDRESS_FIELDS == ("postcode", "city", "street", "house_no")


# --- Impressum fallback (ensure_address) ---------------------------------------------
@pytest.fixture
def db_calls(monkeypatch):
    calls = SimpleNamespace(result=[], fill=[], status=[])
    monkeypatch.setattr(
        cav,
        "write_company_result",
        lambda cid, status, url=None, row=None: calls.result.append((cid, int(status))),
    )
    monkeypatch.setattr(
        cav,
        "fill_missing_address_columns",
        lambda cid, address: calls.fill.append((cid, dict(address))),
    )
    monkeypatch.setattr(
        cav,
        "set_company_status",
        lambda cid, status: calls.status.append((cid, int(status))),
    )
    return calls


def fake_impressum(monkeypatch, data, link="https://beta.de/impressum"):
    page = SimpleNamespace(content=b"<html></html>", url="https://beta.de")
    monkeypatch.setattr(cav, "fetch", lambda url: page)
    monkeypatch.setattr(cav, "find_impressum_link", lambda content, base: link)
    monkeypatch.setattr(cav, "extract_visible_text", lambda content: "text")
    monkeypatch.setattr(
        cav,
        "optimize_text",
        lambda text: SimpleNamespace(text=text, summary=lambda name: "summary"),
    )
    monkeypatch.setattr(cav, "extract_from_text", lambda text: data)


GERMAN_ADDRESS = {
    "company_name": "Beta GmbH",
    "postal_address": {
        "street": "Hauptstr.",
        "house_no": "5",
        "postcode": "10115",
        "city": "Berlin",
        "country": "Deutschland",
    },
}


def test_complete_address_is_used_without_touching_the_network_or_the_db(
    monkeypatch, db_calls
):
    def boom(*a, **k):
        raise AssertionError("must not be called")

    monkeypatch.setattr(cav, "fetch", boom)
    assert cav.ensure_address(dict(FULL)) == ADDR_DB
    assert (db_calls.result, db_calls.fill, db_calls.status) == ([], [], [])


def test_missing_address_is_filled_from_the_impressum(monkeypatch, db_calls):
    fake_impressum(monkeypatch, GERMAN_ADDRESS)
    company = dict(EMPTY)

    result = cav.ensure_address(company)

    assert result == {"ok": True, "source": "impressum", "error": None}
    assert (company["postcode"], company["city"]) == ("10115", "Berlin")
    assert (company["street"], company["house_no"]) == ("Hauptstr.", "5")
    assert db_calls.fill == [
        (
            2,
            {
                "postcode": "10115",
                "city": "Berlin",
                "street": "Hauptstr.",
                "house_no": "5",
            },
        )
    ]
    assert db_calls.result == [(2, CompanyStatus.OK)]
    assert db_calls.status == [(2, CompanyStatus.OK)]


def test_filled_columns_are_never_overwritten(monkeypatch, db_calls):
    other = {
        "postal_address": {
            "street": "Neue Str.",
            "house_no": "9",
            "postcode": "99999",
            "city": "Ulm",
        }
    }
    fake_impressum(monkeypatch, other)
    company = {
        **EMPTY,
        "postcode": "10115",
        "city": "Berlin",
    }  # street and number missing

    result = cav.ensure_address(company)

    assert result["ok"] is True
    assert company["postcode"] == "10115" and company["city"] == "Berlin"  # kept
    assert company["street"] == "Neue Str." and company["house_no"] == "9"  # filled


def test_address_that_stays_incomplete_is_marked_and_skipped(monkeypatch, db_calls):
    partial = {
        "postal_address": {"street": "Hauptstr.", "postcode": "10115", "city": "Berlin"}
    }
    fake_impressum(monkeypatch, partial)

    result = cav.ensure_address(dict(EMPTY))

    assert result["ok"] is False
    assert "house_no" in result["error"]
    assert db_calls.status == [(2, CompanyStatus.ADDRESS_INCOMPLETE)]


def test_empty_extraction_leaves_the_address_incomplete(monkeypatch, db_calls):
    fake_impressum(monkeypatch, {})
    result = cav.ensure_address(dict(EMPTY))
    assert result["ok"] is False
    assert db_calls.result == [(2, CompanyStatus.PARSING_FAILED)]
    assert db_calls.status == [(2, CompanyStatus.ADDRESS_INCOMPLETE)]


def test_company_without_a_website_gets_status_5(monkeypatch, db_calls):
    result = cav.ensure_address({**EMPTY, "web": ""})
    assert result["ok"] is False
    assert db_calls.result == [(2, CompanyStatus.NO_WEBSITE)]


def test_missing_impressum_link_gets_status_1(monkeypatch, db_calls):
    fake_impressum(monkeypatch, {}, link=None)
    result = cav.ensure_address(dict(EMPTY))
    assert result["ok"] is False
    assert db_calls.result == [(2, CompanyStatus.NO_IMPRESSUM_LINK_FOUND)]


def test_network_error_gets_status_4_and_does_not_raise(monkeypatch, db_calls):
    def fail(url):
        raise FetchError("HTTP 403")

    monkeypatch.setattr(cav, "fetch", fail)
    result = cav.ensure_address(dict(EMPTY))
    assert result["ok"] is False and "HTTP 403" in result["error"]
    assert db_calls.result == [(2, CompanyStatus.ERROR)]


# --- when a recording counts as successful -------------------------------------------
def outcome(**changes):
    base = {
        "country_set": True,
        "city_autofilled": True,
        "city_suggested": None,
        "street_suggested": True,
        "error": None,
    }
    return {**base, **changes}


@pytest.mark.parametrize(
    "data, expected",
    [
        (outcome(), True),
        (outcome(city_autofilled=False, city_suggested=True), True),
        (outcome(city_autofilled=False, city_suggested=False), False),
        (outcome(city_autofilled=False, city_suggested=None), False),
        (outcome(street_suggested=False), False),
        (outcome(country_set=False), False),
        (outcome(error="boom"), False),
        (None, False),
        ({}, False),
    ],
)
def test_scenario_succeeded(data, expected):
    assert cav.scenario_succeeded(data) is expected


# --- upload and DB update ------------------------------------------------------------
def test_upload_and_update_uploads_first_then_marks_the_company_ok(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cav,
        "UploadVideoEx",
        lambda server, path, name: calls.append(("upload", server, path, name))
        or {"video_url": "http://srv/media/a.webm", "process_status": "none"},
    )
    monkeypatch.setattr(
        cav,
        "set_company_status",
        lambda cid, status: calls.append(("status", cid, int(status))),
    )

    info = cav.upload_and_update(
        "http://srv", {"id": 7, "company_name": "ACME"}, "a.webm"
    )

    assert info["video_url"] == "http://srv/media/a.webm"
    assert calls == [
        ("upload", "http://srv", "a.webm", "ACME"),
        ("status", 7, CompanyStatus.OK),
    ]


def test_failed_upload_leaves_the_company_status_alone(monkeypatch):
    calls = []

    def fail(server, path, name):
        raise Exception("Upload failed with status 500")

    monkeypatch.setattr(cav, "UploadVideoEx", fail)
    monkeypatch.setattr(cav, "set_company_status", lambda *a: calls.append(a))

    with pytest.raises(Exception, match="status 500"):
        cav.upload_and_update("http://srv", {"id": 7, "company_name": "ACME"}, "a.webm")
    assert (
        calls == []
    )  # no video on the server, so the company must stay "without video"


# --- result records ------------------------------------------------------------------
REQUIRED_KEYS = {
    "company_name",
    "status",
    "video_path",
    "video_url",
    "address_source",
    "country",
    "city_autofilled",
    "street_suggested",
    "error",
}


def test_make_result_has_every_field_the_task_asks_for():
    result = cav.make_result(
        FULL,
        ADDR_DB,
        "uploaded",
        "v.webm",
        "http://x/v.webm",
        outcome(country="Deutschland", street_value="A 1", warnings=[]),
    )
    assert REQUIRED_KEYS <= set(result)
    assert result["company_name"] == "ACME GmbH"
    assert result["address_source"] == "db"
    assert result["country"] == "Deutschland"
    assert result["street_value"] == "A 1"


def test_make_result_without_an_outcome_has_empty_scenario_fields():
    result = cav.make_result(
        FULL, {"source": "impressum"}, "skipped", error="no Impressum link"
    )
    assert result["status"] == "skipped" and result["error"] == "no Impressum link"
    assert result["address_source"] == "impressum"
    assert result["country"] is None and result["city_autofilled"] is None
    assert result["warnings"] == []


def test_write_results_writes_totals_and_keeps_umlauts(tmp_path):
    path = tmp_path / "out.json"
    records = [
        {"company_name": "Schön und Wieder", "status": "uploaded"},
        {"company_name": "Beta", "status": "skipped"},
    ]

    cav.write_results(str(path), records)

    text = path.read_text(encoding="utf-8")
    assert "Schön und Wieder" in text  # not escaped as \u00f6
    data = json.loads(text)
    assert data["total"] == 2 and data["uploaded"] == 1
    assert data["results"] == records
    assert data["generated_at"]
    assert not path.with_suffix(".tmp").exists()  # the temporary file is gone


def test_write_results_creates_missing_folders_and_replaces_the_old_file(tmp_path):
    path = tmp_path / "deep" / "dir" / "out.json"
    cav.write_results(str(path), [{"company_name": "A", "status": "uploaded"}])
    cav.write_results(str(path), [])
    assert json.loads(path.read_text(encoding="utf-8"))["total"] == 0


def test_print_summary_lists_only_the_companies_that_were_not_uploaded(capsys):
    cav.print_summary(
        [
            {"company_name": "A", "status": "uploaded", "error": None},
            {
                "company_name": "B",
                "status": "not_magento",
                "error": "platform: shopify",
            },
            {"company_name": "C", "status": "skipped", "error": None},
        ]
    )
    out = capsys.readouterr().out
    assert "Done: 1 uploaded, 2 not uploaded (of 3)." in out
    assert "B: not_magento (platform: shopify)" in out
    assert "C: skipped" in out
    assert "A:" not in out


# --- extension folder and command line -----------------------------------------------
def test_extension_dir_without_manifest_is_rejected(tmp_path):
    with pytest.raises(cav.ExtensionError, match="manifest.json"):
        cav.check_extension_dir(str(tmp_path))


def test_extension_dir_with_manifest_returns_its_absolute_path(tmp_path):
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    assert cav.check_extension_dir(str(tmp_path)) == os.path.abspath(tmp_path)


@pytest.fixture
def clean_env(monkeypatch):
    """Run parse_args against a private copy of the environment."""
    env = {}
    monkeypatch.setattr(os, "environ", env)
    return env


def parse(tmp_path, *argv):
    return cav.parse_args(["--env-file", str(tmp_path / "missing.env"), *argv])


def test_command_line_defaults(clean_env, tmp_path):
    args = parse(tmp_path)
    assert args.company is None and args.limit == 0
    assert args.dry_run is False and args.address_only is False
    assert args.no_upload is False and args.stop_on_first is False
    assert args.output == "address_results.json"
    assert (args.width, args.height) == (1440, 900)
    assert args.profile_dir is None


def test_command_line_options_are_read(clean_env, tmp_path):
    args = parse(
        tmp_path,
        "--company",
        "ACME",
        "--limit",
        "3",
        "--stop-on-first",
        "--no-upload",
        "--output",
        "x.json",
        "--server",
        "http://s:1",
    )
    assert (args.company, args.limit) == ("ACME", 3)
    assert args.stop_on_first and args.no_upload
    assert (args.output, args.server) == ("x.json", "http://s:1")


def test_environment_variables_set_the_defaults(clean_env, tmp_path):
    clean_env.update(
        {
            "QWFV_SERVER": "http://env:9",
            "QWFV_OUTPUT": "env.json",
            "QWFV_PROFILE_DIR": ".prof",
            "QWFV_VIDEO_DIR": "vids",
        }
    )
    args = parse(tmp_path)
    assert (args.server, args.output) == ("http://env:9", "env.json")
    assert (args.profile_dir, args.video_dir) == (".prof", "vids")


def test_db_settings_are_taken_from_the_postgres_variables(clean_env, tmp_path):
    clean_env.update(
        {"POSTGRES_DB": "mydb", "POSTGRES_USER": "me", "POSTGRES_PASSWORD": "pw"}
    )
    parse(tmp_path)
    assert clean_env["DB_HOST"] == "localhost"
    assert (clean_env["DB_NAME"], clean_env["DB_USER"], clean_env["DB_PASSWORD"]) == (
        "mydb",
        "me",
        "pw",
    )


def test_explicit_db_settings_are_not_overwritten(clean_env, tmp_path):
    clean_env.update(
        {"DB_HOST": "db", "DB_PASSWORD": "explicit", "POSTGRES_PASSWORD": "other"}
    )
    parse(tmp_path)
    assert clean_env["DB_HOST"] == "db" and clean_env["DB_PASSWORD"] == "explicit"
