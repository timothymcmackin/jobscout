"""Explicit allowlist of supported job boards.

This tuple is the ONLY code-level list of sources: config.json's `sources` block
is validated against these keys, and the central collector runs exactly what is
listed here. Adding a board = one adapter module + one SourceSpec entry (no
dynamic module discovery).
"""

from __future__ import annotations

from .arbeitnow import collect_arbeitnow
from .ats import collect_ats
from .base import SourceSpec
from .email_alerts import collect_email_alerts
from .himalayas import collect_himalayas
from .hn_jobs import collect_hn_jobs
from .jobicy import collect_jobicy
from .jobspy import collect_jobspy
from .newsletter import collect_newsletters
from .remoteok import collect_remoteok
from .remotive import collect_remotive
from .wordsnlogic import collect_wordsnlogic
from .rss import collect_rss
from .working_nomads import collect_working_nomads
from .wwr import collect_wwr

_JOBSPY_LABEL = "JobSpy (Indeed, LinkedIn, Glassdoor, ZipRecruiter, Google)"

SOURCES = (
    # The JobSpy boards share one collector (the central loop runs it once)
    # but keep independent toggle keys.
    SourceSpec("indeed", _JOBSPY_LABEL, collect_jobspy),
    SourceSpec("linkedin", _JOBSPY_LABEL, collect_jobspy),
    # Off by default (opt in with `"sources": {"glassdoor": true}`): measured
    # from a home network, Glassdoor and ZipRecruiter answer 403 to JobSpy's
    # scraper and Google Jobs returns zero rows. Left registered so a user on
    # a network/version where they work can enable them without a code change.
    SourceSpec("glassdoor", _JOBSPY_LABEL, collect_jobspy, default_on=False),
    SourceSpec("zip_recruiter", _JOBSPY_LABEL, collect_jobspy, default_on=False),
    SourceSpec("google", _JOBSPY_LABEL, collect_jobspy, default_on=False),
    SourceSpec("remoteok", "RemoteOK", collect_remoteok),
    SourceSpec("arbeitnow", "Arbeitnow", collect_arbeitnow),
    SourceSpec("remotive", "Remotive", collect_remotive),
    SourceSpec("jobicy", "Jobicy", collect_jobicy),
    SourceSpec("himalayas", "Himalayas", collect_himalayas),
    SourceSpec("working_nomads", "Working Nomads", collect_working_nomads),
    SourceSpec("hn_jobs", "Hacker News Jobs", collect_hn_jobs),
    SourceSpec("wwr", "We Work Remotely RSS", collect_wwr),
    SourceSpec("wordsnlogic", "Words n Logic", collect_wordsnlogic),
    # User-configured feeds: only "set up" when the config lists any, so an
    # empty list is skipped rather than reported as a degraded source.
    SourceSpec("rss", "User RSS feeds", collect_rss,
               active=lambda conf: bool(conf.extra_rss)),
    # Roundup newsletters: one row per job LINKED from each post.
    SourceSpec("newsletter", "Job newsletters", collect_newsletters,
               active=lambda conf: bool(getattr(conf, "newsletter_feeds", None))),
    # Company boards the user chose to watch (Greenhouse/Ashby/Lever).
    SourceSpec("ats", "Company ATS watchlist", collect_ats,
               active=lambda conf: bool(getattr(conf, "watch_companies", None))),
    # Job-alert emails (IMAP): every posting linked from a recent alert.
    SourceSpec("email", "Job-alert emails", collect_email_alerts,
               active=lambda conf: getattr(conf, "email_alerts", None) is not None),
)

SOURCE_BY_KEY = {source.key: source for source in SOURCES}
if len(SOURCE_BY_KEY) != len(SOURCES):
    raise RuntimeError("Source registry contains duplicate keys.")

SOURCE_KEYS = frozenset(SOURCE_BY_KEY)
DEFAULT_ON = {source.key: source.default_on for source in SOURCES}
