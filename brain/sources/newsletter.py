"""Job-roundup newsletters as a source: every posting LINKED from a post.

`extra_rss` treats each feed entry as one job. That is wrong for a newsletter
like "Writing and documentation jobs — US openings", where one entry is a
roundup of fifty postings: the judge would score the newsletter itself and
every job inside it would be lost. `newsletter_feeds` in config.json lists
feeds whose entries are roundups; this adapter reads each recent entry's body
and yields one row per job link in it (see joblinks.py for what counts).

Where the body comes from: most feeds (Substack included) ship the full post
as content:encoded, so no page fetch is needed. A feed that only carries a
teaser falls back to fetching the entry's own page — through the same SSRF
guard as every other fetch — and reading the links out of that.

Trust: the feed URL is user-written; the feed body, every entry, every page
and every link in them are hostile. Bytes come through fetch_feed_bytes /
fetch_url_safe, the parser is handed bytes (never a URL), links are only
candidates for the guarded fetch stage, and a bad feed fails only itself.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator

import fetch

from . import joblinks
from .rss import entry_date

MAX_ENTRIES_PER_FEED = 10        # newest roundups; older ones are stale jobs
MIN_BODY_CHARS = 400             # below this the "body" is a teaser: fetch the page
MAX_JOBS_PER_FEED = 500


def _warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr, flush=True)


def _entry_body(entry) -> str:
    content = entry.get("content")
    if isinstance(content, list) and content:
        value = content[0].get("value") if isinstance(content[0], dict) else None
        if isinstance(value, str) and value.strip():
            return value
    return str(entry.get("summary") or entry.get("description") or "")


def _body_or_page(entry) -> str:
    body = _entry_body(entry)
    if len(body) >= MIN_BODY_CHARS:
        return body
    link = entry.get("link")
    if isinstance(link, str) and link:
        response = fetch.fetch_url_safe(link, accept="text/html")
        if response is not None and "html" in response.headers.get("Content-Type", "").lower():
            return response.content.decode("utf-8", errors="replace")
    return body


def scrape_newsletter(feed_url: str) -> Iterator[dict]:
    """One roundup feed. Yields nothing on any error (logged)."""
    try:
        import feedparser  # lazy: only feed sources pull this dependency
        print(f"  Newsletter: {feed_url}...", flush=True)
        raw = fetch.fetch_feed_bytes(feed_url)
        if not raw:
            _warn(f"Newsletter feed unreachable, blocked, or not a feed: {feed_url!r}")
            return
        feed = feedparser.parse(raw)
        if not feed.entries:
            _warn(f"Newsletter feed parsed but has no entries: {feed_url!r}")
            return
        label = str(feed.feed.get("title") or feed_url)[:60]
        seen: set[str] = set()
        sent = 0
        for entry in feed.entries[:MAX_ENTRIES_PER_FEED]:
            date = entry_date(entry)
            for link in joblinks.extract_job_links(_body_or_page(entry)):
                if sent >= MAX_JOBS_PER_FEED:
                    return
                url = link["url"]
                if url in seen:
                    continue
                seen.add(url)
                title, company = joblinks.split_title_company(link["text"])
                if not title:
                    # A bare URL with no anchor text: nothing to call it.
                    continue
                sent += 1
                yield {
                    "source": f"Newsletter/{label}",
                    "title": title,
                    "company": company or joblinks.company_from_url(url),
                    # Newsletters put the location right after the link.
                    "location": link["context"].strip(" —–-|"),
                    "url": url,
                    "description": "",
                    "date": date,
                }
    except Exception as e:  # noqa: BLE001 — a bad feed is non-fatal
        _warn(f"Newsletter feed failed ({feed_url!r}): {e!r}")


def collect_newsletters(conf) -> Iterator[dict]:
    for feed_url in getattr(conf, "newsletter_feeds", None) or []:
        yield from scrape_newsletter(feed_url)
