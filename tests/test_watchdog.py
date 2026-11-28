"""watchdog.py: one missed-run notice per period, each run summary sent once."""
from __future__ import annotations

import contextlib
import io
import json
import threading
import time
from datetime import datetime, timezone

from helpers import T0, SimulatedCrash, TempCase, tree

import state
import watchdog


class WatchdogCase(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.record_path = self.tmp / "last_run.json"

    def write_record(self, finished_at: str, status: str = "ok", error=None, changes=None) -> None:
        if changes is None:
            changes = ["added: Harbor Data Summit", "updated: Northwind ML Day"]
        data = {"finished_at": finished_at, "status": status, "error": error, "changes": changes}
        self.record_path.write_text(json.dumps(data), encoding="utf-8")

    def run_watchdog(self, *extra, now=T0, period="daily"):
        return self.cli(watchdog, "--state-dir", self.state_dir, "--run-record", self.record_path,
                        "--period", period, "--label", "Meetup tracker", "--now", now, *extra)


class MissedRunTests(WatchdogCase):
    def test_missed_run_notice_is_sent_once_per_period(self):
        self.assertEqual(self.run_watchdog(), (0, f"{T0} sent missed-run notice for 2031-03-01\n"))
        self.assertEqual(self.run_watchdog(now="2031-03-01T18:00:00Z")[1],
                         "2031-03-01T18:00:00Z nothing to do\n")
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: no run this day (2031-03-01)"])
        self.assertIn("No run record has been written yet.", self.smtp.sent[0].get_content())
        self.run_watchdog(now="2031-03-02T09:00:00Z")
        self.assertEqual(self.smtp.subjects[1], "Meetup tracker: no run this day (2031-03-02)")

    def test_weekly_period_uses_iso_weeks(self):
        self.write_record("2031-03-01T03:00:00Z")  # Saturday of the previous ISO week
        self.run_watchdog("--no-summary", now="2031-03-08T07:00:00Z", period="weekly")
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: no run this week (2031-W10)"])
        self.assertIn("The last finished run was Sat 1 Mar 2031, 03:00 UTC (7 days ago).",
                      self.smtp.sent[0].get_content())
        self.write_record("2031-03-08T03:07:12Z")  # Sunday's backup run falls in the same ISO week
        self.assertEqual(self.run_watchdog("--no-summary", now="2031-03-09T03:00:00Z", period="weekly")[1],
                         "2031-03-09T03:00:00Z nothing to do\n")

    def test_unreadable_record_counts_as_no_run(self):
        self.record_path.write_text("{half a record")
        self.run_watchdog()
        self.assertIn("A run record exists but could not be read.", self.smtp.sent[0].get_content())
        self.write_record("not a time")
        self.run_watchdog(now="2031-03-02T09:00:00Z")
        self.assertIn("The run record has no valid finished_at time.", self.smtp.sent[1].get_content())

    def test_period_keys(self):
        when = datetime(2031, 3, 1, 9, 30, tzinfo=timezone.utc)
        self.assertEqual([watchdog.period_key(when, p) for p in ("hourly", "daily", "weekly")],
                         ["2031-03-01T09", "2031-03-01", "2031-W09"])
        self.assertEqual(watchdog.period_key(datetime(2030, 12, 30, tzinfo=timezone.utc), "weekly"), "2031-W01")


class SummaryTests(WatchdogCase):
    def test_each_run_summary_is_sent_once(self):
        self.write_record("2031-03-01T08:15:00Z")
        self.assertEqual(self.run_watchdog(), (0, f"{T0} sent run summary\n"))
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: run finished, 2 changes"])
        self.assertEqual(self.smtp.sent[0].get_content(),
                         "The latest run of Meetup tracker finished Sat 1 Mar 2031, 08:15 UTC "
                         "(less than an hour ago).\n\nStatus: ok\n\nChanges:\n"
                         "- added: Harbor Data Summit\n- updated: Northwind ML Day\n")
        self.assertEqual(self.run_watchdog(now="2031-03-01T12:00:00Z")[1], "2031-03-01T12:00:00Z nothing to do\n")
        self.write_record("2031-03-01T20:00:00Z", changes=[])
        self.run_watchdog(now="2031-03-01T21:00:00Z")
        self.assertEqual(self.smtp.subjects[1], "Meetup tracker: run finished, 0 changes")
        self.assertEqual(len(self.smtp.sent), 2)

    def test_failed_run_summary_reports_the_error(self):
        self.write_record("2031-03-01T08:15:00Z", status="error", error="sheet write could not be verified")
        self.run_watchdog()
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: run FAILED"])
        self.assertIn("Status: failed\nError: sheet write could not be verified\n",
                      self.smtp.sent[0].get_content())

    def test_unsent_summary_is_sent_on_a_later_run(self):
        self.write_record("2031-03-01T08:15:00Z")
        self.smtp.fail = True
        self.assertEqual(self.run_watchdog(),
                         (1, f"{T0} NOT delivered: run summary; will retry on the next run\n"))
        self.smtp.fail = False
        self.assertEqual(self.run_watchdog(now="2031-03-01T12:00:00Z")[1],
                         "2031-03-01T12:00:00Z sent run summary\n")
        self.assertEqual(len(self.smtp.sent), 1)

    def test_a_failure_on_the_second_message_does_not_resend_the_first(self):
        self.write_record("2031-02-27T08:00:00Z")  # an old run nobody was told about
        self.smtp.fail_after = 1
        self.assertEqual(self.run_watchdog()[0], 1)
        self.smtp.fail_after = None
        self.run_watchdog(now="2031-03-01T10:00:00Z")
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: run finished, 2 changes",
                                              "Meetup tracker: no run this day (2031-03-01)"])

    def test_a_crash_between_two_messages_keeps_the_first_one_recorded(self):
        self.write_record("2031-02-27T08:00:00Z")  # needs a summary and a missed-run notice
        self.smtp.crash_after = 1  # the process dies while sending the second message
        with self.assertRaises(SimulatedCrash):
            self.run_watchdog()
        self.smtp.crash_after = None
        saved = json.loads((self.state_dir / "watchdog.json").read_text())
        self.assertEqual(saved["summary_sent_for"], "2031-02-27T08:00:00Z")
        self.run_watchdog(now="2031-03-01T10:00:00Z")
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: run finished, 2 changes",
                                              "Meetup tracker: no run this day (2031-03-01)"])

    def test_no_summary_only_watches_for_missed_runs(self):
        self.write_record("2031-03-01T08:15:00Z")
        self.assertEqual(self.run_watchdog("--no-summary")[1], f"{T0} nothing to do\n")
        self.assertEqual(self.smtp.sent, [])

    def test_record_fields_are_treated_as_untrusted_text(self):
        self.write_record("2031-03-01T08:15:00Z", status="error", error="bad\nBcc: x@example.com",
                          changes=["line one\r\nSubject: spoofed", {"not": "text"}] + ["filler"] * 60)
        self.run_watchdog()
        body = self.smtp.sent[0].get_content()
        self.assertIn("\nError: bad Bcc: x@example.com\n", body)
        self.assertIn("\n- line one Subject: spoofed\n", body)
        self.assertIn("\n... and 12 more\n", body)
        self.assertIsNone(self.smtp.sent[0]["Bcc"])
        self.assertEqual(self.smtp.subjects, ["Meetup tracker: run FAILED"])


class DryRunAndLockTests(WatchdogCase):
    def test_dry_run_sends_nothing_and_writes_nothing(self):
        self.write_record("2031-02-20T08:00:00Z")
        before = tree(self.tmp)
        code, out = self.run_watchdog("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("--- dry run: this message would be sent ---"), 2)
        self.assertTrue(out.endswith(f"{T0} dry run: would send run summary, missed-run notice for "
                                     "2031-03-01; nothing sent, nothing written\n"))
        self.assertEqual(tree(self.tmp), before)
        self.assertEqual(self.smtp.connections, [])

    def test_overlapping_run_is_skipped_after_its_wait(self):
        self.state_dir.mkdir()
        with state.exclusive_lock(self.state_dir / "watchdog.lock"):
            self.assertEqual(self.run_watchdog("--wait", 0.2), (0, f"{T0} skipped: another run holds the lock\n"))
        self.assertEqual(self.smtp.sent, [])

    def test_a_second_copy_waits_for_the_first_instead_of_skipping(self):
        self.state_dir.mkdir()
        entered = threading.Event()

        def hold_briefly():
            with state.exclusive_lock(self.state_dir / "watchdog.lock"):
                entered.set()
                time.sleep(0.3)

        holder = threading.Thread(target=hold_briefly)
        holder.start()
        self.addCleanup(holder.join)
        self.assertTrue(entered.wait(10))
        self.assertEqual(self.run_watchdog("--wait", 10), (0, f"{T0} sent missed-run notice for 2031-03-01\n"))

    def test_bad_wait_values_are_usage_errors(self):
        for value in ("-1", "601", "nan", "soon"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                watchdog.main(["--wait", value])
            self.assertEqual(caught.exception.code, 2, value)
