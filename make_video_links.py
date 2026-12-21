"""Generate shareable /watch?id=<token> links for companies that have a video."""

import argparse
import logging
import os
import sys

from db import connect
from links.video_links import get_secret, make_token

DEFAULT_BASE_URL = "http://localhost:8000"
log = logging.getLogger("video_links")


def load_env() -> None:
    """Load .env if python-dotenv is installed; already set variables win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Create shareable video links for companies"
    )
    parser.add_argument(
        "--company", metavar="NAME", help="Only this company (exact match)"
    )
    parser.add_argument(
        "--base-url",
        metavar="URL",
        help="Base URL for the links (default: VIDEO_BASE_URL)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate tokens that already exist",
    )
    return parser.parse_args(argv)


def resolve_base_url(cli_value=None) -> str:
    value = cli_value or os.environ.get("VIDEO_BASE_URL") or DEFAULT_BASE_URL
    return value.rstrip("/")


def build_watch_url(base_url: str, token: str) -> str:
    return f"{base_url}/watch?id={token}"


def build_select_query(company=None):
    sql = """
        SELECT c.id, c.company_name, c.link_token
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
        WHERE v.video_url <> ''
    """
    params = []
    if company:
        sql += " AND c.company_name = %s"
        params.append(company)
    sql += " ORDER BY c.id"
    return sql, params


def pick_targets(rows, force: bool):
    """Split rows into (to_update, skipped)."""
    if force:
        return list(rows), []
    todo = [r for r in rows if not r["link_token"]]
    skipped = [r for r in rows if r["link_token"]]
    return todo, skipped


def main(argv=None) -> int:
    load_env()
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stderr
    )

    try:
        secret = get_secret()
    except RuntimeError as e:
        log.error("%s. Add it to .env.", e)
        return 2

    base_url = resolve_base_url(args.base_url)
    sql, params = build_select_query(args.company)

    try:
        conn = connect()
    except Exception as e:
        log.error("Failed to connect to the database: %s", e)
        return 2

    links = []
    try:
        with conn, conn.cursor() as cur:  # one transaction: all or nothing
            cur.execute(sql, params)
            rows = cur.fetchall()
            todo, skipped = pick_targets(rows, args.force)
            for rec in todo:
                token = make_token(rec["id"], secret)
                cur.execute(
                    "UPDATE companies SET link_token = %s WHERE id = %s",
                    (token, rec["id"]),
                )
                links.append((rec["company_name"], build_watch_url(base_url, token)))
    except Exception as e:
        log.error("Failed to generate links: %s", e)
        return 2
    finally:
        conn.close()

    if args.company and not rows:
        log.error("Company %r not found or has no video", args.company)
        return 1

    for name, url in links:
        print(f"{name}\t{url}")
    log.info("Links generated: %d, skipped: %d", len(links), len(skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
