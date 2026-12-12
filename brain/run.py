#!/usr/bin/env python3
"""JobScout brain — source -> exclude -> judge -> publish (one pipeline).

Flow:
  1. load config.json + profile.md
  2. ask the dashboard which links are already considered (+ past reject reasons)
  3. scrape every enabled source in the registry (brain/sources/), dedup
  4. drop anything already on the dashboard OR already judged locally — BEFORE
     any LLM call, so no GPU is spent re-judging a decided posting
  5. cheap heuristic pre-filter -> top N candidates
  6. fetch each candidate's full posting text (SSRF-guarded, capped, cached)
  7. judge each with the local model (fail closed on bad output), record state
  8. publish survivors (match/maybe) to the dashboard as "Potential"; send the
     'no' verdicts to the reject ledger so neither side re-judges them

Durability: step 8 writes results to a local outbox (brain/state/pending.json)
BEFORE the network call and clears it only on a confirmed publish. If the
dashboard is down/unreachable, the run's output is kept and retried automatically
on the next run (or immediately with --publish-only) — a failed publish never
throws away judged work.

Run:  python3 brain/run.py                 (full run)
      python3 brain/run.py --top 25        (cap candidates judged)
      python3 brain/run.py --dry-run       (judge but don't publish)
      python3 brain/run.py --publish-only  (just flush held results, no scraping)
      python3 brain/run.py --check-sources (scrape only: what each source really
                                            returned; non-zero exit if degraded)
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from urllib.parse import urlparse

_BRAIN_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_BRAIN_DIR)
sys.path.insert(0, _BRAIN_DIR)
sys.path.insert(0, _REPO_ROOT)   # so `ats` (the optional CV scorer) imports as a package

import audit                  # noqa: E402
import config as cfg          # noqa: E402
import dashboard as dash      # noqa: E402
import embed                  # noqa: E402
import fetch                  # noqa: E402
import heuristic              # noqa: E402
import notify                 # noqa: E402
import sources                # noqa: E402
import state                  # noqa: E402
from judge import Judge       # noqa: E402
from sources.jobspy import rate_limit_note  # noqa: E402

from ats.cv import CVError, load_cv_text  # noqa: E402
from ats.scorer import CVScorer           # noqa: E402

DEFAULT_TOP = 30
FETCH_WORKERS = 6            # concurrent posting-page fetches
# Hosts that rate-limit: LinkedIn answers roughly half of anonymous job-page
# requests with HTTP 429, apparently by which of its servers answers, whatever
# the spacing (measured 2026-12-11). So its pages are fetched one at a time,
# with a pause before each request, and a failed fetch is retried after a
# longer pause. Every other host is fetched concurrently.
SERIAL_FETCH_HOSTS = ("linkedin.com",)
SERIAL_FETCH_PAUSE = 2.0     # seconds before the first try; x2, x3... on retries
SERIAL_FETCH_RETRIES = 4     # extra attempts after a failed fetch
# A triage-model 'no' below this score is final; anything else — a higher
# 'no', a 'maybe', a 'match', an error — is re-judged by the main model.
TRIAGE_NO_BELOW = 30
# Below this many characters of posting text there is nothing to judge: the
# board sent no description and the page fetch failed (or returned only page
# chrome). Such a job is published as "unread" instead of getting a score the
# model would have to guess from the title alone.
MIN_POSTING_CHARS = 200
# Max rows per publish request. MUST stay <= the dashboard's MAX_INGEST / MAX_REJECT
# (both 500 in dashboard/server.py): a bigger batch is rejected with a 400, which
# would wedge the outbox forever once it grew past the limit. We chunk instead.
PUBLISH_BATCH = 500


def _posting_text(job: dict, fetched: str | None) -> str:
    """The ad text the judge reads: the board's own description FIRST, the fetched
    page text appended as a supplement.

    Order matters. This used to be `fetched or description`, which only asks "is the
    fetch non-empty?" — so a JS-rendered board that serves nothing but page chrome
    ("<title> | Jobs By Workable") still won, and jobs were judged on 80 characters
    of chrome instead of the real ad. Not "the longer of the two" either: some job
    pages extract to thousands of characters of cookie banner + "similar jobs"
    footer and would beat any real description on length. The description is the
    board's structured summary of THIS ad, so it leads; the page text can only add.
    Both are untrusted posting text either way, so concatenating changes no trust
    boundary."""
    parts = [p for p in (job.get("description"), fetched) if p]
    return "\n\n".join(parts)[:fetch.MAX_PAGE_TEXT_CHARS]


def _exclusion_rule(job: dict, excl: "dash.Exclusion",
                    scored: dict) -> tuple[str, str, dict] | None:
    """Which exclusion rule drops this job, or None to keep it.
    Returns (audit disposition, human reason, audit 'exclude' stage detail).

    ORDER IS LOAD-BEARING TWICE OVER: cheapest-and-most-certain first (an exact
    normalized-link hit, then the local ledger, then the FUZZY position match),
    and it fixes which single cause the audit log attributes when more than one
    applies. Don't reorder without updating brain/audit.py's reason strings.

    Rule 2 reads `scored` directly instead of calling state.already_scored only
    to recover the prior verdict for the log — the predicate is identical."""
    norm = dash.normalize_url(job.get("url", ""))
    if norm in excl.links:
        return (audit.KNOWN_LINK, "this link is already on the dashboard",
                {"rule": "known-link", "norm_url": norm})

    prev = scored.get(state.job_id(job))
    if prev is not None:
        return (audit.ALREADY_JUDGED,
                f"an earlier run judged it {prev.get('verdict')} "
                f"{prev.get('score')}/100 on {str(prev.get('scored_at'))[:10]}",
                {"rule": "already-judged", "scored_at": prev.get("scored_at"),
                 "prev_verdict": prev.get("verdict"), "prev_score": prev.get("score")})

    hit = dash.blocking_position(excl.blocked_positions,
                                 job.get("company", ""), job.get("title", ""))
    if hit is not None:
        company, title = hit
        return (audit.BLOCKED_POSITION,
                f"a dashboard row for {company!r} / {title!r} fuzzily matched this "
                f"(company, title) — see brain/dashboard.similar_title",
                {"rule": "blocked-position", "matched_company": company,
                 "matched_title": title,
                 "job_company_norm": dash.normalize_text(job.get("company", "")),
                 "job_title_norm": dash.normalize_text(job.get("title", ""))})
    return None


def _age_suffix(date_str: str | None, today: date | None = None) -> str:
    """" · posted Nd ago" when the row's date parses, else "" (fail-soft).

    Applying within the first days of a posting measurably raises response
    rates, so freshness belongs on the dashboard row where jobs get triaged.
    Board dates are untrusted text in many shapes; only an ISO YYYY-MM-DD prefix
    is accepted — anything else means no suffix, never a wrong one. A future
    date (a board's timezone skew) clamps to "today". Must stay a SUFFIX so the
    note still starts with the machine-verdict shape dashboard.user_feedback
    recognises."""
    try:
        posted = date.fromisoformat((date_str or "").strip()[:10])
    except ValueError:
        return ""
    days = max(((today or date.today()) - posted).days, 0)
    return " · posted today" if days == 0 else f" · posted {days}d ago"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="JobScout brain — find, judge, publish jobs.")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP,
                    help=f"max candidates to fetch + judge (default {DEFAULT_TOP})")
    ap.add_argument("--dry-run", action="store_true",
                    help="judge but do not publish to the dashboard")
    ap.add_argument("--publish-only", action="store_true",
                    help="don't scrape/judge — just push any results held from a "
                         "previous run that couldn't reach the dashboard")
    ap.add_argument("--hours", type=int, default=0,
                    help="ask the boards for postings from the last N hours "
                         "(default: since the previous run, +6h overlap, "
                         "clamped to 24..168)")
    ap.add_argument("--check-sources", action="store_true",
                    help="run every enabled source and report what each actually "
                         "returned, then exit — no judging, no publishing. Exits "
                         "non-zero if any source looks degraded.")
    args = ap.parse_args(argv)

    try:
        conf = cfg.load()
    except cfg.ConfigError as e:
        # Onboarding hasn't run (or config is broken) — there is no ntfy config to
        # notify with, so just report and exit.
        print(f"Config error: {e}", file=sys.stderr)
        return 2

    # Source health check: scrape everything, report what each source produced,
    # exit. A dead board does not raise — it just yields less — so the only way
    # to see one is to count. No model calls, so it's safe to run whenever a run
    # feels thin (it IS a full scrape, so it takes the scrape's time).
    conf.lookback_hours = _lookback(args)

    if args.check_sources:
        sources.collect(conf)
        print()
        print(sources.health_summary())
        return 1 if sources.degraded() else 0

    # One notification at the end covers every exit: a thrown error sends the
    # failure template, a clean finish sends new/none. `outcome` is None for a
    # dry run (a test, nothing published — don't ping). `report` carries this
    # run's published matches for the opt-in detailed channels.
    desktop = getattr(conf, "desktop_notifications", False)
    report: dict = {}
    try:
        rc, outcome = _run_pipeline(conf, args, report)
    except Exception:
        notify.notify_run(conf.ntfy, "failure", desktop=desktop)
        raise  # keep the traceback — the failure ping says "check the terminal/log"
    if outcome is not None:
        notify.notify_run(conf.ntfy, outcome, survivors=report.get("survivors"),
                          desktop=desktop)
    return rc


def _run_pipeline(conf: "cfg.Config", args,
                  report: dict | None = None) -> tuple[int, str | None]:
    """The source -> exclude -> judge -> publish pipeline. Returns
    (exit_code, notify_outcome) where outcome is 'new'/'none'/'failure', or None
    when no notification should fire (a dry run). When `report` is given, its
    'survivors' entry is filled with the matches published this run."""
    print(f"Model: {conf.model}   Dashboard: {conf.dashboard_base}")
    if not args.publish_only:
        print(f"Candidate cap: judging up to {args.top} new posting(s) this run "
              "(change with --top).")
        print("Existing dashboard jobs and locally judged postings are skipped; "
              "jobs left in Review stay visible until you apply or reject them.")

    # --publish-only: skip scraping/judging entirely and just flush the outbox
    # (results a previous run judged but couldn't publish).
    if args.publish_only:
        if args.dry_run:
            print("Nothing to do: --dry-run with --publish-only — nothing is published.")
            return 0, None
        added = _publish_durable(conf.dashboard_base, [], [])
        if added is None:
            print("Nothing pending to publish.")
            return 0, None
        return 0, ("new" if added > 0 else "none")

    # Retry anything held from a previous failed publish, before this run's work.
    _publish_durable(conf.dashboard_base, [], [])

    # Records why every posting this run sees is or isn't shown to you. Always on,
    # written on a dry run too, and incapable of failing the run (see audit.py).
    audit_rec = audit.recorder_for(conf, args, triage_no_below=TRIAGE_NO_BELOW)

    def _finish(rc: int, outcome: str | None) -> tuple[int, str | None]:
        """Every exit writes the audit first, so a short run is still auditable."""
        audit_rec.close(exit_code=rc, outcome=outcome)
        if audit_rec.path is not None:
            print(f"\nAudit: {audit_rec.path}  (read it with: brain/audit.py)")
        return rc, outcome

    excl = dash.exclusion(conf.dashboard_base)
    if excl.links:
        print(f"Dashboard knows {len(excl.links)} link(s); "
              f"{len(excl.rejection_reasons)} reject reason(s) for feedback.")
    else:
        print("Dashboard exclusion empty or unreachable — proceeding without it.")

    # 3. source + dedup
    raw = sources.collect(conf)
    print(f"\nRaw results: {len(raw)}")
    # The scrape itself succeeded (whatever it found), so the next run may
    # narrow its window to "since now". Recorded even for a dry run: the
    # boards were asked, and the judging that follows doesn't change that.
    if raw:
        state.save_last_run()
    # Which sources actually pulled their weight — printed right next to the
    # count it explains. A source that quietly returns nothing (a retired feed
    # URL, a renamed API field) is otherwise invisible: the run just looks like
    # a thin day.
    print(sources.health_summary())
    if not raw:
        print("No jobs collected from any source.", file=sys.stderr)
        return _finish(1, "failure")
    jobs = sources.deduplicate(raw)
    print(f"After dedup: {len(jobs)}")
    # Coverage starts here: one audit record per UNIQUE posting. Pre-dedup rows
    # can only ever be counts — normalize_job discards the rows it rejects, and
    # deduplicate() doesn't say which duplicate won.
    audit_rec.seen(jobs)
    audit_rec.counts(raw=len(raw), dedup=len(jobs), dedup_dropped=len(raw) - len(jobs))

    # 4. exclude already-considered (dashboard) + already-judged (local state) +
    #    positions already on the dashboard under ANY status. Boards re-post the
    #    same job under fresh URLs, so dash.position_blocked matches (company,
    #    title) FUZZILY against the map exclusion() built. Link matching is
    #    normalize_url'd on BOTH sides so tracking-param variants still match.
    scored = state.load_scored()
    before = len(jobs)

    # A loop, not a comprehension, so the audit can name WHICH of the three rules
    # dropped each posting — "excluded" as one number can hide a fuzzy
    # position match that killed a job you wanted.
    kept: list[dict] = []
    dropped: dict[str, int] = {}
    for j in jobs:
        rule = _exclusion_rule(j, excl, scored)
        if rule is None:
            kept.append(j)
            audit_rec.note(j, exclude={"rule": "pass"})
            continue
        disposition, reason, detail = rule
        dropped[disposition] = dropped.get(disposition, 0) + 1
        audit_rec.decide(j, disposition, reason, exclude=detail)
    jobs = kept
    audit_rec.counts(eligible=len(jobs),
                     excluded_known_link=dropped.get(audit.KNOWN_LINK, 0),
                     excluded_already_judged=dropped.get(audit.ALREADY_JUDGED, 0),
                     excluded_blocked_position=dropped.get(audit.BLOCKED_POSITION, 0))
    print(f"Excluded already-known/judged/known-position: {before - len(jobs)}; "
          f"remaining: {len(jobs)}")
    if before - len(jobs):
        print(f"  known link {dropped.get(audit.KNOWN_LINK, 0)} · "
              f"already judged {dropped.get(audit.ALREADY_JUDGED, 0)} · "
              f"blocked position {dropped.get(audit.BLOCKED_POSITION, 0)}"
              + ("  (brain/audit.py --disposition blocked-position)"
                 if dropped.get(audit.BLOCKED_POSITION) else ""))
    if not jobs:
        print("Nothing new to judge.")
        return _finish(0, "none")

    # 5. heuristic prefilter -> top N (keyword echo, plus a semantic rerank
    #    when an embedding model is configured and answering)
    embedder = _build_embedder(conf)
    # `trace` is the audit's only window into this stage: rank() returns survivors
    # only, and the scores that decided everything else are otherwise lost.
    prefilter: dict = {}
    candidates = heuristic.rank(jobs, conf.search.queries, args.top, embedder=embedder,
                                seniority=getattr(conf.search, "seniority", ""),
                                trace=prefilter)
    audit_rec.prefilter(jobs, candidates, prefilter)
    audit_rec.counts(candidates=len(candidates),
                     prefilter_kept=prefilter.get("kept"),
                     prefilter_cutoff_score=prefilter.get("cutoff_score"))
    rescued = sum(1 for j in candidates
                  if "_sim" in j and j["_score"] < heuristic.EMBED_WEIGHT + heuristic.PREFILTER_THRESHOLD)
    print(f"Candidates after heuristic prefilter (top {args.top}): {len(candidates)}"
          + (f" ({rescued} with no keyword hit, kept on meaning)" if embedder and rescued else ""))
    over_cap = (prefilter.get("kept") or 0) - len(candidates)
    if over_cap > 0:
        print(f"  {over_cap} posting(s) cleared the prefilter but lost the top-"
              f"{args.top} cap — see them with: brain/audit.py --near-miss")
    if not candidates:
        print("No candidates cleared the heuristic prefilter.")
        return _finish(0, "none")

    # 6. full posting text — concurrently: each fetch is one bounded, pinned
    #    request, and thirty of them in series was most of a minute of waiting.
    print("Fetching full posting text...")
    with_text = 0
    texts, attempts = _fetch_posting_texts(candidates)
    for j, text in zip(candidates, texts):
        j["_posting_text"] = _posting_text(j, text)
        if text:
            with_text += 1
        # Lengths only, never the text itself — see audit.py's privacy note. The
        # fetch layer collapses every failure (SSRF block, DNS, non-200, size cap,
        # non-HTML) into None, so a miss is recorded as an opaque "no text".
        audit_rec.note(j, fetch={"text": bool(text),
                                 "text_chars": len(text or ""),
                                 "description_chars": len(j.get("description") or ""),
                                 "posting_chars": len(j["_posting_text"]),
                                 **({"attempts": attempts[id(j)]} if id(j) in attempts else {})})
    print(f"Full text fetched: {with_text}/{len(candidates)}")
    audit_rec.counts(with_text=with_text)

    # 7. judge (+ optional CV-fit scoring of survivors)
    judge = Judge(conf.model, conf.ollama_base, conf.profile_text, excl.rejection_reasons)
    triage = _build_triage(conf, excl.rejection_reasons)
    cv_scorer = _build_cv_scorer(conf)

    # Midpoint heartbeat: the scrape is done, the long judging pass is next.
    # Probe the model (this also warms it into memory) and send the halfway
    # ping. A probe failure only WARNS — we still attempt to judge so any real
    # error surfaces per-job.
    if judge.warmup():
        print("Judge model is up — judging now.")
        if not args.dry_run:
            notify.notify_run(conf.ntfy, "progress")
    else:
        print("! Judge model did not respond to the warm-up probe — judging may "
              "fail. Is Ollama running?", file=sys.stderr)
        if not args.dry_run:
            notify.notify_run(conf.ntfy, "warmup_failed")
    if triage is not None and not triage.warmup():
        print("! Triage model did not respond — judging everything with the main "
              "model instead.", file=sys.stderr)
        triage = None

    survivors: list[dict] = []
    rejects: list[dict] = []
    errors = 0
    triaged_out = 0
    unread = 0
    for i, j in enumerate(candidates, 1):
        if len(j.get("_posting_text") or "") < MIN_POSTING_CHARS:
            unread += 1
            print(f"[{i}/{len(candidates)}] unread     {j.get('title', '')[:50]!r}")
            survivors.append(_unread_row(j, audit_rec, scored))
            continue
        verdict = _judge_two_stage(judge, triage, j)
        if verdict is None:
            errors += 1
            print(f"[{i}/{len(candidates)}] ERROR  {j.get('title', '')[:50]!r}")
            audit_rec.decide(j, audit.JUDGE_ERROR,
                             "the model gave no usable verdict after two attempts",
                             judge={"error": True, "model": conf.model})
            continue
        v, sc, why = verdict["verdict"], verdict["score"], verdict["why"]
        state.record(j, v, sc, scored)
        flag = " [injection?]" if verdict.get("injection_suspected") else ""
        if verdict.get("triaged"):
            triaged_out += 1
            flag += " [triage]"
        print(f"[{i}/{len(candidates)}] {v:5} {sc:3}{flag}  {j.get('title', '')[:50]!r}")
        judged = {"verdict": v, "score": sc, "why": why,
                  "disqualified": verdict.get("disqualified", False),
                  "injection_suspected": verdict.get("injection_suspected", False),
                  "triaged": bool(verdict.get("triaged")),
                  "stage": "triage" if verdict.get("triaged") else "main",
                  "model": verdict.get("model", "")}
        if v == "no":
            # A triage-only 'no' is the skip most worth auditing: a small fast
            # model ended it and the main model never saw the posting.
            if verdict.get("triaged"):
                reason = (f"the triage model {verdict.get('model') or '?'} alone said "
                          f"no {sc}/100, under TRIAGE_NO_BELOW={TRIAGE_NO_BELOW}, so "
                          f"{conf.model} never saw it"
                          + (f" — {why}" if why else ""))
            else:
                reason = f"{conf.model} said no {sc}/100" + (f" — {why}" if why else "")
            audit_rec.decide(j, audit.JUDGED_NO, reason, judge=judged)
            rejects.append({"link": j.get("url", ""), "reason": why or "no",
                            "source": "jobscout"})
        else:
            note = f"{v} {sc}/100: {why}" if why else f"{v} {sc}/100"
            # Prompt-injection: surface and publish anyway — never auto-drop or
            # auto-cap (either would let a hostile posting bury or hide a job).
            if verdict.get("injection_suspected"):
                note += ("  |  ⚠️ This posting appears to contain text aimed at the "
                         "scorer — treat its score with skepticism")
            if cv_scorer is not None:
                cv = cv_scorer.score(j)
                if cv is not None:
                    note += f"  |  CV-fit {cv['score']}/100"
                    if cv["gaps"]:
                        note += f" (gaps: {cv['gaps']})"
            # Freshness LAST, so the note keeps its machine-verdict prefix.
            note += _age_suffix(j.get("date"))
            # "queued", not "added": the dashboard dedups server-side and returns
            # only a batch total, so per-job "accepted as new" isn't knowable here.
            audit_rec.decide(
                j,
                audit.PUBLISHED_MATCH if v == "match" else audit.PUBLISHED_MAYBE,
                f"{conf.model} said {v} {sc}/100" + (f" — {why}" if why else ""),
                judge=judged, publish={"queued": True, "note": note})
            survivors.append({
                "Company": j.get("company", ""),
                "Role": j.get("title", ""),
                "Job link": j.get("url", ""),
                "Notes": note,
            })

    print(f"\nJudged {len(candidates)}: {len(survivors)} survivors, "
          f"{len(rejects)} rejected, {errors} errors"
          + (f" ({triaged_out} rejected by the triage model alone)" if triage else "")
          + (f"; {unread} unread (no posting text), published unjudged." if unread else "."))
    audit_rec.counts(survivors=len(survivors), rejects=len(rejects),
                     judge_errors=errors, triaged_out=triaged_out, unread=unread)
    # Checkpoint the audit before the publish leg — the scrape and the whole
    # judging pass are behind us, and a crash in publishing shouldn't cost the
    # record of it. Idempotent (atomic rename), so the final close supersedes it.
    audit_rec.close()
    if errors and errors == len(candidates) - unread:
        print("! Every judge call failed; no candidates were decided.", file=sys.stderr)
        return _finish(1, (None if args.dry_run else "failure"))

    # Repeat the degraded-source verdict at the END, where the eye lands: the
    # health table above scrolls away behind the judging pass, and a broken
    # source only reported off-screen is a bug nobody acts on.
    bad = sources.degraded()
    if bad:
        print(f"! {len(bad)} source(s) degraded this run "
              f"({', '.join(h['label'] for h in bad)}) — see \"Source health\" above, "
              f"or re-check with: brain/run.py --check-sources", file=sys.stderr)
    limited = rate_limit_note()
    if limited:
        print(f"! {limited}", file=sys.stderr)

    # 8. publish (durably). Persist the outbox and publish BEFORE marking anything
    # scored: a posting must never be recorded as "already judged" (and so skipped
    # on every future run) unless it's also safely queued in the outbox. Otherwise
    # a crash here — or a later lost/corrupt pending.json — would drop it silently.
    if args.dry_run:
        # A dry run records nothing, so a later real run will judge AND publish
        # these rather than skipping them as already-scored.
        print("Dry run — not publishing (and not recording these as judged).")
        # The audit IS written, which makes --dry-run the cheap way to test a
        # filtering change. Nothing lands in scored.json, so the next real run
        # audits these same postings again.
        return _finish(0, None)
    added = _publish_durable(conf.dashboard_base, survivors, rejects)
    state.save_scored(scored)
    if report is not None and (added or 0) > 0:
        report["survivors"] = survivors
    audit_rec.counts(published_added=added or 0)
    # Binary outcome — the generic body carries no count, just new-vs-none.
    return _finish(0, ("new" if (added or 0) > 0 else "none"))


def _is_serial_host(url: str) -> bool:
    """Is this URL on a host that must be fetched one request at a time?"""
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in SERIAL_FETCH_HOSTS)


def _fetch_serially(urls: list[str]) -> list[tuple[str | None, int]]:
    """(text, attempts) for each URL, fetched one at a time: a pause before every
    request, and up to SERIAL_FETCH_RETRIES retries, each after a longer pause."""
    out = []
    for url in urls:
        text, tries = None, 0
        while text is None and tries <= SERIAL_FETCH_RETRIES:
            tries += 1
            time.sleep(SERIAL_FETCH_PAUSE * tries)
            text = fetch.fetch_posting_text_cached(url)
        out.append((text, tries))
    return out


def _fetch_posting_texts(candidates: list[dict]) -> tuple[list, dict]:
    """Each candidate's fetched page text (None on failure), in candidate order,
    plus {id(job): attempts} for the jobs fetched serially.

    Most pages are fetched concurrently. Pages on SERIAL_FETCH_HOSTS go through
    one worker, one at a time with retries, alongside the rest."""
    texts: list[str | None] = [None] * len(candidates)
    serial = [i for i, j in enumerate(candidates)
              if j.get("url") and _is_serial_host(j["url"])]
    serial_set = set(serial)
    parallel = [i for i, j in enumerate(candidates)
                if j.get("url") and i not in serial_set]
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS, thread_name_prefix="jobscout-fetch") as pool:
        serial_future = pool.submit(_fetch_serially, [candidates[i]["url"] for i in serial])
        for i, text in zip(parallel, pool.map(
                lambda i: fetch.fetch_posting_text_cached(candidates[i]["url"]), parallel)):
            texts[i] = text
        attempts = {}
        for i, (text, tries) in zip(serial, serial_future.result()):
            texts[i] = text
            attempts[id(candidates[i])] = tries
    return texts, attempts


def _unread_row(job: dict, audit_rec, scored: dict) -> dict:
    """A dashboard row for a posting whose text couldn't be read: published
    without a score, so you can open the link and decide yourself. Recorded as
    judged so a run that fails to publish still retries it from the outbox
    rather than judging it again."""
    state.record(job, "unread", 0, scored)
    note = (f"{dash.UNREAD_LABEL} couldn't read the posting text, so it wasn't "
            f"scored — open the link to check it" + _age_suffix(job.get("date")))
    audit_rec.decide(job, audit.PUBLISHED_UNREAD,
                     f"only {len(job.get('_posting_text') or '')} characters of "
                     f"posting text (under {MIN_POSTING_CHARS}), so not judged",
                     publish={"queued": True, "note": note})
    return {"Company": job.get("company", ""), "Role": job.get("title", ""),
            "Job link": job.get("url", ""), "Notes": note}


def _build_triage(conf: "cfg.Config", rejection_reasons: list[str]):
    """The optional first-pass judge (a small, fast model), or None."""
    model = getattr(conf, "triage_model", "")
    if not model or model == conf.model:
        return None
    print(f"Two-stage judging: {model} screens first, {conf.model} decides.")
    return Judge(model, conf.ollama_base, conf.profile_text, rejection_reasons)


def _judge_two_stage(judge, triage, job: dict) -> dict | None:
    """Ask the triage model first; only its confident 'no' is final (marked
    `triaged`), everything else goes to the main model. A triage error just
    means the main model judges, so triage can only ever save work — never
    lose a job the main model would have kept."""
    if triage is not None:
        first = triage.judge(job)
        if (first is not None and first["verdict"] == "no"
                and first["score"] < TRIAGE_NO_BELOW):
            first["triaged"] = True
            # Which model actually ended it — the audit log's reason for a
            # triage-only 'no' is meaningless without the name. getattr because
            # the test fakes have no .model, and an audit nicety must not break them.
            first["model"] = getattr(triage, "model", "")
            return first
    out = judge.judge(job)
    if out is not None:
        out.setdefault("model", getattr(judge, "model", ""))
    return out


def _lookback(args) -> int:
    """The JobSpy window for this run: --hours when given (clamped to the
    adapter's range), else sized from the last successful scrape."""
    from sources import jobspy
    if args.hours and args.hours > 0:
        return max(jobspy.MIN_HOURS_OLD, min(jobspy.HOURS_OLD, args.hours))
    last = state.load_last_run()
    hours = jobspy.lookback_hours(last)
    if last is not None:
        print(f"Last scrape finished {last.astimezone().strftime('%Y-%m-%d %H:%M')}; "
              f"asking boards for the last {hours}h.")
    return hours


def _build_embedder(conf: "cfg.Config"):
    """The semantic-rerank embedder, or None (and one line) when no model is
    configured or Ollama can't serve it — the keyword prefilter then runs alone."""
    model = getattr(conf, "embed_model", "")
    if not model:
        return None
    embedder = embed.Embedder(model, conf.ollama_base)
    if not embedder.available():
        print(f"! Semantic rerank off: embedding model {model!r} didn't "
              f"answer (pull it with: ollama pull {model}).", file=sys.stderr)
        return None
    print(f"Semantic rerank on ({model}).")
    return embedder


def _build_cv_scorer(conf: "cfg.Config") -> CVScorer | None:
    """Build the optional CV-fit scorer. Returns None (and prints one line) when
    no CV is configured or the CV can't be read as text — the pipeline then runs
    exactly as before, just without CV-fit notes."""
    if not conf.cv_path:
        return None
    try:
        cv_text = load_cv_text(conf.cv_path)
    except CVError as e:
        print(f"! CV-fit scoring off: {e}", file=sys.stderr)
        return None
    print(f"CV loaded ({len(cv_text)} chars) — adding a CV-fit score to each survivor.")
    return CVScorer(conf.model, conf.ollama_base, cv_text)


def _merge(old: list[dict], new: list[dict], key: str) -> list[dict]:
    """Concatenate old + new, dropping duplicates by `key` (keeps the first seen).
    Entries with an empty key are all kept (can't dedup them safely)."""
    out: list[dict] = []
    seen: set[str] = set()
    for item in list(old) + list(new):
        if not isinstance(item, dict):
            continue
        k = (item.get(key) or "").strip()
        if k:
            if k in seen:
                continue
            seen.add(k)
        out.append(item)
    return out


def _send_batches(fn, base: str, items: list[dict], label: str) -> tuple[bool, int]:
    """POST `items` via `fn` in chunks of <= PUBLISH_BATCH (the dashboard rejects
    bigger batches with a 400, which would otherwise wedge the outbox forever).
    Returns (all_ok, added). Stops at the first failed chunk — the caller keeps the
    whole outbox and a retry re-sends everything; the server dedups what landed."""
    added = 0
    for start in range(0, len(items), PUBLISH_BATCH):
        chunk = items[start:start + PUBLISH_BATCH]
        try:
            r = fn(base, chunk)
            added += int(r.get("added", 0) or 0)
            print(f"{label}: {r.get('added', 0)} added, {r.get('skipped', 0)} skipped.")
        except (dash.DashboardError, ValueError, TypeError) as e:
            print(f"! Could not publish {label} ({e}).", file=sys.stderr)
            return False, added
    return True, added


def _send(base: str, survivors: list[dict], rejects: list[dict]) -> tuple[bool, int]:
    """Attempt the actual POSTs (chunked). Returns (all_ok, added) where `added` is
    the NEW survivor rows the dashboard accepted (after its own dedup). all_ok is
    False if any leg failed — the caller then keeps the outbox for a later retry."""
    ok = True
    added = 0
    if survivors:
        s_ok, added = _send_batches(dash.ingest, base, survivors, "survivors")
        ok = ok and s_ok
    if rejects:
        r_ok, _ = _send_batches(dash.reject, base, rejects, "rejects")
        ok = ok and r_ok
    return ok, added


def _publish_durable(base: str, survivors: list[dict], rejects: list[dict]) -> int | None:
    """Durable publish: fold this run's results into the on-disk outbox (any prior
    unpublished results + these), persist BEFORE the network call, then POST. On
    full success the outbox is cleared; on any failure it's kept so the next run
    (or `--publish-only`) retries automatically — nothing judged is ever lost.

    Returns the NEW-row count on a send, or None when there was nothing to send."""
    pend = state.load_pending()
    all_survivors = _merge(pend["survivors"], survivors, "Job link")
    all_rejects = _merge(pend["rejects"], rejects, "link")
    if not all_survivors and not all_rejects:
        return None

    # Persist first — if the POST below crashes or the dashboard is down, the work
    # is already safe on disk.
    state.save_pending(all_survivors, all_rejects)
    if pend["survivors"] or pend["rejects"]:
        print(f"Outbox: {len(all_survivors)} survivor(s)/{len(all_rejects)} reject(s) "
              "to publish (including results held from a previous run).")

    ok, added = _send(base, all_survivors, all_rejects)
    if ok:
        state.clear_pending()
    else:
        print(f"! Some results couldn't be published — kept the outbox "
              f"({state.PENDING_FILE.name}) for an automatic retry next run "
              "(or now: brain/run.py --publish-only). Anything already published is "
              "skipped on retry.", file=sys.stderr)
    return added


if __name__ == "__main__":
    raise SystemExit(main())
