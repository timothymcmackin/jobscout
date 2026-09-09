"""Job-alert emails as a source (IMAP): let the boards do the searching.

LinkedIn, Indeed, Glassdoor, Welcome to the Jungle and most company career
sites will email a saved search's new postings, including from boards this
tool cannot scrape (a login-gated app, a bot-blocked site). Point JobScout at
the mailbox those alerts land in and every posting linked from a recent alert
becomes a candidate — widest coverage, no scraping.

config.json:
    "email_alerts": {
      "host": "imap.mail.yahoo.com",        # IMAP server (TLS, port 993)
      "user": "you@example.com",
      "password": "app-password",           # OR "password_keychain": "<service>"
      "folder": "INBOX",                    # optional; a filtered folder is best
      "days": 3,                            # optional: how far back to look
      "senders": ["jobs-noreply@linkedin.com", "indeed.com"]   # optional filter
    }

Use an app-specific password (Gmail, Yahoo, iCloud all require one for IMAP)
and, ideally, a mail rule that files alerts into their own folder so the
scan is small. `password_keychain` reads the secret from the macOS Keychain
(`security find-generic-password -s <service> -a <user> -w`) so it need not
sit in config.json at all.

Trust: host/user/secret are user-written. The mailbox contents are HOSTILE:
messages are parsed with the stdlib email parser (no execution), links are
picked by joblinks and remain only candidates for the SSRF-guarded fetch
stage, and every field is capped downstream. The IMAP session is TLS with
certificate verification, read-only, and bounded by a socket timeout and
message caps. A failing mailbox warns and is skipped — never crashes a run.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import imaplib
import re
import ssl
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import dashboard

from . import joblinks

IMAP_TIMEOUT = 30
MAX_MESSAGES = 200               # newest alerts scanned per run
MAX_MESSAGE_BYTES = 2_000_000    # skip anything bigger (an alert is ~50-200 KB)
MAX_JOBS_PER_MAILBOX = 1_000
DEFAULT_DAYS = 3
DEFAULT_FOLDER = "INBOX"
# Anchor texts that are navigation, not a posting title.
_NOT_A_TITLE = re.compile(r"^(view|see|show|browse|apply|unsubscribe|manage|open|"
                          r"click|read|learn|get|update|edit|sign|log|more|all|"
                          r"easy apply|view job|see all|view all)\b", re.IGNORECASE)


def _warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr, flush=True)


# --- secret lookup -----------------------------------------------------------

def keychain_password(service: str, account: str) -> str | None:
    """The macOS Keychain item for (service, account), or None. Fixed argv, no
    shell; a missing `security` tool or item just means None."""
    try:
        done = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    secret = done.stdout.rstrip("\n")
    return secret or None


def resolve_password(settings) -> str | None:
    if getattr(settings, "password", None):
        return settings.password
    service = getattr(settings, "password_keychain", None)
    if service:
        return keychain_password(service, settings.user)
    return None


# --- message parsing ---------------------------------------------------------

def _html_of(msg) -> str:
    """The HTML body (preferred) or the plain body wrapped so its bare URLs
    become anchors — both as one HTML string for joblinks."""
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is not None:
        try:
            return html_part.get_content()
        except (LookupError, UnicodeDecodeError, ValueError):
            pass
    text_part = msg.get_body(preferencelist=("plain",))
    if text_part is None:
        return ""
    try:
        text = text_part.get_content()
    except (LookupError, UnicodeDecodeError, ValueError):
        return ""
    # Plain text has no anchors: turn each URL into <a href=url>url</a>; the
    # title then has to come from the URL/company fallbacks.
    return "".join(f'<a href="{u}">{u}</a>\n'
                   for u in re.findall(r"https?://[^\s<>\"']+", text)[:joblinks.MAX_LINKS_PER_DOCUMENT])


def _date_of(msg) -> str:
    try:
        parsed = email.utils.parsedate_to_datetime(msg.get("Date", ""))
    except (TypeError, ValueError, IndexError):
        return ""
    if parsed is None:
        return ""
    return parsed.date().isoformat()


def _sender_domain(msg) -> str:
    _, address = email.utils.parseaddr(msg.get("From", ""))
    return address.rsplit("@", 1)[-1].lower() if "@" in address else ""


def jobs_from_message(raw: bytes) -> Iterator[dict]:
    """Every posting linked from one alert email. Same URL (after tracking
    params are dropped) yields once per message."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    label = _sender_domain(msg) or "unknown"
    date = _date_of(msg)
    seen: set[str] = set()
    for link in joblinks.extract_job_links(_html_of(msg)):
        url = link["url"]
        key = dashboard.normalize_url(url) or url
        if key in seen:
            continue
        text = link["text"]
        if not text or _NOT_A_TITLE.match(text) or len(text) < 4:
            # Logo links and "View job" buttons: the same posting is usually
            # linked again from its title, and that one carries the name — so
            # this one must not consume the URL.
            continue
        seen.add(key)
        title, company = joblinks.split_title_company(text)
        yield {
            "source": f"Email/{label}",
            "title": title,
            "company": company or joblinks.company_from_url(url),
            "location": link["context"].strip(" —–-|")[:100],
            "url": url,
            "description": "",
            "date": date,
        }


# --- the mailbox walk --------------------------------------------------------

def _since(days: int) -> str:
    when = datetime.now(timezone.utc) - timedelta(days=max(0, days))
    return when.strftime("%d-%b-%Y")


def _search(box, since: str, senders: list[str]) -> list[bytes]:
    """Message ids matching the window (and any sender), newest last."""
    if not senders:
        status, data = box.search(None, "SINCE", since)
        return data[0].split() if status == "OK" and data and data[0] else []
    ids: list[bytes] = []
    for sender in senders:
        # A sender is an address or a domain; IMAP FROM is a substring match.
        safe = "".join(ch for ch in sender if ch.isalnum() or ch in "@._-+")
        if not safe:
            continue
        status, data = box.search(None, "SINCE", since, "FROM", f'"{safe}"')
        if status == "OK" and data and data[0]:
            ids.extend(i for i in data[0].split() if i not in ids)
    return sorted(ids, key=lambda i: int(i) if i.isdigit() else 0)


def _fetch(box, message_id: bytes) -> bytes | None:
    status, data = box.fetch(message_id, "(RFC822.SIZE BODY.PEEK[])")
    if status != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            size_match = re.search(rb"RFC822\.SIZE (\d+)", item[0] if isinstance(item[0], bytes) else b"")
            if size_match and int(size_match.group(1)) > MAX_MESSAGE_BYTES:
                return None
            return item[1][:MAX_MESSAGE_BYTES + 1] if len(item[1]) <= MAX_MESSAGE_BYTES else None
    return None


def collect_email_alerts(conf) -> Iterator[dict]:
    settings = getattr(conf, "email_alerts", None)
    if settings is None:
        return
    password = resolve_password(settings)
    if not password:
        _warn("email_alerts: no password (set \"password\" or \"password_keychain\"); skipped.")
        return
    folder = getattr(settings, "folder", None) or DEFAULT_FOLDER
    days = getattr(settings, "days", None) or DEFAULT_DAYS
    senders = list(getattr(settings, "senders", None) or [])
    print(f"  IMAP {settings.host} [{folder}], last {days} day(s)"
          f"{' from ' + ', '.join(senders) if senders else ''}...", flush=True)

    box = imaplib.IMAP4_SSL(settings.host, getattr(settings, "port", None) or 993,
                            ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT)
    try:
        box.login(settings.user, password)
        status, _ = box.select(folder, readonly=True)
        if status != "OK":
            raise RuntimeError(f"could not open folder {folder!r}")
        ids = _search(box, _since(int(days)), senders)[-MAX_MESSAGES:]
        print(f"  {len(ids)} message(s) in the window.", flush=True)
        sent = 0
        for message_id in reversed(ids):          # newest first
            raw = _fetch(box, message_id)
            if raw is None:
                continue
            for row in jobs_from_message(raw):
                if sent >= MAX_JOBS_PER_MAILBOX:
                    return
                sent += 1
                yield row
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001 — cleanup never fails the run
            pass
