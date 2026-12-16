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

Most jobs on the board are on-site or hybrid, so the adapter applies the user's
`search.remote_preference` before taking its newest MAX_API_ENTRIES: remote-only
skips jobs the site labels Hybrid or On-site, hybrid-ok skips On-site, and
on-site keeps everything. Only the site's own label counts for skipping; a job
with no label (most of them) is kept for the judge, which reads the full posting.
For remote-only, jobs that look remote (labeled Remote, or a "Remote" region
or location) come first, newest first, and unlabeled jobs fill the remaining
slots; otherwise recent unlabeled jobs would crowd out older remote ones.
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

# Work-mode labels (the site's "m" field, lowercased) to skip per preference.
_SKIP_MODES = {
    "remote-only": {"hybrid", "on-site"},
    "hybrid-ok": {"on-site"},
    "on-site": set(),
}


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


def _skipped_modes(conf) -> set[str]:
    """Labels to drop for the user's remote preference. No usable config
    (tests pass None) means no filtering."""
    pref = getattr(getattr(conf, "search", None), "remote_preference", None)
    return _SKIP_MODES.get(pref, set()) if isinstance(pref, str) else set()


def _looks_remote(row: dict) -> bool:
    regions = row.get("rs") if isinstance(row.get("rs"), list) else []
    text = " ".join(str(v) for v in [row.get("m"), row.get("r"), row.get("l"), *regions]
                    if isinstance(v, str))
    return "remote" in text.lower()


def collect_wordsnlogic(conf) -> Iterator[dict]:
    response = fetch.fetch_url_safe(WORDSNLOGIC_URL, timeout=TIMEOUT,
                                    max_bytes=MAX_RESPONSE_BYTES)
    if response is None:
        raise SourceFetchError("request failed")
    try:
        html = response.content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceFetchError("page is not UTF-8") from exc

    skip = _skipped_modes(conf)
    rows = [row for row in _jobs(html)
            if isinstance(row, dict) and row.get("t")
            and str(row.get("m") or "").strip().lower() not in skip]
    if "hybrid" in skip:  # remote-only
        # Stable sort: page order (newest first) is kept within each group.
        rows.sort(key=lambda row: not _looks_remote(row))
    for row in rows[:MAX_API_ENTRIES]:
        yield {
            "source": "Words n Logic",
            "title": row.get("t"),
            "company": row.get("c"),
            "location": _location(row),
            "url": row.get("u"),
            "description": row.get("d"),
            "date": row.get("p"),
        }
