"""ntfy run notifications: config block parses + fails closed; the notify layer
sends only the three fixed generic templates and never POSTs when disabled."""

import unittest
from types import SimpleNamespace

import pathsetup  # noqa: F401
import config as C
import notify as N


class TestParseNtfy(unittest.TestCase):
    def test_missing_block_is_none(self):
        self.assertIsNone(C.parse_ntfy(None))
        self.assertIsNone(C.parse_ntfy({}))

    def test_disabled_is_none(self):
        self.assertIsNone(C.parse_ntfy(
            {"enabled": False, "server": "https://ntfy.sh", "topic": "jobscout-x"}))

    def test_valid_block(self):
        n = C.parse_ntfy(
            {"enabled": True, "server": "https://ntfy.sh", "topic": "jobscout-abc123"})
        self.assertIsNotNone(n)
        self.assertEqual(n.server, "https://ntfy.sh")
        self.assertEqual(n.topic, "jobscout-abc123")
        self.assertTrue(n.enabled)

    def test_server_defaults_when_absent(self):
        n = C.parse_ntfy({"enabled": True, "topic": "jobscout-abc"})
        self.assertEqual(n.server, C.DEFAULT_NTFY_SERVER)

    def test_trailing_slash_stripped(self):
        n = C.parse_ntfy(
            {"enabled": True, "server": "https://ntfy.sh/", "topic": "jobscout-abc"})
        self.assertEqual(n.server, "https://ntfy.sh")

    def test_bad_topic_fails_closed(self):
        for bad in ("", "has space", "with/slash", "x" * 65, "-leadingdash"):
            self.assertIsNone(C.parse_ntfy(
                {"enabled": True, "server": "https://ntfy.sh", "topic": bad}), bad)

    def test_non_http_server_fails_closed(self):
        for bad in ("ftp://ntfy.sh", "file:///etc/passwd", "javascript:alert(1)", "ntfy.sh"):
            self.assertIsNone(C.parse_ntfy(
                {"enabled": True, "server": bad, "topic": "jobscout-abc"}), bad)

    def test_token_and_details_opt_in(self):
        n = C.parse_ntfy({"enabled": True, "topic": "jobscout-x", "token": " tk_1 ",
                          "include_details": True})
        self.assertEqual(n.token, "tk_1")
        self.assertTrue(n.include_details)
        self.assertTrue(n.details_allowed)
        # A token with whitespace/control characters can't be a header value.
        n = C.parse_ntfy({"enabled": True, "topic": "jobscout-x", "token": "a b\n",
                          "include_details": True})
        self.assertEqual(n.token, "")
        self.assertFalse(n.details_allowed)             # public ntfy.sh, no token
        n = C.parse_ntfy({"enabled": True, "topic": "jobscout-x", "include_details": "yes"})
        self.assertFalse(n.include_details)             # must be a JSON true
        n = C.parse_ntfy({"enabled": True, "topic": "jobscout-x", "server": "http://ntfy.lan",
                          "include_details": True})
        self.assertTrue(n.details_allowed)              # own server

    def test_self_hosted_lan_server_allowed(self):
        # Self-hosting on a private address is a feature, not an SSRF target — the
        # value is the user's own config, and notify only POSTs (no fetch-and-read).
        n = C.parse_ntfy(
            {"enabled": True, "server": "http://192.168.1.5:8080", "topic": "jobscout-abc"})
        self.assertEqual(n.server, "http://192.168.1.5:8080")


class TestTemplates(unittest.TestCase):
    def test_five_fixed_templates(self):
        self.assertEqual(set(N.TEMPLATES),
                         {"progress", "warmup_failed", "new", "none", "failure"})

    def test_template_selection(self):
        self.assertIn("new potential jobs", N.template("new"))
        self.assertIn("no new matches", N.template("none"))
        self.assertIn("run failed", N.template("failure"))
        self.assertIn("judging candidates now", N.template("progress"))
        self.assertIn("didn't respond", N.template("warmup_failed"))

    def test_unknown_kind_is_none(self):
        self.assertIsNone(N.template("bogus"))

    def test_templates_carry_no_placeholders(self):
        # No format slots -> impossible to interpolate a count/title/URL/error.
        for body in N.TEMPLATES.values():
            self.assertNotIn("{", body)
            self.assertNotIn("%", body)


class TestNotifyRun(unittest.TestCase):
    def test_none_config_is_silent_noop(self):
        self.assertFalse(N.notify_run(None, "new"))

    def test_disabled_config_is_silent_noop(self):
        n = C.Ntfy(server="https://ntfy.sh", topic="jobscout-x", enabled=False)
        self.assertFalse(N.notify_run(n, "new"))

    def test_unknown_kind_sends_nothing(self):
        sent = []
        orig = N._post
        N._post = lambda *a: sent.append(a) or True
        try:
            n = C.Ntfy(server="https://ntfy.sh", topic="jobscout-x")
            self.assertFalse(N.notify_run(n, "bogus"))
            self.assertEqual(sent, [])
        finally:
            N._post = orig

    def test_enabled_posts_fixed_body(self):
        captured = {}
        orig = N._post

        def fake_post(server, topic, body, token=""):
            captured.update(server=server, topic=topic, body=body)
            return True

        N._post = fake_post
        try:
            n = C.Ntfy(server="https://ntfy.sh", topic="jobscout-x")
            self.assertTrue(N.notify_run(n, "new"))
            self.assertEqual(captured["body"], N.TEMPLATES["new"])
            self.assertEqual(captured["topic"], "jobscout-x")
        finally:
            N._post = orig

    def test_generic_body_even_with_survivors_on_a_public_topic(self):
        captured = {}
        orig = N._post
        N._post = lambda s, t, body, token="": captured.update(body=body, token=token) or True
        try:
            n = C.Ntfy(server="https://ntfy.sh", topic="jobscout-x", include_details=True)
            self.assertTrue(N.notify_run(n, "new", survivors=[{"Role": "Writer", "Company": "Acme"}]))
            self.assertEqual(captured["body"], N.TEMPLATES["new"])   # details refused
            self.assertEqual(captured["token"], "")
        finally:
            N._post = orig

    def test_detailed_body_with_a_token_or_own_server(self):
        captured = {}
        orig = N._post
        N._post = lambda s, t, body, token="": captured.update(body=body, token=token) or True
        try:
            rows = [{"Role": "Senior Technical\x1b Writer", "Company": "Acme"},
                    {"Role": "Docs Lead", "Company": ""}]
            n = C.Ntfy(server="https://ntfy.sh", topic="jobscout-x", token="tk_abc",
                       include_details=True)
            self.assertTrue(N.notify_run(n, "new", survivors=rows))
            self.assertIn("2 new potential job(s)", captured["body"])
            self.assertIn("• Senior Technical Writer — Acme", captured["body"])
            self.assertIn("• Docs Lead", captured["body"])
            self.assertNotIn("\x1b", captured["body"])
            self.assertEqual(captured["token"], "tk_abc")
            # Own server, no token: also allowed.
            n = C.Ntfy(server="http://ntfy.lan", topic="jobscout-x", include_details=True)
            N.notify_run(n, "new", survivors=rows)
            self.assertIn("Docs Lead", captured["body"])
            # Not for the other kinds, and not without the opt-in.
            N.notify_run(n, "none", survivors=rows)
            self.assertEqual(captured["body"], N.TEMPLATES["none"])
            n = C.Ntfy(server="http://ntfy.lan", topic="jobscout-x")
            N.notify_run(n, "new", survivors=rows)
            self.assertEqual(captured["body"], N.TEMPLATES["new"])
        finally:
            N._post = orig

    def test_match_summary_caps_lines_and_length(self):
        rows = [{"Role": f"Role {i}", "Company": "C"} for i in range(20)]
        body = N.match_summary(rows)
        self.assertEqual(body.count("•"), N.MAX_DETAIL_LINES)
        self.assertIn("…and 14 more", body)
        self.assertLessEqual(len(body), N.MAX_DETAIL_CHARS)
        self.assertEqual(N.match_summary([]), "")
        self.assertEqual(N.match_summary(["junk", 3]), "")

    def test_post_sends_bearer_token_header(self):
        seen = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            seen["url"] = req.full_url
            return _Resp()

        orig = N.urllib.request.urlopen
        N.urllib.request.urlopen = fake_urlopen
        try:
            self.assertTrue(N._post("https://ntfy.sh", "jobscout-x", "hi", token="tk_1"))
            self.assertEqual(seen["auth"], "Bearer tk_1")
            self.assertTrue(N._post("https://ntfy.sh", "jobscout-x", "hi"))
            self.assertIsNone(seen["auth"])
        finally:
            N.urllib.request.urlopen = orig

    def test_desktop_notification_passes_text_as_arguments(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = argv
            seen["shell"] = kw.get("shell", False)
            return SimpleNamespace(returncode=0)

        orig = N.subprocess.run
        N.subprocess.run = fake_run
        try:
            self.assertTrue(N.desktop_notify("JobScout", 'x" & do shell script "rm"\n\x07'))
        finally:
            N.subprocess.run = orig
        argv = seen["argv"]
        self.assertEqual(argv[:2], ["osascript", "-e"])
        self.assertFalse(seen["shell"])
        # The hostile body is an ARGUMENT, not part of the script, and cleaned.
        self.assertNotIn("do shell script", argv[2])
        self.assertEqual(argv[-1], 'x" & do shell script "rm"')

    def test_desktop_failure_is_swallowed(self):
        orig = N.subprocess.run
        N.subprocess.run = lambda *a, **k: (_ for _ in ()).throw(OSError("no osascript"))
        try:
            self.assertFalse(N.desktop_notify("t", "b"))
        finally:
            N.subprocess.run = orig

    def test_desktop_fires_for_new_and_failure_even_without_ntfy(self):
        shown = []
        orig = N.desktop_notify
        N.desktop_notify = lambda title, body: shown.append(body) or True
        try:
            self.assertFalse(N.notify_run(None, "new", survivors=[{"Role": "W", "Company": "A"}],
                                          desktop=True))
            self.assertFalse(N.notify_run(None, "failure", desktop=True))
            self.assertFalse(N.notify_run(None, "none", desktop=True))
        finally:
            N.desktop_notify = orig
        self.assertEqual(len(shown), 2)
        self.assertIn("W — A", shown[0])          # local: details always ok
        self.assertEqual(shown[1], N.TEMPLATES["failure"])

    def test_post_rejects_non_http(self):
        self.assertFalse(N._post("ftp://ntfy.sh", "jobscout-x", "hi"))

    def test_post_rejects_empty_target(self):
        self.assertFalse(N._post("", "jobscout-x", "hi"))
        self.assertFalse(N._post("https://ntfy.sh", "", "hi"))


if __name__ == "__main__":
    unittest.main()
