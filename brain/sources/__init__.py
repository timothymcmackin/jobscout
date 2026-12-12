"""Registry-driven job sourcing with per-board failure isolation and health.

Every source is wrapped so one bad board (a format change, a timeout, a dead
feed) logs a warning and is skipped — a run never crashes on a source. Every
yielded row is hostile: normalize_job caps and validates it here before anything
downstream sees it.

Boards are collected CONCURRENTLY (a small thread pool): the JobSpy pass alone
is minutes of paced calls, while every API/feed board is a second or two, so
running them side by side makes the scrape take about as long as its slowest
member instead of the sum. Each board's rows are gathered in its own worker
and folded into the result — and into HEALTH — in registry order on the main
thread, so output and health are deterministic whatever the finishing order.
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .base import Job, SourceSpec, normalize_job
from .registry import SOURCE_BY_KEY, SOURCES

MAX_RESULTS_PER_SOURCE = 10_000
# Concurrent boards. Each is one HTTP client at a time; JobSpy paces itself.
MAX_WORKERS = 6

# --- per-run source health ----------------------------------------------------
# A dead board does not raise — it just yields less. A feed URL that now serves
# an HTML page, or an API that renamed a field, produces a clean-looking run
# that quietly returns nothing, and reading the code can't catch that: the code
# is correct, the world moved. Counting what each source ACTUALLY produced is
# what makes the difference visible. collect() fills HEALTH; run.py prints it.
HEALTH: list[dict] = []
# Below this share of rows carrying a company name, a source is reported as
# degraded. An empty company is not cosmetic: it disables company-based dedup
# and rejection feedback for every row that source produces.
MIN_COMPANY_RATE = 0.5


def _warn(message: str) -> None:
    print(f"  ! {message}", file=sys.stderr, flush=True)


def _record_health(source: SourceSpec, usable: int, invalid: int, with_company: int) -> None:
    """Log one enabled source's yield, and warn NOW if it looks broken."""
    problem = ""
    if usable == 0:
        problem = "produced NO usable rows"
    elif (with_company / usable) < MIN_COMPANY_RATE:
        problem = f"{usable - with_company}/{usable} rows carry no company name"
    HEALTH.append({"key": source.key, "label": source.label, "rows": usable,
                   "invalid": invalid, "with_company": with_company, "problem": problem})
    if problem:
        _warn(f"{source.label} looks DEGRADED: {problem}")


def degraded() -> list[dict]:
    """The sources this run flagged. Empty when everything pulled its weight."""
    return [h for h in HEALTH if h["problem"]]


def health_summary() -> str:
    """One block for the end of the scrape: which enabled sources are working
    and which are silently dead."""
    if not HEALTH:
        return "Source health: no sources ran."
    bad = degraded()
    lines = [f"Source health: {len(HEALTH)} source(s) ran, {len(bad)} degraded."]
    # Degraded first, then by yield — the thing to act on leads.
    for h in sorted(HEALTH, key=lambda x: (not x["problem"], -x["rows"])):
        invalid = f", {h['invalid']} invalid" if h["invalid"] else ""
        note = f"   <-- {h['problem']}" if h["problem"] else ""
        lines.append(f"  {'!' if h['problem'] else ' '} {h['label'][:28]:28} "
                     f"{h['rows']:>5} row(s), {h['with_company']:>5} with a company"
                     f"{invalid}{note}")
    if bad:
        lines.append("  A degraded source is usually a feed URL that now answers 200 "
                     "with an HTML page, or an API that renamed a field. Check it: "
                     "brain/run.py --check-sources")
    # LinkedIn shares one health row with the other JobSpy boards, so a
    # rate-limited LinkedIn can hide behind their yield; report it on its own line.
    from .jobspy import rate_limit_note
    note = rate_limit_note()
    if note:
        lines.append(f"  ! {note}")
    return "\n".join(lines)


@dataclass
class _Yield:
    """What one board produced, gathered in its worker."""
    jobs: list[Job] = field(default_factory=list)
    invalid: int = 0
    with_company: int = 0


def _collect_one(source: SourceSpec, conf) -> _Yield:
    """Drain one adapter, normalizing every hostile row. Never raises: a
    failure mid-stream keeps the rows already gathered and logs the error."""
    out = _Yield()
    collected = 0
    rows = None
    print(f"=== {source.label} ===", flush=True)
    try:
        rows = iter(source.collect(conf))
        for raw in rows:
            collected += 1
            job = normalize_job(raw, source.label)
            if job is None:
                out.invalid += 1
            else:
                out.jobs.append(job)
                if job["company"].strip():
                    out.with_company += 1
            if collected >= MAX_RESULTS_PER_SOURCE:
                _warn(f"{source.label} reached the "
                      f"{MAX_RESULTS_PER_SOURCE}-row cap; stopping")
                break
    except Exception as exc:  # noqa: BLE001 -- one board must not stop a run
        _warn(f"{source.label} failed: {exc!r}")
    finally:
        close = getattr(rows, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 -- cleanup cannot stop the run
                pass
    if out.invalid:
        _warn(f"{source.label} skipped {out.invalid} invalid row(s)")
    return out


def _enabled(conf) -> list[SourceSpec]:
    """The sources this run collects, in registry order, one per collector."""
    enabled: list[SourceSpec] = []
    seen_collectors: set[int] = set()
    for source in SOURCES:
        if not conf.source_on(source.key):
            continue
        if source.active is not None and not source.active(conf):
            continue
        collector_id = id(source.collect)
        if collector_id in seen_collectors:
            continue
        seen_collectors.add(collector_id)
        enabled.append(source)
    return enabled


def collect(conf) -> list[Job]:
    """Run enabled registry adapters concurrently and normalize their hostile
    output. Rows and health are folded in REGISTRY order, not finishing order."""
    jobs: list[Job] = []
    HEALTH.clear()
    enabled = _enabled(conf)
    if not enabled:
        return jobs
    workers = max(1, min(MAX_WORKERS, len(enabled)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jobscout-src") as pool:
        results = list(pool.map(lambda s: _collect_one(s, conf), enabled))
    for source, produced in zip(enabled, results):
        jobs.extend(produced.jobs)
        _record_health(source, len(produced.jobs), produced.invalid, produced.with_company)
    return jobs


def deduplicate(jobs: list[dict]) -> list[dict]:
    """Drop duplicate postings by URL, then by title+company when both exist.

    A title without a company is not a stable identity: unrelated feeds often
    publish the same generic title, so their distinct URLs must remain visible.
    """
    seen_urls: set[str] = set()
    seen_keys: set[str] = set()
    out: list[dict] = []
    for job in jobs:
        url = (job.get("url") or "").strip().rstrip("/")
        title = (job.get("title") or "").lower().strip()
        company = (job.get("company") or "").lower().strip()
        key = f"{title}|{company}" if title and company else ""
        if url and url in seen_urls:
            continue
        if key and key in seen_keys:
            continue
        if url:
            seen_urls.add(url)
        if key:
            seen_keys.add(key)
        out.append(job)
    return out


__all__ = [
    "HEALTH",
    "Job",
    "MAX_RESULTS_PER_SOURCE",
    "MAX_WORKERS",
    "MIN_COMPANY_RATE",
    "SOURCE_BY_KEY",
    "SOURCES",
    "SourceSpec",
    "collect",
    "deduplicate",
    "degraded",
    "health_summary",
    "normalize_job",
]
