"""Words n Logic job board adapter (technical-writing jobs).

jobs.wordsnlogic.com has no API. Its home page is a static HTML page that embeds
every listed job as JSON in `<script id="jobs-data" type="application/json">`
(verified against the live page: ~800 jobs, newest first, ~1.2 MB). This reads
that block instead of scraping the HTML. The site also has an RSS feed
(feed.xml), but its items carry only a one-line summary and cover only the
current month, so the embedded JSON is the better source.

Field names in the JSON are single letters: t title, c company, l location,
r region, m work mode (Remote/Hybrid/On-site), et employment type, u URL,
d description, p date the employer posted it (YYYY-MM-DD, may be "").
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

import fetch

from .http import SourceFetchError

WORDSNLOGIC_URL = "https://jobs.wordsnlogic.com/"
MAX_API_ENTRIES = 100
# The page embeds every job with descriptions (~1.2 MB measured); leave room to grow.
MAX_RESPONSE_BYTES = 6_000_000
TIMEOUT = 20

_DATA_RE = re.compile(
    r'<script\s+id="jobs-data"\s+type="application/json"\s*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE)


def _jobs(html: str) -> list:
    match = _DATA_RE.search(html)
    if not match:
        raise ValueError("jobs-data block not found (page layout changed?)")
    data = json.loads(match.group(1))
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ValueError("unexpected jobs-data shape")
    return data["jobs"]


def _location(row: dict) -> str:
    place = str(row.get("l") or row.get("r") or "").strip()
    mode = str(row.get("m") or "").strip()
    if mode and mode.lower() not in place.lower():
        return f"{place} — {mode}" if place else mode
    return place


def collect_wordsnlogic(_conf) -> Iterator[dict]:
    response = fetch.fetch_url_safe(WORDSNLOGIC_URL, timeout=TIMEOUT,
                                    max_bytes=MAX_RESPONSE_BYTES)
    if response is None:
        raise SourceFetchError("request failed")
    try:
        html = response.content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceFetchError("page is not UTF-8") from exc

    sent = 0
    for row in _jobs(html):
        if sent >= MAX_API_ENTRIES:
            return
        if not isinstance(row, dict) or not row.get("t"):
            continue
        sent += 1
        yield {
            "source": "Words n Logic",
            "title": row.get("t"),
            "company": row.get("c"),
            "location": _location(row),
            "url": row.get("u"),
            "description": row.get("d"),
            "date": row.get("p"),
        }
