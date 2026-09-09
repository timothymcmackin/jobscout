"""Jobicy public-API adapter (remote board with salary/geo metadata).

Two passes per run: the unfiltered newest page (what this adapter always did),
then one `tag=<search term>` call per configured search phrase. `tag` is a
keyword match over title/description (measured: tag="technical writer" returns
technical-writer rows the newest page never shows). Rows are de-duplicated by
URL across passes so a posting that appears in both is yielded once.
"""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import quote

from .base import search_terms
from .http import fetch_json

# count is Jobicy's own page size (max 50); we still hard-cap locally.
JOBICY_API = "https://jobicy.com/api/v2/remote-jobs?count=50"
MAX_API_ENTRIES = 100
# Bound the targeted calls: each is one request, and search terms are user-written.
MAX_SEARCH_TERMS = 8


def _rows(url: str) -> list:
    # Jobs live under the top-level "jobs" array (verified against the live API).
    data = fetch_json(url)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ValueError("unexpected response shape")
    return data["jobs"]


def collect_jobicy(conf) -> Iterator[dict]:
    urls = [JOBICY_API]
    urls += [f"{JOBICY_API}&tag={quote(term)}"
             for term in search_terms(conf)[:MAX_SEARCH_TERMS]]
    seen: set[str] = set()
    sent = 0
    for index, url in enumerate(urls):
        try:
            rows = _rows(url)
        except Exception:
            # The unfiltered page is the contract (a bad shape fails the board);
            # a failed targeted call just loses that term's extra rows.
            if index == 0:
                raise
            continue
        for row in rows:
            if sent >= MAX_API_ENTRIES:
                return
            if not isinstance(row, dict) or not row.get("jobTitle"):
                continue
            link = str(row.get("url") or "")
            if link and link in seen:
                continue
            if link:
                seen.add(link)
            sent += 1
            yield {
                "source": "API/Jobicy",
                "title": row.get("jobTitle"),
                "company": row.get("companyName"),
                "location": row.get("jobGeo") or "Remote",
                "url": row.get("url"),
                # jobDescription is full HTML; jobExcerpt is the short summary.
                "description": row.get("jobExcerpt") or row.get("jobDescription"),
                "date": row.get("pubDate"),
            }
