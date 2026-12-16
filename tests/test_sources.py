"""Source registry, streaming adapters, normalization, and failure isolation."""

import contextlib
import io
import json
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pathsetup  # noqa: F401
import config as C
import fetch as F
import sources as SRC
from sources import arbeitnow as ARBEITNOW
from sources import ats as ATS
from sources import base as BASE
from sources import himalayas as HIMALAYAS
from sources import hn_jobs as HN_JOBS
from sources import http as HTTP
from sources import jobicy as JOBICY
from sources import joblinks as JL
from sources import jobspy as JOBSPY
from sources import newsletter as NL
from sources import remoteok as REMOTEOK
from sources import remotive as REMOTIVE
from sources import wordsnlogic as WNL
from sources import rss as RSS
from sources import working_nomads as WN
from sources import wwr as WWR
from sources.registry import SOURCE_BY_KEY, SOURCE_KEYS, SOURCES


@contextlib.contextmanager
def quiet():
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        yield buffer


def _conf(source_on=lambda _name: True, **fields):
    return types.SimpleNamespace(source_on=source_on, **fields)


class TestNormalizeJob(unittest.TestCase):
    def test_caps_hostile_fields(self):
        row = SRC.normalize_job({
            "source": "s" * 1_000,
            "title": "t" * 1_000,
            "company": "c" * 1_000,
            "location": "l" * 1_000,
            "url": "https://example.com/job/1",
            "description": "d" * 9_999,
            "date": "2" * 1_000,
        })
        self.assertIsNotNone(row)
        self.assertLessEqual(len(row["source"]), BASE.SOURCE_CAP)
        self.assertLessEqual(len(row["title"]), BASE.TITLE_CAP)
        self.assertLessEqual(len(row["company"]), BASE.TITLE_CAP)
        self.assertLessEqual(len(row["location"]), BASE.TITLE_CAP)
        self.assertLessEqual(len(row["description"]), BASE.DESC_CAP)
        self.assertLessEqual(len(row["date"]), BASE.DATE_CAP)

    def test_blank_location_and_source_use_defaults(self):
        row = SRC.normalize_job({
            "title": "Analyst",
            "url": "https://example.com/job/1",
            "location": "",
        }, "Test board")
        self.assertEqual(row["location"], "Unspecified")
        self.assertEqual(row["source"], "Test board")

    def test_dates_are_preserved_as_iso_text(self):
        first = SRC.normalize_job({
            "title": "Analyst", "url": "https://example.com/1",
            "date": date(2026, 7, 10),
        })
        second = SRC.normalize_job({
            "title": "Editor", "url": "https://example.com/2",
            "date": datetime(2026, 7, 10, 9, 30),
        })
        self.assertEqual(first["date"], "2026-07-10")
        self.assertEqual(second["date"], "2026-07-10T09:30:00")

    def test_non_finite_float_fields_are_missing_not_text(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                row = SRC.normalize_job({
                    "title": "Analyst", "company": value,
                    "url": "https://example.com/1",
                })
                self.assertEqual(row["company"], "")

    def test_rejects_malformed_or_unsafe_urls(self):
        invalid_urls = (
            "file:///tmp/x",
            "not a URL",
            "https://[invalid",
            "https://user:pass@example.com/job",
            "https://\ud800.example/job",
        )
        self.assertIsNone(SRC.normalize_job({"url": "https://example.com/1"}))
        for url in invalid_urls:
            with self.subTest(url=repr(url)):
                self.assertIsNone(SRC.normalize_job({"title": "Analyst", "url": url}))

    def test_rejects_oversized_url_instead_of_truncating_it(self):
        url = "https://example.com/" + "a" * BASE.URL_CAP
        self.assertIsNone(SRC.normalize_job({"title": "Analyst", "url": url}))

    def test_mapping_with_raising_getter_fails_only_that_row(self):
        class ExplodingMapping(dict):
            def get(self, _key, _default=None):
                raise RuntimeError("hostile getter")

        self.assertIsNone(SRC.normalize_job(ExplodingMapping()))


class TestDeduplicate(unittest.TestCase):
    def test_dedup_by_url_ignoring_trailing_slash(self):
        jobs = [
            {"url": "https://x.com/job/1", "title": "A", "company": "C"},
            {"url": "https://x.com/job/1/", "title": "A2", "company": "C2"},
        ]
        self.assertEqual(len(SRC.deduplicate(jobs)), 1)

    def test_dedup_by_title_company_when_no_url(self):
        jobs = [
            {"url": "", "title": "Backend Eng", "company": "Acme"},
            {"url": "", "title": "backend eng", "company": "ACME"},
        ]
        self.assertEqual(len(SRC.deduplicate(jobs)), 1)

    def test_distinct_empty_title_company_rows_are_kept(self):
        jobs = [
            {"url": "https://x.com/1", "title": "", "company": ""},
            {"url": "https://x.com/2", "title": "", "company": ""},
        ]
        self.assertEqual(len(SRC.deduplicate(jobs)), 2)

    def test_companyless_same_title_jobs_with_distinct_urls_are_kept(self):
        jobs = [
            {"url": "https://x.com/1", "title": "Software Engineer", "company": ""},
            {"url": "https://x.com/2", "title": "Software Engineer", "company": ""},
        ]
        self.assertEqual(len(SRC.deduplicate(jobs)), 2)


class TestRegistry(unittest.TestCase):
    def _collect_with(self, specs, enabled=lambda _name: True):
        original = SRC.SOURCES
        SRC.SOURCES = specs
        try:
            with quiet():
                return SRC.collect(_conf(source_on=enabled))
        finally:
            SRC.SOURCES = original

    def test_keys_are_unique(self):
        self.assertEqual(len(SOURCES), len(SOURCE_BY_KEY))

    def test_boards_have_independent_keys(self):
        self.assertIn("indeed", SOURCE_BY_KEY)
        self.assertIn("linkedin", SOURCE_BY_KEY)
        self.assertNotIn("jobspy", SOURCE_BY_KEY)

    def test_all_sources_off_touches_no_adapter(self):
        with quiet():
            self.assertEqual(SRC.collect(_conf(source_on=lambda _name: False)), [])

    def test_only_enabled_adapter_runs(self):
        calls: list[str] = []

        def first(_conf):
            calls.append("first")
            return [{"title": "Analyst", "url": "https://example.com/1"}]

        def second(_conf):
            calls.append("second")
            return [{"title": "Editor", "url": "https://example.com/2"}]

        rows = self._collect_with(
            (SRC.SourceSpec("first", "First", first),
             SRC.SourceSpec("second", "Second", second)),
            enabled=lambda name: name == "second",
        )
        self.assertEqual(calls, ["second"])
        self.assertEqual([row["title"] for row in rows], ["Editor"])

    def test_inactive_source_is_skipped_without_health_entry(self):
        # `active` says "not set up for this config" (e.g. no RSS feeds listed):
        # skipped entirely, never flagged as degraded.
        def never_runs(_conf):
            raise AssertionError("inactive source must not be collected")

        rows = self._collect_with((SRC.SourceSpec(
            "rss", "User RSS feeds", never_runs, active=lambda _c: False),))
        self.assertEqual(rows, [])
        self.assertEqual(SRC.HEALTH, [])

    def test_shared_collector_runs_once_for_two_board_keys(self):
        calls: list[str] = []

        def shared(_conf):
            calls.append("shared")
            return [{"title": "Analyst", "url": "https://example.com/1"}]

        rows = self._collect_with((
            SRC.SourceSpec("indeed", "JobSpy", shared),
            SRC.SourceSpec("linkedin", "JobSpy", shared),
        ))
        self.assertEqual(calls, ["shared"])
        self.assertEqual(len(rows), 1)

    def test_broken_stream_does_not_stop_following_source(self):
        def broken(_conf):
            yield {"title": "First", "url": "https://example.com/1"}
            raise RuntimeError("boom")

        def healthy(_conf):
            yield {"title": "Second", "url": "https://example.com/2"}

        rows = self._collect_with((
            SRC.SourceSpec("broken", "Broken", broken),
            SRC.SourceSpec("healthy", "Healthy", healthy),
        ))
        self.assertEqual([row["title"] for row in rows], ["First", "Second"])

    def test_hostile_mapping_is_skipped_and_stream_continues(self):
        class ExplodingMapping(dict):
            def get(self, _key, _default=None):
                raise RuntimeError("hostile getter")

        def collector(_conf):
            yield ExplodingMapping()
            yield {"title": "Analyst", "url": "https://example.com/2"}

        rows = self._collect_with((SRC.SourceSpec("one", "One", collector),))
        self.assertEqual([row["title"] for row in rows], ["Analyst"])

    def test_boards_run_concurrently_but_fold_in_registry_order(self):
        import threading
        import time as _time
        started = threading.Barrier(2, timeout=5)   # both boards must be live at once

        def slow(_conf):
            started.wait()
            _time.sleep(0.05)
            yield {"title": "Slow", "company": "S", "url": "https://example.com/slow"}

        def fast(_conf):
            started.wait()
            yield {"title": "Fast", "company": "F", "url": "https://example.com/fast"}

        rows = self._collect_with((SRC.SourceSpec("slow", "Slow", slow),
                                   SRC.SourceSpec("fast", "Fast", fast)))
        # Registry order, not finishing order — for rows AND health.
        self.assertEqual([r["title"] for r in rows], ["Slow", "Fast"])
        self.assertEqual([h["key"] for h in SRC.HEALTH], ["slow", "fast"])

    def test_worker_count_is_bounded(self):
        import threading
        seen: set[str] = set()
        lock = threading.Lock()

        def board(_conf):
            with lock:
                seen.add(threading.current_thread().name)
            yield {"title": "T", "company": "C", "url": "https://example.com/1"}

        specs = tuple(SRC.SourceSpec(f"b{i}", f"B{i}", (lambda i: lambda c: board(c))(i))
                      for i in range(SRC.MAX_WORKERS * 3))
        rows = self._collect_with(specs)
        self.assertEqual(len(rows), SRC.MAX_WORKERS * 3)
        self.assertLessEqual(len(seen), SRC.MAX_WORKERS)
        self.assertTrue(all(name.startswith("jobscout-src") for name in seen))

    def test_result_cap_is_applied_during_iteration(self):
        produced: list[int] = []

        def collector(_conf):
            for index in range(5):
                produced.append(index)
                yield {"title": f"Analyst {index}",
                       "url": f"https://example.com/{index}"}

        original_cap = SRC.MAX_RESULTS_PER_SOURCE
        SRC.MAX_RESULTS_PER_SOURCE = 2
        try:
            rows = self._collect_with((SRC.SourceSpec("one", "One", collector),))
        finally:
            SRC.MAX_RESULTS_PER_SOURCE = original_cap
        self.assertEqual(len(rows), 2)
        self.assertEqual(produced, [0, 1])


class TestSourceHealth(unittest.TestCase):
    """A dead board does not raise — it yields less. HEALTH makes that visible:
    a feed serving an HTML page or an API that renamed a field produces a clean
    run that quietly returns nothing."""

    def _collect_with(self, specs):
        original = SRC.SOURCES
        SRC.SOURCES = specs
        try:
            with quiet():
                SRC.collect(_conf())
        finally:
            SRC.SOURCES = original

    def test_a_source_that_returns_nothing_is_flagged_not_silent(self):
        def dead(_conf):
            return iter(())

        def alive(_conf):
            yield {"title": "Analyst", "company": "Acme", "url": "https://example.com/1"}

        self._collect_with((SRC.SourceSpec("dead", "Dead", dead),
                            SRC.SourceSpec("alive", "Alive", alive)))
        health = {h["key"]: h for h in SRC.HEALTH}
        self.assertEqual(health["dead"]["problem"], "produced NO usable rows")
        self.assertEqual(health["alive"]["problem"], "")
        self.assertEqual([h["key"] for h in SRC.degraded()], ["dead"])
        self.assertIn("Dead", SRC.health_summary())

    def test_rows_without_a_company_are_flagged(self):
        # An empty company silently disables company-based dedup and rejection
        # feedback for every row that source produces.
        def nameless(_conf):
            for index in range(4):
                yield {"title": f"Analyst {index}", "url": f"https://example.com/{index}"}

        self._collect_with((SRC.SourceSpec("nameless", "Nameless", nameless),))
        self.assertEqual(SRC.HEALTH[0]["rows"], 4)
        self.assertEqual(SRC.HEALTH[0]["with_company"], 0)
        self.assertIn("no company name", SRC.HEALTH[0]["problem"])

    def test_health_is_reset_per_run_not_accumulated(self):
        def alive(_conf):
            yield {"title": "Analyst", "company": "Acme", "url": "https://example.com/1"}

        spec = (SRC.SourceSpec("alive", "Alive", alive),)
        self._collect_with(spec)
        self._collect_with(spec)
        self.assertEqual(len(SRC.HEALTH), 1)

    def test_a_disabled_source_is_not_reported_as_degraded(self):
        # Only ENABLED sources are health-checked; an off toggle is a choice,
        # not a fault.
        original = SRC.SOURCES
        SRC.SOURCES = (SRC.SourceSpec("off", "Off", lambda _c: iter(())),)
        try:
            with quiet():
                SRC.collect(_conf(source_on=lambda _name: False))
        finally:
            SRC.SOURCES = original
        self.assertEqual(SRC.HEALTH, [])
        self.assertEqual(SRC.degraded(), [])


class TestJobSpyAdapter(unittest.TestCase):
    def test_jobspy_failure_yields_nothing(self):
        # scrape_jobspy wraps everything; force the lazy import to blow up ->
        # caught, nothing yielded.
        import builtins
        real_import = builtins.__import__

        def fail_import(name, *a, **k):
            if name == "jobspy":
                raise RuntimeError("boom\x1b[31m")
            return real_import(name, *a, **k)

        builtins.__import__ = fail_import
        try:
            with quiet() as output:
                rows = list(JOBSPY.scrape_jobspy("eng", "indeed", "Germany", "", False))
        finally:
            builtins.__import__ = real_import
        self.assertEqual(rows, [])
        self.assertNotIn("\x1b", output.getvalue())
        self.assertIn("\\x1b", output.getvalue())

    def test_unsupported_site_yields_nothing(self):
        with quiet():
            self.assertEqual(list(JOBSPY.scrape_jobspy("eng", "naukri", "", "", False)), [])

    def test_all_five_boards_are_registered_and_called_in_order(self):
        for key in ("indeed", "linkedin", "glassdoor", "zip_recruiter", "google"):
            self.assertIn(key, SOURCE_BY_KEY)
        captured = []
        conf = _conf(
            search=types.SimpleNamespace(remote_preference="remote-only",
                                         queries=["eng"], country="united states", city=""),
            extra_jobspy_locations=[],
        )
        with patch.object(JOBSPY, "scrape_jobspy",
                          lambda q, site, *a, **k: captured.append(site) or []), \
                patch.object(JOBSPY.time, "sleep", lambda *_: None), quiet():
            list(JOBSPY.collect_jobspy(conf))
        self.assertEqual(captured, list(JOBSPY.JOBSPY_SITES))

    def test_per_site_kwargs(self):
        # Google needs a single natural-language query; Glassdoor needs the
        # country like Indeed; LinkedIn/ZipRecruiter get neither.
        seen = {}

        def fake_scrape(**kwargs):
            seen[kwargs["site_name"][0]] = kwargs
            import pandas as pd
            return pd.DataFrame()

        import jobspy
        with patch.object(jobspy, "scrape_jobs", fake_scrape), quiet():
            for site in JOBSPY.JOBSPY_SITES:
                list(JOBSPY.scrape_jobspy("technical writer", site,
                                          "united states", "", True))
        self.assertEqual(seen["google"]["google_search_term"],
                         "technical writer jobs remote in united states")
        self.assertEqual(seen["glassdoor"]["country_indeed"], "united states")
        self.assertEqual(seen["indeed"]["country_indeed"], "united states")
        self.assertNotIn("country_indeed", seen["linkedin"])
        self.assertNotIn("country_indeed", seen["zip_recruiter"])
        self.assertNotIn("google_search_term", seen["indeed"])

    def test_google_query_without_location(self):
        self.assertEqual(JOBSPY.google_query(" api docs ", "", False), "api docs jobs")

    def test_lookback_hours_clamps_gap_plus_overlap(self):
        now = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(JOBSPY.lookback_hours(None, now), JOBSPY.HOURS_OLD)
        three_hours_ago = now - timedelta(hours=3)
        self.assertEqual(JOBSPY.lookback_hours(three_hours_ago, now), JOBSPY.MIN_HOURS_OLD)
        two_days_ago = now - timedelta(hours=48)
        self.assertEqual(JOBSPY.lookback_hours(two_days_ago, now), 48 + JOBSPY.OVERLAP_HOURS)
        a_month_ago = now - timedelta(days=30)
        self.assertEqual(JOBSPY.lookback_hours(a_month_ago, now), JOBSPY.HOURS_OLD)
        # A naive timestamp is read as UTC; a future one (clock skew) is not trusted.
        self.assertEqual(JOBSPY.lookback_hours(now.replace(tzinfo=None) - timedelta(hours=3), now),
                         JOBSPY.MIN_HOURS_OLD)
        self.assertEqual(JOBSPY.lookback_hours(now + timedelta(hours=1), now), JOBSPY.HOURS_OLD)

    def test_window_flows_from_config_to_every_board_call(self):
        seen = []
        conf = _conf(
            search=types.SimpleNamespace(remote_preference="remote-only", queries=["eng"],
                                         country="united states", city=""),
            extra_jobspy_locations=["Canada"], lookback_hours=30,
        )
        with patch.object(JOBSPY, "scrape_jobspy",
                          lambda *a, **k: seen.append(k.get("hours_old")) or []), \
                patch.object(JOBSPY.time, "sleep", lambda *_: None), quiet():
            list(JOBSPY.collect_jobspy(conf))
        self.assertTrue(seen and all(h == 30 for h in seen))
        # No/invalid window on the config -> the full default.
        for bad in (0, -1, 9999, "24", True, None):
            self.assertEqual(JOBSPY._hours_old(_conf(lookback_hours=bad)), JOBSPY.HOURS_OLD)
        self.assertEqual(JOBSPY._hours_old(_conf()), JOBSPY.HOURS_OLD)

    def test_both_sites_off_never_touches_jobspy(self):
        conf = _conf(source_on=lambda _name: False)
        self.assertEqual(list(JOBSPY.collect_jobspy(conf)), [])

    def test_site_toggle_drops_only_that_site(self):
        captured = []
        conf = _conf(
            source_on=lambda name: name == "linkedin",
            search=types.SimpleNamespace(remote_preference="remote-only",
                                         queries=["eng"], country="Germany", city=""),
            extra_jobspy_locations=[],
        )
        with patch.object(JOBSPY, "scrape_jobspy",
                          lambda q, site, *a, **k: captured.append(site) or []), \
                patch.object(JOBSPY.time, "sleep", lambda *_: None), quiet():
            list(JOBSPY.collect_jobspy(conf))
        self.assertEqual(captured, ["linkedin"])

    def test_linkedin_waits_longer_than_indeed(self):
        waits = []
        with patch.object(JOBSPY.time, "sleep", waits.append):
            JOBSPY.pause_after("indeed")
            JOBSPY.pause_after("linkedin")
        self.assertEqual(waits[0], JOBSPY.JOBSPY_PAUSE)
        low, high = JOBSPY.LINKEDIN_PAUSE
        self.assertTrue(low <= waits[1] <= high)


class _FakeFrame:
    """Stands in for the pandas DataFrame JobSpy returns."""

    def __init__(self, rows):
        self._rows = rows

    def iterrows(self):
        return enumerate(self._rows)


class TestLinkedInRateLimit(unittest.TestCase):
    """JobSpy swallows LinkedIn 429s (it logs them and returns no jobs); the
    adapter must notice from the log, retry once, and tally what still failed."""

    def setUp(self):
        JOBSPY.LINKEDIN_RATE_LIMIT["searches"] = 0
        JOBSPY.LINKEDIN_RATE_LIMIT["failed"] = []

    def _run(self, responses, site="linkedin"):
        """responses: one (rows, log_429) pair per scrape_jobs call, in order."""
        calls = []
        waits = []
        queue = list(responses)

        def fake_scrape_jobs(**kwargs):
            calls.append(kwargs)
            rows, log_429 = queue.pop(0)
            if log_429:
                JOBSPY.logging.getLogger("JobSpy:LinkedIn").error(
                    "LinkedIn: Max retries exceeded (Caused by ResponseError("
                    "'too many 429 error responses'))")
            return _FakeFrame(rows)

        fake_module = types.SimpleNamespace(scrape_jobs=fake_scrape_jobs)
        with patch.dict("sys.modules", {"jobspy": fake_module}), \
                patch.object(JOBSPY.time, "sleep", waits.append), quiet():
            out = list(JOBSPY.scrape_jobspy("tech writer", site, "united states",
                                            "", True))
        return out, calls, waits

    def test_429_then_success_retries_once_and_keeps_retry_rows(self):
        job = {"title": "Writer", "company": "Acme", "job_url": "https://x/1"}
        out, calls, waits = self._run([([], True), ([job], False)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(waits, [JOBSPY.LINKEDIN_RETRY_WAIT])
        self.assertEqual([r["url"] for r in out], ["https://x/1"])
        self.assertEqual(JOBSPY.LINKEDIN_RATE_LIMIT["failed"], [])
        self.assertEqual(JOBSPY.rate_limit_note(), "")

    def test_429_twice_is_tallied_and_reported(self):
        out, calls, _ = self._run([([], True), ([], True)])
        self.assertEqual(out, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(JOBSPY.LINKEDIN_RATE_LIMIT["failed"],
                         [("tech writer", "united states")])
        self.assertIn("1 of 1", JOBSPY.rate_limit_note())

    def test_no_429_means_no_retry(self):
        out, calls, waits = self._run([([], False)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(waits, [])
        self.assertEqual(JOBSPY.LINKEDIN_RATE_LIMIT["searches"], 1)

    def test_indeed_is_never_retried(self):
        # Even if something logs a 429 on the LinkedIn logger during an Indeed
        # call, Indeed results are not watched or retried.
        out, calls, waits = self._run([([], True)], site="indeed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(waits, [])
        self.assertEqual(JOBSPY.LINKEDIN_RATE_LIMIT["searches"], 0)

    def test_watcher_is_detached_after_the_call(self):
        logger = JOBSPY.logging.getLogger("JobSpy:LinkedIn")
        before = list(logger.handlers)
        self._run([([], True), ([], False)])
        self.assertEqual(logger.handlers, before)

    def test_health_summary_reports_rate_limit(self):
        JOBSPY.LINKEDIN_RATE_LIMIT["searches"] = 13
        JOBSPY.LINKEDIN_RATE_LIMIT["failed"] = [("a", "us"), ("b", "us")]
        original = list(SRC.HEALTH)
        SRC.HEALTH[:] = [{"key": "indeed", "label": "JobSpy (Indeed + LinkedIn)",
                          "rows": 10, "invalid": 0, "with_company": 10,
                          "problem": ""}]
        try:
            self.assertIn("LinkedIn rate-limited 2 of 13", SRC.health_summary())
        finally:
            SRC.HEALTH[:] = original


class TestExtraLocations(unittest.TestCase):
    def _capture(self, locations, queries=("eng",), country="United States"):
        """Run the extra-locations pass with scrape_jobspy + time.sleep stubbed,
        returning the (country, location_override) pairs it would have scraped."""
        captured = []
        conf = _conf(
            search=types.SimpleNamespace(remote_preference="remote-only",
                                         queries=list(queries), country=country,
                                         city=""),
            extra_jobspy_locations=list(locations),
        )
        with patch.object(JOBSPY, "scrape_jobspy",
                          lambda q, site, c, city, is_remote, location_override=None, **k:
                          captured.append((c, location_override)) or []), \
                patch.object(JOBSPY.time, "sleep", lambda *_: None), quiet():
            list(JOBSPY._extra_locations(conf, ["indeed", "linkedin"]))
        return captured

    def test_each_entry_drives_its_own_indeed_country(self):
        # Regression: extras used to inherit the PRIMARY country, so every extra
        # country searched the primary country's Indeed. Each entry must drive its
        # own Indeed domain, while the full entry is kept as the location_override.
        captured = self._capture(["Mexico", "Berlin, Germany"])
        self.assertEqual({c for c, _ in captured}, {"Mexico", "Germany"})
        self.assertNotIn("United States", {c for c, _ in captured})
        self.assertEqual({o for _, o in captured}, {"Mexico", "Berlin, Germany"})

    def test_trailing_comma_and_blanks_never_leak_a_comma_country(self):
        # Hand-edited config can hold "Mexico," or " , "; the derived country must
        # never carry a stray comma.
        captured = self._capture(["Mexico,", " , ", "Berlin, Germany"])
        for c, _ in captured:
            self.assertNotIn(",", c)
        self.assertIn("Mexico", {c for c, _ in captured})

    def test_expands_eu_region_to_member_countries(self):
        # JobSpy rejects "EU"; the alias must expand to its member countries.
        captured = self._capture(["EU"])
        searched = {c for c, _ in captured}
        self.assertEqual(searched, set(JOBSPY._EU_COUNTRIES))
        self.assertNotIn("eu", searched)
        self.assertIn("ireland", searched)

    def test_region_dedups_with_explicit_entry(self):
        # A country also covered by the region must not be searched twice.
        captured = self._capture(["EU", "Germany"])
        self.assertEqual({c for c, _ in captured}, set(JOBSPY._EU_COUNTRIES))

    def test_expand_locations_passthrough_and_dedup(self):
        # Pure helper: unknown entries pass through; case-insensitive dedup;
        # blanks drop.
        self.assertEqual(JOBSPY.expand_locations(["Mexico", "mexico", "  "]), ["Mexico"])

    def test_caps_number_of_extra_locations(self):
        # Each location multiplies into queries×sites scrape calls; a long paste
        # must be bounded to MAX_EXTRA_LOCATIONS.
        with quiet():
            locs = [f"Country{i}" for i in range(JOBSPY.MAX_EXTRA_LOCATIONS + 5)]
            captured = self._capture(locs, queries=("eng",))
        searched = {c for c, _ in captured}
        self.assertEqual(len(searched), JOBSPY.MAX_EXTRA_LOCATIONS)
        self.assertNotIn(f"Country{JOBSPY.MAX_EXTRA_LOCATIONS}", searched)


class TestAtsWatchlist(unittest.TestCase):
    def _conf(self, entries, queries=("technical writer", "api documentation")):
        return _conf(watch_companies=list(entries),
                     search=types.SimpleNamespace(queries=list(queries)))

    def test_parse_watch_entry_accepts_urls_and_explicit_form(self):
        cases = {
            "https://job-boards.greenhouse.io/reddit/jobs/8089959": ("greenhouse", "reddit"),
            "https://boards.greenhouse.io/acme": ("greenhouse", "acme"),
            "https://job-boards.eu.greenhouse.io/airship/jobs/1": ("greenhouse", "airship"),
            "https://jobs.ashbyhq.com/notion/1fc309c8": ("ashby", "notion"),
            "https://jobs.lever.co/terrahq/7a677b0b/apply": ("lever", "terrahq"),
            " Lever:terrahq ": ("lever", "terrahq"),
            "greenhouse:my-co.2": ("greenhouse", "my-co.2"),
        }
        for entry, expected in cases.items():
            self.assertEqual(ATS.parse_watch_entry(entry), expected, entry)

    def test_parse_watch_entry_rejects_other_hosts_and_bad_slugs(self):
        for entry in ("https://example.com/reddit", "https://jobs.lever.co/",
                      "workday:acme", "greenhouse:", "greenhouse:../x", "", "lever"):
            self.assertIsNone(ATS.parse_watch_entry(entry), entry)

    def test_registered_and_active_only_when_configured(self):
        self.assertIn("ats", SOURCE_BY_KEY)
        spec = SOURCE_BY_KEY["ats"]
        self.assertFalse(spec.active(_conf(watch_companies=[])))
        self.assertTrue(spec.active(_conf(watch_companies=["lever:x"])))

    def test_title_filter_needs_every_meaningful_word_of_one_term(self):
        filters = ATS.title_filter(["senior technical writer", "software documentation",
                                    "documentation", "  "])
        self.assertEqual(filters, [["technical", "writer"], ["software", "documentation"],
                                   ["documentation"]])
        keep = ("Staff Technical Writer", "Writer, Technical (API)",
                "Documentation Engineer", "Software Documentation Lead")
        drop = ("Senior Software Engineer", "Technical Program Manager",
                "Writer", "Technically Minded Copywriter")
        for title in keep:
            self.assertTrue(ATS._title_matches(title, filters), title)
        for title in drop:
            self.assertFalse(ATS._title_matches(title, filters), title)
        self.assertTrue(ATS._title_matches("Anything", []))

    def test_greenhouse_rows_are_title_filtered_and_mapped(self):
        payload = {"jobs": [
            {"title": "Senior Technical Writer", "company_name": "Reddit",
             "location": {"name": "Remote - US"},
             "absolute_url": "https://job-boards.greenhouse.io/reddit/jobs/1",
             "first_published": "2026-09-01T02:19:34-04:00"},
            {"title": "Account Executive", "company_name": "Reddit",
             "absolute_url": "https://job-boards.greenhouse.io/reddit/jobs/2"},
            {"title": "Senior Software Engineer", "company_name": "Reddit",
             "absolute_url": "https://job-boards.greenhouse.io/reddit/jobs/3"},
        ]}
        with patch.object(ATS, "fetch_json", return_value=payload) as fetched, quiet():
            rows = list(ATS.collect_ats(self._conf(["greenhouse:reddit"])))
        self.assertEqual(fetched.call_args[0][0],
                         "https://boards-api.greenhouse.io/v1/boards/reddit/jobs")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company"], "Reddit")
        self.assertEqual(rows[0]["location"], "Remote - US")
        self.assertEqual(rows[0]["date"], "2026-09-01T02:19:34-04:00")
        self.assertEqual(rows[0]["source"], "ATS/Greenhouse")

    def test_no_search_terms_means_every_row(self):
        payload = {"jobs": [
            {"title": "Anything", "absolute_url": "https://job-boards.greenhouse.io/a/1"},
            {"title": "Else", "absolute_url": "https://job-boards.greenhouse.io/a/2"},
        ]}
        with patch.object(ATS, "fetch_json", return_value=payload), quiet():
            rows = list(ATS.collect_ats(self._conf(["greenhouse:a"], queries=())))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["company"], "A")  # slug fallback

    def test_ashby_uses_plain_description_and_skips_unlisted(self):
        payload = {"jobs": [
            {"title": "Technical Writer", "location": "San Francisco", "isRemote": True,
             "isListed": True, "jobUrl": "https://jobs.ashbyhq.com/notion/1",
             "descriptionPlain": "Write docs", "publishedAt": "2026-08-24T14:44:49Z"},
            {"title": "Technical Writer II", "isListed": False,
             "jobUrl": "https://jobs.ashbyhq.com/notion/2"},
        ]}
        with patch.object(ATS, "fetch_json", return_value=payload), quiet():
            rows = list(ATS.collect_ats(self._conf(["https://jobs.ashbyhq.com/notion/x"])))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company"], "Notion")
        self.assertEqual(rows[0]["location"], "San Francisco — Remote")
        self.assertEqual(rows[0]["description"], "Write docs")

    def test_lever_maps_categories_and_millisecond_dates(self):
        payload = [
            {"text": "API Documentation Lead", "categories": {"location": "Bilbao"},
             "workplaceType": "remote", "createdAt": 1787332176476,
             "hostedUrl": "https://jobs.lever.co/terrahq/1", "descriptionPlain": "d"},
            {"text": "Backend Developer", "hostedUrl": "https://jobs.lever.co/terrahq/2"},
        ]
        with patch.object(ATS, "fetch_json", return_value=payload), quiet():
            rows = list(ATS.collect_ats(self._conf(["lever:terrahq"])))
        self.assertEqual([r["title"] for r in rows], ["API Documentation Lead"])
        self.assertEqual(rows[0]["location"], "Bilbao — Remote")
        self.assertEqual(rows[0]["date"], "2026-08-21")
        self.assertEqual(rows[0]["company"], "Terrahq")
        self.assertEqual(ATS._iso_from_millis("junk"), "")
        self.assertEqual(ATS._iso_from_millis(-5), "")

    def test_one_bad_board_does_not_stop_the_others(self):
        good = {"jobs": [{"title": "Technical Writer",
                          "absolute_url": "https://job-boards.greenhouse.io/b/1"}]}
        with patch.object(ATS, "fetch_json", side_effect=[{"oops": 1}, good]), quiet() as out:
            rows = list(ATS.collect_ats(self._conf(["greenhouse:a", "greenhouse:b"])))
        self.assertEqual([r["url"] for r in rows], ["https://job-boards.greenhouse.io/b/1"])
        self.assertIn("greenhouse:a failed", out.getvalue())

    def test_unsupported_entries_warn_and_duplicates_collapse(self):
        conf = self._conf(["https://example.com/jobs", "lever:x", "https://jobs.lever.co/x/1"])
        with patch.object(ATS, "fetch_json", return_value=[]) as fetched, quiet() as out:
            list(ATS.collect_ats(conf))
        self.assertEqual(fetched.call_count, 1)
        self.assertIn("not a Greenhouse/Ashby/Lever board", out.getvalue())

    def test_slug_is_quoted_into_one_path_segment(self):
        with patch.object(ATS, "fetch_json", return_value=[]) as fetched, quiet():
            list(ATS.collect_ats(self._conf(["lever:a.b-c_d"])))
        self.assertEqual(fetched.call_args[0][0],
                         "https://api.lever.co/v0/postings/a.b-c_d?mode=json")

    def test_config_loads_watch_companies(self):
        self.assertEqual(C._str_list(["lever:x", " ", None]), ["lever:x"])
        conf = C.Config(model="m", ollama_base="http://o", search=C.Search(),
                        cv_path=None, dashboard_port=1, extra_rss=[],
                        extra_jobspy_locations=[], profile_text="p")
        self.assertEqual(conf.watch_companies, [])


class TestJobLinks(unittest.TestCase):
    def test_is_job_link_by_host_path_or_subdomain(self):
        yes = ("https://job-boards.greenhouse.io/reddit/jobs/1",
               "https://jobs.ashbyhq.com/notion/abc",
               "https://ghc.wd1.myworkdayjobs.com/en-US/x/job/Writer_R1",
               "https://www.linkedin.com/jobs/view/4461192507",
               "https://www.linkedin.com/comm/jobs/view/4461192507?trk=eml",
               "https://www.indeed.com/viewjob?jk=abc",
               "https://www.indeed.com/rc/clk/dl?jk=abc",
               "https://himalayas.app/companies/acme/jobs/writer-1",
               "https://careers.airbnb.com/positions/8171646",
               "https://example.com/careers/technical-writer",
               "https://acme.com/jobs/123")
        no = ("https://job-boards.greenhouse.io/",          # a board root, not a posting
              "https://www.linkedin.com/login",
              "https://www.linkedin.com/comm/feed/",          # a board's non-posting page
              "https://www.linkedin.com/jobs/search?keywords=x",
              "https://www.indeed.com/",
              "https://substackcdn.com/image/x.png",
              "https://example.com/blog/how-to-write",
              "mailto:jobs@example.com", "ftp://x/jobs/1", "", "https://")
        for url in yes:
            self.assertTrue(JL.is_job_link(url), url)
        for url in no:
            self.assertFalse(JL.is_job_link(url), url)

    def test_company_from_url(self):
        cases = {
            "https://job-boards.greenhouse.io/li-thermal-works/jobs/1": "Li Thermal Works",
            "https://jobs.lever.co/terrahq/x": "Terrahq",
            "https://ghc.wd1.myworkdayjobs.com/en-US/x/job/R1": "Ghc",
            "https://careers-aptiveresources.icims.com/jobs/1/job": "Aptiveresources",
            "https://acme.bamboohr.com/careers/12": "Acme",
            "https://www.linkedin.com/jobs/view/1": "",
        }
        for url, expected in cases.items():
            self.assertEqual(JL.company_from_url(url), expected, url)

    def test_split_title_company(self):
        self.assertEqual(JL.split_title_company("Senior Technical Writer — Acme"),
                         ("Senior Technical Writer", "Acme"))
        self.assertEqual(JL.split_title_company("Writer | Globex"), ("Writer", "Globex"))
        self.assertEqual(JL.split_title_company("Writer at Initech"), ("Writer", "Initech"))
        self.assertEqual(JL.split_title_company("Docs Lead"), ("Docs Lead", ""))
        self.assertEqual(JL.split_title_company("  "), ("", ""))
        # Only the FIRST dash splits, so a dashed title keeps its tail.
        self.assertEqual(JL.split_title_company("A — B — C"), ("A", "B — C"))

    def test_extract_job_links_with_context_and_dedup(self):
        html = (b'<ul><li><p><a href="https://job-boards.greenhouse.io/fictiv/jobs/1">'
                b'<span>Content Writer &#8212; Fictiv</span></a><span> &#8212; Remote - USA'
                b'</span></p></li>'
                b'<li><a href="https://job-boards.greenhouse.io/fictiv/jobs/1">dup</a></li>'
                b'<li><a href="https://example.com/blog">not a job</a></li>'
                b'<script>document.write("<a href=https://x.com/jobs/9>e</a>")</script></ul>')
        links = JL.extract_job_links(html)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["url"], "https://job-boards.greenhouse.io/fictiv/jobs/1")
        self.assertEqual(links[0]["text"], "Content Writer — Fictiv")
        self.assertEqual(links[0]["context"], "— Remote - USA")

    def test_extract_caps_link_count(self):
        html = "".join(f'<a href="https://acme.com/jobs/{i}">j{i}</a>'
                       for i in range(JL.MAX_LINKS_PER_DOCUMENT + 50))
        self.assertEqual(len(JL.extract_job_links(html)), JL.MAX_LINKS_PER_DOCUMENT)


class TestNewsletter(unittest.TestCase):
    FEED = (b'<?xml version="1.0"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/">'
            b'<channel><title>Working Notes</title>'
            b'<item><title>US openings</title><link>https://n.example/p/us</link>'
            b'<pubDate>Tue, 08 Sep 2026 12:00:00 GMT</pubDate>'
            b'<content:encoded><![CDATA[' + b'x' * 400 +
            b'<ul><li><p><a href="https://job-boards.greenhouse.io/fictiv/jobs/1">'
            b'Content Writer &#8212; Fictiv</a><span> &#8212; Remote - USA</span></p></li>'
            b'<li><a href="https://ghc.wd1.myworkdayjobs.com/x/job/R1">Tech Writer</a></li>'
            b'<li><a href="https://acme.com/jobs/7"></a></li>'
            b'<li><a href="https://docs.google.com/spreadsheets/d/1">full list</a></li>'
            b'</ul>]]></content:encoded></item>'
            b'<item><title>Teaser only</title><link>https://n.example/p/teaser</link>'
            b'<description>short</description></item>'
            b'</channel></rss>')

    def test_one_row_per_job_link_not_per_entry(self):
        page = F.SafeResponse(200, {"Content-Type": "text/html"},
                              b'<a href="https://jobs.lever.co/acme/1">Docs Lead at Acme</a>')
        with patch.object(F, "fetch_feed_bytes", return_value=self.FEED), \
                patch.object(F, "fetch_url_safe", return_value=page) as fetched, quiet():
            rows = list(NL.scrape_newsletter("https://n.example/feed"))
        self.assertEqual([r["title"] for r in rows],
                         ["Content Writer", "Tech Writer", "Docs Lead"])
        self.assertEqual(rows[0]["company"], "Fictiv")
        self.assertEqual(rows[0]["location"], "Remote - USA")
        self.assertEqual(rows[0]["date"], "2026-09-08")
        self.assertEqual(rows[0]["source"], "Newsletter/Working Notes")
        self.assertEqual(rows[1]["company"], "Ghc")          # from the URL
        self.assertEqual(rows[2]["company"], "Acme")         # from "at"
        # The teaser entry fell back to fetching its own page — once.
        self.assertEqual(fetched.call_count, 1)
        self.assertEqual(fetched.call_args[0][0], "https://n.example/p/teaser")

    def test_bad_feed_is_non_fatal(self):
        with patch.object(F, "fetch_feed_bytes", return_value=None), quiet() as out:
            self.assertEqual(list(NL.scrape_newsletter("https://n.example/feed")), [])
        self.assertIn("unreachable", out.getvalue())
        with patch.object(F, "fetch_feed_bytes", side_effect=RuntimeError("x")), quiet():
            self.assertEqual(list(NL.scrape_newsletter("https://n.example/feed")), [])

    def test_registered_and_active_only_when_configured(self):
        spec = SOURCE_BY_KEY["newsletter"]
        self.assertFalse(spec.active(_conf(newsletter_feeds=[])))
        self.assertTrue(spec.active(_conf(newsletter_feeds=["https://n.example/feed"])))
        conf = C.Config(model="m", ollama_base="http://o", search=C.Search(),
                        cv_path=None, dashboard_port=1, extra_rss=[],
                        extra_jobspy_locations=[], profile_text="p")
        self.assertEqual(conf.newsletter_feeds, [])


class TestUserRss(unittest.TestCase):
    def test_rss_unreachable_yields_nothing(self):
        with patch.object(F, "fetch_feed_bytes", return_value=None), quiet():
            rows = list(RSS.scrape_rss("https://example.com/feed.xml"))
        self.assertEqual(rows, [])

    def test_rss_parses_prefetched_bytes(self):
        feed = (b'<?xml version="1.0"?><rss version="2.0"><channel>'
                b'<item><title>Backend Engineer</title>'
                b'<link>https://example.com/jobs/1</link>'
                b'<description>Work on services</description></item>'
                b'</channel></rss>')
        with patch.object(F, "fetch_feed_bytes", return_value=feed), quiet():
            rows = list(RSS.scrape_rss("https://example.com/feed.xml"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Backend Engineer")
        self.assertEqual(rows[0]["url"], "https://example.com/jobs/1")

    def test_rss_zero_entry_feed_warns_and_yields_nothing(self):
        # Valid XML, empty channel — the quiet shape of a dead feed. It must
        # yield nothing AND say so, not just contribute nothing silently.
        feed = b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'
        with patch.object(F, "fetch_feed_bytes", return_value=feed), quiet() as buffer:
            rows = list(RSS.scrape_rss("https://example.com/feed.xml"))
        self.assertEqual(rows, [])
        self.assertIn("no entries", buffer.getvalue())

    def test_rss_dates_become_iso_for_the_freshness_note(self):
        # Feeds ship RFC-822 dates ("Fri, 18 Jul 2026 …"), which the freshness
        # note's ISO-prefix parse rejects; entry_date prefers feedparser's
        # format-agnostic *_parsed struct and emits ISO.
        feed = (b'<?xml version="1.0"?><rss version="2.0"><channel>'
                b'<item><title>Writer</title>'
                b'<link>https://example.com/jobs/1</link>'
                b'<pubDate>Fri, 18 Jul 2026 09:30:15 +0000</pubDate>'
                b'<description>d</description></item>'
                b'</channel></rss>')
        with patch.object(F, "fetch_feed_bytes", return_value=feed), quiet():
            rows = list(RSS.scrape_rss("https://example.com/feed.xml"))
        self.assertEqual(rows[0]["date"], "2026-07-18")

    def test_rss_external_entity_is_not_expanded(self):
        feed = (b'<?xml version="1.0"?>'
                b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/hosts">]>'
                b'<rss version="2.0"><channel><item><title>&xxe;</title>'
                b'<link>https://example.com/jobs/1</link></item></channel></rss>')
        with patch.object(F, "fetch_feed_bytes", return_value=feed), quiet():
            rows = list(RSS.scrape_rss("https://example.com/feed.xml"))
        self.assertIn(rows[0]["title"], ("", "&xxe;"))
        self.assertNotIn("localhost", rows[0]["title"])

    def test_entry_date_falls_back_to_the_raw_string(self):
        # An unparseable date degrades to the old behaviour (string through, so
        # no freshness note downstream) — never to a guessed or wrong day.
        self.assertEqual(RSS.entry_date({"published": "sometime soon"}), "sometime soon")
        self.assertEqual(RSS.entry_date({"updated": "also odd"}), "also odd")
        self.assertEqual(RSS.entry_date({}), "")

    def test_collect_rss_walks_every_configured_feed(self):
        seen = []
        conf = _conf(extra_rss=["https://a.test/f", "https://b.test/f"])
        with patch.object(RSS, "scrape_rss",
                          lambda url: seen.append(url) or iter(())):
            list(RSS.collect_rss(conf))
        self.assertEqual(seen, ["https://a.test/f", "https://b.test/f"])


class TestOtherAdapters(unittest.TestCase):
    def test_remoteok_returns_at_most_exact_limit_with_or_without_metadata(self):
        valid = [{"position": f"Role {index}", "url": f"https://example.com/{index}"}
                 for index in range(REMOTEOK.MAX_API_ENTRIES + 5)]
        for payload in (valid, [{"legal": "metadata"}, *valid]):
            with patch.object(REMOTEOK, "fetch_json", return_value=payload):
                rows = list(REMOTEOK.collect_remoteok(None))
            self.assertEqual(len(rows), REMOTEOK.MAX_API_ENTRIES)

    def test_remoteok_rejects_wrong_envelope(self):
        with patch.object(REMOTEOK, "fetch_json", return_value={"jobs": []}):
            with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                list(REMOTEOK.collect_remoteok(None))

    def test_arbeitnow_maps_fields_and_rejects_wrong_envelope(self):
        payload = {"data": [{
            "title": "Backend Developer", "company_name": "Acme",
            "url": "https://arbeitnow.com/jobs/bd", "location": "Berlin",
            "remote": True, "description": "Build services", "created_at": 1_720_000_000,
        }]}
        with patch.object(ARBEITNOW, "fetch_json", return_value=payload):
            rows = list(ARBEITNOW.collect_arbeitnow(None))
        self.assertEqual(rows[0]["company"], "Acme")
        self.assertEqual(rows[0]["location"], "Berlin — Remote")
        self.assertEqual(rows[0]["date"], "2024-07-03")
        with patch.object(ARBEITNOW, "fetch_json", return_value=[]):
            with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                list(ARBEITNOW.collect_arbeitnow(None))

    def test_wordsnlogic_reads_embedded_json(self):
        jobs = [
            {"t": "Technical Writer", "c": "Acme", "l": "Austin, TX", "m": "Hybrid",
             "u": "https://acme.example/jobs/1", "d": "Write docs", "p": "2026-12-14"},
            {"t": "", "u": "https://acme.example/jobs/2"},
            {"t": "Docs Lead", "c": "Beta", "l": "", "r": "Remote (US)", "m": "Remote",
             "u": "https://beta.example/j", "p": ""},
        ]
        html = ('<html><script id="jobs-data" type="application/json">'
                + json.dumps({"jobs": jobs, "regions": []}) + "</script></html>")
        response = F.SafeResponse(200, {}, html.encode())
        with patch.object(WNL.fetch, "fetch_url_safe", return_value=response):
            rows = list(WNL.collect_wordsnlogic(None))
        self.assertEqual([r["title"] for r in rows], ["Technical Writer", "Docs Lead"])
        self.assertEqual(rows[0]["company"], "Acme")
        self.assertEqual(rows[0]["location"], "Austin, TX — Hybrid")
        self.assertEqual(rows[0]["date"], "2026-12-14")
        self.assertEqual(rows[1]["location"], "Remote (US)")

    def test_wordsnlogic_filters_by_remote_preference(self):
        jobs = [{"t": mode or "none", "m": mode, "u": f"https://x.example/{i}"}
                for i, mode in enumerate(["Remote", "Hybrid", "On-site", "", "Flexible"])]
        html = ('<script id="jobs-data" type="application/json">'
                + json.dumps({"jobs": jobs}) + "</script>")
        response = F.SafeResponse(200, {}, html.encode())
        expected = {
            "remote-only": ["Remote", "none", "Flexible"],
            "hybrid-ok": ["Remote", "Hybrid", "none", "Flexible"],
            "on-site": ["Remote", "Hybrid", "On-site", "none", "Flexible"],
        }
        for pref, titles in expected.items():
            conf = types.SimpleNamespace(
                search=types.SimpleNamespace(remote_preference=pref))
            with patch.object(WNL.fetch, "fetch_url_safe", return_value=response):
                rows = list(WNL.collect_wordsnlogic(conf))
            self.assertEqual([r["title"] for r in rows], titles, pref)

    def test_wordsnlogic_cap_counts_only_kept_jobs(self):
        jobs = [{"t": f"On-site {i}", "m": "On-site", "u": f"https://x.example/o{i}"}
                for i in range(WNL.MAX_API_ENTRIES)]
        jobs.append({"t": "Remote", "m": "Remote", "u": "https://x.example/r"})
        html = ('<script id="jobs-data" type="application/json">'
                + json.dumps({"jobs": jobs}) + "</script>")
        conf = types.SimpleNamespace(
            search=types.SimpleNamespace(remote_preference="remote-only"))
        with patch.object(WNL.fetch, "fetch_url_safe",
                          return_value=F.SafeResponse(200, {}, html.encode())):
            rows = list(WNL.collect_wordsnlogic(conf))
        self.assertEqual([r["title"] for r in rows], ["Remote"])

    def test_wordsnlogic_puts_remote_looking_jobs_first(self):
        jobs = [
            {"t": "Unlabeled new", "l": "Austin, TX", "u": "https://x.example/1"},
            {"t": "Remote region", "rs": ["Remote (US)"], "u": "https://x.example/2"},
            {"t": "Remote label", "m": "Remote", "u": "https://x.example/3"},
        ]
        html = ('<script id="jobs-data" type="application/json">'
                + json.dumps({"jobs": jobs}) + "</script>")
        response = F.SafeResponse(200, {}, html.encode())
        for pref, titles in (
                ("remote-only", ["Remote region", "Remote label", "Unlabeled new"]),
                ("on-site", ["Unlabeled new", "Remote region", "Remote label"])):
            conf = types.SimpleNamespace(
                search=types.SimpleNamespace(remote_preference=pref))
            with patch.object(WNL.fetch, "fetch_url_safe", return_value=response):
                rows = list(WNL.collect_wordsnlogic(conf))
            self.assertEqual([r["title"] for r in rows], titles, pref)

    def test_wordsnlogic_fails_loudly_when_data_block_missing(self):
        response = F.SafeResponse(200, {}, b"<html>redesigned</html>")
        with patch.object(WNL.fetch, "fetch_url_safe", return_value=response):
            with self.assertRaisesRegex(ValueError, "jobs-data block not found"):
                list(WNL.collect_wordsnlogic(None))
        with patch.object(WNL.fetch, "fetch_url_safe", return_value=None):
            with self.assertRaises(HTTP.SourceFetchError):
                list(WNL.collect_wordsnlogic(None))

    def test_arbeitnow_passes_string_date_through(self):
        # If the API ever sends an ISO string instead of epoch seconds, keep it.
        payload = {"data": [{"title": "T", "url": "https://arbeitnow.com/j",
                             "created_at": "2026-07-14"}]}
        with patch.object(ARBEITNOW, "fetch_json", return_value=payload):
            rows = list(ARBEITNOW.collect_arbeitnow(None))
        self.assertEqual(rows[0]["date"], "2026-07-14")

    def test_epoch_milliseconds_fail_soft_instead_of_publishing_a_wrong_year(self):
        milliseconds = 1_720_000_000_000
        self.assertEqual(ARBEITNOW._iso_from_epoch(milliseconds), "")
        self.assertEqual(HIMALAYAS._date(milliseconds), "")

    def test_remotive_maps_fields_and_rejects_wrong_envelope(self):
        payload = {"jobs": [{
            "title": "Data Engineer", "company_name": "Globex",
            "url": "https://remotive.com/j/1",
            "candidate_required_location": "Europe",
            "description": "Pipelines", "publication_date": "2026-07-10",
        }]}
        with patch.object(REMOTIVE, "fetch_json", return_value=payload):
            rows = list(REMOTIVE.collect_remotive(None))
        self.assertEqual(rows[0]["company"], "Globex")
        self.assertEqual(rows[0]["location"], "Europe")
        with patch.object(REMOTIVE, "fetch_json", return_value={"data": []}):
            with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                list(REMOTIVE.collect_remotive(None))

    def test_jobicy_maps_renamed_fields(self):
        payload = {"jobs": [{
            "jobTitle": "Content Designer", "companyName": "Initech",
            "url": "https://jobicy.com/j/2", "jobGeo": "Anywhere",
            "jobExcerpt": "Short", "pubDate": "2026-07-11",
        }]}
        with patch.object(JOBICY, "fetch_json", return_value=payload):
            rows = list(JOBICY.collect_jobicy(None))
        self.assertEqual(rows[0]["title"], "Content Designer")
        self.assertEqual(rows[0]["description"], "Short")

    def test_jobicy_adds_one_tag_call_per_search_term_and_dedups(self):
        conf = _conf(search=types.SimpleNamespace(
            queries=["technical writer", "api documentation"]))
        calls = []

        def fake(url):
            calls.append(url)
            if "tag=" not in url:
                return {"jobs": [{"jobTitle": "Newest", "url": "https://jobicy.com/j/1"}]}
            return {"jobs": [{"jobTitle": "Newest", "url": "https://jobicy.com/j/1"},
                             {"jobTitle": "Writer", "url": f"https://jobicy.com/j/{len(calls)}"}]}

        with patch.object(JOBICY, "fetch_json", side_effect=fake):
            rows = list(JOBICY.collect_jobicy(conf))
        self.assertEqual(calls[0], JOBICY.JOBICY_API)
        self.assertIn("tag=technical%20writer", calls[1])
        self.assertIn("tag=api%20documentation", calls[2])
        # The newest-page row appears once; each targeted row once.
        self.assertEqual([r["url"] for r in rows],
                         ["https://jobicy.com/j/1", "https://jobicy.com/j/2",
                          "https://jobicy.com/j/3"])

    def test_jobicy_failed_targeted_call_keeps_the_rest(self):
        conf = _conf(search=types.SimpleNamespace(queries=["writer"]))
        good = {"jobs": [{"jobTitle": "A", "url": "https://jobicy.com/j/a"}]}
        with patch.object(JOBICY, "fetch_json", side_effect=[good, {"oops": 1}]):
            rows = list(JOBICY.collect_jobicy(conf))
        self.assertEqual([r["title"] for r in rows], ["A"])
        # ...but a bad NEWEST page still fails the board.
        with patch.object(JOBICY, "fetch_json", side_effect=[{"oops": 1}, good]):
            with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                list(JOBICY.collect_jobicy(conf))

    def test_himalayas_uses_application_link_and_joins_locations(self):
        payload = {"jobs": [{
            "title": "UX Researcher", "companyName": "Hooli",
            "locationRestrictions": ["Ireland", "Spain"],
            "description": "Research", "applicationLink": "https://hooli.com/apply",
            "pubDate": "2026-07-12",
        }]}
        with patch.object(HIMALAYAS, "fetch_json",
                          side_effect=[payload, {"jobs": []}]):
            rows = list(HIMALAYAS.collect_himalayas(None))
        self.assertEqual(rows[0]["url"], "https://hooli.com/apply")
        self.assertEqual(rows[0]["location"], "Ireland, Spain")

    def test_himalayas_recovers_company_from_slug_when_api_sends_placeholder(self):
        # The live API can return the literal string "name" for companyName.
        # Without the slug fallback every such row reaches the judge as
        # "COMPANY: name" and company-based dedup can't match it.
        payload = {"jobs": [
            {"title": "A", "companyName": "name",
             "companySlug": "bright-vision-technologies",
             "applicationLink": "https://himalayas.app/a"},
            {"title": "B", "companyName": "Real Co", "companySlug": "ignored-slug",
             "applicationLink": "https://himalayas.app/b"},
            {"title": "C", "companyName": "", "companySlug": "zoetis",
             "applicationLink": "https://himalayas.app/c"},
        ]}
        with patch.object(HIMALAYAS, "fetch_json", side_effect=[payload, {"jobs": []}]):
            rows = list(HIMALAYAS.collect_himalayas(None))
        self.assertEqual([r["company"] for r in rows],
                         ["Bright Vision Technologies", "Real Co", "Zoetis"])

    def test_himalayas_pages_until_empty_and_caps(self):
        # limit is silently capped at 20 server-side, so one call can never reach
        # MAX_API_ENTRIES; the adapter must page with offset.
        def page(n):
            return {"jobs": [{"title": f"t{n}-{i}", "companyName": "Co",
                              "applicationLink": f"https://himalayas.app/{n}-{i}"}
                             for i in range(HIMALAYAS.PAGE_SIZE)]}

        calls = []

        def fake(url):
            calls.append(url)
            return page(len(calls)) if len(calls) <= 3 else {"jobs": []}

        with patch.object(HIMALAYAS, "fetch_json", side_effect=fake):
            rows = list(HIMALAYAS.collect_himalayas(None))
        self.assertEqual(len(rows), 3 * HIMALAYAS.PAGE_SIZE)
        self.assertIn("offset=0", calls[0])
        # Offset advances by the rows actually returned, not a hardcoded stride.
        self.assertIn(f"offset={HIMALAYAS.PAGE_SIZE}", calls[1])

    def test_himalayas_caps_at_max_entries(self):
        big = {"jobs": [{"title": f"t{i}", "companyName": "Co",
                         "applicationLink": f"https://himalayas.app/{i}"}
                        for i in range(HIMALAYAS.PAGE_SIZE)]}
        with patch.object(HIMALAYAS, "fetch_json", return_value=big):
            rows = list(HIMALAYAS.collect_himalayas(None))
        self.assertEqual(len(rows), HIMALAYAS.MAX_API_ENTRIES)

    def test_himalayas_bad_first_page_raises_but_later_page_keeps_rows(self):
        with patch.object(HIMALAYAS, "fetch_json", return_value={"data": []}):
            with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                list(HIMALAYAS.collect_himalayas(None))
        good = {"jobs": [{"title": "keep", "companyName": "Co",
                          "applicationLink": "https://himalayas.app/1"}]}
        with patch.object(HIMALAYAS, "fetch_json", side_effect=[good, {"oops": 1}]):
            rows = list(HIMALAYAS.collect_himalayas(None))
        self.assertEqual([r["title"] for r in rows], ["keep"])

    def test_working_nomads_maps_elasticsearch_envelope(self):
        payload = {"hits": {"hits": [
            {"_source": {"title": "QA Engineer", "company": "Acme Labs",
                         "slug": "qa-engineer-acme-labs-1740290",
                         "locations": ["Ireland", "Spain"],
                         "description": "<p>Test the platform</p>",
                         "pub_date": "2026-07-20T08:33:12.493250-04:00"}},
        ]}}
        with patch.object(WN, "fetch_json", return_value=payload):
            rows = list(WN.collect_working_nomads(None))
        self.assertEqual(rows[0]["title"], "QA Engineer")
        self.assertEqual(rows[0]["company"], "Acme Labs")
        self.assertEqual(rows[0]["location"], "Ireland, Spain")
        self.assertEqual(
            rows[0]["url"],
            "https://www.workingnomads.com/jobs/qa-engineer-acme-labs-1740290")

    def test_working_nomads_rejects_wrong_envelope(self):
        for bad in ({"jobs": []}, {"hits": []}, {"hits": {"hits": {}}}, []):
            with patch.object(WN, "fetch_json", return_value=bad):
                with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                    list(WN.collect_working_nomads(None))

    def test_working_nomads_skips_rows_without_a_usable_slug(self):
        # No slug -> no URL we can build -> normalize_job drops the row anyway.
        payload = {"hits": {"hits": [
            {"_source": {"title": "No Slug", "company": "X", "slug": ""}},
            {"_source": {"title": "", "company": "X", "slug": "empty-title"}},
            {"not_source": {}},
            {"_source": {"title": "Good", "company": "X", "slug": "good"}},
        ]}}
        with patch.object(WN, "fetch_json", return_value=payload):
            rows = list(WN.collect_working_nomads(None))
        self.assertEqual([r["title"] for r in rows], ["No Slug", "Good"])
        self.assertEqual(rows[0]["url"], "")
        self.assertIsNone(SRC.normalize_job(rows[0], "WN"))

    def test_working_nomads_quotes_a_hostile_slug_into_one_path_segment(self):
        payload = {"hits": {"hits": [
            {"_source": {"title": "Evil", "company": "X",
                         "slug": "../../admin?x=1#f"}},
        ]}}
        with patch.object(WN, "fetch_json", return_value=payload):
            rows = list(WN.collect_working_nomads(None))
        url = rows[0]["url"]
        self.assertTrue(url.startswith("https://www.workingnomads.com/jobs/"))
        for char in ("?", "#", "/../"):
            self.assertNotIn(char, url[len("https://www.workingnomads.com/jobs/"):])

    def test_working_nomads_adds_an_exact_title_call_per_search_term(self):
        conf = _conf(search=types.SimpleNamespace(
            queries=['tech "writer" AND (x)', "api documentation"]))
        calls = []

        def fake(url):
            calls.append(url)
            n = len(calls)
            return {"hits": {"hits": [
                {"_source": {"title": "Shared", "company": "X", "slug": "shared"}},
                {"_source": {"title": f"Row {n}", "company": "X", "slug": f"row-{n}"}},
            ]}}

        with patch.object(WN, "fetch_json", side_effect=fake):
            rows = list(WN.collect_working_nomads(conf))
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[0].startswith(WN.WORKING_NOMADS_SEARCH + "?q=expired"))
        # Lucene-significant characters are stripped so the term stays one phrase.
        self.assertIn("title%3A%22tech%20writer%20AND%20x%22", calls[1])
        self.assertIn("title%3A%22api%20documentation%22", calls[2])
        self.assertIn("expired%3Afalse", calls[1])
        self.assertEqual([r["title"] for r in rows],
                         ["Shared", "Row 1", "Row 2", "Row 3"])

    def test_working_nomads_no_config_means_only_the_newest_page(self):
        payload = {"hits": {"hits": []}}
        with patch.object(WN, "fetch_json", return_value=payload) as fetched:
            list(WN.collect_working_nomads(None))
        self.assertEqual(fetched.call_count, 1)

    def test_working_nomads_falls_back_to_company_slug(self):
        payload = {"hits": {"hits": [
            {"_source": {"title": "T", "company": "",
                         "company_slug": "bright-vision-technologies",
                         "slug": "t-1"}},
        ]}}
        with patch.object(WN, "fetch_json", return_value=payload):
            rows = list(WN.collect_working_nomads(None))
        self.assertEqual(rows[0]["company"], "Bright Vision Technologies")

    def test_wwr_splits_company_from_title(self):
        feed = (b'<?xml version="1.0"?><rss><channel>'
                b'<item><title>Acme Corp: Senior Data Analyst</title>'
                b'<link>https://weworkremotely.com/j/1</link>'
                b'<pubDate>Sat, 19 Jul 2026 08:00:00 +0000</pubDate>'
                b'<description>Write docs</description></item>'
                b'<item><title>No Colon Role</title>'
                b'<link>https://weworkremotely.com/j/2</link>'
                b'<description>x</description></item>'
                # Multi-colon: split on the FIRST colon only.
                b'<item><title>Globex: Senior Engineer: Platform Team</title>'
                b'<link>https://weworkremotely.com/j/3</link>'
                b'<description>y</description></item></channel></rss>')
        with patch.object(F, "fetch_feed_bytes", return_value=feed), quiet():
            rows = list(WWR.collect_wwr(None))
        self.assertEqual(rows[0]["company"], "Acme Corp")
        self.assertEqual(rows[0]["title"], "Senior Data Analyst")
        self.assertEqual(rows[0]["date"], "2026-07-19")  # RFC-822 → ISO
        self.assertEqual(rows[1]["company"], "")
        self.assertEqual(rows[1]["title"], "No Colon Role")
        self.assertEqual(rows[2]["company"], "Globex")
        self.assertEqual(rows[2]["title"], "Senior Engineer: Platform Team")

    def test_hn_jobs_parses_company_out_of_the_yc_batch_convention(self):
        payload = {"hits": [
            {"title": "Acme (YC S23) Is Hiring a Founding Engineer",
             "url": "https://ycombinator.com/companies/acme/jobs/1",
             "created_at": "2026-07-10T12:00:00Z"},
            {"title": "No Batch Marker Here", "url": "https://example.com/j/2",
             "created_at": "2026-07-11T00:00:00Z"},
        ]}
        with patch.object(HN_JOBS, "fetch_json", return_value=payload):
            rows = list(HN_JOBS.collect_hn_jobs(None))
        self.assertEqual(rows[0]["company"], "Acme")
        self.assertEqual(rows[0]["date"], "2026-07-10T12:00:00Z")
        self.assertEqual(rows[1]["company"], "")

    def test_hn_jobs_skips_rows_without_a_title_and_rejects_wrong_envelope(self):
        payload = {"hits": [{"title": "", "url": "https://example.com/j"},
                            {"url": "https://example.com/j2"}]}
        with patch.object(HN_JOBS, "fetch_json", return_value=payload):
            self.assertEqual(list(HN_JOBS.collect_hn_jobs(None)), [])
        with patch.object(HN_JOBS, "fetch_json", return_value={"jobs": []}):
            with self.assertRaisesRegex(ValueError, "unexpected response shape"):
                list(HN_JOBS.collect_hn_jobs(None))

    def test_json_helper_fails_closed_on_invalid_json(self):
        response = F.SafeResponse(200, {"Content-Type": "application/json"}, b"not json")
        with patch.object(F, "fetch_url_safe", return_value=response):
            with self.assertRaises(HTTP.SourceFetchError):
                HTTP.fetch_json("https://example.com/api")


class TestConfigSources(unittest.TestCase):
    """The optional `sources` block: boards default ON; the block only carries
    explicit overrides; mistakes fail loudly instead of being ignored."""

    def test_absent_block_means_everything_on(self):
        self.assertEqual(C._source_toggles(None), {})
        conf = C.Config(model="m", ollama_base="http://o", search=C.Search(),
                        cv_path=None, dashboard_port=1, extra_rss=[],
                        extra_jobspy_locations=[], profile_text="p")
        for key in SOURCE_KEYS:
            self.assertEqual(conf.source_on(key), SOURCE_BY_KEY[key].default_on)
        # The default-off boards are exactly the three JobSpy boards measured
        # as blocked/broken; everything else is on.
        off = {key for key in SOURCE_KEYS if not conf.source_on(key)}
        self.assertEqual(off, {"glassdoor", "zip_recruiter", "google"})

    def test_default_off_board_can_be_opted_in(self):
        conf = C.Config(model="m", ollama_base="http://o", search=C.Search(),
                        cv_path=None, dashboard_port=1, extra_rss=[],
                        extra_jobspy_locations=[], profile_text="p",
                        sources={"glassdoor": True})
        self.assertTrue(conf.source_on("glassdoor"))
        self.assertFalse(conf.source_on("google"))

    def test_overrides_are_respected_and_partial(self):
        toggles = C._source_toggles({"remoteok": False, "wwr": True})
        self.assertEqual(toggles, {"remoteok": False, "wwr": True})
        conf = C.Config(model="m", ollama_base="http://o", search=C.Search(),
                        cv_path=None, dashboard_port=1, extra_rss=[],
                        extra_jobspy_locations=[], profile_text="p",
                        sources=toggles)
        self.assertFalse(conf.source_on("remoteok"))
        self.assertTrue(conf.source_on("himalayas"))  # unlisted -> default on

    def test_unknown_key_fails_loudly(self):
        with self.assertRaisesRegex(C.ConfigError, "unknown key"):
            C._source_toggles({"remotok": True})  # typo must not be ignored

    def test_non_boolean_value_fails_loudly(self):
        with self.assertRaisesRegex(C.ConfigError, "true or false"):
            C._source_toggles({"remoteok": "false"})

    def test_non_object_block_fails_loudly(self):
        with self.assertRaisesRegex(C.ConfigError, "object of boolean toggles"):
            C._source_toggles(["remoteok"])


class TestConfigDefaults(unittest.TestCase):
    """config.load is exercised indirectly elsewhere; here just the pure helper."""
    def test_str_list_filters_and_coerces(self):
        self.assertEqual(C._str_list(["a", " b ", "", 3, None, "c"]), ["a", "b", "3", "c"])
        self.assertEqual(C._str_list("not a list"), [])


if __name__ == "__main__":
    unittest.main()
