"""Company ATS watchlist: poll Greenhouse, Ashby and Lever job boards directly.

A posting appears on the employer's own applicant-tracking board before any
aggregator picks it up, and all three of these ATSes publish a public,
key-less JSON feed per company. `watch_companies` in config.json lists the
boards to poll — as a pasted URL from any posting on that board, or as an
explicit "<ats>:<slug>":

    "watch_companies": [
      "https://job-boards.greenhouse.io/reddit/jobs/8089959",
      "https://jobs.ashbyhq.com/notion",
      "lever:terrahq"
    ]

A company board lists every open role, so rows are pre-filtered here by
title: a title is kept when it contains every meaningful word of at least one
search term (see title_filter) — otherwise twenty companies would push a few
thousand unrelated rows at the candidate cap. With no search terms configured
every row is yielded.

Trust: slugs are user-written but still hostile to the URL (percent-quoted
into one path segment); every response body is hostile and goes through the
SSRF-guarded fetcher; a bad company fails only itself.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import heuristic

from .base import search_terms
from .http import fetch_json

MAX_COMPANIES = 100
MAX_ROWS_PER_COMPANY = 200

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board/{slug}"
LEVER_API = "https://api.lever.co/v0/postings/{slug}?mode=json"

# Hostname -> ATS. The slug is always the first path segment on these hosts.
_HOST_TO_ATS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "job-boards.eu.greenhouse.io": "greenhouse",
    "boards.eu.greenhouse.io": "greenhouse",
    "jobs.ashbyhq.com": "ashby",
    "jobs.lever.co": "lever",
}
ATS_NAMES = ("greenhouse", "ashby", "lever")
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def _warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr, flush=True)


def parse_watch_entry(entry: str) -> tuple[str, str] | None:
    """"greenhouse:reddit" or a board/posting URL -> (ats, slug); None when
    the entry names no supported board (logged by the caller)."""
    text = (entry or "").strip()
    if not text:
        return None
    if "://" not in text:
        ats, sep, slug = text.partition(":")
        ats, slug = ats.strip().lower(), slug.strip()
        if sep and ats in ATS_NAMES and _SLUG.match(slug):
            return ats, slug
        return None
    parsed = urlsplit(text)
    ats = _HOST_TO_ATS.get((parsed.hostname or "").lower())
    if ats is None:
        return None
    segments = [s for s in parsed.path.split("/") if s]
    if not segments or not _SLUG.match(segments[0]):
        return None
    return ats, segments[0]


def _watchlist(conf) -> list[tuple[str, str]]:
    entries = getattr(conf, "watch_companies", None) or []
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        parsed = parse_watch_entry(str(entry))
        if parsed is None:
            _warn(f"watch_companies: not a Greenhouse/Ashby/Lever board, skipped: {entry!r}")
            continue
        if parsed not in seen:
            seen.add(parsed)
            out.append(parsed)
    if len(out) > MAX_COMPANIES:
        _warn(f"watch_companies lists {len(out)} boards; polling only the first "
              f"{MAX_COMPANIES}.")
        out = out[:MAX_COMPANIES]
    return out


def title_filter(terms: list[str]) -> list[list[str]]:
    """Each search term as the list of whole words a title must ALL contain.

    One keyword hit is far too loose for a company board — "software
    documentation" would keep every Software Engineer. So a title passes only
    when it contains every non-stopword token of at least one term (or the term
    verbatim). A single-word term like "documentation" therefore matches any
    title carrying that word, which is how to widen the net deliberately."""
    out: list[list[str]] = []
    for term in terms:
        tokens = [t for t in re.findall(r"[a-z0-9+#]+", term.lower())
                  if len(t) >= 2 and t not in heuristic.STOPWORDS]
        if tokens:
            out.append(tokens)
    return out


def _title_matches(title: object, filters: list[list[str]]) -> bool:
    if not filters:
        return True
    words = set(re.findall(r"[a-z0-9+#]+", str(title or "").lower()))
    return any(all(token in words for token in tokens) for tokens in filters)


def _company_from_slug(slug: str) -> str:
    return re.sub(r"[-_.]+", " ", slug).strip().title()


def _iso_from_millis(value: object) -> str:
    """Lever's createdAt is epoch milliseconds (as a number or a digit string)."""
    try:
        millis = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    if millis <= 0 or millis > 4_102_444_800_000:  # past year 2100: not a date
        return ""
    try:
        return datetime.fromtimestamp(millis / 1000, tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _greenhouse(slug: str) -> Iterator[dict]:
    data = fetch_json(GREENHOUSE_API.format(slug=quote(slug, safe="")))
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ValueError("unexpected response shape")
    for row in data["jobs"][:MAX_ROWS_PER_COMPANY]:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        location = row.get("location")
        yield {
            "source": "ATS/Greenhouse",
            "title": row.get("title"),
            "company": row.get("company_name") or _company_from_slug(slug),
            "location": (location.get("name") if isinstance(location, dict) else "") or "",
            "url": row.get("absolute_url"),
            # content=false: the posting page is server-rendered, so the fetch
            # stage reads the full ad without a per-job API call here.
            "description": "",
            "date": row.get("first_published") or row.get("updated_at"),
        }


def _ashby(slug: str) -> Iterator[dict]:
    data = fetch_json(ASHBY_API.format(slug=quote(slug, safe="")))
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ValueError("unexpected response shape")
    for row in data["jobs"][:MAX_ROWS_PER_COMPANY]:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        if row.get("isListed") is False:
            continue
        location = str(row.get("location") or "").strip()
        if row.get("isRemote") is True:
            location = f"{location} — Remote" if location else "Remote"
        yield {
            "source": "ATS/Ashby",
            "title": row.get("title"),
            "company": _company_from_slug(slug),
            "location": location,
            "url": row.get("jobUrl") or row.get("applyUrl"),
            # The posting page is a JS app; the API's plain text is the ad.
            "description": row.get("descriptionPlain") or row.get("descriptionHtml"),
            "date": row.get("publishedAt"),
        }


def _lever(slug: str) -> Iterator[dict]:
    data = fetch_json(LEVER_API.format(slug=quote(slug, safe="")))
    if not isinstance(data, list):
        raise ValueError("unexpected response shape")
    for row in data[:MAX_ROWS_PER_COMPANY]:
        if not isinstance(row, dict) or not row.get("text"):
            continue
        categories = row.get("categories")
        location = ""
        if isinstance(categories, dict):
            location = str(categories.get("location") or "").strip()
        if str(row.get("workplaceType") or "").lower() == "remote":
            location = f"{location} — Remote" if location else "Remote"
        yield {
            "source": "ATS/Lever",
            "title": row.get("text"),
            "company": _company_from_slug(slug),
            "location": location,
            "url": row.get("hostedUrl") or row.get("applyUrl"),
            "description": row.get("descriptionPlain") or row.get("description"),
            "date": _iso_from_millis(row.get("createdAt")),
        }


_COLLECTORS = {"greenhouse": _greenhouse, "ashby": _ashby, "lever": _lever}


def collect_ats(conf) -> Iterator[dict]:
    """Every watched board, title-filtered. One bad board warns and is skipped."""
    boards = _watchlist(conf)
    keywords = title_filter(search_terms(conf))
    if boards:
        print(f"  Watching {len(boards)} company board(s).", flush=True)
    for ats, slug in boards:
        kept = total = 0
        try:
            for row in _COLLECTORS[ats](slug):
                total += 1
                if _title_matches(row.get("title"), keywords):
                    kept += 1
                    yield row
        except Exception as exc:  # noqa: BLE001 — one board must not stop the rest
            _warn(f"{ats}:{slug} failed: {exc!r}")
            continue
        print(f"  {ats}:{slug}: {kept}/{total} title(s) match your search terms.",
              flush=True)
