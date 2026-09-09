"""Pick job-posting links out of hostile HTML (newsletters, alert emails).

A roundup post or an alert email is a page of prose with dozens of links,
only some of which are postings. This module is the one place that decides
which links count as a job (`is_job_link`), what the anchor text says about
it (`split_title_company`), and what the URL itself says about the employer
(`company_from_url`). Both the newsletter and email sources build their rows
from it, so a new ATS host is added once, here.

Everything parsed here is hostile: markup is read with BeautifulSoup (never
executed), every string is capped by normalize_job downstream, and a link is
only ever a candidate — the fetch stage still validates and pins it before
anything is read from the target.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

MAX_LINKS_PER_DOCUMENT = 300
MAX_ANCHOR_CHARS = 300

# Applicant-tracking hosts: they serve nothing but postings, so any path on
# them is one. Exact host, or a suffix after a dot.
ATS_HOSTS = frozenset({
    "greenhouse.io", "ashbyhq.com", "lever.co", "myworkdayjobs.com", "icims.com",
    "smartrecruiters.com", "bamboohr.com", "workable.com", "jobvite.com",
    "applytojob.com", "recruitee.com", "breezy.hr", "gem.com", "rippling.com",
    "successfactors.com", "taleo.net", "ultipro.com", "paylocity.com",
    "dover.com", "pinpointhq.com", "teamtailor.com", "personio.com",
    "workday.com", "oraclecloud.com", "eightfold.ai", "avature.net",
})
# Boards and aggregators: they also serve feeds, profiles, settings and
# "see all jobs" pages (alert emails are full of those), so on these hosts
# the PATH must look like one posting.
BOARD_HOSTS = frozenset({
    "linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com",
    "welcometothejungle.com", "otta.com", "wellfound.com", "builtin.com",
    "dice.com", "remotive.com", "weworkremotely.com", "himalayas.app",
    "jobicy.com", "remoteok.com", "workingnomads.com", "arbeitnow.com",
    "remote.co", "flexjobs.com", "writethedocs.org", "ycombinator.com",
    "simplyhired.com", "monster.com", "careerbuilder.com",
})
JOB_HOSTS = ATS_HOSTS | BOARD_HOSTS
# On any other host, these path markers or a jobs/careers subdomain count.
_JOB_PATH = re.compile(r"/(jobs?|careers?|positions?|openings?|vacanc(?:y|ies)|"
                       r"job-openings|opportunities)(/|$)", re.IGNORECASE)
# A board URL that names ONE posting: /jobs/view/123, /viewjob?jk=, Indeed's
# click-through, or an id after /jobs/ or /job/ — not a bare /jobs/ listing.
_BOARD_POSTING = re.compile(r"/(jobs?/view/|viewjob|rc/clk|pagead/clk|remote-jobs/|"
                            r"jobs?/[^/]+|listings?/[^/]+|companies/[^/]+/jobs/[^/]+)",
                            re.IGNORECASE)
_BOARD_LISTING = re.compile(r"/jobs?/(search|collections|recent|alerts?)(/|$|\?)", re.IGNORECASE)
_JOB_SUBDOMAIN = re.compile(r"^(jobs|careers|apply|recruiting|talent)\.", re.IGNORECASE)
# Boards' own non-posting pages we must not treat as a job.
_NOT_A_POSTING = re.compile(r"/(login|signin|signup|register|unsubscribe|settings|"
                            r"privacy|terms|about|blog|search|alerts?)(/|$)", re.IGNORECASE)
# Splits "Title — Company" style anchor text. Em/en dash or a pipe, first one.
_TITLE_SPLIT = re.compile(r"\s+[—–|]\s+")
_AT_SPLIT = re.compile(r"\s+(?:at|@)\s+", re.IGNORECASE)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _host_in(host: str, allow: frozenset[str]) -> bool:
    return any(host == h or host.endswith("." + h) for h in allow)


def is_job_link(url: str) -> bool:
    """Does this URL plausibly point at ONE job posting?"""
    if not isinstance(url, str) or len(url) > 4_096:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    path = parsed.path or "/"
    if _NOT_A_POSTING.search(path):
        return False
    if _host_in(host, ATS_HOSTS):
        # A board's root page is not a posting: require some path.
        return path.strip("/") != ""
    if _host_in(host, BOARD_HOSTS):
        return bool(_BOARD_POSTING.search(path)) and not _BOARD_LISTING.search(path)
    return bool(_JOB_PATH.search(path) or _JOB_SUBDOMAIN.match(host))


def company_from_url(url: str) -> str:
    """The employer as far as the URL itself says: an ATS board slug
    ("job-boards.greenhouse.io/reddit/…" -> "Reddit") or a tenant subdomain
    ("ghc.wd1.myworkdayjobs.com", "careers-acme.icims.com" -> "Ghc", "Acme").
    "" when the URL carries no employer (an aggregator link)."""
    # Imported lazily: ats imports heuristic, which is only importable when the
    # brain dir is on sys.path (true for every real caller and the tests).
    from .ats import parse_watch_entry
    parsed = parse_watch_entry(url)
    if parsed is not None:
        return _pretty(parsed[1])
    host = _host(url)
    labels = host.split(".")
    if host.endswith(".myworkdayjobs.com") and len(labels) >= 4:
        return _pretty(labels[0])
    if host.endswith(".icims.com") and len(labels) >= 3:
        return _pretty(re.sub(r"^(careers?|jobs)-", "", labels[0]))
    for suffix in (".bamboohr.com", ".applytojob.com", ".recruitee.com",
                   ".breezy.hr", ".teamtailor.com", ".pinpointhq.com"):
        if host.endswith(suffix) and len(labels) >= 3:
            return _pretty(labels[0])
    return ""


def _pretty(slug: str) -> str:
    return re.sub(r"[-_.]+", " ", slug).strip().title()


def split_title_company(text: str) -> tuple[str, str]:
    """"Senior Technical Writer — Acme" -> ("Senior Technical Writer", "Acme").
    Also "Title | Acme" and "Title at Acme". Text with no such marker is all
    title. Both halves are capped; either may be empty."""
    clean = " ".join((text or "").split())[:MAX_ANCHOR_CHARS]
    if not clean:
        return "", ""
    parts = _TITLE_SPLIT.split(clean, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    parts = _AT_SPLIT.split(clean)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    return clean, ""


def extract_job_links(html: bytes | str) -> list[dict]:
    """Every job-looking <a href> in a hostile HTML document, in order, as
    {url, text, context}: `text` is the anchor's own text and `context` the
    rest of its enclosing list item / paragraph (where newsletters put the
    location). Duplicate URLs keep the first occurrence."""
    if isinstance(html, bytes):
        html = html.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    out: list[dict] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not is_job_link(href) or href in seen:
            continue
        seen.add(href)
        text = anchor.get_text(" ", strip=True)[:MAX_ANCHOR_CHARS]
        container = anchor.find_parent(["li", "p", "td", "div"])
        context = ""
        if container is not None:
            whole = container.get_text(" ", strip=True)
            context = " ".join(whole.replace(text, " ", 1).split())[:MAX_ANCHOR_CHARS]
        out.append({"url": href, "text": text, "context": context})
        if len(out) >= MAX_LINKS_PER_DOCUMENT:
            break
    return out
