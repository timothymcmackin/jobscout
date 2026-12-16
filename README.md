# JobScout

**Current version:** v1.7 · See [CHANGELOG.md](CHANGELOG.md) for what changed.

> A local-first job-search tool for macOS. A script finds jobs that
> fit your preferences, then a local LLM *judges* job
> postings against a profile you build in a first-run interview, and a local
> dashboard tracks every application through its lifecycle. Everything runs on
> your own Mac — no cloud, no accounts, no secrets.

---

## What it does

JobScout has three local parts:

1. **The brain** — scrapes a dozen job boards (Indeed + LinkedIn via JobSpy,
   plus remote-job boards over their public APIs/feeds — see "Job boards"
   below), and optionally your watched company boards, job newsletters, and
   IMAP job-alert emails. It fetches each posting's full text and has a local
   Ollama model judge it against your profile (a verdict + a 0–100 score).
   Good matches are published to your dashboard with a "posted N days ago"
   freshness note. Runs can be scheduled to happen automatically.
2. **The dashboard** — a local web app to review found jobs and track every
   application through its status lifecycle (Potential → Applied → Interviewing →
   Offer → … ). Rejecting a job with a note teaches the brain to down-rank
   similar jobs next run.
3. **The ATS scorer** — optional. Supply a CV and each published job also gets a
   CV-fit score (how well your CV's evidence matches that posting). Markdown,
   TXT, or DOCX CVs score most reliably; born-digital PDFs work too.

## System requirements

- **Apple Silicon Mac** (M-series). Intel Macs are untested and likely far too
  slow.
- **16 GB RAM or more** is the tested floor. Less will run behind a warning, because
  scoring may be slow or low quality.
- macOS with Terminal access (you'll paste a few commands once).

## Install

JobScout needs three things on your Mac: a Python 3.12 interpreter, Ollama (the
local model runner), and the JobScout code itself. You install the first two once
with Homebrew; `1-install.command` handles everything else.

**1. Install Homebrew** (if you don't already have it). Open Terminal and follow
the one-line command at <https://brew.sh>.

**2. Install Python 3.12 and Ollama:**

```bash
brew install python@3.12
brew install ollama
```

**3. Start Ollama** — open the Ollama app and make sure it's running when you want to 
run the script (it should be on your Mac's top bar, near the clock). Alternatively,
you can also type in a Terminal tab  (`open -a Ollama`) or run `ollama serve`. 
Leave it running; it's the local model server.

**4. Get JobScout** — download or clone this repository to a folder you'll keep,
for example:

```bash
git clone <repo-url> ~/jobscout
```

That's the whole manual install. JobScout never auto-installs Homebrew, Python, or
Ollama for you, and it never pipes a script from the internet into your shell.

## Setup (run once)

Double-click **`1-install.command`** in the JobScout folder (or run
`./1-install.command` in Terminal). It:

1. Checks your prerequisites and stops with a clear fix if anything's missing
2. Builds a local Python sandbox (`.venv`) and installs the pinned dependencies
3. Recommends a local model for your Mac's RAM and offers to download it
4. Walks you through a short **interview** — who you are, the roles you want,
   where you're searching, and your dealbreakers. If the local model is already
   ready, it can optionally help turn your own description into clearer target
   roles and focused job-board search terms; if it is not ready yet, setup still
   works and tells you how to come back.
5. Optionally sets up **phone notifications** when a run finishes (off by
   default — see [Run notifications](#run-notifications)).

Your answers are written to two local files at the repo root — `profile.md` (your
hand-editable judging brief) and `config.json` (model + search settings). Both are
gitignored and never leave your machine. Nothing is uploaded anywhere.

> If you'd rather not download the model during setup, decline the offer —
> JobScout prints the exact `ollama pull …` command to run yourself later.

### Search terms vs. profile

During setup, JobScout asks for both **target roles/paths** and **search terms**.
They are not the same thing:

- **Target roles/paths** describe what you actually want. They go into
  `profile.md`, where the judge can reason over nuance.
- **Search terms** are short phrases sent to job boards to collect postings.
  Keep them focused — usually 3–6 phrases. Too broad means noisy results; too
  many terms makes every run slower because each phrase is searched across
  multiple sources.

If the selected local model is running and downloaded, onboarding can suggest
search terms from your own answers. You review and edit the suggestions before
anything is written. If the model is not ready, JobScout uses only generic
cleanup (spacing, casing, duplicate removal) and your own wording.

## Daily loop

Once you're set up, **make sure Ollama is running**, then double-click
**`2-search-jobs.command`** (or run `./2-search-jobs.command`). One launch does the whole loop:

1. It starts your local **dashboard**
2. Runs the **search** — scrapes the sources, fetches each posting's full text,
   judges every one against your profile, and publishes the good matches to the
   dashboard as **Potential** (this can take several minutes; your Mac is kept
   awake while it runs). Every posting it considered is logged with the reason it
   was or wasn't shown — see [the audit log](#why-didnt-i-see-that-job-the-audit-log)
3. Opens the dashboard in your browser to review, and keeps it running until you
   press **Ctrl-C**.

Everything the run prints in the terminal is also saved to its own file,
`logs/search-<date>_<time>.log` (for example `logs/search-2026-12-12_074901.log`),
so you can read it after closing the window. JobScout doesn't delete old run logs;
remove them from `logs/` whenever you like. Opening the dashboard without
searching writes no log, and scheduled runs log to `logs/schedule.log` instead
(see [Run it on a schedule](#run-it-on-a-schedule)).

The dashboard has three top-level views:

- **⭐ Review** — the Potential jobs the search just found, waiting for your call.
  The count badge shows how many are left to triage. Keep the good ones by moving
  them to **Applied** (or any later status); use **Reject** to add a note when one
  isn't right — that note teaches the next search to down-rank similar jobs, so
  matches improve over time.
- **🏢 Applications** — the readable company/job list for everything you've kept,
  with search, sort, filters, and status changes.
- **📊 Tracker** — charts and summary stats for jobs you've applied to, tracked
  through its status lifecycle: Applied → In conversation → Interviewing → Offer → … .

After a fresh search you'll land on **Review** (that's where the new jobs are); once
you've triaged them, use **Applications** for the day-to-day list and **Tracker**
for the big-picture view.

> Don't want to watch the terminal? Turn on [run notifications](#run-notifications)
> and JobScout pings your phone when each run finishes.

### Just open the dashboard (no search)

To look at and update the jobs you already have — without scraping and without the
several-minute wait — double-click **`3-open-dashboard.command`** (or run
`./2-search-jobs.command --no-search`). It brings the dashboard straight up; it doesn't even
need Ollama running.

Search options are forwarded to the brain, for example `./2-search-jobs.command --dry-run`
(judge without publishing), `./2-search-jobs.command --top 10` (cap how many postings
are judged), or `./2-search-jobs.command --hours 72` (ask the boards for the last
72 hours instead of the automatic window).

By default, one run judges up to 30 new candidates. Jobs already sitting in
Review stay there until you either keep them or reject them, so seeing the same
Review queue again is normal if you have not triaged it yet.

**The lookback window shrinks itself.** The first run asks the scrape-based
boards for a week of postings; after that, each run asks only for the time
since the last successful scrape plus a few hours' overlap (24 hours minimum,
one week maximum). A run every few hours then collects only what is genuinely
new, so the candidate cap stops filling with the same week's postings.

**Candidates are ranked before they are judged.** A keyword pre-filter keeps
the top N; set `"embed_model"` in `config.json` (for example `nomic-embed-text`,
pulled with `ollama pull nomic-embed-text`) to add a semantic rerank, so a role
like *Documentation Engineer* that never literally says "technical writer" can
still make the cut. Any embedding failure falls back to keywords.

**Optional two-stage judging.** Set `"triage_model"` to a small, fast Ollama
model and it screens every candidate first; only a confident rejection is
final, everything else still goes to your main model. On a slow machine this
cuts most of the judging time.

**Boards and page fetches run concurrently**, so a run takes about as long as
its slowest board rather than the sum of all of them. The exception is
LinkedIn, which turns away about half of requests ("429 Too Many Requests"):
its posting pages are fetched one at a time, with a short pause before each,
and a failed fetch is retried up to four times.

**A posting it couldn't read isn't scored.** LinkedIn search results carry no
description, so for those jobs the program depends on downloading the page.
If that still fails (or any board's posting has under 200 characters of text),
the job goes to your dashboard as **Potential** with the note *"unread:
couldn't read the posting text, so it wasn't scored"* instead of a score the
model would have had to guess from the title. Open the link to judge it
yourself.

> **Your results are never lost.** Each run writes its judged matches to a local
> outbox *before* sending them to the dashboard. If the dashboard is unreachable,
> the matches are kept and published automatically on the next run — so a hiccup
> never wastes a run. To push held results immediately without re-searching:
> `.venv/bin/python brain/run.py --publish-only`.

### Run it on a schedule

To search automatically instead of double-clicking, double-click
**`4-schedule.command`**. It installs a macOS launchd agent that runs the
search **headless** every few hours (no browser; the dashboard and Ollama are
started only for the run and stopped afterwards). Turn on notifications first
so you hear about matches.

```bash
./4-schedule.command             # install (every 3 hours by default)
./4-schedule.command --status    # installed? when did it last run?
./4-schedule.command --run-now   # trigger one run immediately
./4-schedule.command --uninstall # remove it
```

Set `"schedule_hours"` in `config.json` (1–24) and re-run `4-schedule.command`
to change the interval. Runs log to `logs/schedule.log`. launchd only runs the
job while you are logged in. You can also run `./2-search-jobs.command --headless`
straight from `cron` on another OS.

To change your profile or model later, re-run the interview:

```bash
./2-search-jobs.command --setup
```

To make the intent explicit when you want local-model help refining your setup:

```bash
./2-search-jobs.command --assist-profile
```

## Why didn't I see that job? (the audit log)

Every run records each posting it considered and why it did or didn't reach your
dashboard. Read it with:

```bash
.venv/bin/python brain/audit.py
```

That prints the last run's summary — how many postings each stage dropped, and why:

```
Run 20260912-190642 · 2026-09-12 15:06 · 2m58s

  already-judged         69   an earlier run already decided it
  prefilter-no-match    373   no keyword hit, and similarity wasn't an outlier
  prefilter-over-cap    285   cleared the prefilter, then lost the --top cap   <-- worth a look
  judged-no               4   the model said no
  published-unread        1   published unjudged: the posting text couldn't be read
  published-maybe         1   published to the dashboard as a maybe
```

The dispositions, in pipeline order:

| Disposition | What happened |
| --- | --- |
| `known-link` | The link is already on your dashboard. |
| `already-judged` | An earlier run decided it; the record names that verdict and date. |
| `blocked-position` | A dashboard row's (company, title) **fuzzily** matched it. |
| `prefilter-no-match` | No search term appeared in it, and (with `embed_model`) its meaning wasn't close enough either. |
| `prefilter-over-cap` | It cleared the prefilter but `--top N` only judges the best N. |
| `judge-error` | The model returned nothing usable after a retry. |
| `judged-no` | The model rejected it; the record carries its one-line reason. |
| `published-unread` | Under 200 characters of posting text, so not judged; sent to your dashboard as **Potential** with an "unread" note. |
| `published-match` / `published-maybe` | Sent to your dashboard as **Potential**. |

### The two worth checking

**`prefilter-over-cap`** is the most likely way a job you wanted got skipped: it
passed the filter and then simply lost the `--top` cap. See them best-first:

```bash
.venv/bin/python brain/audit.py --near-miss
```

```
Run 20260912-190642 — the prefilter kept 290, --top 5 judged 5; the lowest one judged scored 18.

    18   kw  18 + sem   0
         Senior Professional Services Technical Architect    GitLab
         https://www.workingnomads.com/jobs/senior-professional-services-technical-architect-gitlab
```

If good jobs are sitting here, raise the cap: `./2-search-jobs.command --top 60`.

**`blocked-position`** is the riskiest filter, because a *fuzzy* title match can
hide a job you wanted. The log names the exact dashboard row responsible:

```bash
.venv/bin/python brain/audit.py --disposition blocked-position
```

```
  Senior Technical Writer — Acme, Inc.   (Greenhouse (acme), posted 2026-09-11)
    https://boards.greenhouse.io/acme/jobs/7
    blocked by the dashboard row  company "acme"  title "senior technical writer"
    this job normalized to        company "acme inc"  title "senior technical writer remote"
```

If that match is wrong, edit or delete the dashboard row it names.

### Other views

```bash
brain/audit.py --drops            every posting that wasn't published, grouped by cause
brain/audit.py --triage-only      what the small triage model rejected on its own
brain/audit.py --search "acme"    find a posting across every retained run
brain/audit.py --runs             list the retained runs
brain/audit.py --run ID           pick an older run
brain/audit.py --json             raw JSONL, for piping to jq
```

`--dry-run` writes the audit too, so it's the cheap way to test a filter change
without publishing anything:

```bash
.venv/bin/python brain/run.py --dry-run --top 5
```

(A dry run deliberately records nothing in `scored.json`, so the next real run
considers those same postings again.)

### What it stores, and for how long

One file per run in `brain/state/audit/`, kept **14 days** — set
`"audit_retain_days"` in `config.json` to change that. It's a diagnostic, not an
archive; delete the folder whenever you like, nothing depends on it.

Each record holds the posting's URL, title, company, source, date, its scores, and
the judge's one-line reason. It does **not** store posting text — only character
counts — and nothing from your `profile.md` or CV. Nothing in it is ever
transmitted anywhere, and `brain/state/` is gitignored.

Two honest limits:

- A failed page fetch is recorded as an opaque **`no-text`**. The fetcher collapses
  an SSRF-policy block, a 403, a JavaScript-only page, a size cap and a DNS failure
  into one "no text" result, and separating them isn't worth loosening that guard.
  For LinkedIn pages the record also carries `attempts`: how many tries the
  fetch took.
- `published-*` means *queued to your dashboard*. The dashboard de-duplicates
  server-side and reports only a batch total, so per-posting "this row was new"
  isn't knowable; the run's total is in the header's `published_added`.

## Adding a CV later

A CV is optional and can be added any time — without redoing the whole interview:

```bash
./2-search-jobs.command --add-cv
```

Give the path when asked. It's copied into the repo (gitignored) and its path is
saved to `config.json`. The next search appends a **CV-fit score** to every job it
publishes.

**Format matters.** Markdown, TXT, and DOCX read most reliably. A born-digital
PDF (exported from Word, Google Docs, a CV builder) works too. A *scanned* PDF
(a photo/scan of a printed CV) has no text layer — the scorer detects this,
skips that CV with a one-line notice, and the rest of the pipeline runs
normally. For the best scores, supply a Markdown or DOCX CV.

To turn CV-fit scoring back off, re-run onboarding and leave the CV blank (or
clear `cv_path` in `config.json`).

## Run notifications

A brain run can take a while, so JobScout can ping your phone when one finishes —
via [ntfy](https://ntfy.sh), a free push service. It's **off by default**;
onboarding asks if you want it.

If you enable notifications:

1. Install the **ntfy** app on your phone (iOS/Android) — or open `ntfy.sh/<topic>` in 
a browser — and **subscribe to exactly that topic**.
2. JobScout generates a long, random **topic** for you (e.g. `jobscout-x7Qa…`) and shows it
— you can create your own if you prefer.
3. Onboarding sends a test notification so you can confirm it works.

After each run you'll get one of three generic messages: *new jobs to review*,
*no new matches*, or *run failed* — that's it.

> **Topics are public.** Anyone who knows your topic name can read its messages,
> so JobScout never puts anything personal in them (no job title, company, count,
> URL, or error text) and uses a long random topic that's effectively impossible
> to guess. Keep your topic to yourself. Self-hosting an ntfy server? Set its URL
> when onboarding asks. To change or disable notifications, re-run onboarding with
> `./2-search-jobs.command --setup`.

**Want the actual job titles in the ping?** Two opt-ins, each only where it is
safe to name a job:

- **`"desktop_notifications": true`** in `config.json` shows the matched roles
  and companies in macOS Notification Center after a run. That never leaves
  your Mac.
- **`"include_details": true`** in the `ntfy` block puts them in the phone ping
  — but only when the topic is *not* public: you also set an access **`"token"`**
  (for an authenticated ntfy server or a reserved topic), or your `"server"` is
  not `ntfy.sh`. On a plain public topic the generic body is still all you get.

## Job boards

Out of the box, the brain searches every built-in board — no configuration
needed:

| Board | Kind | Default | What it covers |
|---|---|---|---|
| Indeed | JobSpy scrape | on | Your profile's country/city + any extra locations |
| LinkedIn | JobSpy scrape | on | Your profile's country/city + any extra locations |
| Glassdoor | JobSpy scrape | **off** | Same, when it works from your network (see below) |
| ZipRecruiter | JobSpy scrape | **off** | US/Canada only |
| Google Jobs | JobSpy scrape | **off** | Aggregated postings, one natural-language query |
| RemoteOK | Public API | on | Global remote, tech-skewed |
| Arbeitnow | Public API | on | Europe-focused remote |
| Remotive | Public API | on | Large general remote board |
| Jobicy | Public API | on | Remote; also queried per search term |
| Himalayas | Public API | on | Large remote aggregator |
| Working Nomads | Public API | on | Large general remote board; also queried per search term |
| We Work Remotely | RSS feed | on | Major remote board |
| Hacker News Jobs | Public API | on | YC-network "Is Hiring" posts |
| Words n Logic | Data in web page | on | Technical-writing and documentation jobs, mostly US; up to 100, filtered by your remote preference |

Every board is optional. To turn one off (or a default-off board on), add a
`sources` block to `config.json` with only the overrides (unlisted boards keep
their default; use JSON `true`/`false` without quotes):

```json
{
  "sources": { "remoteok": false, "linkedin": false, "glassdoor": true }
}
```

An unknown key or a quoted `"false"` stops the run with a clear message rather
than being silently ignored.

**Glassdoor, ZipRecruiter and Google Jobs ship off** because, measured from a
home network, Glassdoor and ZipRecruiter answer `403` to JobSpy's scraper and
Google Jobs returns nothing. They stay registered so you can opt in if they
work from your network or a later JobSpy release fixes them.

Most API/RSS boards return their newest postings regardless of your search
terms — the judge is what filters them down to your profile, so expect the raw
scrape count to look big. Jobicy and Working Nomads are the exceptions: on top
of their newest page they now run one targeted query per search term, so a
niche role that never reaches the newest page still shows up.

Words n Logic also uses your **remote preference** (`search.remote_preference`
in `config.json`). Most of its jobs are on-site or hybrid, so with
`remote-only` it skips jobs the site labels Hybrid or On-site and takes jobs
that look remote first, then fills its 100 slots with jobs that have no label.
With `hybrid-ok` it skips only On-site jobs; with `on-site` it skips nothing.
Jobs with no label are always kept, and the judge decides from the full posting.

**Source health.** A dead board usually doesn't error — it just quietly returns
nothing (a retired feed URL serves an HTML page with a 200; an API renames a
field). Every run prints a per-source health table, and a source producing no
usable rows (or rows with no company names) is flagged as DEGRADED. To check the
boards without judging or publishing anything:

```bash
.venv/bin/python brain/run.py --check-sources
```

It runs the full scrape, prints the table, and exits non-zero if anything looks
broken.

**LinkedIn rate limits.** LinkedIn blocks anonymous searches that come too fast
(HTTP 429, "too many requests"). To stay under the limit, JobScout waits 8–12
seconds after each LinkedIn search (the other JobSpy boards get 2 seconds), which adds a couple
of minutes to a run. If a LinkedIn search is still blocked, JobScout waits 60
seconds and tries it once more. Searches that fail twice return no LinkedIn jobs
for that run, and the health table and the end of the run say how many. This is
usually temporary: run again later. If it happens every run, turn LinkedIn off
with `"sources": { "linkedin": false }`. JobSpy's own `ERROR - JobSpy:LinkedIn
... 429` log lines are expected when this happens.

## Advanced: extra job sources

You can broaden coverage further by adding your own sources to `config.json`
(written by onboarding, gitignored). Two slots:

```json
{
  "extra_jobspy_locations": ["Mexico", "Canada", "Berlin, Germany"],
  "extra_rss": ["https://example.com/jobs.rss", "https://another.org/feed.atom"]
}
```

- **`extra_jobspy_locations`** — additional countries/places to search, on top of
  your main country. The onboarding "search more than one country?" question fills
  this for you; you can also hand-edit it. Each entry is searched with all of your
  profile's queries on Indeed + LinkedIn, and each gets its **own** Indeed national
  domain — the part after the last comma, so `"Berlin, Germany"` searches Germany's
  Indeed and a bare `"Mexico"` searches Mexico's. (The API/RSS boards are
  global-remote and unaffected by locations.) Job boards don't accept `"EU"` as a
  place, so the shortcut **`"EU"`** (or `"Europe"`) expands to the member countries
  they *do* accept. Heads-up: a region is many countries × your queries × two
  boards, so it makes a run noticeably longer.
- **`extra_rss`** — RSS or Atom job feeds. Each is fetched safely (HTTPS only,
  timeout, size cap, no internal addresses) and parsed for title/link/summary.

Both are **resilient**: if a location is unsupported or a feed 404s, times out,
or returns junk, the brain logs one warning and moves on — a bad source never
crashes a run.

**Out of scope: raw HTML job-board URLs.** Scraping an arbitrary careers page
needs bespoke, per-site parsing that breaks whenever the site changes. JobScout
only extends through structured sources. If a board offers an RSS feed, use
that; if it emails alerts, use `email_alerts` below.

## Advanced: company boards, newsletters, and alert emails

Three more `config.json` slots pull in postings that the aggregators miss —
each is only active when you configure it, and each is skipped with one warning
if it fails.

### `watch_companies` — poll a company's own board

Greenhouse, Ashby and Lever publish a public, key-less JSON feed per company. A
posting lands there before any aggregator sees it. List the boards as a pasted
URL from any posting on that board, or as `"<ats>:<slug>"`:

```json
{
  "watch_companies": [
    "https://job-boards.greenhouse.io/reddit/jobs/8089959",
    "https://jobs.ashbyhq.com/notion",
    "lever:terrahq"
  ]
}
```

Each board lists every open role, so rows are filtered by title: a title is
kept when it contains every meaningful word of at least one of your search
terms (a one-word term like `documentation` widens the net on purpose).

### `newsletter_feeds` — one row per job linked from a roundup

A roundup newsletter (for example a "documentation jobs this week" Substack) is
one feed entry linking dozens of postings. `extra_rss` would score the
newsletter itself; `newsletter_feeds` instead reads each recent post and yields
one candidate per job link inside it, with the title and employer pulled from
the link text.

```json
{ "newsletter_feeds": ["https://docadam.substack.com/feed"] }
```

### `email_alerts` — let the boards do the searching

LinkedIn, Indeed, Glassdoor, Welcome to the Jungle and most company sites will
email a saved search's new postings — including from boards JobScout cannot
scrape (a login-gated app, a bot-blocked site). Point JobScout at the mailbox
those alerts land in and every posting linked from a recent alert becomes a
candidate.

```json
{
  "email_alerts": {
    "host": "imap.mail.yahoo.com",
    "user": "you@example.com",
    "password_keychain": "jobscout-imap",
    "folder": "Job alerts",
    "days": 3,
    "senders": ["jobs-noreply@linkedin.com", "indeed.com"]
  }
}
```

Use an **app-specific password** (Gmail, Yahoo and iCloud all require one for
IMAP). Either put it in `"password"` or, better, store it in the macOS Keychain
and name the service in `"password_keychain"` so it stays out of the file:

```bash
security add-generic-password -s jobscout-imap -a you@example.com -w
```

The connection is TLS with certificate verification, read-only, and bounded by
a timeout and message caps. A mail rule that files alerts into their own folder
(`"folder"`) keeps each scan small.

## Running the tests

The trust-boundary behavior (input validation, SSRF guards, fail-closed model
parsing, graceful source skips) is covered by a stdlib `unittest` suite. From the
repo root, after `1-install.command` has built `.venv`:

```bash
.venv/bin/python -m unittest discover -s tests
```

See [`tests/README.md`](tests/README.md) for what each file covers.

## License

MIT — see [LICENSE](LICENSE). Author: Márcio Florindo.
