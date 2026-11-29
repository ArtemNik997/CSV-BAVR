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
