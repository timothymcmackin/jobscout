#!/usr/bin/env python3
"""The audit log — every posting the brain considered, and why it did or didn't
show it to you.

The pipeline decides in six stages but only the last one used to explain itself:
a judged job carries its verdict into the dashboard row's Notes or the reject
ledger, while everything dropped EARLIER was reported as a bare count on stdout
and then forgotten. That made the one question you actually want to ask —
"did it skip something I'd have wanted?" — unanswerable. This module answers it.

One JSONL file per run under brain/state/audit/: a header line carrying the
filtering knobs that applied, then one line per unique posting (after dedup)
naming its terminal disposition and the reason, in plain English.

Read it with this same module as a CLI:

    brain/audit.py                  the last run's summary
    brain/audit.py --drops          everything NOT published, grouped by cause
    brain/audit.py --near-miss      the best jobs the --top cap left out
    brain/audit.py --disposition blocked-position
    brain/audit.py --search "acme"

PRIVACY: a record carries the posting's URL, title, company, source, date,
scores, and the judge's one-line `why` (already capped at 300 chars upstream).
It NEVER stores posting text — only character counts — and nothing from
profile.md or cv.md. The file is a history of what you were looking for, which
is why it's pruned by age and why brain/state/ is gitignored. Nothing in it is
ever transmitted anywhere.

AUDIT I/O MUST NEVER FAIL A RUN. Every public Recorder method is wrapped: a
failure disables the log for the rest of the run, prints one line to stderr, and
lets the pipeline carry on. A diagnostic that can break the thing it diagnoses
is worse than no diagnostic.

AUDIT_DIR is read at CALL time, never captured into another constant at import —
that is what lets the tests point it at a temp dir (the way tests rebind
state.SCORED_FILE). Don't "optimise" it into a module-level cached path.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# So `brain/audit.py` works as a standalone CLI, the same way run.py does it.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import heuristic                 # noqa: E402
from config import STATE_DIR     # noqa: E402

AUDIT_DIR = STATE_DIR / "audit"
# How long a run's audit is kept. Short on purpose: this is a diagnostic and a
# record of your job search, not an archive. Override with `audit_retain_days`.
RETAIN_DAYS = 14
SCHEMA_VERSION = 1
RUN_PREFIX = "run-"
RUN_SUFFIX = ".jsonl"
_STAMP_FMT = "%Y%m%d-%H%M%S"

# --- dispositions, in pipeline order ----------------------------------------
# Stable wire names: they're written into the log and accepted on the CLI, so
# renaming one breaks reading older files.
NOT_REACHED = "not-reached"
KNOWN_LINK = "known-link"
ALREADY_JUDGED = "already-judged"
BLOCKED_POSITION = "blocked-position"
PREFILTER_NO_MATCH = "prefilter-no-match"
PREFILTER_OVER_CAP = "prefilter-over-cap"
JUDGE_ERROR = "judge-error"
JUDGED_NO = "judged-no"
PUBLISHED_MAYBE = "published-maybe"
PUBLISHED_MATCH = "published-match"
PUBLISHED_UNREAD = "published-unread"

DISPOSITIONS = (
    KNOWN_LINK, ALREADY_JUDGED, BLOCKED_POSITION,
    PREFILTER_NO_MATCH, PREFILTER_OVER_CAP,
    JUDGE_ERROR, JUDGED_NO, PUBLISHED_UNREAD, PUBLISHED_MAYBE, PUBLISHED_MATCH,
    NOT_REACHED,
)

# One line each, for the summary view.
BLURBS = {
    KNOWN_LINK: "already on the dashboard",
    ALREADY_JUDGED: "an earlier run already decided it",
    BLOCKED_POSITION: "a dashboard row's (company, title) matched fuzzily",
    PREFILTER_NO_MATCH: "no keyword hit, and similarity wasn't an outlier",
    PREFILTER_OVER_CAP: "cleared the prefilter, then lost the --top cap",
    JUDGE_ERROR: "the model gave no usable verdict",
    JUDGED_NO: "the model said no",
    PUBLISHED_MAYBE: "published to the dashboard as a maybe",
    PUBLISHED_MATCH: "published to the dashboard as a match",
    PUBLISHED_UNREAD: "published unjudged: the posting text couldn't be read",
    NOT_REACHED: "the run ended before this one was decided",
}
# The two worth a second look when a job you wanted never appeared: one is a
# fuzzy match that may be wrong, the other is a cap you can simply raise.
SUSPECT = (BLOCKED_POSITION, PREFILTER_OVER_CAP)
PUBLISHED = (PUBLISHED_MATCH, PUBLISHED_MAYBE, PUBLISHED_UNREAD)

# Transient key the recorder caches on each job dict, alongside the pipeline's
# own _score/_sim/_posting_text. Keyed by state.job_id rather than id(job)
# because run.py rebinds its job list and CPython recycles freed dicts' ids.
KEY_FIELD = "_audit_key"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _run_id(when: datetime) -> str:
    return when.strftime(_STAMP_FMT)


# --- recording --------------------------------------------------------------

def recorder_for(conf, args, **extra) -> "Recorder":
    """Build the recorder for one pipeline run. Never raises — a broken config
    costs you the audit log, not the run.

    `extra` takes knobs the recorder can't reach on its own (run.py's own module
    constants); passing them in beats importing run.py from here, which would be
    a cycle."""
    try:
        days = int(getattr(conf, "audit_retain_days", 0) or 0) or RETAIN_DAYS
    except (TypeError, ValueError):
        days = RETAIN_DAYS
    try:
        rec = Recorder(retain_days=days)
        rec.begin(conf, args, **extra)
        return rec
    except Exception as exc:   # noqa: BLE001 — see module docstring
        print(f"! Audit log off for this run ({exc!r}).", file=sys.stderr)
        return Recorder(enabled=False)


class Recorder:
    """Collects one record per posting, then writes the run's JSONL file.

    Buffered in memory and written once (at each exit, plus once after judging):
    a job's disposition isn't terminal until the judge answers, so streaming
    would mean rewriting lines. The cost is that a hard crash loses that run's
    audit — acceptable for a diagnostic, and the alternative can't express a
    not-yet-decided record at all.
    """

    def __init__(self, *, retain_days: int = RETAIN_DAYS, enabled: bool = True,
                 started: datetime | None = None) -> None:
        self.enabled = enabled
        self.retain_days = retain_days
        self.started = started or _now()
        self.run_id = _run_id(self.started)
        self._records: dict[str, dict] = {}
        self._order: list[str] = []
        self._header: dict = {}
        self._counts: dict = {}
        self._broken = False
        self._path: Path | None = None
        self.key_collisions = 0

    # -- the never-throw wrapper --------------------------------------------

    def _guard(self, fn, *a, **k):
        if self._broken or not self.enabled:
            return None
        try:
            return fn(*a, **k)
        except Exception as exc:   # noqa: BLE001 — an audit must never fail the run
            self._broken = True
            print(f"  ! Audit log disabled for this run ({exc!r}).",
                  file=sys.stderr, flush=True)
            return None

    # -- public surface ------------------------------------------------------

    def begin(self, conf, args, **extra) -> None:
        """Snapshot the knobs that decide what gets filtered. Everything is read
        via getattr: a SimpleNamespace conf (the tests) won't carry the newer
        optional fields, and a missing knob must not cost the whole log."""
        self._guard(self._begin, conf, args, extra)

    def seen(self, jobs: list[dict]) -> None:
        """Open a record for every unique posting after dedup."""
        self._guard(self._seen, jobs)

    def decide(self, job: dict, disposition: str, reason: str = "", **stages) -> None:
        """Set a posting's terminal disposition. Last call wins."""
        self._guard(self._decide, job, disposition, reason, stages)

    def note(self, job: dict, **stages) -> None:
        """Merge stage detail without changing the disposition."""
        self._guard(self._note, job, stages)

    def prefilter(self, jobs: list[dict], candidates: list[dict],
                  trace: dict | None) -> None:
        """Record the prefilter's verdict on every job it saw."""
        self._guard(self._prefilter, jobs, candidates, trace or {})

    def counts(self, **counts) -> None:
        self._guard(self._counts.update, counts)

    def close(self, exit_code: int | None = None, outcome: str | None = None) -> None:
        """Write the file. Idempotent by atomic rename, so calling it again after
        more records land just supersedes the earlier version."""
        self._guard(self._close, exit_code, outcome)

    @property
    def path(self) -> Path | None:
        """Where this run's audit landed, once written."""
        return self._path

    # -- implementations -----------------------------------------------------

    def _begin(self, conf, args, extra: dict) -> None:
        search = getattr(conf, "search", None)
        self._header = {
            "model": getattr(conf, "model", ""),
            "triage_model": getattr(conf, "triage_model", ""),
            "embed_model": getattr(conf, "embed_model", ""),
            "top": getattr(args, "top", None),
            "dry_run": bool(getattr(args, "dry_run", False)),
            "lookback_hours": getattr(conf, "lookback_hours", 0),
            "prefilter_threshold": heuristic.PREFILTER_THRESHOLD,
            "embed_weight": heuristic.EMBED_WEIGHT,
            "rescue_sigma": heuristic.RESCUE_SIGMA,
            "queries": list(getattr(search, "queries", []) or []),
            "seniority": getattr(search, "seniority", ""),
            "remote_preference": getattr(search, "remote_preference", ""),
            "cv_path": getattr(conf, "cv_path", None),
        }
        self._header.update(extra)

    def _seen(self, jobs: list[dict]) -> None:
        import state
        for j in jobs:
            key = state.job_id(j)
            j[KEY_FIELD] = key
            if key in self._records:
                # Can't happen for post-dedup jobs (dedup and job_id apply the
                # same URL rule), but keep the first rather than overwrite —
                # losing a record is worse than a duplicate we can count.
                self.key_collisions += 1
                continue
            self._order.append(key)
            self._records[key] = {
                "type": "job",
                "run_id": self.run_id,
                "key": key,
                "url": j.get("url", ""),
                "norm_url": _norm_url(j.get("url", "")),
                "title": j.get("title", ""),
                "company": j.get("company", ""),
                "location": j.get("location", ""),
                "source": j.get("source", ""),
                "date": j.get("date", ""),
                "disposition": NOT_REACHED,
                "reason": "the run ended before this posting was decided",
                "stages": {},
            }

    def _record(self, job: dict) -> dict | None:
        key = job.get(KEY_FIELD)
        if key is None:
            import state
            key = state.job_id(job)
        return self._records.get(key)

    def _decide(self, job: dict, disposition: str, reason: str, stages: dict) -> None:
        rec = self._record(job)
        if rec is None:
            return
        rec["disposition"] = disposition
        rec["reason"] = reason
        for name, detail in stages.items():
            rec["stages"][name] = detail

    def _note(self, job: dict, stages: dict) -> None:
        rec = self._record(job)
        if rec is None:
            return
        for name, detail in stages.items():
            rec["stages"][name] = detail

    def _prefilter(self, jobs: list[dict], candidates: list[dict], trace: dict) -> None:
        shared = {k: trace.get(k) for k in
                  ("threshold", "cap", "kept", "cutoff_score", "embedded")}
        per_job = trace.get("jobs") or []
        detail_by_key = {}
        if len(per_job) == len(jobs):
            for j, detail in zip(jobs, per_job):
                detail_by_key[j.get(KEY_FIELD)] = detail
        survived = {j.get(KEY_FIELD) for j in candidates}

        for j in jobs:
            key = j.get(KEY_FIELD)
            detail = dict(detail_by_key.get(key) or {})
            detail.update({k: v for k, v in shared.items() if v is not None})
            if key in survived:
                self._note(j, {"prefilter": detail})
                continue
            # Two very different drops. "Cleared but outranked" is the one you
            # fix by raising --top; "no match" means the filter never wanted it.
            if detail.get("cleared"):
                rank = detail.get("rank")
                where = (f", this ranked {rank + 1} of {detail.get('kept')}"
                         if isinstance(rank, int) else "")
                self._decide(j, PREFILTER_OVER_CAP,
                             f"{_score_phrase(detail)}; the --top {shared.get('cap')} "
                             f"cap cut off at {shared.get('cutoff_score')}{where}",
                             {"prefilter": detail})
            elif detail:
                self._decide(j, PREFILTER_NO_MATCH, _no_match_reason(detail, shared),
                             {"prefilter": detail})
            else:
                self._decide(j, PREFILTER_NO_MATCH,
                             "dropped by the prefilter (no trace available)",
                             {"prefilter": detail})

    def _close(self, exit_code, outcome) -> None:
        import sources
        import state
        header = {
            "type": "run",
            "schema": SCHEMA_VERSION,
            "run_id": self.run_id,
            "started_at": self.started.isoformat(timespec="seconds"),
            "finished_at": _now().isoformat(timespec="seconds"),
            "exit_code": exit_code,
            "outcome": outcome,
            "dry_run": bool(self._header.get("dry_run")),
            "config": dict(self._header),
            "counts": dict(self._counts, records=len(self._records),
                           key_collisions=self.key_collisions),
            "dispositions": self._tally(),
            # By value: collect() clears the live list, and a later scrape in the
            # same process would otherwise mutate what we just "saved".
            "source_health": [dict(h) for h in getattr(sources, "HEALTH", [])],
        }
        lines = [_dumps(header)]
        lines += [_dumps(self._records[k]) for k in self._order]

        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        # Claim the filename locally and only publish it on `path` once the bytes
        # are down, so a caller never prints a path to a file that isn't there.
        target = self._path or _free_path(self.run_id)
        state.atomic_write(target, "\n".join(lines) + "\n")
        self._path = target
        # AFTER the rename, never before: the newest run must not be prunable.
        prune(self.retain_days)

    def _tally(self) -> dict:
        out: dict[str, int] = {}
        for rec in self._records.values():
            d = rec["disposition"]
            out[d] = out.get(d, 0) + 1
        return {d: out[d] for d in DISPOSITIONS if d in out}


# Characters json.dumps leaves raw under ensure_ascii=False but that count as
# line breaks to str.splitlines() (and to plenty of other line-oriented tools).
# Job descriptions really do carry them, and one unescaped NEL turns a single
# record into two unparseable halves — so escape them on the way out.
_LINEBREAKS = {"": "\\u0085", " ": "\\u2028", " ": "\\u2029",
               "": "\\u000b", "": "\\u000c", "": "\\u001c",
               "": "\\u001d", "": "\\u001e"}


def _dumps(obj) -> str:
    """One JSONL line. default=str so one odd value degrades to a string instead
    of costing the whole log."""
    line = json.dumps(obj, ensure_ascii=False, default=str)
    for raw, escaped in _LINEBREAKS.items():
        if raw in line:
            line = line.replace(raw, escaped)
    return line


def _norm_url(url: str) -> str:
    """The exact key the exclusion test uses, so "why did this count as a known
    link?" is answerable from the log alone."""
    try:
        import dashboard as dash
        return dash.normalize_url(url or "")
    except Exception:   # noqa: BLE001
        return url or ""


def _score_phrase(detail: dict) -> str:
    kw = detail.get("keyword_score")
    sem = detail.get("semantic_points")
    if kw is None:
        return f"scored {detail.get('score')}"
    if sem:
        return f"scored {detail.get('score')} (keyword {kw} + meaning {sem})"
    return f"scored {detail.get('score')} on keywords"


def _no_match_reason(detail: dict, shared: dict) -> str:
    """Why a job never cleared the prefilter.

    Deliberately NOT phrased as "below the threshold": heuristic.rank tests the
    keyword score against the threshold BEFORE adding the semantic points, so a
    job can finish with a score far above the threshold and still be dropped
    here. Saying "below threshold" would make this log lie."""
    kw = detail.get("keyword_score", 0)
    if shared.get("embedded"):
        if kw:
            return (f"keyword score {kw} was under the threshold of "
                    f"{shared.get('threshold')}, and its similarity "
                    f"({detail.get('sim')}) wasn't an outlier for this batch")
        return (f"none of your search terms appeared in it, and its similarity "
                f"({detail.get('sim')}) wasn't an outlier for this batch "
                f"(needs mean + {heuristic.RESCUE_SIGMA}σ)")
    return (f"keyword score {kw} was under the threshold of "
            f"{shared.get('threshold')} (no semantic rerank this run)")


# --- retention --------------------------------------------------------------

def _free_path(run_id: str) -> Path:
    """An unused filename for this run id — two runs inside the same second get
    -2, -3 rather than one silently overwriting the other."""
    path = AUDIT_DIR / f"{RUN_PREFIX}{run_id}{RUN_SUFFIX}"
    n = 2
    while path.exists():
        path = AUDIT_DIR / f"{RUN_PREFIX}{run_id}-{n}{RUN_SUFFIX}"
        n += 1
    return path


def _stamp_of(path: Path) -> datetime | None:
    """The run time encoded in a filename, or None when it doesn't parse."""
    name = path.name
    if not name.startswith(RUN_PREFIX) or not name.endswith(RUN_SUFFIX):
        return None
    core = name[len(RUN_PREFIX):-len(RUN_SUFFIX)]
    try:
        # The first 15 chars are "YYYYmmdd-HHMMSS"; a same-second "-2" suffix follows.
        return datetime.strptime(core[:15], _STAMP_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def prune(retain_days: int = RETAIN_DAYS) -> int:
    """Delete audit files older than `retain_days`, by the date in the FILENAME.

    Not mtime: a restore or a stray `touch` would otherwise resurrect or destroy
    the wrong runs. A filename that doesn't parse is left alone — never delete
    what we can't date. Returns how many were removed."""
    cutoff = _now() - timedelta(days=max(1, retain_days))
    removed = 0
    try:
        entries = sorted(AUDIT_DIR.glob(f"{RUN_PREFIX}*{RUN_SUFFIX}"))
    except OSError:
        return 0
    for path in entries:
        stamp = _stamp_of(path)
        if stamp is None or stamp >= cutoff:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


# --- reading ----------------------------------------------------------------

class Run:
    """One parsed audit file."""

    def __init__(self, path: Path, header: dict, jobs: list[dict], bad_lines: int):
        self.path = path
        self.header = header
        self.jobs = jobs
        self.bad_lines = bad_lines

    @property
    def run_id(self) -> str:
        return str(self.header.get("run_id") or self.path.stem)

    @property
    def config(self) -> dict:
        return self.header.get("config") or {}

    @property
    def counts(self) -> dict:
        return self.header.get("counts") or {}

    def by_disposition(self, name: str) -> list[dict]:
        return [j for j in self.jobs if j.get("disposition") == name]

    def tally(self) -> dict:
        out = self.header.get("dispositions")
        if isinstance(out, dict) and out:
            return out
        counted: dict[str, int] = {}
        for j in self.jobs:
            d = str(j.get("disposition"))
            counted[d] = counted.get(d, 0) + 1
        return counted


def load_run(path: Path) -> Run | None:
    """Parse one audit file, fail-soft: a truncated or non-JSON line is skipped
    and counted (a run killed mid-write still reads)."""
    header: dict = {}
    jobs: list[dict] = []
    bad = 0
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    # split("\n"), not splitlines(): the latter also breaks on NEL/U+2028/U+2029,
    # which would tear one record into unparseable halves. _dumps escapes those
    # now, but a file written before that fix must still read.
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
        elif obj.get("type") == "run":
            header = obj
        elif obj.get("type") == "job":
            jobs.append(obj)
    return Run(path, header, jobs, bad)


def run_files() -> list[Path]:
    """Retained audit files, newest first."""
    try:
        paths = list(AUDIT_DIR.glob(f"{RUN_PREFIX}*{RUN_SUFFIX}"))
    except OSError:
        return []
    return sorted(paths, key=lambda p: p.name, reverse=True)


def load_runs(limit: int | None = None) -> list[Run]:
    runs = []
    for path in run_files():
        run = load_run(path)
        if run is not None:
            runs.append(run)
        if limit is not None and len(runs) >= limit:
            break
    return runs


# --- viewer -----------------------------------------------------------------

def _local(iso: str) -> str:
    try:
        return (datetime.fromisoformat(iso).astimezone()
                .strftime("%Y-%m-%d %H:%M"))
    except (TypeError, ValueError):
        return iso or "?"


def _duration(header: dict) -> str:
    try:
        a = datetime.fromisoformat(header["started_at"])
        b = datetime.fromisoformat(header["finished_at"])
    except (KeyError, TypeError, ValueError):
        return ""
    secs = max(int((b - a).total_seconds()), 0)
    return f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def _job_line(j: dict) -> str:
    title = (j.get("title") or "?")[:52]
    company = (j.get("company") or "?")[:30]
    return f"{title:54} {company}"


def _print_header(run: Run) -> None:
    h = run.header
    c = run.counts
    dry = "  [dry run]" if h.get("dry_run") or run.config.get("dry_run") else ""
    bits = [f"Run {run.run_id}", _local(str(h.get("started_at", "")))]
    dur = _duration(h)
    if dur:
        bits.append(dur)
    if c.get("published_added") is not None:
        bits.append(f"published {c['published_added']} new")
    print(" · ".join(bits) + dry)
    raw, dedup, dropped = c.get("raw"), c.get("dedup"), c.get("dedup_dropped")
    if dedup is not None:
        print(f"{dedup} postings after dedup ({raw} raw, {dropped} duplicates).")
    if run.bad_lines:
        print(f"  ! {run.bad_lines} unreadable line(s) skipped — "
              "a run probably crashed mid-write.")


def _print_summary(run: Run) -> None:
    _print_header(run)
    tally = run.tally()
    if not tally:
        print("\nNo postings recorded for this run.")
        return
    print()
    width = max(len(d) for d in tally)
    for name in DISPOSITIONS:
        if name not in tally:
            continue
        flag = "   <-- worth a look" if name in SUSPECT and tally[name] else ""
        print(f"  {name:{width}}  {tally[name]:5}   {BLURBS.get(name, '')}{flag}")
    triage = sum(1 for j in run.by_disposition(JUDGED_NO)
                 if (j.get("stages", {}).get("judge") or {}).get("triaged"))
    if triage:
        print(f"\n  {triage} of the 'no' verdicts came from the triage model alone "
              "(brain/audit.py --triage-only).")
    cfg = run.config
    print(f"\n  Knobs this run: --top {cfg.get('top')} · "
          f"prefilter threshold {cfg.get('prefilter_threshold')} · "
          f"model {cfg.get('model') or '?'}"
          + (f" · triage {cfg['triage_model']}" if cfg.get("triage_model") else "")
          + (f" · embed {cfg['embed_model']}" if cfg.get("embed_model") else ""))
    print("\n  brain/audit.py --drops                         every posting it didn't show you")
    print("  brain/audit.py --near-miss                     the best jobs the cap left out")
    print("  brain/audit.py --disposition blocked-position   what the fuzzy matcher hid")


def _print_drops(run: Run, limit: int) -> None:
    _print_header(run)
    print()
    for name in DISPOSITIONS:
        if name in PUBLISHED:
            continue
        rows = run.by_disposition(name)
        if not rows:
            continue
        flag = "   <-- worth a look" if name in SUSPECT else ""
        print(f"{name}  ({len(rows)}){flag}   {BLURBS.get(name, '')}")
        for j in rows[:limit]:
            print(f"    {_job_line(j)}")
            print(f"      {j.get('reason', '')}")
        if len(rows) > limit:
            print(f"    … {len(rows) - limit} more "
                  f"(brain/audit.py --disposition {name} --limit 0)")
        print()


def _print_disposition(run: Run, name: str, limit: int) -> None:
    rows = run.by_disposition(name)
    print(f"Run {run.run_id} — {name} ({len(rows)} of {len(run.jobs)})")
    print(f"  {BLURBS.get(name, '')}\n")
    if not rows:
        print("  Nothing in this group.")
        return
    shown = rows if limit == 0 else rows[:limit]
    for j in shown:
        print(f"  {j.get('title') or '?'} — {j.get('company') or '?'}"
              f"   ({j.get('source') or '?'}"
              + (f", posted {j['date']}" if j.get("date") else "") + ")")
        print(f"    {j.get('url', '')}")
        ex = (j.get("stages", {}) or {}).get("exclude") or {}
        if name == BLOCKED_POSITION and ex.get("matched_company"):
            print(f"    blocked by the dashboard row  "
                  f"company {ex['matched_company']!r}  title {ex['matched_title']!r}")
            print(f"    this job normalized to        "
                  f"company {ex.get('job_company_norm')!r}  "
                  f"title {ex.get('job_title_norm')!r}")
        else:
            print(f"    {j.get('reason', '')}")
        print()
    if limit and len(rows) > limit:
        print(f"  … {len(rows) - limit} more (--limit 0 for all)")
    if name == BLOCKED_POSITION and rows:
        print("  A wrong match here HIDES a job you wanted. Fix it by editing or "
              "deleting the\n  dashboard row, or narrow brain/dashboard.similar_title.")


def _print_near_miss(run: Run, count: int) -> None:
    rows = run.by_disposition(PREFILTER_OVER_CAP)
    cap = run.config.get("top")
    if not rows:
        print(f"Run {run.run_id} — nothing lost the --top cap this run: every "
              "posting that cleared the prefilter was judged.")
        return
    cutoff = kept = None
    for j in rows:
        pf = (j.get("stages", {}) or {}).get("prefilter") or {}
        cutoff = pf.get("cutoff_score", cutoff)
        kept = pf.get("kept", kept)
    print(f"Run {run.run_id} — the prefilter kept {kept}, --top {cap} judged {cap}; "
          f"the lowest one judged scored {cutoff}.\n")

    def key(j):
        return ((j.get("stages", {}) or {}).get("prefilter") or {}).get("score") or 0

    for j in sorted(rows, key=key, reverse=True)[:count]:
        pf = (j.get("stages", {}) or {}).get("prefilter") or {}
        meaning = "  [meaning only]" if pf.get("rescued") else ""
        sim = f"  sim {pf['sim']}" if pf.get("sim") is not None else ""
        print(f"  {pf.get('score', 0):4}   kw {pf.get('keyword_score', 0):3} + "
              f"sem {pf.get('semantic_points', 0):3}{sim}{meaning}")
        print(f"         {_job_line(j)}")
        print(f"         {j.get('url', '')}")
    print(f"\n  To judge these next run:  ./2-search-jobs.command --top {(cap or 30) * 2}")


def _print_triage_only(run: Run, limit: int) -> None:
    rows = [j for j in run.jobs
            if ((j.get("stages", {}) or {}).get("judge") or {}).get("triaged")]
    below = run.config.get("triage_no_below")
    model = run.config.get("triage_model") or "the triage model"
    print(f"Run {run.run_id} — {len(rows)} posting(s) rejected by {model} alone "
          f"(score under {below}); the main model never saw them.\n")
    for j in (rows if limit == 0 else rows[:limit]):
        jd = (j.get("stages", {}) or {}).get("judge") or {}
        print(f"  no {jd.get('score')}   {_job_line(j)}")
        print(f"       {j.get('url', '')}")
        if jd.get("why"):
            print(f"       {jd['why']}")


def _print_search(runs: list[Run], needle: str, limit: int) -> None:
    needle = needle.lower()
    hits = []
    for run in runs:
        for j in run.jobs:
            haystack = " ".join(str(j.get(k, "")) for k in
                                ("title", "company", "url", "source")).lower()
            if needle in haystack:
                hits.append((run, j))
    print(f"{len(hits)} match(es) for {needle!r} across {len(runs)} retained run(s).\n")
    for run, j in hits[:limit or len(hits)]:
        print(f"  {run.run_id}  {j.get('disposition')}")
        print(f"    {_job_line(j)}")
        print(f"    {j.get('url', '')}")
        print(f"    {j.get('reason', '')}")
        print()


def _print_runs(runs: list[Run]) -> None:
    print(f"{len(runs)} retained run(s), newest first "
          f"(kept {RETAIN_DAYS} days by default):\n")
    for run in runs:
        c = run.counts
        published = sum(len(run.by_disposition(d)) for d in PUBLISHED)
        print(f"  {run.run_id}  {_local(str(run.header.get('started_at','')))}  "
              f"{c.get('dedup', len(run.jobs)):5} considered  "
              f"{published:3} published  "
              f"top {run.config.get('top')}"
              + ("  [dry run]" if run.header.get("dry_run") else ""))


def _pick(runs: list[Run], run_id: str | None) -> Run | None:
    if run_id is None:
        return runs[0] if runs else None
    for run in runs:
        if run.run_id == run_id or run.path.stem == run_id:
            return run
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Read JobScout's audit log — every posting it considered, "
                    "and why it did or didn't show it to you.")
    ap.add_argument("--runs", action="store_true",
                    help="list the retained runs, newest first")
    ap.add_argument("--run", metavar="ID",
                    help="pick a run by id (default: the most recent)")
    ap.add_argument("--drops", action="store_true",
                    help="every posting that was NOT published, grouped by cause")
    ap.add_argument("--disposition", choices=DISPOSITIONS, metavar="NAME",
                    help="show one group in full. One of: " + ", ".join(DISPOSITIONS))
    ap.add_argument("--near-miss", type=int, nargs="?", const=20, metavar="N",
                    help="the top N postings that cleared the prefilter but lost "
                         "the --top cap (default 20) — the likeliest place a job "
                         "you wanted was skipped")
    ap.add_argument("--triage-only", action="store_true",
                    help="postings the small triage model rejected on its own")
    ap.add_argument("--search", metavar="TEXT",
                    help="find a posting by company/title/URL across every "
                         "retained run")
    ap.add_argument("--json", action="store_true",
                    help="print the selected run's raw records as JSONL (for jq)")
    ap.add_argument("--limit", type=int, default=20, metavar="N",
                    help="cap rows per group (default 20; 0 = no cap)")
    args = ap.parse_args(argv)

    runs = load_runs()
    if not runs:
        print(f"No audit logs yet in {AUDIT_DIR}.")
        print("They're written on every run, including a dry run:")
        print("  .venv/bin/python brain/run.py --dry-run --top 5")
        return 0

    if args.search:
        _print_search(runs, args.search, args.limit)
        return 0
    if args.runs:
        _print_runs(runs)
        return 0

    run = _pick(runs, args.run)
    if run is None:
        print(f"No run {args.run!r}. Known runs: "
              f"{', '.join(r.run_id for r in runs[:10])}", file=sys.stderr)
        return 1

    if args.json:
        print(_dumps(run.header))
        for j in run.jobs:
            print(_dumps(j))
        return 0
    if args.disposition:
        _print_disposition(run, args.disposition, args.limit)
        return 0
    if args.near_miss is not None:
        _print_near_miss(run, args.near_miss)
        return 0
    if args.triage_only:
        _print_triage_only(run, args.limit)
        return 0
    if args.drops:
        _print_drops(run, args.limit)
        return 0
    _print_summary(run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
