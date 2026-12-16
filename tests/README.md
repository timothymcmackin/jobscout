# Tests

Stdlib `unittest` only — no test dependencies beyond the runtime ones the brain
already needs (`requests`, `beautifulsoup4`, plus the lazily-imported
`feedparser`/`pypdf`). Run them from the repo root, inside the same `.venv`
`1-install.command` builds:

```bash
.venv/bin/python -m unittest discover -s tests
```

What's covered (the trust-boundary / fail-closed behavior, not the happy path):

| File | Module(s) | Focus |
|---|---|---|
| `test_store.py` | `dashboard/store.py` | status allowlist, CSV formula-injection guard, date normalization, CSV re-validation, JSON-store corrupt-file recovery + abort-on-error |
| `test_judge.py` | `brain/judge.py` | hostile model output fails closed; score clamp; `disqualified` forces `no`; rejection-pattern prompt block; injection-flag surfaces (never changes verdict/score); posting fenced + can't escape the fence |
| `test_notify.py` | `brain/config.py`, `brain/notify.py` | `ntfy` config parses + fails closed (bad topic/non-http server); self-hosted LAN server allowed; only five fixed generic templates; disabled/None = silent no-op; detailed body only with a token or non-`ntfy.sh` server; bearer-token header; desktop notification passes text as osascript args (no AppleScript injection) |
| `test_fetch.py` | `brain/fetch.py` | pinned SSRF fetch: address policy (loopback/private/metadata/special-use/embedded-IPv4 including NAT64 + Teredo), DNS resolved once then pinned (no rebinding), redirect re-validation, decoded-byte caps, invalid URL forms; HTML-as-feed rejected |
| `test_sources.py` | `brain/sources/`, `brain/config.py` | registry toggles + failure isolation + result caps; LinkedIn search 429 pacing, single retry, and rate-limit reporting; concurrent collect folds rows/health in registry order with a bounded pool; per-run source HEALTH (dead/nameless boards flagged); normalize_job caps hostile rows; per-adapter mapping/envelope tests (RemoteOK, Arbeitnow, Remotive, Jobicy + per-term `tag=`, Himalayas paging + placeholder-company fallback, Working Nomads ES envelope + hostile slug + per-term `title:` phrase, WWR title split, Words n Logic embedded-JSON parse + missing-block failure + remote-preference filter and remote-first order, five JobSpy sites + per-site kwargs, ATS watchlist parse/filter/isolation, joblinks host/path rules, newsletter one-row-per-link); JobSpy lookback window sizing; RSS zero-entry warning + RFC-822→ISO dates + external-entity blocking; `sources` config block fails loudly on mistakes |
| `test_email_alerts.py` | `brain/sources/email_alerts.py`, `brain/config.py` | `email_alerts` block parse/clamps; message → titled rows (tracking-param twins collapsed, logo/"View job" links skipped); plain-text fallback; read-only newest-first IMAP walk with per-sender search; Keychain password lookup via fixed `security` argv |
| `test_embed.py` | `brain/embed.py` | `/api/embed` client batches + validates output field-by-field; every bad shape and network error fails soft to `None`; cosine edge cases |
| `test_dashboard.py` | `brain/dashboard.py` | rejection feedback comes only from the USER (machine verdicts never echo back); URL normalization (tracking params, prose); fuzzy position blocking (legal suffixes, adjacent-rank titles, no substring false positives); `blocking_position` names the blocking row, agrees with `position_blocked`, and picks a stable match when several titles qualify |
| `test_server.py` | `dashboard/server.py` | dashboard API contracts consumed by the brain, including preservation of user-authored reject-ledger provenance |
| `test_state.py` | `brain/state.py` | stable job ids, corrupt-ledger recovery, save/load round-trip; pending-outbox round-trip + corrupt/non-dict recovery + idempotent clear; last-run timestamp round-trip (aware UTC) + corrupt/naive recovery |
| `test_run.py` | `brain/run.py` | durable publish — outbox merge/dedup, cleared on success, kept + merged on failure, recovered on retry, nothing-to-send → no-op; chunked sends (≤ server cap, no deadlock past 500); outbox persisted before `save_scored`; dry-run records nothing; posting text = description first + fetched appended; freshness suffix fail-soft; two-stage judge (only a confident triage `no` is final); concurrent fetch keeps candidate order; LinkedIn pages fetched one at a time with paced retries, then published `unread` once the retries run out; a posting under `MIN_POSTING_CHARS` is published `unread` without being judged, and its note is never read back as user feedback; lookback window from last run / `--hours`; scrape time recorded only when boards returned rows; audit trail — every post-dedup posting recorded, the three exclusion causes distinguished (first match wins), triage-only `no` names the model that ended it, written on a dry run / an empty prefilter / a judge-error run, and an audit failure never fails the run |
| `test_heuristic.py` | `brain/heuristic.py` | keyword scoring + threshold ranking; optional embedding rerank (zero-keyword outlier rescued, uniform similarity rescues nothing, any failure falls back to keywords); `trace` out-param is inert, separates keyword from semantic points, and marks cleared-vs-over-cap — including the corner where a dropped posting's final score sits far above the threshold |
| `test_audit.py` | `brain/audit.py` | one record per posting with the identity needed to find it; header snapshots the filtering knobs and copies source health; last `decide` wins; prefilter drops split over-cap from no-match (and never claim "below threshold" about a high score); an unseen or mis-sized trace is ignored, not misattributed; **a broken audit never fails the run** (unwritable dir, non-serializable value, no path published unless the bytes landed); Unicode line breaks stay on one line; age-based pruning spares the newest run and any undateable filename; viewer summary/drops/near-miss/triage-only/search/json, empty dir is not an error, corrupt line tolerated |
| `test_assist.py` | `onboarding/assist.py` | generic cleanup, search-term guidance, local-only Ollama guard, hostile suggestion parsing |
| `test_onboarding.py` | `onboarding/models.py`, `onboarding/profile_template.py` | RAM→model recommendation; deterministic profile/config rendering; optional `ntfy` block included/omitted |
| `test_ats.py` | `ats/cv.py`, `ats/scorer.py` | CV extraction + quality gate (md/txt/docx, oversize, binary, bad zip); score parser fail-closed |

`pathsetup.py` puts the component directories on `sys.path` so the tests import
the modules the way the app does.

Tests that touch on-disk state rebind the module's path globals to a
`tempfile.mkdtemp()` in `setUp` and restore them in `tearDown` — `state.py`'s
`SCORED_FILE`/`PENDING_FILE`/`LAST_RUN_FILE` and `audit.AUDIT_DIR`. Do the same for
any new one: `fetch.PAGE_CACHE_DIR` is the counterexample, and the suite really does
write into the live `brain/state/page_cache/` because of it.
