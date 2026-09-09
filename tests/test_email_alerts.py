"""Job-alert emails over IMAP: config parsing, message-to-rows, mailbox walk."""

import contextlib
import io
import types
import unittest
from email.message import EmailMessage
from unittest.mock import patch

import pathsetup  # noqa: F401
import config as C
from sources import email_alerts as EA
from sources.registry import SOURCE_BY_KEY


@contextlib.contextmanager
def quiet():
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        yield buffer


def _alert(html: str, sender="LinkedIn Job Alerts <jobs-noreply@linkedin.com>",
           date="Tue, 08 Sep 2026 12:00:00 +0000", plain: str | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Subject"] = "New jobs"
    msg["Date"] = date
    if plain is not None:
        msg.set_content(plain)
    else:
        msg.set_content("text fallback")
        msg.add_alternative(html, subtype="html")
    return bytes(msg)


LINKEDIN_HTML = """
<table><tr><td>
  <a href="https://www.linkedin.com/comm/jobs/view/4461192507?trk=eml-logo"><img src="x"></a>
  <a href="https://www.linkedin.com/comm/jobs/view/4461192507?trk=eml-title">Senior Technical Writer</a>
  <span>Russell Tobin · Remote (United States)</span>
</td></tr><tr><td>
  <a href="https://www.linkedin.com/comm/jobs/view/999?trk=t">Documentation Manager</a>
</td></tr><tr><td>
  <a href="https://www.linkedin.com/comm/jobs/search?keywords=x">See all jobs</a>
  <a href="https://www.linkedin.com/comm/feed/">Go to feed</a>
  <a href="https://www.linkedin.com/psettings/unsubscribe/x">Unsubscribe</a>
  <a href="https://job-boards.greenhouse.io/acme/jobs/1">View job</a>
</td></tr></table>"""


class TestParseEmailAlerts(unittest.TestCase):
    def test_missing_or_disabled_is_none(self):
        self.assertIsNone(C.parse_email_alerts(None))
        self.assertIsNone(C.parse_email_alerts({"host": "h", "user": "u", "enabled": False}))
        self.assertIsNone(C.parse_email_alerts({"host": "h"}))
        self.assertIsNone(C.parse_email_alerts({"host": "h/x", "user": "u"}))

    def test_valid_block_with_defaults_and_clamps(self):
        block = C.parse_email_alerts({"host": "imap.example.com", "user": "u",
                                      "password_keychain": "jobscout-imap", "days": 99,
                                      "port": "bad", "senders": ["linkedin.com", 3, ""]})
        self.assertEqual(block.port, 993)
        self.assertEqual(block.days, 30)
        self.assertEqual(block.folder, "INBOX")
        self.assertEqual(block.senders, ["linkedin.com", "3"])
        self.assertEqual(block.password_keychain, "jobscout-imap")
        self.assertEqual(block.password, "")

    def test_registered_and_active_only_when_configured(self):
        spec = SOURCE_BY_KEY["email"]
        self.assertFalse(spec.active(types.SimpleNamespace(email_alerts=None)))
        self.assertTrue(spec.active(types.SimpleNamespace(email_alerts=object())))
        conf = C.Config(model="m", ollama_base="http://o", search=C.Search(),
                        cv_path=None, dashboard_port=1, extra_rss=[],
                        extra_jobspy_locations=[], profile_text="p")
        self.assertIsNone(conf.email_alerts)


class TestJobsFromMessage(unittest.TestCase):
    def test_linkedin_alert_yields_titled_postings_only(self):
        rows = list(EA.jobs_from_message(_alert(LINKEDIN_HTML)))
        self.assertEqual([r["title"] for r in rows],
                         ["Senior Technical Writer", "Documentation Manager"])
        self.assertEqual(rows[0]["source"], "Email/linkedin.com")
        self.assertEqual(rows[0]["date"], "2026-09-08")
        # The tracking-param twin of the same posting was collapsed, and the
        # logo link (no text) did not consume the URL before the titled one.
        self.assertIn("trk=eml-title", rows[0]["url"])
        self.assertIn("Russell Tobin", rows[0]["location"])
        # "View job" on an ATS link is navigation text, not a title.
        self.assertNotIn("https://job-boards.greenhouse.io/acme/jobs/1",
                         [r["url"] for r in rows])

    def test_title_and_company_from_anchor_text(self):
        html = '<a href="https://jobs.lever.co/acme/1">Docs Lead — Acme Corp</a>'
        rows = list(EA.jobs_from_message(_alert(html)))
        self.assertEqual((rows[0]["title"], rows[0]["company"]), ("Docs Lead", "Acme Corp"))

    def test_plain_text_only_message_uses_bare_urls(self):
        rows = list(EA.jobs_from_message(_alert(
            "", plain="New: https://job-boards.greenhouse.io/acme/jobs/7 and more")))
        self.assertEqual(rows[0]["url"], "https://job-boards.greenhouse.io/acme/jobs/7")
        self.assertEqual(rows[0]["company"], "Acme")

    def test_garbage_message_yields_nothing(self):
        self.assertEqual(list(EA.jobs_from_message(b"\xff\xfe not an email")), [])
        self.assertEqual(list(EA.jobs_from_message(_alert("<p>no links</p>"))), [])


class _FakeBox:
    """Enough of imaplib.IMAP4_SSL for the walk: one folder of raw messages."""
    instances: list = []

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.calls: list = []
        self.messages: dict[bytes, bytes] = dict(_FakeBox.pending)
        self.logged_out = False
        _FakeBox.instances.append(self)

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if password != "secret":
            raise EA.imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return ("OK", [b"3"])

    def search(self, charset, *criteria):
        self.calls.append(("search",) + criteria)
        ids = list(self.messages)
        if "FROM" in criteria:
            wanted = criteria[criteria.index("FROM") + 1].strip('"').encode()
            ids = [i for i in ids if wanted in self.messages[i]]
        return ("OK", [b" ".join(ids)])

    def fetch(self, message_id, parts):
        self.calls.append(("fetch", message_id))
        raw = self.messages[message_id]
        return ("OK", [(b"1 (RFC822.SIZE %d BODY[] {%d}" % (len(raw), len(raw)), raw), b")"])

    def logout(self):
        self.logged_out = True


class TestCollect(unittest.TestCase):
    def setUp(self):
        _FakeBox.instances = []
        _FakeBox.pending = {
            b"1": _alert('<a href="https://jobs.lever.co/a/1">Older Writer</a>',
                         sender="alerts@indeed.com"),
            b"2": _alert(LINKEDIN_HTML),
        }

    def _conf(self, **over):
        settings = dict(host="imap.example.com", user="me@example.com", password="secret",
                        port=993, folder="Jobs", days=3, senders=[], password_keychain="")
        settings.update(over)
        return types.SimpleNamespace(email_alerts=types.SimpleNamespace(**settings))

    def test_walks_newest_first_read_only(self):
        with patch.object(EA.imaplib, "IMAP4_SSL", _FakeBox), quiet():
            rows = list(EA.collect_email_alerts(self._conf()))
        box = _FakeBox.instances[0]
        self.assertEqual([r["title"] for r in rows],
                         ["Senior Technical Writer", "Documentation Manager", "Older Writer"])
        self.assertEqual(box.calls[0], ("login", "me@example.com", "secret"))
        self.assertEqual(box.calls[1], ("select", "Jobs", True))
        self.assertEqual(box.calls[2][:2], ("search", "SINCE"))
        self.assertTrue(box.logged_out)
        self.assertEqual(box.timeout, EA.IMAP_TIMEOUT)

    def test_sender_filter_searches_per_sender(self):
        with patch.object(EA.imaplib, "IMAP4_SSL", _FakeBox), quiet():
            rows = list(EA.collect_email_alerts(self._conf(senders=["indeed.com", "x y;"])))
        self.assertEqual([r["title"] for r in rows], ["Older Writer"])
        searches = [c for c in _FakeBox.instances[0].calls if c[0] == "search"]
        self.assertEqual(searches[0][-1], '"indeed.com"')
        self.assertEqual(searches[1][-1], '"xy"')   # hostile characters stripped

    def test_keychain_password_is_used_when_no_plain_one(self):
        with patch.object(EA.imaplib, "IMAP4_SSL", _FakeBox), \
                patch.object(EA, "keychain_password", return_value="secret") as kc, quiet():
            rows = list(EA.collect_email_alerts(
                self._conf(password="", password_keychain="jobscout-imap")))
        self.assertEqual(len(rows), 3)
        kc.assert_called_once_with("jobscout-imap", "me@example.com")

    def test_no_password_skips_without_connecting(self):
        with patch.object(EA.imaplib, "IMAP4_SSL", _FakeBox), \
                patch.object(EA, "keychain_password", return_value=None), quiet() as out:
            rows = list(EA.collect_email_alerts(self._conf(password="", password_keychain="k")))
        self.assertEqual(rows, [])
        self.assertEqual(_FakeBox.instances, [])
        self.assertIn("no password", out.getvalue())

    def test_bad_login_raises_for_the_collector_to_report(self):
        # The central collector turns a raised error into a warned, skipped
        # board; here just make sure the session is still closed.
        with patch.object(EA.imaplib, "IMAP4_SSL", _FakeBox), quiet():
            with self.assertRaises(EA.imaplib.IMAP4.error):
                list(EA.collect_email_alerts(self._conf(password="wrong")))
        self.assertTrue(_FakeBox.instances[0].logged_out)

    def test_absent_settings_yield_nothing(self):
        self.assertEqual(list(EA.collect_email_alerts(types.SimpleNamespace(email_alerts=None))), [])


class TestKeychain(unittest.TestCase):
    def test_reads_via_security_tool_with_fixed_argv(self):
        done = types.SimpleNamespace(returncode=0, stdout="s3cret\n")
        with patch.object(EA.subprocess, "run", return_value=done) as run:
            self.assertEqual(EA.keychain_password("svc", "acct"), "s3cret")
        argv = run.call_args[0][0]
        self.assertEqual(argv[:2], ["security", "find-generic-password"])
        self.assertIn("svc", argv)
        self.assertIn("acct", argv)
        self.assertFalse(run.call_args[1].get("shell", False))

    def test_missing_item_or_tool_is_none(self):
        done = types.SimpleNamespace(returncode=44, stdout="")
        with patch.object(EA.subprocess, "run", return_value=done):
            self.assertIsNone(EA.keychain_password("svc", "acct"))
        with patch.object(EA.subprocess, "run", side_effect=OSError("no security")):
            self.assertIsNone(EA.keychain_password("svc", "acct"))


if __name__ == "__main__":
    unittest.main()
