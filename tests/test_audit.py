"""The audit log: one record per posting considered, and why it was or wasn't shown.

These pin the properties the log is useless without: a record for every posting,
a disposition that doesn't lie about WHY, retention that can't eat the newest run,
and — above all — that a broken audit can never take the run down with it.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pathsetup  # noqa: F401
import audit as A


@contextlib.contextmanager
def quiet():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        yield buf


def _job(url="https://x.com/1", title="Technical Writer", company="Acme, Inc.",
         **extra):
    job = {"url": url, "title": title, "company": company,
           "location": "Remote", "description": "writes docs",
           "source": "API/Remotive", "date": "2026-09-11"}
    job.update(extra)
    return job


def _conf(**extra):
    conf = SimpleNamespace(model="big", search=SimpleNamespace(queries=["docs"]),
                           cv_path=None)
    for k, v in extra.items():
        setattr(conf, k, v)
    return conf


def _args(**extra):
    args = SimpleNamespace(top=30, dry_run=False, publish_only=False)
    for k, v in extra.items():
        setattr(args, k, v)
    return args


# The clock the audit module sees during these tests. The fixtures are dated
# September 2026; with the real clock, closing a run prunes anything older than
# RETAIN_DAYS, so once that date was 14 days past, every log a test wrote was
# deleted the moment it was written.
TEST_NOW = datetime(2026, 9, 12, 15, 0, 0, tzinfo=timezone.utc)


class _AuditDirCase(unittest.TestCase):
    """Redirect AUDIT_DIR to a temp dir and pin the audit clock to TEST_NOW.
    Without the redirect the suite writes real audit files into
    brain/state/audit/ — the mistake fetch.PAGE_CACHE_DIR makes."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._orig = A.AUDIT_DIR
        A.AUDIT_DIR = self.dir / "audit"
        self._orig_now = A._now
        A._now = lambda: TEST_NOW

    def tearDown(self):
        A.AUDIT_DIR = self._orig
        A._now = self._orig_now

    def read(self, rec):
        """The records a recorder wrote, as (header, jobs)."""
        lines = [json.loads(ln) for ln in
                 rec.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return lines[0], lines[1:]


class TestRecording(_AuditDirCase):
    def test_writes_a_header_then_one_line_per_job(self):
        rec = A.Recorder()
        jobs = [_job(url="https://x.com/1"), _job(url="https://x.com/2")]
        rec.seen(jobs)
        rec.close(exit_code=0, outcome="new")
        header, records = self.read(rec)
        self.assertEqual(header["type"], "run")
        self.assertEqual(header["schema"], A.SCHEMA_VERSION)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r["type"] == "job" for r in records))

    def test_record_carries_the_identity_needed_to_find_a_posting(self):
        rec = A.Recorder()
        rec.seen([_job(url="https://x.com/1?utm_source=feed")])
        rec.close()
        _, (r,) = self.read(rec)
        self.assertEqual(r["url"], "https://x.com/1?utm_source=feed")
        self.assertEqual(r["norm_url"], "https://x.com/1")   # the exclusion key
        self.assertEqual(r["title"], "Technical Writer")
        self.assertEqual(r["company"], "Acme, Inc.")
        self.assertEqual(r["source"], "API/Remotive")

    def test_header_snapshots_the_filtering_knobs(self):
        rec = A.recorder_for(_conf(triage_model="small", embed_model="nomic",
                                   lookback_hours=48),
                             _args(top=7), triage_no_below=30)
        rec.seen([_job()])
        rec.close()
        header, _ = self.read(rec)
        cfg = header["config"]
        self.assertEqual(cfg["top"], 7)
        self.assertEqual(cfg["model"], "big")
        self.assertEqual(cfg["triage_model"], "small")
        self.assertEqual(cfg["embed_model"], "nomic")
        self.assertEqual(cfg["lookback_hours"], 48)
        self.assertEqual(cfg["triage_no_below"], 30)
        self.assertEqual(cfg["queries"], ["docs"])
        self.assertIn("prefilter_threshold", cfg)

    def test_a_conf_missing_the_newer_fields_still_logs(self):
        """A SimpleNamespace conf (or an older config.json) must cost nothing."""
        rec = A.recorder_for(SimpleNamespace(model="m"), SimpleNamespace())
        rec.seen([_job()])
        rec.close()
        self.assertIsNotNone(rec.path)
        header, records = self.read(rec)
        self.assertEqual(len(records), 1)
        self.assertEqual(header["config"]["model"], "m")

    def test_source_health_is_snapshotted_by_value(self):
        """collect() clears the live HEALTH list; a later scrape must not mutate
        what we already recorded."""
        import sources as SRC
        orig = list(SRC.HEALTH)
        try:
            SRC.HEALTH.clear()
            SRC.HEALTH.append({"key": "remotive", "label": "Remotive", "rows": 5,
                               "invalid": 0, "with_company": 5, "problem": ""})
            rec = A.Recorder()
            rec.seen([_job()])
            rec.close()
            SRC.HEALTH.clear()          # a later collect() in the same process
            header, _ = self.read(rec)
            self.assertEqual(len(header["source_health"]), 1)
            self.assertEqual(header["source_health"][0]["label"], "Remotive")
        finally:
            SRC.HEALTH[:] = orig

    def test_unseen_jobs_are_recorded_as_not_reached(self):
        rec = A.Recorder()
        rec.seen([_job(url="https://x.com/1"), _job(url="https://x.com/2")])
        rec.decide(_job(url="https://x.com/1"), A.JUDGED_NO, "nope")
        rec.close()
        _, records = self.read(rec)
        by_url = {r["url"]: r for r in records}
        self.assertEqual(by_url["https://x.com/1"]["disposition"], A.JUDGED_NO)
        self.assertEqual(by_url["https://x.com/2"]["disposition"], A.NOT_REACHED)

    def test_decide_overrides_and_last_call_wins(self):
        rec = A.Recorder()
        job = _job()
        rec.seen([job])
        rec.decide(job, A.PREFILTER_OVER_CAP, "first")
        rec.decide(job, A.JUDGED_NO, "second")
        rec.close()
        _, (r,) = self.read(rec)
        self.assertEqual(r["disposition"], A.JUDGED_NO)
        self.assertEqual(r["reason"], "second")

    def test_note_merges_stages_without_touching_the_disposition(self):
        rec = A.Recorder()
        job = _job()
        rec.seen([job])
        rec.decide(job, A.JUDGED_NO, "nope", judge={"verdict": "no"})
        rec.note(job, fetch={"text": True, "text_chars": 10})
        rec.close()
        _, (r,) = self.read(rec)
        self.assertEqual(r["disposition"], A.JUDGED_NO)
        self.assertEqual(r["stages"]["judge"]["verdict"], "no")
        self.assertEqual(r["stages"]["fetch"]["text_chars"], 10)

    def test_repeated_seen_keeps_one_record_and_counts_the_collision(self):
        rec = A.Recorder()
        rec.seen([_job()])
        rec.seen([_job()])
        rec.close()
        header, records = self.read(rec)
        self.assertEqual(len(records), 1)
        self.assertEqual(header["counts"]["key_collisions"], 1)

    def test_a_job_never_seen_is_silently_ignored(self):
        """decide() on an unknown posting must not invent a partial record."""
        rec = A.Recorder()
        rec.seen([_job(url="https://x.com/1")])
        rec.decide(_job(url="https://elsewhere.com/9"), A.JUDGED_NO, "nope")
        rec.close()
        _, records = self.read(rec)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["url"], "https://x.com/1")

    def test_dispositions_tally_matches_the_records(self):
        rec = A.Recorder()
        jobs = [_job(url=f"https://x.com/{i}") for i in range(4)]
        rec.seen(jobs)
        rec.decide(jobs[0], A.KNOWN_LINK, "known")
        rec.decide(jobs[1], A.KNOWN_LINK, "known")
        rec.decide(jobs[2], A.PUBLISHED_MATCH, "yes")
        rec.close()
        header, records = self.read(rec)
        self.assertEqual(header["dispositions"],
                         {A.KNOWN_LINK: 2, A.PUBLISHED_MATCH: 1, A.NOT_REACHED: 1})
        self.assertEqual(sum(header["dispositions"].values()), len(records))

    def test_close_is_idempotent_and_supersedes(self):
        rec = A.Recorder()
        job = _job()
        rec.seen([job])
        rec.close()
        first = rec.path
        rec.decide(job, A.JUDGED_NO, "decided later")
        rec.close()
        self.assertEqual(rec.path, first)                  # same file, rewritten
        _, (r,) = self.read(rec)
        self.assertEqual(r["disposition"], A.JUDGED_NO)
        self.assertEqual(len(list(A.AUDIT_DIR.glob("run-*.jsonl"))), 1)

    def test_two_runs_in_the_same_second_get_distinct_files(self):
        when = datetime(2026, 9, 12, 14, 31, 2, tzinfo=timezone.utc)
        first, second = A.Recorder(started=when), A.Recorder(started=when)
        for rec in (first, second):
            rec.seen([_job()])
            rec.close()
        self.assertNotEqual(first.path, second.path)
        self.assertEqual(len(list(A.AUDIT_DIR.glob("run-*.jsonl"))), 2)


class TestNeverFailsTheRun(_AuditDirCase):
    def test_a_write_failure_disables_the_log_without_raising(self):
        # A file where the directory must go, so mkdir can't succeed.
        A.AUDIT_DIR.parent.mkdir(parents=True, exist_ok=True)
        A.AUDIT_DIR.write_text("not a directory", encoding="utf-8")
        rec = A.Recorder()
        rec.seen([_job()])
        with quiet() as out:
            rec.close()          # must not raise
        self.assertIn("Audit log disabled", out.getvalue())
        self.assertIsNone(rec.path)

    def test_path_stays_none_when_the_write_itself_fails(self):
        """A path is only published once the bytes are down — otherwise the run
        prints "Audit: <file>" for a file that was never created."""
        A.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(A.AUDIT_DIR, 0o500)          # traversable, not writable
        try:
            rec = A.Recorder()
            rec.seen([_job()])
            with quiet() as out:
                rec.close()
            self.assertIn("Audit log disabled", out.getvalue())
            self.assertIsNone(rec.path)
        finally:
            os.chmod(A.AUDIT_DIR, 0o700)

    def test_a_disabled_recorder_accepts_every_call(self):
        rec = A.Recorder(enabled=False)
        job = _job()
        rec.seen([job])
        rec.decide(job, A.JUDGED_NO, "nope")
        rec.note(job, fetch={})
        rec.prefilter([job], [], {})
        rec.counts(raw=1)
        rec.close(exit_code=0, outcome="none")
        self.assertIsNone(rec.path)
        self.assertFalse(A.AUDIT_DIR.exists())

    def test_a_non_serializable_stage_value_degrades_instead_of_raising(self):
        rec = A.Recorder()
        job = _job()
        rec.seen([job])
        rec.decide(job, A.JUDGED_NO, "nope", judge={"model": object()})
        rec.close()
        _, (r,) = self.read(rec)      # parsed as JSON, so it was written validly
        self.assertIsInstance(r["stages"]["judge"]["model"], str)

    def test_unicode_line_breaks_in_a_title_stay_on_one_line(self):
        """Regression: json.dumps(ensure_ascii=False) leaves NEL/U+2028/U+2029 raw,
        and str.splitlines() treats them as breaks — so a real posting title tore
        one record into unparseable halves. Board text genuinely contains these."""
        breaks = ["", " ", " ", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]
        title = "Writer" + "".join(breaks) + "Remote"
        rec = A.Recorder()
        rec.seen([_job(title=title)])
        rec.close()
        raw = rec.path.read_text(encoding="utf-8")
        self.assertEqual(len(raw.splitlines()), 2)      # header + one job, no tearing
        parsed = A.load_run(rec.path)
        self.assertEqual(parsed.bad_lines, 0)
        self.assertEqual(parsed.jobs[0]["title"], title)   # escaped, not mangled

    def test_one_broken_call_does_not_abort_the_rest_of_the_run(self):
        rec = A.Recorder()
        rec.seen([_job()])
        with quiet():
            rec.counts(**{"bad": object()})   # harmless; counts take anything
            rec.close()
        self.assertIsNotNone(rec.path)


class TestPrefilterRecording(_AuditDirCase):
    def _run(self, trace):
        jobs = [_job(url="https://x.com/1"), _job(url="https://x.com/2"),
                _job(url="https://x.com/3")]
        rec = A.Recorder()
        rec.seen(jobs)
        rec.prefilter(jobs, [jobs[0]], trace)
        rec.close()
        _, records = self.read(rec)
        return {r["url"]: r for r in records}

    def test_separates_over_cap_from_no_match(self):
        trace = {
            "threshold": 3, "cap": 1, "kept": 2, "cutoff_score": 40,
            "embedded": True,
            "jobs": [
                {"keyword_score": 12, "semantic_points": 28, "score": 40,
                 "sim": 0.9, "rescued": False, "cleared": True, "returned": True,
                 "rank": 0},
                {"keyword_score": 12, "semantic_points": 13, "score": 25,
                 "sim": 0.7, "rescued": False, "cleared": True, "returned": False,
                 "rank": 1},
                {"keyword_score": 0, "semantic_points": 5, "score": 5,
                 "sim": 0.2, "rescued": False, "cleared": False, "returned": False,
                 "rank": None},
            ],
        }
        by_url = self._run(trace)
        # Survived: stage detail recorded, disposition left for the judge.
        self.assertEqual(by_url["https://x.com/1"]["disposition"], A.NOT_REACHED)
        self.assertEqual(by_url["https://x.com/1"]["stages"]["prefilter"]["score"], 40)
        # Cleared the filter, lost the cap — the fixable case.
        over = by_url["https://x.com/2"]
        self.assertEqual(over["disposition"], A.PREFILTER_OVER_CAP)
        self.assertIn("--top 1", over["reason"])
        self.assertIn("cut off at 40", over["reason"])
        self.assertEqual(over["stages"]["prefilter"]["keyword_score"], 12)
        self.assertEqual(over["stages"]["prefilter"]["semantic_points"], 13)
        # Never cleared the filter.
        self.assertEqual(by_url["https://x.com/3"]["disposition"], A.PREFILTER_NO_MATCH)

    def test_no_match_reason_never_claims_below_threshold_when_the_score_is_high(self):
        """rank() tests the KEYWORD score before adding semantic points, so a
        dropped job can carry a high final score. The reason must not say
        'below threshold' about a score of 32."""
        trace = {
            "threshold": 3, "cap": 5, "kept": 1, "cutoff_score": 52,
            "embedded": True,
            "jobs": [
                {"keyword_score": 12, "semantic_points": 40, "score": 52,
                 "cleared": True, "returned": True, "rank": 0, "sim": 1.0},
                {"keyword_score": 0, "semantic_points": 32, "score": 32,
                 "cleared": False, "returned": False, "rank": None, "sim": 0.75},
                {"keyword_score": 0, "semantic_points": 0, "score": 0,
                 "cleared": False, "returned": False, "rank": None, "sim": 0.0},
            ],
        }
        by_url = self._run(trace)
        r = by_url["https://x.com/2"]
        self.assertEqual(r["disposition"], A.PREFILTER_NO_MATCH)
        self.assertNotIn("below", r["reason"].lower())
        self.assertIn("outlier", r["reason"])
        self.assertEqual(r["stages"]["prefilter"]["score"], 32)

    def test_an_empty_trace_still_records_a_drop(self):
        """heuristic.rank may be stubbed (it is, in test_run.py) and fill nothing;
        the audit must fall back to "dropped" rather than lose the posting."""
        by_url = self._run({})
        self.assertEqual(by_url["https://x.com/2"]["disposition"], A.PREFILTER_NO_MATCH)
        self.assertIn("no trace", by_url["https://x.com/2"]["reason"])
        self.assertEqual(by_url["https://x.com/1"]["disposition"], A.NOT_REACHED)

    def test_a_mismatched_trace_length_is_ignored_not_misattributed(self):
        """Wrong-length trace must never pair job 1's score with job 2."""
        by_url = self._run({"cap": 1, "jobs": [{"score": 99, "cleared": True}]})
        self.assertEqual(by_url["https://x.com/2"]["disposition"], A.PREFILTER_NO_MATCH)
        self.assertNotIn("score", by_url["https://x.com/2"]["stages"]["prefilter"])


class TestRetention(_AuditDirCase):
    def _write(self, stamp, body='{"type": "run"}'):
        A.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        path = A.AUDIT_DIR / f"run-{stamp}.jsonl"
        path.write_text(body + "\n", encoding="utf-8")
        return path

    def _stamp(self, days_ago):
        return (TEST_NOW - timedelta(days=days_ago)).strftime("%Y%m%d-%H%M%S")

    def test_deletes_only_files_past_the_window(self):
        old = self._write(self._stamp(20))
        recent = self._write(self._stamp(1))
        self.assertEqual(A.prune(14), 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_leaves_an_unparseable_name_alone(self):
        """Never delete what we can't date."""
        A.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        junk = A.AUDIT_DIR / "run-garbage.jsonl"
        junk.write_text("{}\n", encoding="utf-8")
        other = A.AUDIT_DIR / "notes.txt"
        other.write_text("mine", encoding="utf-8")
        self._write(self._stamp(40))
        A.prune(14)
        self.assertTrue(junk.exists())
        self.assertTrue(other.exists())

    def test_keeps_a_same_second_suffixed_file(self):
        path = self._write(self._stamp(1) + "-2")
        A.prune(14)
        self.assertTrue(path.exists())

    def test_prunes_a_suffixed_file_that_is_old(self):
        path = self._write(self._stamp(40) + "-3")
        A.prune(14)
        self.assertFalse(path.exists())

    def test_close_never_prunes_the_run_it_just_wrote(self):
        """Pruning happens after the rename; a zero/absurd window must not eat it."""
        rec = A.Recorder(retain_days=0)
        rec.seen([_job()])
        rec.close()
        self.assertTrue(rec.path.exists())

    def test_missing_dir_prunes_nothing_and_does_not_raise(self):
        self.assertEqual(A.prune(14), 0)

    def test_config_retain_days_is_honoured(self):
        rec = A.recorder_for(_conf(audit_retain_days=3), _args())
        self.assertEqual(rec.retain_days, 3)

    def test_zero_or_garbage_retain_days_falls_back_to_the_default(self):
        for value in (0, None, "", "nonsense"):
            with self.subTest(value=value):
                rec = A.recorder_for(_conf(audit_retain_days=value), _args())
                self.assertEqual(rec.retain_days, A.RETAIN_DAYS)


class TestReading(_AuditDirCase):
    def test_load_run_skips_and_counts_a_corrupt_line(self):
        A.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        path = A.AUDIT_DIR / "run-20260912-143102.jsonl"
        path.write_text('{"type": "run", "run_id": "20260912-143102"}\n'
                        '{"type": "job", "url": "u", "disposition": "judged-no"}\n'
                        '{"type": "job", "url": "trunc\n',
                        encoding="utf-8")
        run = A.load_run(path)
        self.assertEqual(len(run.jobs), 1)
        self.assertEqual(run.bad_lines, 1)
        self.assertEqual(run.run_id, "20260912-143102")

    def test_runs_are_newest_first(self):
        for stamp in ("20260910-010101", "20260912-010101", "20260911-010101"):
            A.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
            (A.AUDIT_DIR / f"run-{stamp}.jsonl").write_text(
                json.dumps({"type": "run", "run_id": stamp}) + "\n", encoding="utf-8")
        self.assertEqual([r.run_id for r in A.load_runs()],
                         ["20260912-010101", "20260911-010101", "20260910-010101"])

    def test_tally_falls_back_to_counting_when_the_header_lacks_it(self):
        A.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        path = A.AUDIT_DIR / "run-20260912-143102.jsonl"
        path.write_text('{"type": "run"}\n'
                        '{"type": "job", "disposition": "judged-no"}\n'
                        '{"type": "job", "disposition": "judged-no"}\n',
                        encoding="utf-8")
        self.assertEqual(A.load_run(path).tally(), {"judged-no": 2})


class TestViewer(_AuditDirCase):
    """The CLI is the whole point — a log nobody can read audits nothing."""

    def _seed(self):
        rec = A.Recorder(started=datetime(2026, 9, 12, 14, 31, 2, tzinfo=timezone.utc))
        jobs = [_job(url=f"https://x.com/{i}", title=f"Role {i}",
                     company=f"Co {i}") for i in range(6)]
        rec.seen(jobs)
        rec.counts(raw=10, dedup=6, dedup_dropped=4, published_added=1)
        rec.decide(jobs[0], A.KNOWN_LINK, "already on the dashboard",
                   exclude={"rule": "known-link", "norm_url": "https://x.com/0"})
        rec.decide(jobs[1], A.BLOCKED_POSITION, "fuzzy match",
                   exclude={"rule": "blocked-position", "matched_company": "acme",
                            "matched_title": "senior technical writer",
                            "job_company_norm": "acme inc",
                            "job_title_norm": "senior technical writer remote"})
        rec.decide(jobs[2], A.PREFILTER_OVER_CAP, "lost the cap",
                   prefilter={"keyword_score": 12, "semantic_points": 13, "score": 25,
                              "sim": 0.71, "cleared": True, "kept": 84,
                              "cutoff_score": 26, "cap": 30, "rank": 40})
        rec.decide(jobs[3], A.PREFILTER_OVER_CAP, "lost the cap",
                   prefilter={"keyword_score": 0, "semantic_points": 24, "score": 24,
                              "sim": 0.78, "rescued": True, "cleared": True,
                              "kept": 84, "cutoff_score": 26, "cap": 30, "rank": 41})
        rec.decide(jobs[4], A.JUDGED_NO, "triage said no",
                   judge={"verdict": "no", "score": 12, "why": "wrong field",
                          "triaged": True, "stage": "triage", "model": "small"})
        rec.decide(jobs[5], A.PUBLISHED_MATCH, "big said match 90/100",
                   judge={"verdict": "match", "score": 90, "triaged": False,
                          "model": "big"},
                   publish={"queued": True, "note": "match 90/100"})
        rec.close(exit_code=0, outcome="new")
        return rec

    def test_empty_dir_is_not_an_error(self):
        with quiet() as out:
            self.assertEqual(A.main([]), 0)
        self.assertIn("No audit logs yet", out.getvalue())

    def test_default_summary_lists_every_disposition(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main([]), 0)
        text = out.getvalue()
        self.assertIn("6 postings after dedup (10 raw, 4 duplicates)", text)
        for name in (A.KNOWN_LINK, A.BLOCKED_POSITION, A.PREFILTER_OVER_CAP,
                     A.JUDGED_NO, A.PUBLISHED_MATCH):
            self.assertIn(name, text)
        self.assertIn("triage model alone", text)

    def test_runs_listing(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--runs"]), 0)
        self.assertIn("20260912-143102", out.getvalue())

    def test_drops_omits_published_rows(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--drops"]), 0)
        text = out.getvalue()
        self.assertIn(A.KNOWN_LINK, text)
        self.assertIn(A.JUDGED_NO, text)
        self.assertNotIn(A.PUBLISHED_MATCH, text)

    def test_blocked_position_names_the_row_doing_the_blocking(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--disposition", "blocked-position"]), 0)
        text = out.getvalue()
        self.assertIn("senior technical writer", text)
        self.assertIn("acme inc", text)            # the job's own normalized form
        self.assertIn("HIDES a job you wanted", text)

    def test_near_miss_orders_by_score_and_shows_the_cutoff(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--near-miss"]), 0)
        text = out.getvalue()
        self.assertIn("lowest one judged scored 26", text)
        self.assertIn("meaning only", text)        # the rescued one is flagged
        self.assertLess(text.index("Role 2"), text.index("Role 3"))  # 25 before 24

    def test_near_miss_with_nothing_over_the_cap(self):
        rec = A.Recorder()
        rec.seen([_job()])
        rec.close()
        with quiet() as out:
            self.assertEqual(A.main(["--near-miss"]), 0)
        self.assertIn("nothing lost the --top cap", out.getvalue())

    def test_triage_only_filter(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--triage-only"]), 0)
        text = out.getvalue()
        self.assertIn("Role 4", text)
        self.assertNotIn("Role 5", text)           # decided by the main model

    def test_search_finds_a_posting_by_company(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--search", "co 1"]), 0)
        self.assertIn("Role 1", out.getvalue())

    def test_search_reports_no_hits_without_failing(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--search", "nothing matches this"]), 0)
        self.assertIn("0 match", out.getvalue())

    def test_json_output_is_parseable(self):
        self._seed()
        with quiet() as out:
            self.assertEqual(A.main(["--json"]), 0)
        lines = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(lines[0]["type"], "run")
        self.assertEqual(len(lines), 7)            # header + 6 jobs

    def test_unknown_run_id_exits_one(self):
        self._seed()
        with quiet():
            self.assertEqual(A.main(["--run", "nope"]), 1)

    def test_unknown_disposition_exits_two(self):
        self._seed()
        with quiet(), self.assertRaises(SystemExit) as cm:
            A.main(["--disposition", "not-a-real-one"])
        self.assertEqual(cm.exception.code, 2)

    def test_every_disposition_is_an_accepted_choice(self):
        """argparse choices and the enum must not drift apart."""
        self._seed()
        for name in A.DISPOSITIONS:
            with self.subTest(name=name), quiet():
                self.assertEqual(A.main(["--disposition", name]), 0)


if __name__ == "__main__":
    unittest.main()
