"""Run notifications: ntfy pings (fixed generic templates by default) and
optional macOS desktop notifications — every path fail-safe.

An ntfy topic is PUBLIC unless it is reserved behind an access token or
served by your own server: anyone who knows the topic name sees every message
sent to it. So by default a notification body is NEVER allowed to carry
anything personal — no job title, company, URL, profile field, count, or raw
error string. The fixed templates below are the ONLY bodies sent, and the
new-vs-none distinction is a binary, not a count.

Two opt-ins loosen that, each only where it is safe:
  * `include_details` in the ntfy block puts the new matches' titles and
    companies in the "new" ping — honoured only when the topic is not public
    (a token is set, or the server isn't ntfy.sh); see Ntfy.details_allowed.
  * `desktop_notifications` shows the same summary in macOS Notification
    Center. That never leaves this Mac, so it always carries details.

The POST can never fail the run: every path returns cleanly (a notification is
a courtesy, not a result). Only http/https with a hard timeout is allowed.
Enabled entirely by config — `brain/run.py` calls `notify_run()` with the parsed
`config.ntfy`; when that is None (block absent or disabled in config.json) it is
a silent no-op.
"""

from __future__ import annotations

import re
import subprocess
import urllib.error
import urllib.request
from urllib.parse import urlparse

NOTIFY_TIMEOUT = 10  # seconds; the POST must never hang the end of a run
MAX_DETAIL_LINES = 6     # matches listed in a detailed ping
MAX_DETAIL_CHARS = 900   # well under ntfy's body limit; readable on a phone
MAX_LINE_CHARS = 90

# The ONLY generic bodies ever sent. "progress"/"warmup_failed" fire at the
# run's midpoint (scrape done, long judging pass next); the rest at the end.
TEMPLATES = {
    "progress": "🔎 JobScout: search finished — judging candidates now.",
    "warmup_failed": ("⚠️ JobScout: the local model didn't respond after the "
                      "search — judging may fail. Check that Ollama is running."),
    "new": "✅ JobScout finished — new potential jobs to review. Open your dashboard.",
    "none": "✅ JobScout finished — no new matches this run.",
    "failure": "⚠️ JobScout run failed — check the terminal/log.",
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def template(kind: str) -> str | None:
    """The fixed body for a result kind ('new' | 'none' | 'failure'), or None for
    an unknown kind (the caller then sends nothing)."""
    return TEMPLATES.get(kind)


def _clean(text: object, cap: int) -> str:
    """Posting text is hostile: one line, no control characters, capped."""
    return " ".join(_CONTROL.sub(" ", str(text or "")).split())[:cap]


def match_summary(survivors: list[dict]) -> str:
    """"N new potential jobs:" plus one "Role — Company" line per match (capped),
    for the opt-in detailed channels. Empty when there is nothing to list."""
    rows = [r for r in survivors if isinstance(r, dict)]
    if not rows:
        return ""
    lines = [f"✅ JobScout: {len(rows)} new potential job(s) to review"]
    for row in rows[:MAX_DETAIL_LINES]:
        role = _clean(row.get("Role") or row.get("title"), MAX_LINE_CHARS)
        company = _clean(row.get("Company") or row.get("company"), MAX_LINE_CHARS)
        if role or company:
            lines.append(f"• {role}{' — ' + company if company else ''}")
    if len(rows) > MAX_DETAIL_LINES:
        lines.append(f"…and {len(rows) - MAX_DETAIL_LINES} more")
    return "\n".join(lines)[:MAX_DETAIL_CHARS]


def notify_run(ntfy, kind: str, survivors: list[dict] | None = None,
               desktop: bool = False) -> bool:
    """Send the ping for a run result. Returns True only when an ntfy ping was
    actually sent, False otherwise (disabled, unknown kind, or any failure).
    NEVER raises — the run's success must not depend on a reachable phone.

    `ntfy` is the parsed `config.Ntfy` (or None). None / disabled => no ntfy
    POST. `survivors` (this run's published matches) only ever reach a body
    when the channel is allowed to carry details; `desktop` additionally shows
    the result in macOS Notification Center."""
    body = template(kind)
    if body is None:
        return False
    detailed = match_summary(survivors or []) if kind == "new" else ""
    if desktop and kind in ("new", "failure"):
        desktop_notify("JobScout", detailed or body)
    if ntfy is None or not getattr(ntfy, "enabled", False):
        return False
    if detailed and getattr(ntfy, "details_allowed", False):
        body = detailed
    return _post(getattr(ntfy, "server", ""), getattr(ntfy, "topic", ""), body,
                token=getattr(ntfy, "token", ""))


def _post(server: str, topic: str, body: str, token: str = "") -> bool:
    """http/https-only POST of `body` to {server}/{topic}, hard timeout, all
    failures swallowed. Returns True only on a completed request. A token, when
    given, goes in the Authorization header (ntfy access tokens)."""
    server = (server or "").rstrip("/")
    topic = (topic or "").strip()
    if not server or not topic:
        return False
    url = f"{server}/{topic}"
    if urlparse(url).scheme not in ("http", "https"):
        return False
    headers = {"Content-Type": "text/plain; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(
            url, data=body.encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=NOTIFY_TIMEOUT):
            return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def desktop_notify(title: str, body: str) -> bool:
    """One macOS Notification Center banner via osascript. The title and body
    are passed as ARGUMENTS to a fixed script (never interpolated into
    AppleScript source), so hostile posting text can't change what runs.
    Returns False on any failure or when osascript isn't available."""
    script = ("on run argv\n"
              "display notification (item 2 of argv) with title (item 1 of argv)\n"
              "end run")
    try:
        done = subprocess.run(
            ["osascript", "-e", script, _clean(title, 60), _clean(body, MAX_DETAIL_CHARS)],
            capture_output=True, timeout=NOTIFY_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0
