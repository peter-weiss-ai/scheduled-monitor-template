"""notify.py: config handling, one recipient, sanitized subjects, dry run and outbox."""
from __future__ import annotations

import contextlib
import io
import os
from datetime import datetime, timedelta, timezone
from unittest import mock

from helpers import TempCase, write_config

import notify

NOW = datetime(2031, 3, 1, 9, 0, tzinfo=timezone.utc)


class ConfigTests(TempCase):
    def assert_skipped(self, expected_log: str, **changes) -> None:
        path = write_config(self.tmp / "bad.json", **changes)
        with self.assertLogs("notify", "WARNING") as logs:
            self.assertFalse(notify.send("Hello", "Body", config_path=str(path), now=NOW))
        self.assertIn(expected_log, "\n".join(logs.output))
        self.assertEqual(self.smtp.connections, [])

    def test_missing_config_is_skipped_with_a_log_line(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            del os.environ[notify.CONFIG_ENV]
            with self.assertLogs("notify", "WARNING") as logs:
                self.assertFalse(notify.send("Hello", "Body", now=NOW))
        self.assertIn("no mail config: set MONITOR_CONFIG or pass --config", logs.output[0])
        self.assertEqual(self.smtp.connections, [])

    def test_incomplete_or_invalid_config_is_skipped(self):
        self.assert_skipped("bad.json: missing password; notification skipped", password=None)
        self.assert_skipped("missing host, to", host="", to=None)
        self.assert_skipped("'port' must be a number from 1 to 65535", port="465")
        self.assert_skipped("'port' must be a number from 1 to 65535", port=True)
        self.assert_skipped("'user' must be text", user=["alerts@example.com"])
        self.assert_skipped("'starttls' must be true or false", starttls="yes")

    def test_only_one_recipient_is_accepted(self):
        for to in ("avery.chen@example.com, jordan.rivera@example.com",
                   "avery.chen@example.com;jordan.rivera@example.com",
                   "Avery Chen <avery.chen@example.com>", "avery.chen@example.com\nBcc: x@example.com",
                   "avery.chen@example.com\n", "avery.chen@example.com\r\n"):
            self.assert_skipped("'to' must be exactly one address", to=to)
        self.assert_skipped("'from' must be exactly one address", **{"from": "alerts@example.com\n"})

    def test_unreadable_or_malformed_files_are_skipped(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{not json")
        os.chmod(bad, 0o600)
        with self.assertLogs("notify", "WARNING") as logs:
            self.assertIsNone(notify.load_config(str(bad)))
            self.assertIsNone(notify.load_config(str(self.tmp / "absent.json")))
        self.assertIn("is not valid JSON", logs.output[0])
        self.assertIn("could not be read (No such file or directory)", logs.output[1])

    def test_config_readable_by_group_or_others_is_not_used(self):
        for mode in (0o644, 0o640, 0o604, 0o660):
            os.chmod(self.config, mode)
            with self.assertLogs("notify", "WARNING") as logs:
                self.assertFalse(notify.send("Hello", "Body", now=NOW), oct(mode))
            self.assertEqual(len(logs.output), 1, "one log line")
            self.assertIn("can be read by other users, so it was not used; run chmod 600 on it",
                          logs.output[0])
            self.assertNotIn("replace-with-an-app-password", logs.output[0])
        self.assertEqual(self.smtp.connections, [], "the password never left the file")
        os.chmod(self.config, 0o600)
        self.assertTrue(notify.send("Hello", "Body", now=NOW), "made private, it is used again")
        os.chmod(self.config, 0o400)
        self.assertTrue(notify.send("Hello", "Body", now=NOW))

    def test_log_lines_never_contain_the_password(self):
        self.smtp.fail = True
        with self.assertLogs("notify", "INFO") as logs:
            self.assertFalse(notify.send("Hello", "Body", now=NOW))
        self.assertIn("mail not sent (SMTPAuthenticationError 535)", logs.output[-1])
        self.assertNotIn("replace-with-an-app-password", "\n".join(logs.output))


class SendTests(TempCase):
    def test_sends_one_message_to_one_recipient_with_a_timeout(self):
        self.assertTrue(notify.send("Hello", "Body text", now=NOW))
        (host, port, options), = self.smtp.connections
        self.assertEqual((host, port), ("smtp.example.com", 465))
        self.assertEqual(options["timeout"], notify.SMTP_TIMEOUT)
        self.assertEqual(options["local_hostname"], "localhost")
        self.assertIn("context", options)  # implicit TLS
        self.assertEqual(self.smtp.calls, ["login"])  # TLS from the start, so no STARTTLS
        self.assertEqual(self.smtp.recipients, [["avery.chen@example.com"]])
        message = self.smtp.sent[0]
        self.assertEqual((message["From"], message["To"]), ("alerts@example.com", "avery.chen@example.com"))
        self.assertTrue(message["Message-ID"].endswith("@example.com>"))
        self.assertEqual(message.get_content(), "Body text\n")

    def test_starttls_config_upgrades_a_plain_connection_before_login(self):
        config = write_config(self.tmp / "starttls.json", port=587, starttls=True)
        self.assertTrue(notify.send("Hello", "Body", config_path=str(config), now=NOW))
        self.assertNotIn("context", self.smtp.connections[0][2])
        self.assertEqual(self.smtp.calls, ["starttls", "login"])  # the password never goes out in clear

    def test_subject_is_one_clean_line(self):
        notify.send("Alert\r\nBcc: dana.kim@example.com\x00\u2028\u200bend " + "x" * 300, "Body", now=NOW)
        message = self.smtp.sent[0]
        self.assertIsNone(message["Bcc"])
        self.assertTrue(message["Subject"].startswith("Alert Bcc: dana.kim@example.com end xxx"))
        self.assertEqual(len(message["Subject"]), 150)
        self.assertTrue(message["Subject"].endswith("..."))

    def test_dry_run_prints_and_sends_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertFalse(notify.send("Hello", "Body", dry_run=True, outbox=str(self.tmp / "box"), now=NOW))
        self.assertEqual(out.getvalue(), "--- dry run: this message would be sent ---\nSubject: Hello\n\n"
                                         "Body\n--- end of message ---\n")
        self.assertEqual(self.smtp.connections, [])
        self.assertFalse((self.tmp / "box").exists())

    def test_outbox_never_overwrites_a_message(self):
        box = self.tmp / "box"
        for _ in range(3):
            self.assertTrue(notify.send("Hello", "Body", outbox=str(box), now=NOW))
        names = sorted(p.name for p in box.iterdir())
        self.assertEqual(len(names), 3)
        self.assertTrue(all(name.startswith("20310301T090000Z-") and name.endswith(".eml") for name in names))
        self.assertEqual(self.smtp.connections, [])


class FormatTests(TempCase):
    def test_dates_are_formatted_without_platform_specific_flags(self):
        self.assertEqual(notify.format_when(datetime(2031, 3, 1, 9, 5, tzinfo=timezone.utc)),
                         "Sat 1 Mar 2031, 09:05 UTC")
        self.assertEqual(notify.format_when(datetime(2031, 12, 31, 23, 59, tzinfo=timezone.utc)),
                         "Wed 31 Dec 2031, 23:59 UTC")
        later = timezone(timedelta(hours=-5))
        self.assertEqual(notify.format_when(datetime(2031, 3, 1, 4, 0, tzinfo=later)),
                         "Sat 1 Mar 2031, 09:00 UTC")

    def test_clean_text_makes_one_capped_line(self):
        self.assertEqual(notify.clean_text("a\tb\r\n\x1bc\u2029d"), "a b c d")
        self.assertEqual(notify.clean_text("word " * 10, 12), "word word...")
        self.assertEqual(notify.clean_text(None), "None")
