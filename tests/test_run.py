"""Durable publish: the brain's outbox survives a failed/missing dashboard.

These cover the fix for "a failed publish wastes the whole run": results are
persisted to brain/state/pending.json before the network call, kept on failure
(merged with any prior unpublished results), and cleared only on success.
"""

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pathsetup  # noqa: F401
import audit as A
import run
import state as ST


class TestMerge(unittest.TestCase):
    def test_dedups_by_key_keeping_first(self):
        old = [{"Job link": "a", "x": 1}]
        new = [{"Job link": "a", "x": 2}, {"Job link": "b"}]
        out = run._merge(old, new, "Job link")
        self.assertEqual([o["Job link"] for o in out], ["a", "b"])
        self.assertEqual(out[0]["x"], 1)  # first occurrence wins

    def test_keeps_all_empty_keys(self):
        out = run._merge([{"Job link": ""}], [{"Job link": ""}], "Job link")
        self.assertEqual(len(out), 2)  # can't dedup blanks — keep both

    def test_skips_non_dicts(self):
        out = run._merge([{"link": "a"}, "junk", 7], [None], "link")
        self.assertEqual(out, [{"link": "a"}])


class TestPublishDurable(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._orig = (ST.STATE_DIR, ST.SCORED_FILE, ST.PENDING_FILE)
        ST.STATE_DIR = self.dir
        ST.SCORED_FILE = self.dir / "scored.json"
        ST.PENDING_FILE = self.dir / "pending.json"
        self._ingest, self._reject = run.dash.ingest, run.dash.reject

    def tearDown(self):
        ST.STATE_DIR, ST.SCORED_FILE, ST.PENDING_FILE = self._orig
        run.dash.ingest, run.dash.reject = self._ingest, self._reject

    def _ok(self):
        run.dash.ingest = lambda base, rows: {"added": len(rows), "skipped": 0}
        run.dash.reject = lambda base, items: {"added": len(items)}

    def _ingest_fails(self):
        def boom(base, rows):
            raise run.dash.DashboardError("HTTP Error 501: Unsupported method ('POST')")
        run.dash.ingest = boom
        run.dash.reject = lambda base, items: {"added": len(items)}

    def test_success_clears_outbox(self):
        self._ok()
        added = run._publish_durable("http://x", [{"Job link": "u1"}], [{"link": "u2"}])
        self.assertEqual(added, 1)
        self.assertFalse(ST.PENDING_FILE.exists())

    def test_failure_keeps_outbox(self):
        self._ingest_fails()
        added = run._publish_durable("http://x", [{"Job link": "u1"}], [])
        self.assertEqual(added, 0)
        self.assertTrue(ST.PENDING_FILE.exists())
        self.assertEqual(ST.load_pending()["survivors"], [{"Job link": "u1"}])

    def test_failed_results_merge_and_retry_next_run(self):
        # Run 1: publish fails -> survivor u1 held.
        self._ingest_fails()
        run._publish_durable("http://x", [{"Job link": "u1"}], [])
        # Run 2: a new survivor u2, still failing -> outbox now holds BOTH.
        run._publish_durable("http://x", [{"Job link": "u2"}], [])
        held = {s["Job link"] for s in ST.load_pending()["survivors"]}
        self.assertEqual(held, {"u1", "u2"})
        # Run 3: dashboard back -> flush-at-start sends everything, clears outbox.
        self._ok()
        added = run._publish_durable("http://x", [], [])
        self.assertEqual(added, 2)
        self.assertFalse(ST.PENDING_FILE.exists())

    def test_held_survivor_not_duplicated_if_rejudged(self):
        self._ingest_fails()
        run._publish_durable("http://x", [{"Job link": "u1"}], [])
        # Same link comes back (e.g. re-scraped) — must not pile up.
        run._publish_durable("http://x", [{"Job link": "u1"}], [])
        self.assertEqual(len(ST.load_pending()["survivors"]), 1)

    def test_nothing_to_send_returns_none(self):
        self._ok()
        self.assertIsNone(run._publish_durable("http://x", [], []))

    def test_oversized_outbox_does_not_deadlock(self):
        # Mimic the server: reject any batch over its 500 cap, accept otherwise.
        # Pre-chunking this wedged the outbox forever (H1); chunking clears it.
        def ingest(base, rows):
            if len(rows) > 500:
                raise run.dash.DashboardError("too many jobs (max 500)")
            return {"added": len(rows), "skipped": 0}
        run.dash.ingest = ingest
        run.dash.reject = lambda base, items: {"added": len(items)}
        survivors = [{"Job link": f"u{i}"} for i in range(1200)]
        added = run._publish_durable("http://x", survivors, [])
        self.assertEqual(added, 1200)
        self.assertFalse(ST.PENDING_FILE.exists())  # fully drained, not wedged


class TestSendChunking(unittest.TestCase):
    def setUp(self):
        self._ingest, self._reject = run.dash.ingest, run.dash.reject
        self.calls = []

    def tearDown(self):
        run.dash.ingest, run.dash.reject = self._ingest, self._reject

    def test_chunks_capped_at_publish_batch(self):
        def ingest(base, rows):
            self.calls.append(len(rows))
            return {"added": len(rows), "skipped": 0}
        run.dash.ingest = ingest
        survivors = [{"Job link": f"u{i}"} for i in range(1200)]
        ok, added = run._send("http://x", survivors, [])
        self.assertTrue(ok)
        self.assertEqual(self.calls, [run.PUBLISH_BATCH, run.PUBLISH_BATCH, 200])
        self.assertTrue(all(c <= run.PUBLISH_BATCH for c in self.calls))
        self.assertEqual(added, 1200)

    def test_stops_at_first_failed_chunk(self):
        def ingest(base, rows):
            self.calls.append(len(rows))
            if len(self.calls) == 2:
                raise run.dash.DashboardError("400 too many")
            return {"added": len(rows), "skipped": 0}
        run.dash.ingest = ingest
        survivors = [{"Job link": f"u{i}"} for i in range(1200)]
        ok, added = run._send("http://x", survivors, [])
        self.assertFalse(ok)
        self.assertEqual(self.calls, [run.PUBLISH_BATCH, run.PUBLISH_BATCH])  # stopped
        self.assertEqual(added, run.PUBLISH_BATCH)  # only the first chunk counted


class _FakeJudge:
    def __init__(self, *a, **k):
        pass

    def warmup(self):
        return True

    def judge(self, job):
        return {"verdict": "match", "score": 90, "why": "good fit"}


class _FailingJudge(_FakeJudge):
    def judge(self, job):
        return None


class TestPostingText(unittest.TestCase):
    """The judge must read the board's description FIRST; the fetched page is a
    supplement. A chrome-only fetch ("… | Jobs By Workable") must never displace
    the real ad text."""

    def test_description_leads_fetched_appends(self):
        job = {"description": "Real ad: build data pipelines for the platform."}
        text = run._posting_text(job, "Acme | Jobs By Workable")
        self.assertTrue(text.startswith("Real ad: build data pipelines for the platform."))
        self.assertIn("Jobs By Workable", text)

    def test_chrome_only_fetch_does_not_win(self):
        # The old `fetched or description` bug: any non-empty fetch won outright.
        job = {"description": "Real ad text"}
        self.assertTrue(run._posting_text(job, "chrome").startswith("Real ad text"))

    def test_fetched_alone_when_no_description(self):
        self.assertEqual(run._posting_text({}, "page text"), "page text")

    def test_description_alone_when_fetch_failed(self):
        self.assertEqual(run._posting_text({"description": "d"}, None), "d")

    def test_empty_both(self):
        self.assertEqual(run._posting_text({}, None), "")

    def test_capped(self):
        job = {"description": "a" * run.fetch.MAX_PAGE_TEXT_CHARS}
        text = run._posting_text(job, "b" * 100)
        self.assertEqual(len(text), run.fetch.MAX_PAGE_TEXT_CHARS)


class TestAgeSuffix(unittest.TestCase):
    """Freshness note: ISO dates only, fail-soft, future dates clamp to today."""

    TODAY = date(2026, 7, 22)

    def test_days_ago(self):
        self.assertEqual(run._age_suffix("2026-07-19", self.TODAY), " · posted 3d ago")

    def test_same_day(self):
        self.assertEqual(run._age_suffix("2026-07-22", self.TODAY), " · posted today")

    def test_iso_prefix_of_a_longer_timestamp(self):
        self.assertEqual(run._age_suffix("2026-07-21T09:30:00+00:00", self.TODAY),
                         " · posted 1d ago")

    def test_future_date_clamps_to_today(self):
        # A board's timezone skew must never produce "posted -1d ago".
        self.assertEqual(run._age_suffix("2026-07-23", self.TODAY), " · posted today")

    def test_unparseable_dates_mean_no_suffix_never_a_wrong_one(self):
        for bad in ("", None, "Fri, 18 Jul 2026 09:30:15 +0000", "soon", "22/07/2026"):
            with self.subTest(date=repr(bad)):
                self.assertEqual(run._age_suffix(bad, self.TODAY), "")


class _PipelineCase(unittest.TestCase):
    """Harness for calling _run_pipeline directly: a temp state dir (audit
    included), the two durability writes wrapped to record their order, and the
    I/O-bound stages stubbed while the real merge/persist path stays live."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._state = (ST.STATE_DIR, ST.SCORED_FILE, ST.PENDING_FILE,
                       ST.save_pending, ST.save_scored)
        ST.STATE_DIR = self.dir
        ST.SCORED_FILE = self.dir / "scored.json"
        ST.PENDING_FILE = self.dir / "pending.json"
        self._last_run = ST.LAST_RUN_FILE
        ST.LAST_RUN_FILE = self.dir / "last_run.json"
        # Point the audit at the temp dir too. Without this the suite writes real
        # run-*.jsonl files into brain/state/audit/ — the mistake fetch.PAGE_CACHE_DIR
        # already makes.
        self._audit_dir = A.AUDIT_DIR
        A.AUDIT_DIR = self.dir / "audit"

        # Record the order of the two durability writes, calling through so the
        # pipeline still behaves for real.
        self.order = []
        real_sp, real_ss = ST.save_pending, ST.save_scored
        ST.save_pending = lambda s, r: (self.order.append("pending"), real_sp(s, r))[1]
        ST.save_scored = lambda sc: (self.order.append("scored"), real_ss(sc))[1]

        # Stub the I/O-bound stages (network, model) — keep the real merge/persist.
        self._mods = {
            (run.sources, "collect"): run.sources.collect,
            (run.sources, "deduplicate"): run.sources.deduplicate,
            (run.dash, "exclusion"): run.dash.exclusion,
            (run.dash, "ingest"): run.dash.ingest,
            (run.dash, "reject"): run.dash.reject,
            (run.heuristic, "rank"): run.heuristic.rank,
            (run.fetch, "fetch_posting_text_cached"): run.fetch.fetch_posting_text_cached,
            (run, "Judge"): run.Judge,
        }
        job = {"url": "https://x.com/1", "title": "T", "company": "C", "description": "d"}
        run.sources.collect = lambda *a, **k: [dict(job)]
        run.sources.deduplicate = lambda raw: raw
        run.dash.exclusion = lambda base: run.dash.Exclusion(set(), [])
        run.dash.ingest = lambda base, rows: {"added": len(rows), "skipped": 0}
        run.dash.reject = lambda base, items: {"added": len(items)}
        run.heuristic.rank = lambda jobs, queries, top, **kw: jobs
        run.fetch.fetch_posting_text_cached = lambda url: "posting text"
        run.Judge = _FakeJudge

    def tearDown(self):
        (ST.STATE_DIR, ST.SCORED_FILE, ST.PENDING_FILE,
         ST.save_pending, ST.save_scored) = self._state
        ST.LAST_RUN_FILE = self._last_run
        A.AUDIT_DIR = self._audit_dir
        for (mod, name), orig in self._mods.items():
            setattr(mod, name, orig)

    def _conf(self):
        return SimpleNamespace(
            model="m", dashboard_base="http://x", ollama_base="http://o",
            search=SimpleNamespace(queries=["q"]), extra_rss=[],
            extra_jobspy_locations=[], profile_text="p", cv_path=None, ntfy=None)


class TestPipelineOrdering(_PipelineCase):
    """The durable-publish invariant (H2): the outbox is persisted BEFORE the run
    is recorded as scored, so a posting is never marked 'already judged' (and thus
    skipped forever) unless it's also safely queued."""

    def test_outbox_persisted_before_scored(self):
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual(rc, 0)
        self.assertEqual(outcome, "new")
        self.assertEqual(self.order, ["pending", "scored"])  # never scored-first

    def test_dry_run_records_nothing(self):
        args = SimpleNamespace(top=30, dry_run=True, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual(rc, 0)
        self.assertIsNone(outcome)
        self.assertEqual(self.order, [])  # no publish, no scored pollution
        self.assertFalse(ST.SCORED_FILE.exists())
        # ...except the scrape time: the boards WERE asked, so the next run
        # may narrow its window regardless of what happened after.
        self.assertIsNotNone(ST.load_last_run())

    def test_triage_skips_the_main_model_for_a_clear_no(self):
        jobs = [{"url": f"https://x.com/{i}", "title": t, "company": "C", "description": "d"}
                for i, t in enumerate(("Barista", "Writer"))]
        run.sources.collect = lambda *a, **k: [dict(j) for j in jobs]
        main_asked = []

        class Main(_FakeJudge):
            def judge(self, job):
                main_asked.append(job["title"])
                return {"verdict": "match", "score": 90, "why": "good fit"}

        triage = _Triage({"Barista": {"verdict": "no", "score": 3, "why": "coffee"}})
        run.Judge = Main
        orig = run._build_triage
        run._build_triage = lambda conf, reasons: triage
        try:
            args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
            rc, outcome = run._run_pipeline(self._conf(), args)
        finally:
            run._build_triage = orig
        self.assertEqual((rc, outcome), (0, "new"))
        self.assertEqual(triage.asked, ["Barista", "Writer"])
        self.assertEqual(main_asked, ["Writer"])
        scored = ST.load_scored()
        self.assertEqual(scored["https://x.com/0"]["verdict"], "no")
        self.assertEqual(scored["https://x.com/1"]["verdict"], "match")

    def test_posting_pages_are_fetched_concurrently_in_order(self):
        import threading
        import time as _time
        jobs = [{"url": f"https://x.com/{i}", "title": f"T{i}", "company": "C", "description": "d"}
                for i in range(4)]
        run.sources.collect = lambda *a, **k: [dict(j) for j in jobs]
        threads: set[str] = set()

        def fetch(url):
            threads.add(threading.current_thread().name)
            _time.sleep(0.02)
            return f"text for {url}"

        run.fetch.fetch_posting_text_cached = fetch
        seen_text = []

        class Main(_FakeJudge):
            def judge(self, job):
                seen_text.append(job["_posting_text"])
                return {"verdict": "match", "score": 90, "why": "ok"}

        run.Judge = Main
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        self.assertGreater(len(threads), 1)
        self.assertTrue(all(n.startswith("jobscout-fetch") for n in threads))
        # Each job got ITS page text, in candidate order.
        self.assertEqual(seen_text, [f"d\n\ntext for https://x.com/{i}" for i in range(4)])

    def test_scrape_time_recorded_after_collect(self):
        self.assertIsNone(ST.load_last_run())
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        self.assertIsNotNone(ST.load_last_run())

    def test_empty_scrape_does_not_advance_the_window(self):
        run.sources.collect = lambda *a, **k: []
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual((rc, outcome), (1, "failure"))
        self.assertIsNone(ST.load_last_run())

    def test_every_judge_call_failing_reports_run_failure(self):
        run.Judge = _FailingJudge
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual((rc, outcome), (1, "failure"))
        self.assertEqual(self.order, [])
        self.assertFalse(ST.SCORED_FILE.exists())


class TestAuditTrail(_PipelineCase):
    """Every posting the pipeline sees must end up in the audit with a disposition
    that names the rule responsible — otherwise "did it skip something I wanted?"
    stays unanswerable."""

    def _audit(self):
        """The single run file this pipeline run wrote, parsed."""
        files = sorted(A.AUDIT_DIR.glob("run-*.jsonl"))
        self.assertEqual(len(files), 1, f"expected one audit file, got {files}")
        run_ = A.load_run(files[0])
        self.assertEqual(run_.bad_lines, 0)
        return run_

    def _by_url(self):
        return {j["url"]: j for j in self._audit().jobs}

    def test_every_post_dedup_posting_gets_a_record(self):
        jobs = [{"url": f"https://x.com/{i}", "title": f"T{i}", "company": "C",
                 "description": "d"} for i in range(3)]
        run.sources.collect = lambda *a, **k: [dict(j) for j in jobs]
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        self.assertEqual(len(self._audit().jobs), 3)

    def test_the_three_exclusion_causes_are_distinguished(self):
        jobs = [
            {"url": "https://x.com/known", "title": "T0", "company": "C",
             "description": "d"},
            {"url": "https://x.com/judged", "title": "T1", "company": "C",
             "description": "d"},
            {"url": "https://x.com/blocked", "title": "Senior Data Engineer",
             "company": "Acme, Inc.", "description": "d"},
            {"url": "https://x.com/fresh", "title": "T3", "company": "C",
             "description": "d"},
        ]
        run.sources.collect = lambda *a, **k: [dict(j) for j in jobs]
        # The fake Exclusion is built positionally elsewhere and leans on the
        # blocked_positions default; here all three fields matter.
        run.dash.exclusion = lambda base: run.dash.Exclusion(
            {"https://x.com/known"}, [],
            {"acme": {run.dash.normalize_text("Senior Data Engineer")}})
        ST.save_scored({"https://x.com/judged": {
            "scored_at": "2026-09-05T08:11:00+00:00", "verdict": "no", "score": 12}})

        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        by_url = self._by_url()
        self.assertEqual(by_url["https://x.com/known"]["disposition"], A.KNOWN_LINK)
        self.assertEqual(by_url["https://x.com/judged"]["disposition"], A.ALREADY_JUDGED)
        self.assertEqual(by_url["https://x.com/blocked"]["disposition"],
                         A.BLOCKED_POSITION)
        self.assertEqual(by_url["https://x.com/fresh"]["disposition"],
                         A.PUBLISHED_MATCH)
        # The already-judged record carries the earlier verdict, so the log can
        # explain the skip without cross-referencing scored.json.
        prev = by_url["https://x.com/judged"]["stages"]["exclude"]
        self.assertEqual(prev["prev_verdict"], "no")
        self.assertEqual(prev["prev_score"], 12)
        # The blocked record names the dashboard row responsible.
        blocked = by_url["https://x.com/blocked"]["stages"]["exclude"]
        self.assertEqual(blocked["matched_company"], "acme")
        self.assertEqual(blocked["matched_title"],
                         run.dash.normalize_text("Senior Data Engineer"))

    def test_exclusion_counts_match_the_printed_total(self):
        jobs = [{"url": "https://x.com/known", "title": "T", "company": "C",
                 "description": "d"},
                {"url": "https://x.com/fresh", "title": "T", "company": "C",
                 "description": "d"}]
        run.sources.collect = lambda *a, **k: [dict(j) for j in jobs]
        run.dash.exclusion = lambda base: run.dash.Exclusion(
            {"https://x.com/known"}, [])
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        counts = self._audit().counts
        self.assertEqual(counts["dedup"], 2)
        self.assertEqual(counts["excluded_known_link"], 1)
        self.assertEqual(counts["eligible"], 1)

    def test_exclusion_order_is_first_match_wins(self):
        """A posting that is BOTH a known link and already judged is attributed to
        the first rule, so the count can't double-report it."""
        job = {"url": "https://x.com/both", "title": "T", "company": "C",
               "description": "d"}
        run.sources.collect = lambda *a, **k: [dict(job)]
        run.dash.exclusion = lambda base: run.dash.Exclusion({"https://x.com/both"}, [])
        ST.save_scored({"https://x.com/both": {
            "scored_at": "2026-09-05T08:11:00+00:00", "verdict": "no", "score": 5}})
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        counts = self._audit().counts
        self.assertEqual(counts["excluded_known_link"], 1)
        self.assertEqual(counts["excluded_already_judged"], 0)

    def test_a_published_match_records_its_verdict_and_note(self):
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        (rec,) = self._audit().jobs
        self.assertEqual(rec["disposition"], A.PUBLISHED_MATCH)
        self.assertEqual(rec["stages"]["judge"]["verdict"], "match")
        self.assertTrue(rec["stages"]["publish"]["queued"])
        self.assertIn("match", rec["stages"]["publish"]["note"])
        # Lengths only — posting text must never reach the log.
        self.assertEqual(rec["stages"]["fetch"]["text_chars"], len("posting text"))
        self.assertNotIn("posting text", json.dumps(rec))

    def test_a_triage_only_no_is_recorded_with_the_model_that_ended_it(self):
        jobs = [{"url": f"https://x.com/{i}", "title": t, "company": "C",
                 "description": "d"}
                for i, t in enumerate(("Barista", "Writer"))]
        run.sources.collect = lambda *a, **k: [dict(j) for j in jobs]
        triage = _Triage({"Barista": {"verdict": "no", "score": 3, "why": "coffee"}})
        triage.model = "small"
        orig = run._build_triage
        run._build_triage = lambda conf, reasons: triage
        try:
            args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
            run._run_pipeline(self._conf(), args)
        finally:
            run._build_triage = orig
        judged = self._by_url()["https://x.com/0"]
        self.assertEqual(judged["disposition"], A.JUDGED_NO)
        self.assertTrue(judged["stages"]["judge"]["triaged"])
        self.assertEqual(judged["stages"]["judge"]["stage"], "triage")
        self.assertEqual(judged["stages"]["judge"]["model"], "small")
        # The reason has to say the main model never saw it — that's the point.
        self.assertIn("small", judged["reason"])
        self.assertIn("never saw it", judged["reason"])

    def test_a_judge_error_is_recorded_not_lost(self):
        run.Judge = _FailingJudge
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, _ = run._run_pipeline(self._conf(), args)
        self.assertEqual(rc, 1)
        (rec,) = self._audit().jobs
        self.assertEqual(rec["disposition"], A.JUDGE_ERROR)
        self.assertTrue(rec["stages"]["judge"]["error"])

    def test_written_on_a_dry_run_without_polluting_state(self):
        args = SimpleNamespace(top=30, dry_run=True, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual((rc, outcome), (0, None))
        self.assertEqual(self.order, [])            # the existing invariant holds
        self.assertFalse(ST.SCORED_FILE.exists())
        audit_run = self._audit()
        self.assertTrue(audit_run.header["dry_run"])
        self.assertEqual(audit_run.jobs[0]["disposition"], A.PUBLISHED_MATCH)

    def test_written_when_nothing_survives_exclusion(self):
        run.dash.exclusion = lambda base: run.dash.Exclusion({"https://x.com/1"}, [])
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual((rc, outcome), (0, "none"))
        self.assertEqual(self._audit().jobs[0]["disposition"], A.KNOWN_LINK)

    def test_written_when_nothing_clears_the_prefilter(self):
        run.heuristic.rank = lambda jobs, queries, top, **kw: []
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual((rc, outcome), (0, "none"))
        self.assertEqual(self._audit().jobs[0]["disposition"], A.PREFILTER_NO_MATCH)

    def test_an_empty_scrape_still_leaves_a_header_to_explain_itself(self):
        """No postings to record, but the run happened — and the header's source
        health is exactly what answers "why did I get nothing that day?"."""
        run.sources.collect = lambda *a, **k: []
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        rc, outcome = run._run_pipeline(self._conf(), args)
        self.assertEqual((rc, outcome), (1, "failure"))
        audit_run = self._audit()
        self.assertEqual(audit_run.jobs, [])
        self.assertEqual(audit_run.header["outcome"], "failure")
        self.assertIn("source_health", audit_run.header)

    def test_written_after_scored_and_never_between_the_two(self):
        args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
        run._run_pipeline(self._conf(), args)
        self.assertEqual(self.order, ["pending", "scored"])
        self.assertEqual(len(self._audit().jobs), 1)

    def test_an_audit_failure_never_fails_the_run(self):
        def boom(*a, **k):
            raise OSError("disk full")

        original = A.Recorder._close
        A.Recorder._close = boom
        try:
            args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
            rc, outcome = run._run_pipeline(self._conf(), args)
        finally:
            A.Recorder._close = original
        self.assertEqual((rc, outcome), (0, "new"))      # the run still succeeds
        self.assertEqual(self.order, ["pending", "scored"])


class _Triage:
    """A scripted triage model: verdict/score per title, or an error."""
    def __init__(self, table):
        self.table, self.asked = table, []

    def warmup(self):
        return True

    def judge(self, job):
        self.asked.append(job["title"])
        return self.table.get(job["title"])


class _Main(_Triage):
    def judge(self, job):
        self.asked.append(job["title"])
        return {"verdict": "match", "score": 80, "why": "main"}


class TestTwoStageJudge(unittest.TestCase):
    def test_only_a_confident_triage_no_is_final(self):
        triage = _Triage({
            "Barista": {"verdict": "no", "score": 5, "why": "not a fit"},
            "Borderline": {"verdict": "no", "score": run.TRIAGE_NO_BELOW, "why": "hmm"},
            "Writer": {"verdict": "maybe", "score": 60, "why": "look"},
            "Broken": None,
        })
        main = _Main({})
        out = {t: run._judge_two_stage(main, triage, {"title": t})
               for t in ("Barista", "Borderline", "Writer", "Broken", "Unknown")}
        self.assertEqual(out["Barista"]["verdict"], "no")
        self.assertTrue(out["Barista"]["triaged"])
        # Everything else went to the main model — including a triage error.
        self.assertEqual(main.asked, ["Borderline", "Writer", "Broken", "Unknown"])
        for title in ("Borderline", "Writer", "Broken", "Unknown"):
            self.assertEqual(out[title]["why"], "main")
            self.assertNotIn("triaged", out[title])

    def test_no_triage_means_the_main_model_alone(self):
        main = _Main({})
        self.assertEqual(run._judge_two_stage(main, None, {"title": "X"})["why"], "main")

    def test_build_triage_only_when_configured_and_different(self):
        conf = SimpleNamespace(model="big", ollama_base="http://o", profile_text="p",
                               triage_model="")
        self.assertIsNone(run._build_triage(conf, []))
        conf.triage_model = "big"
        self.assertIsNone(run._build_triage(conf, []))
        conf.triage_model = "small"
        orig = run.Judge
        run.Judge = _FakeJudge
        try:
            self.assertIsNotNone(run._build_triage(conf, []))
        finally:
            run.Judge = orig


class TestLookback(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._orig = (ST.STATE_DIR, ST.LAST_RUN_FILE)
        ST.STATE_DIR, ST.LAST_RUN_FILE = self.dir, self.dir / "last_run.json"

    def tearDown(self):
        ST.STATE_DIR, ST.LAST_RUN_FILE = self._orig

    def test_first_run_is_the_full_week(self):
        from sources import jobspy
        self.assertEqual(run._lookback(SimpleNamespace(hours=0)), jobspy.HOURS_OLD)

    def test_recent_run_narrows_the_window(self):
        from sources import jobspy
        ST.save_last_run()
        self.assertEqual(run._lookback(SimpleNamespace(hours=0)), jobspy.MIN_HOURS_OLD)

    def test_explicit_hours_wins_but_is_clamped(self):
        from sources import jobspy
        ST.save_last_run()
        self.assertEqual(run._lookback(SimpleNamespace(hours=48)), 48)
        self.assertEqual(run._lookback(SimpleNamespace(hours=5)), jobspy.MIN_HOURS_OLD)
        self.assertEqual(run._lookback(SimpleNamespace(hours=9999)), jobspy.HOURS_OLD)


if __name__ == "__main__":
    unittest.main()
