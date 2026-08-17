"""Hacker News Jobs adapter (YC-network "Is Hiring" posts).

The official Firebase API only lists item IDs (one extra request per job), so
this uses Algolia's public HN search index instead, which returns full rows —
title, url, date — for the whole page in one call, same shape as the other
API sources.

The index does not expose a company field at all. Titles overwhelmingly follow
a "<Company> (YC <batch>) ..." convention (99/100 sampled), so the company is
parsed out of the title rather than left blank — leaving it blank would drop
this source under the health check's company-rate floor and have every run
flag it as degraded. Location is not sent by the index either, but there is no
equally reliable pattern to parse it from, so it stays blank and falls back to
"Unspecified" downstream rather than guessing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .http import fetch_json

HN_JOBS_API = "https://hn.algolia.com/api/v1/search_by_date?tags=job&hitsPerPage=100"
MAX_API_ENTRIES = 100
_YC_BATCH = re.compile(r"\(YC\b")


def _company_from_title(title: object) -> str:
    if not isinstance(title, str):
        return ""
    match = _YC_BATCH.search(title)
    return title[:match.start()].strip() if match else ""


def collect_hn_jobs(_conf) -> Iterator[dict]:
    data = fetch_json(HN_JOBS_API)
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise ValueError("unexpected response shape")

    for row in data["hits"][:MAX_API_ENTRIES]:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        yield {
            "source": "API/Hacker News Jobs",
            "title": row.get("title"),
            "company": _company_from_title(row.get("title")),
            "location": "",
            "url": row.get("url"),
            "description": "",
            "date": row.get("created_at"),
        }
