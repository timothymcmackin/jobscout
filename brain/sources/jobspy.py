"""Indeed, LinkedIn, Glassdoor, ZipRecruiter and Google Jobs adapters backed by
python-jobspy.

One adapter serves five registry keys so each board can be toggled
independently while keeping the query-major call order. Every JobSpy call is
individually wrapped: one bad query/site/location logs a warning and is
skipped — a run never crashes on a board.

Board quirks the call shape works around:
  * Google Jobs ignores `search_term`/`location` and needs one natural-language
    `google_search_term` ("technical writer jobs remote in united states").
  * Glassdoor reuses Indeed's `country_indeed` to pick its national site.
  * ZipRecruiter covers the US and Canada only; elsewhere it yields nothing
    (logged, not fatal).
  * LinkedIn rate-limits its anonymous (guest) search endpoint and answers HTTP
    429 when called too often. JobSpy swallows that error (it only logs it and
    returns no jobs), so this module listens to JobSpy's LinkedIn logger to
    notice a 429, paces LinkedIn calls further apart than the other boards',
    retries a rate-limited search once after a longer wait, and counts the
    searches that still failed.
"""

from __future__ import annotations

import logging
import random
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timezone

JOBSPY_SITES = ("indeed", "linkedin", "glassdoor", "zip_recruiter", "google")
JOBSPY_LABELS = {
    "indeed": "Indeed", "linkedin": "LinkedIn", "glassdoor": "Glassdoor",
    "zip_recruiter": "ZipRecruiter", "google": "Google Jobs",
}
RESULTS_WANTED = 15
HOURS_OLD = 168                  # the widest window: one week (first run, or a long gap)
MIN_HOURS_OLD = 24               # never narrower than a day: boards date coarsely
OVERLAP_HOURS = 6                # re-cover the tail of the previous window
JOBSPY_PAUSE = 2                 # politeness between JobSpy calls (non-LinkedIn boards)
LINKEDIN_PAUSE = (8, 12)         # seconds, randomized: LinkedIn 429s at a 2s pace
LINKEDIN_RETRY_WAIT = 60         # seconds to back off before retrying a 429'd search
MAX_EXTRA_LOCATIONS = 40         # each adds queries×sites scrape calls — bound the run
                                 # (high enough to hold an expanded region like "EU")

# Per-run LinkedIn rate-limit tally, reset at the start of collect_jobspy().
# "searches" counts LinkedIn calls; "failed" lists the (term, location) pairs
# that were still rate-limited after the retry.
LINKEDIN_RATE_LIMIT: dict = {"searches": 0, "failed": []}

# Region aliases: a user can type "EU" instead of listing the member countries.
# Names match JobSpy's accepted country strings exactly (it rejects "EU" itself).
_EU_COUNTRIES = (
    "austria", "belgium", "bulgaria", "croatia", "cyprus", "czechia", "denmark",
    "estonia", "finland", "france", "germany", "greece", "hungary", "ireland",
    "italy", "latvia", "lithuania", "luxembourg", "malta", "netherlands", "poland",
    "portugal", "romania", "slovakia", "slovenia", "spain", "sweden",
)
REGION_ALIASES = {
    "eu": _EU_COUNTRIES,
    "e.u.": _EU_COUNTRIES,
    "european union": _EU_COUNTRIES,
    # "Europe" goes a bit wider than the political EU (still JobSpy-valid names).
    "europe": _EU_COUNTRIES + ("uk", "switzerland", "norway"),
}


def _warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr, flush=True)


def lookback_hours(last_run: datetime | None, now: datetime | None = None) -> int:
    """How far back to ask the boards: the gap since the last scrape plus an
    overlap, clamped to [MIN_HOURS_OLD, HOURS_OLD]. No last run = the full week.
    Idempotency (state.already_scored + dashboard exclusion) makes the overlap
    free, and a narrow window is what lets the candidate cap stop binding."""
    if last_run is None:
        return HOURS_OLD
    now = now or datetime.now(timezone.utc)
    if last_run.tzinfo is None:
        last_run = last_run.replace(tzinfo=timezone.utc)
    gap = (now - last_run).total_seconds() / 3600
    if gap < 0:
        return HOURS_OLD  # clock went backwards: don't trust it, be generous
    return int(max(MIN_HOURS_OLD, min(HOURS_OLD, gap + OVERLAP_HOURS)))


def _hours_old(conf) -> int:
    """The window for this run: a positive `lookback_hours` on the config (set
    by run.py from the last-run state or --hours), else the full week."""
    hours = getattr(conf, "lookback_hours", 0)
    if isinstance(hours, int) and not isinstance(hours, bool) and 0 < hours <= HOURS_OLD:
        return hours
    return HOURS_OLD


class _RateLimitWatcher(logging.Handler):
    """Attached to JobSpy's LinkedIn logger for one call; notes any 429 it logs.
    JobSpy reports a 429 two ways: "429 Response - Blocked ..." for a direct
    answer, and "... too many 429 error responses" once its own retries run out."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.hit = False

    def emit(self, record: logging.LogRecord) -> None:
        if "429" in record.getMessage():
            self.hit = True


def _scrape_once(scrape_jobs, kwargs: dict, site: str) -> tuple[list, bool]:
    """Run one JobSpy call; return its rows and whether LinkedIn rate-limited it."""
    watcher = _RateLimitWatcher()
    logger = logging.getLogger("JobSpy:LinkedIn")
    if site == "linkedin":
        logger.addHandler(watcher)
    try:
        df = scrape_jobs(**kwargs)
    finally:
        logger.removeHandler(watcher)
    return [r for _, r in df.iterrows()], watcher.hit


def pause_after(site: str) -> None:
    """Wait before the next board call. LinkedIn gets a longer, randomized gap."""
    if site == "linkedin":
        time.sleep(random.uniform(*LINKEDIN_PAUSE))
    else:
        time.sleep(JOBSPY_PAUSE)


def rate_limit_note() -> str:
    """One warning line if LinkedIn rate-limited searches this run, else ""."""
    failed = LINKEDIN_RATE_LIMIT["failed"]
    if not failed:
        return ""
    return (f"LinkedIn rate-limited {len(failed)} of {LINKEDIN_RATE_LIMIT['searches']} "
            f"search(es) even after a retry; those searches returned no LinkedIn jobs. "
            f"Running again later usually works (see README: Job boards).")


def scrape_jobspy(search_term: str, site: str, country: str, city: str,
                  is_remote: bool, location_override: str | None = None,
                  hours_old: int = HOURS_OLD) -> Iterator[dict]:
    """One JobSpy query against one site. Yields nothing on any error (logged).
    A LinkedIn search that comes back rate-limited (429) is retried once after
    LINKEDIN_RETRY_WAIT seconds; if it still fails, it is tallied for the report."""
    if site not in JOBSPY_SITES:
        _warn(f"Unsupported JobSpy site: {site}")
        return
    location = location_override or (f"{city}, {country}" if city else country)
    tag = location_override or (location or "anywhere")
    try:
        from jobspy import scrape_jobs  # imported lazily so non-brain code needs no dep
        print(f"  JobSpy [{site}] \"{search_term}\" ({tag}, last {hours_old}h)...", flush=True)
        kwargs: dict = {
            "site_name": [site],
            "search_term": search_term,
            "results_wanted": RESULTS_WANTED,
            "hours_old": hours_old,
            "description_format": "markdown",
        }
        if is_remote:
            kwargs["is_remote"] = True
        if location:
            kwargs["location"] = location
        # Indeed and Glassdoor need a country to pick their national site;
        # LinkedIn and ZipRecruiter ignore it.
        if site in ("indeed", "glassdoor") and country:
            kwargs["country_indeed"] = country
        if site == "google":
            kwargs["google_search_term"] = google_query(search_term, location, is_remote)
        rows, limited = _scrape_once(scrape_jobs, kwargs, site)
        if site == "linkedin":
            LINKEDIN_RATE_LIMIT["searches"] += 1
            if limited:
                print(f"  LinkedIn rate-limited this search; waiting "
                      f"{LINKEDIN_RETRY_WAIT}s and retrying once...", flush=True)
                time.sleep(LINKEDIN_RETRY_WAIT)
                retry_rows, limited = _scrape_once(scrape_jobs, kwargs, site)
                if len(retry_rows) >= len(rows):
                    rows = retry_rows
                if limited:
                    LINKEDIN_RATE_LIMIT["failed"].append((search_term, tag))
                    _warn(f"LinkedIn still rate-limited for {search_term!r} ({tag!r}); "
                          f"skipping it this run.")
        for r in rows:
            loc = str(r.get("location", "") or "").strip()
            yield {
                "source": f"JobSpy/{site}",
                "title": r.get("title"),
                "company": r.get("company"),
                "location": loc or ("Remote" if is_remote else location),
                "url": r.get("job_url"),
                "description": r.get("description"),
                "date": r.get("date_posted"),
            }
    except Exception as e:  # noqa: BLE001 — any source failure is non-fatal
        _warn(f"JobSpy [{site}] failed for {search_term!r} ({tag!r}): {e!r}")


def google_query(search_term: str, location: str, is_remote: bool) -> str:
    """The one natural-language string Google Jobs searches on. JobSpy passes it
    through verbatim, so it has to carry the role, the place and the remote
    intent itself — the structured kwargs are ignored for this site."""
    parts = [search_term.strip(), "jobs"]
    if is_remote:
        parts.append("remote")
    if location:
        parts.append(f"in {location}")
    return " ".join(p for p in parts if p)


def expand_locations(locations: list[str]) -> list[str]:
    """Expand region aliases ("EU" → the member countries JobSpy supports) and
    de-duplicate case-insensitively, preserving order. Unknown entries pass
    through unchanged — JobSpy validates them and skips any it doesn't recognise."""
    out: list[str] = []
    seen: set[str] = set()
    for entry in locations:
        e = entry.strip()
        if not e:
            continue
        expanded = REGION_ALIASES.get(e.lower())
        if expanded is not None:
            _warn(f"'{e}' expands to {len(expanded)} countries — this makes the "
                  f"run longer.")
        for loc in (expanded or (e,)):
            key = loc.lower()
            if key not in seen:
                seen.add(key)
                out.append(loc)
    return out


def _extra_locations(conf, sites: list[str]) -> Iterator[dict]:
    """The profile's queries against the extra locations the user listed —
    additional countries or a region alias from onboarding (e.g. "Mexico", "EU")
    or free-form places from advanced config (e.g. "Berlin, Germany").

    Each entry drives its OWN Indeed national domain (the part after the last
    comma, so "Berlin, Germany" → Germany; a bare entry is the country itself) —
    NOT the primary country. Passing the primary country was a bug: every extra
    country then searched the primary country's Indeed instead of its own."""
    search = conf.search
    is_remote = search.remote_preference == "remote-only"
    locations = expand_locations(conf.extra_jobspy_locations)
    if len(locations) > MAX_EXTRA_LOCATIONS:
        _warn(f"{len(locations)} extra locations given; searching only the first "
              f"{MAX_EXTRA_LOCATIONS} (raise MAX_EXTRA_LOCATIONS to change).")
        locations = locations[:MAX_EXTRA_LOCATIONS]
    total_calls = len(locations) * len(search.queries) * len(sites)
    if total_calls:
        print(f"  Extra market plan: {len(locations)} location(s) × "
              f"{len(search.queries)} search term(s) × {len(sites)} boards "
              f"= {total_calls} board calls.", flush=True)
    for loc_i, loc in enumerate(locations, 1):
        print(f"  Extra market {loc_i}/{len(locations)}: {loc}", flush=True)
        # Indeed's national domain comes from the entry itself: the last non-empty
        # comma segment ("Berlin, Germany" → Germany; "Mexico," → Mexico); never
        # let a stray comma leak back in as the country.
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        country = parts[-1] if parts else ""
        for query in search.queries:
            for site in sites:
                yield from scrape_jobspy(query, site, country, "", is_remote,
                                         location_override=loc, hours_old=_hours_old(conf))
                pause_after(site)


def collect_jobspy(conf) -> Iterator[dict]:
    """Primary-market pass, then any extra markets — query-major, per-site toggles."""
    LINKEDIN_RATE_LIMIT["searches"] = 0
    LINKEDIN_RATE_LIMIT["failed"] = []
    sites = [site for site in JOBSPY_SITES if conf.source_on(site)]
    if not sites:
        return
    search = conf.search
    is_remote = search.remote_preference == "remote-only"

    hours = _hours_old(conf)
    base_calls = len(search.queries) * len(sites)
    print(f"  Search plan: {len(search.queries)} search term(s) × "
          f"{len(sites)} board(s) = {base_calls} board calls, "
          f"postings from the last {hours}h.", flush=True)
    if base_calls:
        pace = f"JobScout waits {JOBSPY_PAUSE}s between calls"
        if "linkedin" in sites:
            pace += (f" and {LINKEDIN_PAUSE[0]}-{LINKEDIN_PAUSE[1]}s after a "
                     f"LinkedIn call (LinkedIn blocks faster searching)")
        print(f"  Each board call asks for up to {RESULTS_WANTED} recent jobs; "
              f"{pace}.", flush=True)
    for query in search.queries:
        for site in sites:
            yield from scrape_jobspy(query, site, search.country, search.city, is_remote,
                                     hours_old=hours)
            pause_after(site)

    if conf.extra_jobspy_locations:
        yield from _extra_locations(conf, sites)

    note = rate_limit_note()
    if note:
        _warn(note)
