from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

CURRENT_URL: str = ""
CDP_PORT: int = 0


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


async def amain(args: argparse.Namespace) -> int:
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

    # Stage 4+: launch browser -> CDP bridge -> agent loop -> results
    return 0
