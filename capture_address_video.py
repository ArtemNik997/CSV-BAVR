"""Record the postal-address entry on a Magento checkout with the QWFV extension.

Stage 1: launch headed Chromium with the QWFV extension in a persistent profile
and verify that the extension is loaded.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
import logging
import re
from pathlib import Path
import json
from datetime import datetime, timezone

from db import CompanyStatus, connect, write_company_result
from impressum import (
    ApiError,
    FetchError,
    _address,
    _clean,
    decide_status,
    extract_from_text,
    extract_visible_text,
    fetch,
    find_impressum_link,
    map_to_row,
    normalize_url,
    optimize_text,
)
from cart_checkout import reach_checkout_address_form
import qscript
from address_entry import move_and_click, run_address_scenario
from cart_checkout import ADDRESS_FORM_FIELD, reach_checkout_address_form
from video_client import UploadVideoEx

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

log = logging.getLogger("capture_address")

DEFAULT_EXTENSION_DIR = "./extensions/qwfv-integration-chrome-extension-1.0.0"
DEFAULT_WIDTH = 1440
DEFAULT_HEIGHT = 900
EXTENSION_WAIT_MS = 10_000
ADDRESS_FIELDS = ("postcode", "city", "street", "house_no")

DEFAULT_VIDEO_DIR = "./video_address"  # separate from ./video of the earlier tasks
NATIVE_POINTER = False  # True: Playwright's own pointer instead of cursor.js

SUCCESS_STATUSES = ("uploaded", "recorded_not_uploaded")

_cursor_registered = False


class ExtensionError(Exception):
    """The extension folder is wrong or the extension did not load."""


def load_env(env_file: str) -> None:
    """Load .env (if python-dotenv is installed) before reading env defaults."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(env_file)


def check_extension_dir(ext_dir: str) -> str:
    """Return the absolute extension path, or raise if manifest.json is missing."""
    path = os.path.abspath(ext_dir)
    if not os.path.isfile(os.path.join(path, "manifest.json")):
        raise ExtensionError(
            f"manifest.json not found in {path}. "
            "Unzip the QWFV extension there (the folder must contain manifest.json)."
        )
    return path


def get_extension_id(context) -> str | None:
    """Return the extension id if it has a worker/background page, else None.

    QWFV is a content-script-only extension (no service worker), so None is
    normal. Real verification happens on the checkout page (elements id^="q-").
    """
    for worker in context.service_workers:
        if worker.url.startswith("chrome-extension://"):
            return worker.url.split("/")[2]
    for page in context.background_pages:
        if page.url.startswith("chrome-extension://"):
            return page.url.split("/")[2]
    try:
        worker = context.wait_for_event("serviceworker", timeout=3000)
        if worker.url.startswith("chrome-extension://"):
            return worker.url.split("/")[2]
    except PlaywrightTimeoutError:
        pass
    return None


@contextmanager
def launch_extension_context(
    ext_dir: str,
    profile_dir: str | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
):
    """Start headed Chromium with the extension. Yields (context, extension_id).

    - profile_dir is the persistent "Chrome profile". If None, a temporary one is
      created and removed at the end; a given profile is kept between runs.
    - The whole session (cart, checkout, recording) must use this one context,
      otherwise the extension is not active.
    """
    ext_path = check_extension_dir(ext_dir)

    temp_profile = None
    if profile_dir:
        profile = os.path.abspath(profile_dir)
        os.makedirs(profile, exist_ok=True)
    else:
        temp_profile = tempfile.mkdtemp(prefix="qwfv-profile-")
        profile = temp_profile

    pw = sync_playwright().start()
    context = None
    try:
        context = pw.chromium.launch_persistent_context(
            profile,  # required positional argument
            headless=False,  # extensions do not work in classic headless
            args=[
                f"--disable-extensions-except={ext_path}",
                f"--load-extension={ext_path}",
            ],
            viewport={"width": width, "height": height},
        )
        ext_id = get_extension_id(context)
        if ext_id:
            print(f"Extension loaded: chrome-extension://{ext_id}/")
        else:
            print(
                "Extension has no service worker (content-script only). "
                "It will be verified on the checkout page."
            )
        yield context, ext_id
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        pw.stop()
        if temp_profile:
            shutil.rmtree(temp_profile, ignore_errors=True)


def parse_args(argv=None) -> argparse.Namespace:
    # Read --env-file first so .env values can be used as defaults.
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)
    load_env(pre_args.env_file)
    os.environ.setdefault("DB_HOST", "localhost")
    os.environ.setdefault("DB_PORT", "5432")
    for pg, db in (
        ("POSTGRES_DB", "DB_NAME"),
        ("POSTGRES_USER", "DB_USER"),
        ("POSTGRES_PASSWORD", "DB_PASSWORD"),
    ):
        if not os.environ.get(db) and os.environ.get(pg):
            os.environ[db] = os.environ[pg]

    p = argparse.ArgumentParser(
        description="Record the postal-address entry on a Magento checkout "
        "with the QWFV extension.",
        parents=[pre],
    )
    p.add_argument(
        "--extension-dir",
        default=os.environ.get("QWFV_EXTENSION_DIR", DEFAULT_EXTENSION_DIR),
        help="folder with the unzipped extension (must contain manifest.json)",
    )
    p.add_argument(
        "--profile-dir",
        default=os.environ.get("QWFV_PROFILE_DIR") or None,
        help="persistent Chrome profile folder (default: temporary, deleted at the end)",
    )
    p.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    p.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    p.add_argument("--company", help="process only this company")
    p.add_argument(
        "--limit", type=int, default=0, help="at most N companies (0 = no limit)"
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="only list companies without video, do not open the browser",
    )
    p.add_argument(
        "--address-only",
        action="store_true",
        help="only complete the addresses (Impressum), do not open the browser",
    )
    p.add_argument(
        "--video-dir",
        default=os.environ.get("QWFV_VIDEO_DIR", DEFAULT_VIDEO_DIR),
        help="folder for the recorded videos",
    )
    p.add_argument(
        "--server",
        default=os.environ.get("QWFV_SERVER", "http://localhost:8000") or None,
        help="web-service base URL for the upload",
    )
    p.add_argument(
        "--no-upload",
        action="store_true",
        help="record only: do not upload and do not update the DB",
    )
    p.add_argument(
        "--stop-on-first",
        action="store_true",
        help="stop after the first successfully recorded company",
    )
    p.add_argument(
        "--output",
        default=os.environ.get("QWFV_OUTPUT", "address_results.json"),
        help="per-company results JSON",
    )

    return p.parse_args(argv)


def build_pending_query(company=None, limit=None):
    """SQL for companies that have no video yet.

    A company "has a video" when a videos row exists with a non-empty video_url.
    The condition is in the JOIN, so a row with an empty video_url counts as
    "no video". All values are passed as %s parameters.
    """
    sql = (
        "SELECT c.* FROM companies c "
        "LEFT JOIN videos v ON v.company_name = c.company_name "
        "AND COALESCE(TRIM(v.video_url), '') <> '' "
        "WHERE v.company_name IS NULL"
    )
    params = []
    if company:
        sql += " AND c.company_name = %s"
        params.append(company)
    sql += " ORDER BY c.id"
    if limit and limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    return sql, params


def fetch_pending_companies(company=None, limit=None) -> list:
    """Return companies without a video as a list of dicts."""
    from db import connect  # imported here so stage 1 works without DB settings

    sql, params = build_pending_query(company, limit)
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def missing_address_fields(row: dict) -> list:
    """Names of address columns that are NULL or empty."""
    return [f for f in ADDRESS_FIELDS if not str(row.get(f) or "").strip()]


def fill_missing_address_columns(company_id: int, address: dict) -> None:
    """Write address parts into EMPTY columns only; filled ones are never overwritten."""
    assignments = ", ".join(
        f"{f} = COALESCE(NULLIF(TRIM({f}), ''), %s)" for f in ADDRESS_FIELDS
    )
    sql = f"UPDATE companies SET {assignments}, updated_at = NOW() WHERE id = %s"
    params = [address.get(f) for f in ADDRESS_FIELDS] + [company_id]
    conn = connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
    finally:
        conn.close()


def install_cursor(context, page) -> None:
    """Show the project's SVG cursor, highlight and click ripple on the current page."""
    global _cursor_registered
    if not _cursor_registered:
        context.add_init_script(path=qscript.INIT_SCRIPT_PATH)  # for later navigations
        _cursor_registered = True
    page.evaluate(
        Path(qscript.INIT_SCRIPT_PATH).read_text(encoding="utf-8")
    )  # right now


@contextmanager
def recording(context, page, video_path: str, width: int, height: int):
    """Record `page` from this moment; yields the cursor position dict for qscript.

    The file is written when the block ends (screencast.stop()).
    """
    os.makedirs(os.path.dirname(os.path.abspath(video_path)), exist_ok=True)
    cur = {"x": width / 2, "y": height / 2}
    if not NATIVE_POINTER:
        install_cursor(context, page)
    page.mouse.move(
        cur["x"], cur["y"]
    )  # put the pointer in place BEFORE recording starts

    if NATIVE_POINTER:  # Playwright's own pointer; it also pauses actions (~600 ms)
        page.screencast.show_actions(cursor="pointer", duration=600)

    page.screencast.start(path=video_path, size={"width": width, "height": height})
    try:
        yield cur
    finally:
        page.screencast.stop()


def set_company_status(company_id: int, status) -> None:
    conn = connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
                (int(status), company_id),
            )
    finally:
        conn.close()


def ensure_address(company: dict) -> dict:
    """Make sure postcode/city/street/house_no are filled; use Impressum if not.

    Returns {"ok": bool, "source": "db" | "impressum", "error": str | None}.
    On success the company dict is updated, so later stages see the full address.
    """
    cid, name = company["id"], company["company_name"]
    missing = missing_address_fields(company)
    if not missing:
        return {"ok": True, "source": "db", "error": None}

    log.info("%s | missing: %s, reading Impressum", name, ", ".join(missing))
    impressum_url = None
    try:
        url = normalize_url(company.get("web"))
        if url is None:
            write_company_result(cid, CompanyStatus.NO_WEBSITE)
            return {
                "ok": False,
                "source": "impressum",
                "error": "no website (status 5)",
            }

        home = fetch(url)
        impressum_url = find_impressum_link(home.content, home.url)
        if impressum_url is None:
            write_company_result(cid, CompanyStatus.NO_IMPRESSUM_LINK_FOUND)
            return {
                "ok": False,
                "source": "impressum",
                "error": "no Impressum link (status 1)",
            }

        page = fetch(impressum_url)
        optimized = optimize_text(extract_visible_text(page.content))
        log.info("%s", optimized.summary(name))
        data = extract_from_text(optimized.text)
        write_company_result(
            cid, decide_status(data), impressum_url, map_to_row(data, name)
        )
    except (FetchError, ApiError) as err:
        write_company_result(cid, CompanyStatus.ERROR, impressum_url)
        return {"ok": False, "source": "impressum", "error": f"{err} (status 4)"}

    # Take the four address parts from the structured answer.
    found = _address(data)
    extracted = {}
    for f in ADDRESS_FIELDS:
        value = _clean(found.get(f))
        extracted[f] = None if value is None else str(value)

    fill_missing_address_columns(cid, extracted)
    for f in ADDRESS_FIELDS:  # keep the in-memory row in sync with the DB
        if not str(company.get(f) or "").strip():
            company[f] = extracted[f]

    still_missing = missing_address_fields(company)
    if still_missing:
        set_company_status(cid, CompanyStatus.ADDRESS_INCOMPLETE)
        return {
            "ok": False,
            "source": "impressum",
            "error": "address incomplete, missing: " + ", ".join(still_missing),
        }

    set_company_status(cid, CompanyStatus.OK)
    return {"ok": True, "source": "impressum", "error": None}


def video_path_for(video_dir: str, company_name: str) -> Path:
    safe = re.sub(r"[^\w.-]+", "_", company_name.strip()).strip("._") or "company"
    return Path(video_dir) / f"{safe}.webm"


def start_recording(page, video_path: Path, width: int, height: int) -> None:
    """Start the video when the address form is visible: pointer + click highlight on.

    Do not combine with record_video_dir: both use the same capture.
    """
    video_path.parent.mkdir(parents=True, exist_ok=True)
    if video_path.exists():
        video_path.unlink()
    page.screencast.show_actions(cursor="pointer", duration=600)
    page.screencast.start(path=str(video_path), size={"width": width, "height": height})


def stop_recording(page) -> None:
    page.screencast.stop()  # the file is written here


def scenario_succeeded(outcome) -> bool:
    """True only if the recorded scenario shows a complete, correct address entry."""
    if not outcome or outcome.get("error"):
        return False
    city_ok = outcome["city_autofilled"] or bool(outcome["city_suggested"])
    return bool(outcome["country_set"] and city_ok and outcome["street_suggested"])


def upload_and_update(server: str, company: dict, video_path: str) -> dict:
    """Upload the video (the server upserts the videos row) and mark the company OK."""
    info = UploadVideoEx(server, video_path, company["company_name"])
    set_company_status(company["id"], CompanyStatus.OK)  # also sets updated_at = NOW()
    return info


def make_result(
    company, addr, status, video_path=None, video_url=None, outcome=None, error=None
) -> dict:
    outcome = outcome or {}
    return {
        "company_name": company["company_name"],
        "status": status,
        "video_path": video_path,
        "video_url": video_url,
        "address_source": addr["source"],
        "country": outcome.get("country"),
        "city_autofilled": outcome.get("city_autofilled"),
        "city_suggested": outcome.get("city_suggested"),
        "street_suggested": outcome.get("street_suggested"),
        "street_value": outcome.get("street_value"),
        "warnings": outcome.get("warnings", []),
        "error": error,
    }


def record_company(context, company: dict, addr: dict, args) -> dict:
    """Cart -> checkout -> record the address entry -> upload -> update the DB."""
    name = company["company_name"]
    flow = reach_checkout_address_form(context, company)
    page = flow["page"]
    try:
        if not flow["ok"]:
            log.warning("%s | %s: %s", name, flow["status"], flow["error"])
            return make_result(company, addr, flow["status"], error=flow["error"])
        link = page.locator('link[href*="qAutocomplete.css"]').first
        try:
            link.wait_for(state="attached", timeout=5000)
            ext_id = link.get_attribute("href").split("/")[2]
            log.info("%s | QWFV extension detected: %s", name, ext_id)
        except PlaywrightTimeoutError:
            return make_result(
                company,
                addr,
                "extension_not_loaded",
                error="QWFV extension not detected on the page",
            )

        print(f"[{name}] checkout address form is visible")
        video_path = os.path.join(args.video_dir, qscript._safe_name(name) + ".webm")
        address = {f: str(company.get(f) or "").strip() for f in ADDRESS_FIELDS}
        outcome = None
        try:
            with recording(context, page, video_path, args.width, args.height) as cur:
                outcome = run_address_scenario(page, cur, address)
                page.wait_for_timeout(2500)  # hold the final state on screen
        except Exception as err:  # the file is still written by recording()
            log.exception("%s | scenario failed", name)
            return make_result(
                company,
                addr,
                "scenario_failed",
                video_path,
                outcome=outcome,
                error=f"{type(err).__name__}: {str(err)[:200]}",
            )
        print(f"[{name}] video saved: {os.path.abspath(video_path)}")

        if not scenario_succeeded(outcome):
            return make_result(
                company,
                addr,
                "scenario_incomplete",
                video_path,
                outcome=outcome,
                error=outcome.get("error")
                or "city or street was not selected from the suggestions",
            )
        if args.no_upload or not args.server:
            return make_result(
                company, addr, "recorded_not_uploaded", video_path, outcome=outcome
            )

        try:
            info = upload_and_update(args.server, company, video_path)
        except Exception as err:
            log.exception("%s | upload failed", name)
            return make_result(
                company,
                addr,
                "upload_failed",
                video_path,
                outcome=outcome,
                error=str(err)[:300],
            )
        print(
            f"[{name}] uploaded: {info['video_url']} "
            f"(process_status={info.get('process_status')})"
        )
        return make_result(
            company, addr, "uploaded", video_path, info["video_url"], outcome
        )
    finally:
        if page is not None:
            page.close()


def print_summary(results: list) -> None:
    uploaded = sum(1 for r in results if r["status"] == "uploaded")
    print(
        f"Done: {uploaded} uploaded, {len(results) - uploaded} not uploaded "
        f"(of {len(results)})."
    )
    for r in results:
        if r["status"] != "uploaded":
            note = f" ({r['error']})" if r["error"] else ""
            print(f"  {r['company_name']}: {r['status']}{note}")


def write_results(path: str, records: list) -> None:
    uploaded = sum(1 for r in records if r["status"] == "uploaded")
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total": len(records),
        "uploaded": uploaded,
        "results": records,
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        companies = fetch_pending_companies(args.company, args.limit)
    except Exception as err:
        print(f"ERROR: cannot read companies: {err}", file=sys.stderr)
        return 1

    if not companies:
        print("No companies without video. Nothing to do.")
        return 0

    print(f"Companies without video: {len(companies)}")
    for c in companies:
        missing = missing_address_fields(c)
        address = (
            "address complete" if not missing else "missing: " + ", ".join(missing)
        )
        print(f"  [{c['id']}] {c['company_name']} ({address})")

    if args.dry_run:
        return 0

    # Stage 3: make sure every company has a full address.
    ready, results = [], []
    for company in companies:
        try:
            addr = ensure_address(company)
        except Exception as err:
            log.exception("%s | address check failed", company["company_name"])
            addr = {"ok": False, "source": None, "error": str(err)}
        if addr["ok"]:
            ready.append((company, addr))
        else:
            log.warning("%s | skipped: %s", company["company_name"], addr["error"])
            results.append(make_result(company, addr, "skipped", error=addr["error"]))

    print(f"Ready for recording: {len(ready)}, skipped: {len(results)}")
    write_results(
        args.output, results
    )  # skipped companies are saved even if the browser fails
    if args.address_only or not ready:
        print_summary(results)
        return 0

    try:
        with launch_extension_context(
            args.extension_dir, args.profile_dir, args.width, args.height
        ) as (context, ext_id):
            for company, addr in ready:
                try:
                    result = record_company(context, company, addr, args)
                except Exception as err:
                    log.exception("%s | unexpected error", company["company_name"])
                    result = make_result(
                        company,
                        addr,
                        "error",
                        error=f"{type(err).__name__}: {str(err)[:200]}",
                    )
                results.append(result)
                write_results(args.output, results)  # after EVERY company
                if args.stop_on_first and result["status"] in SUCCESS_STATUSES:
                    print(
                        "Stopping after the first recorded company (--stop-on-first)."
                    )
                    break
    except ExtensionError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    finally:
        write_results(args.output, results)  # also on Ctrl+C or an unexpected error

    print_summary(results)
    print(f"Results: {os.path.abspath(args.output)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
