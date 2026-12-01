"""monitor.py end to end: alert once, retry failed sends, throttle error notices, dry runs."""
from __future__ import annotations

import contextlib
import email.message
import io
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta
from unittest import mock

from helpers import FIXTURE, FIXTURE_NEXT, ROOT, T0, TempCase, tree, write_page

import monitor
import state


def at(hours: float) -> str:
    """T0 plus `hours`, as a --now value."""
    return state.to_iso(state.from_iso(T0) + timedelta(hours=hours))


class FakeResponse(io.BytesIO):
    """What an opener returns: a readable body with headers."""

    def __init__(self, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        super().__init__(body)
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type


def patch_open(**kwargs):
    """Replace the network call that fetch() makes; the opener arrives as the first argument."""
    return mock.patch.object(urllib.request.OpenerDirector, "open", autospec=True, **kwargs)


FETCH_CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    import monitor
    try:
        monitor.fetch(sys.argv[2])
        print("read it")
    except monitor.SourceError as exc:
        print(exc)
""")

HOSTILE_CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    import monitor
    monitor.PARSE_SECONDS = 1.0
    sys.exit(monitor.main(["--source", sys.argv[2], "--state-dir", sys.argv[3], "--dry-run",
                           "--now", "2031-03-01T09:00:00Z"]))
""")


class MonitorCase(TempCase):
    def run_monitor(self, *extra, source=FIXTURE, now=T0):
        return self.cli(monitor, "--source", source, "--state-dir", self.state_dir, "--now", now, *extra)

    def saved(self) -> dict:
        return json.loads((self.state_dir / "state.json").read_text())

    def record(self) -> dict:
        return json.loads((self.state_dir / "last_run.json").read_text())

    def bodies(self) -> list:
        return [message.get_content() for message in self.smtp.sent]


class AlertOnceTests(MonitorCase):
    def test_each_item_is_alerted_exactly_once(self):
        self.assertEqual(self.run_monitor(), (0, f"{T0} 3 new items; alert delivered\n"))
        self.assertEqual(self.smtp.subjects, ["3 new items on Northwind Labs workshops"])
        self.assertEqual(self.smtp.recipients, [["avery.chen@example.com"]])
        for title in ("Sensor calibration clinic", "Intro to PCB design", "Soldering basics"):
            self.assertIn(title, self.bodies()[0])

        self.assertEqual(self.run_monitor(now=at(0.25)), (0, f"{at(0.25)} no new items\n"))
        code, out = self.run_monitor(source=FIXTURE_NEXT, now=at(24))
        self.assertEqual(out, f"{at(24)} 1 new item; alert delivered\n")
        self.assertEqual(self.smtp.subjects[1], "New on Northwind Labs workshops: Motor control lab")
        self.assertNotIn("Sensor calibration", self.bodies()[1])

        self.run_monitor(source=FIXTURE_NEXT, now=at(25))
        self.run_monitor(source=FIXTURE, now=at(26))  # ws-101 is back on the page: still seen
        self.assertEqual(len(self.smtp.sent), 2)
        self.assertEqual(self.saved()["seen"], ["ws-103", "ws-102", "ws-101", "ws-104"])

    def test_dedupe_holds_past_the_cap_in_insertion_order(self):
        page = self.tmp / "page.html"
        for n in range(2, 12):  # the page always shows the newest two ids
            write_page(page, [f"id-{n}", f"id-{n - 1}"])
            self.run_monitor("--cap", 3, source=page, now=at(n))
        text = "\n".join(self.bodies())
        for n in range(1, 12):
            self.assertEqual(text.count(f"Item id-{n}\n"), 1, f"id-{n}")
        self.assertEqual(self.saved()["seen"], ["id-9", "id-10", "id-11"])

    def test_ids_still_on_the_page_are_kept_even_beyond_the_cap(self):
        page = write_page(self.tmp / "page.html", ["a", "b", "c", "d", "e"])
        self.run_monitor("--cap", 2, source=page)
        self.assertEqual(self.run_monitor("--cap", 2, source=page, now=at(1))[1], f"{at(1)} no new items\n")
        self.assertEqual(len(self.smtp.sent), 1)
        self.assertEqual(self.saved()["seen"], ["a", "b", "c", "d", "e"])

    def test_seed_records_the_page_without_alerting(self):
        self.assertEqual(self.run_monitor("--seed")[1],
                         f"{T0} seeded: 3 items recorded as seen, no alert sent\n")
        self.assertEqual(self.run_monitor(now=at(1))[1], f"{at(1)} no new items\n")
        self.assertEqual(self.smtp.sent, [])

    def test_run_record_is_written_on_success_and_on_failure(self):
        self.run_monitor()
        self.assertEqual(self.record(), {"finished_at": T0, "status": "ok", "error": None,
                                         "changes": ["new: Sensor calibration clinic",
                                                     "new: Intro to PCB design", "new: Soldering basics"]})
        self.run_monitor(source=self.tmp / "missing.html", now=at(1))
        self.assertEqual(self.record()["status"], "error")
        self.assertEqual(self.record()["error"], "fetch failed: No such file or directory")


class DeliveryFailureTests(MonitorCase):
    def test_failed_send_leaves_items_unseen_and_they_are_retried(self):
        self.smtp.fail = True
        self.assertEqual(self.run_monitor(),
                         (1, f"{T0} 3 new items; alert NOT delivered, will retry on the next run\n"))
        self.assertEqual(self.saved()["seen"], [])
        self.assertEqual(self.record()["status"], "error")
        self.smtp.fail = False
        self.assertEqual(self.run_monitor(now=at(0.25)), (0, f"{at(0.25)} 3 new items; alert delivered\n"))
        self.assertEqual(self.saved()["seen"], ["ws-103", "ws-102", "ws-101"])

    def test_missing_config_is_skipped_with_a_log_line(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            del os.environ["MONITOR_CONFIG"]
            with self.assertLogs("notify", "WARNING") as logs:
                code, _ = self.run_monitor()
        self.assertEqual(code, 1)
        self.assertIn("no mail config: set MONITOR_CONFIG or pass --config; notification skipped",
                      logs.output[0])
        self.assertEqual((self.smtp.connections, self.saved()["seen"]), ([], []))

    def test_a_mail_config_others_can_read_is_not_used_and_the_alert_is_retried(self):
        os.chmod(self.config, 0o644)
        with self.assertLogs("notify", "WARNING") as logs:
            code, out = self.run_monitor()
        self.assertEqual((code, out),
                         (1, f"{T0} 3 new items; alert NOT delivered, will retry on the next run\n"))
        self.assertIn("run chmod 600 on it", logs.output[0])
        self.assertEqual((self.smtp.connections, self.saved()["seen"]), ([], []))
        os.chmod(self.config, 0o600)
        self.assertEqual(self.run_monitor(now=at(0.25)), (0, f"{at(0.25)} 3 new items; alert delivered\n"))


class ErrorNoticeTests(MonitorCase):
    def test_error_notices_are_throttled_and_recovery_follows_one(self):
        missing = self.tmp / "listing-private-marker.html"
        options = ("--error-after", 2, "--error-every", 24)
        self.run_monitor(*options, source=missing)  # first failure: below the threshold
        self.assertEqual(self.smtp.sent, [])
        self.run_monitor(*options, source=missing, now=at(1))
        self.assertEqual(self.smtp.subjects, ["Monitor failing: Northwind Labs workshops"])
        self.assertIn("failed 2 times in a row, since Sat 1 Mar 2031, 09:00 UTC", self.bodies()[0])
        for hour in (2, 12, 24.5):  # inside the 24-hour throttle window
            self.run_monitor(*options, source=missing, now=at(hour))
        self.assertEqual(len(self.smtp.sent), 1)
        self.run_monitor(*options, source=missing, now=at(25))
        self.assertEqual(len(self.smtp.sent), 2)

        self.assertEqual(self.run_monitor(*options, now=at(26))[0], 0)
        self.assertEqual(self.smtp.subjects[2:], ["Monitor recovered: Northwind Labs workshops",
                                                  "3 new items on Northwind Labs workshops"])
        self.run_monitor(*options, now=at(27))
        self.assertEqual(len(self.smtp.sent), 4)
        everything = "".join(self.bodies()) + json.dumps(self.saved()) + json.dumps(self.record())
        self.assertNotIn("private-marker", everything)  # the source is never repeated

    def test_no_recovery_notice_without_an_error_notice(self):
        self.run_monitor("--error-after", 3, source=self.tmp / "missing.html")
        self.run_monitor("--error-after", 3, now=at(1))
        self.assertEqual(self.smtp.subjects, ["3 new items on Northwind Labs workshops"])

    def test_undelivered_recovery_notice_is_retried(self):
        self.run_monitor("--error-after", 1, source=self.tmp / "missing.html")
        self.smtp.fail = True
        self.run_monitor("--error-after", 1, now=at(1))
        self.smtp.fail = False
        self.run_monitor("--error-after", 1, now=at(2))
        self.assertEqual(self.smtp.subjects, ["Monitor failing: Northwind Labs workshops",
                                              "Monitor recovered: Northwind Labs workshops",
                                              "3 new items on Northwind Labs workshops"])

    def test_empty_page_is_a_failure_unless_allowed(self):
        empty = write_page(self.tmp / "empty.html", [])
        code, out = self.run_monitor(source=empty)
        self.assertEqual((code, out), (1, f"{T0} check failed (1 in a row): no items found; "
                                          "the page layout may have changed\n"))
        self.assertEqual(self.run_monitor("--allow-empty", source=empty, now=at(1))[0], 0)

    def test_unexpected_error_is_recorded_not_raised(self):
        with mock.patch.object(monitor, "parse", side_effect=RuntimeError("parser bug")):
            self.assertEqual(self.run_monitor()[0], 1)
        self.assertEqual(self.record()["error"], "RuntimeError: parser bug")


class DryRunAndLockTests(MonitorCase):
    def test_dry_run_sends_nothing_and_writes_nothing(self):
        code, out = self.run_monitor("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("--- dry run: this message would be sent ---\nSubject: 3 new items on", out)
        self.assertTrue(out.endswith(f"{T0} dry run: 3 new items; nothing sent, nothing written\n"))
        self.assertFalse(self.state_dir.exists())

        self.run_monitor()  # a real run, so there is state for the dry runs to leave alone
        before = tree(self.tmp)
        out = self.run_monitor("--dry-run", source=FIXTURE_NEXT, now=at(1))[1]
        self.assertIn("Subject: New on Northwind Labs workshops: Motor control lab", out)
        out = self.run_monitor("--dry-run", "--error-after", 1, source=self.tmp / "missing.html", now=at(2))[1]
        self.assertIn("Subject: Monitor failing: Northwind Labs workshops", out)
        self.assertEqual(tree(self.tmp), before)

        (self.state_dir / "state.json").write_text("{corrupt")  # not even quarantined
        before = tree(self.tmp)
        self.run_monitor("--dry-run", now=at(3))
        self.assertEqual(tree(self.tmp), before)
        self.assertEqual(len(self.smtp.connections), 1)  # only the real run connected

    def test_overlapping_run_is_skipped(self):
        self.state_dir.mkdir()
        with state.exclusive_lock(self.state_dir / "monitor.lock"):
            self.assertEqual(self.run_monitor(), (0, f"{T0} skipped: another run holds the lock\n"))
        self.assertEqual(self.smtp.sent, [])
        self.assertFalse((self.state_dir / "state.json").exists())

    def test_corrupt_state_is_recovered(self):
        self.state_dir.mkdir()
        (self.state_dir / "state.json").write_text('{"seen": ')
        self.assertEqual(self.run_monitor()[0], 0)
        self.assertEqual(self.saved()["seen"], ["ws-103", "ws-102", "ws-101"])
        self.assertTrue((self.state_dir / "state.json.corrupt").exists())


class InputTests(MonitorCase):
    def test_page_text_cannot_add_headers_or_lines(self):
        page = self.tmp / "page.html"
        page.write_text('<ul><li class="item" data-id="x"><a href="https://example.com/x">'
                        "Big news&#13;&#10;Bcc: dana.kim@example.com\u2028and more</a>"
                        '<span class="meta">Room 1&#10;Bcc: sam.okafor@example.com\u2029Room 2</span>'
                        "</li></ul>", encoding="utf-8")
        self.run_monitor(source=page)
        message = self.smtp.sent[0]
        self.assertEqual(message["Subject"],
                         "New on Northwind Labs workshops: Big news Bcc: dana.kim@example.com and more")
        self.assertIsNone(message["Bcc"])
        self.assertIn("\n- Big news Bcc: dana.kim@example.com and more "
                      "(Room 1 Bcc: sam.okafor@example.com Room 2)\n  https://example.com/x\n",
                      message.get_content())

    def test_parse_reads_ids_titles_links_and_details(self):
        items = monitor.parse(FIXTURE.read_text())
        self.assertEqual([item.id for item in items], ["ws-103", "ws-102", "ws-101"])
        self.assertEqual(items[0], monitor.Item("ws-103", "Sensor calibration clinic",
                                                "https://example.com/workshops/sensor-calibration",
                                                "Room 2, 9 Apr 2031"))

    def test_parse_fallback_ids_duplicates_and_unsafe_links(self):
        html = ('<ul><li class="item"><a href="/a">First</a>'
                '<li class="item" data-id="d"><a href="javascript:alert(1)">Second</a>'
                '<li class="item" data-id="d"><a href="/c">Duplicate</a>'
                '<li class="other"><a href="/x">Not an item</a></ul>')
        items = monitor.parse(html, "https://example.com/list")
        self.assertEqual([(item.title, item.url) for item in items],
                         [("First", "https://example.com/a"), ("Second", "")])
        self.assertEqual(len(items[0].id), 16)
        self.assertEqual(items[0].id, monitor.parse(html, "https://example.com/list")[0].id)

    def test_items_without_their_own_link_keep_distinct_ids(self):
        source = "https://example.com/workshops?view=private-marker"
        html = ('<ul><li class="item"><a href="#">Workshop 1</a></li>'
                '<li class="item"><a href="">Workshop 2</a></li>'
                '<li class="item"><a>Workshop 3</a></li>'
                '<li class="item"><a href="?view=private-marker#top">Workshop 4</a></li>'
                '<li class="item"><span class="meta">a detail but no title or link</span></li></ul>')
        items = monitor.parse(html, source)
        self.assertEqual([(item.title, item.url) for item in items],
                         [(f"Workshop {n}", "") for n in range(1, 5)])
        self.assertEqual(len({item.id for item in items}), 4)

        with mock.patch.object(monitor, "fetch", return_value=html):
            self.assertEqual(self.run_monitor(source=source)[1], f"{T0} 4 new items; alert delivered\n")
        everything = (" ".join(self.smtp.subjects) + "".join(self.bodies())
                      + json.dumps(self.saved()) + json.dumps(self.record()))
        self.assertNotIn("private-marker", everything)  # the source address is not copied into messages
        for n in range(1, 5):
            self.assertIn(f"- Workshop {n}\n", self.bodies()[0])

    def test_fetch_refuses_other_schemes_and_oversized_sources(self):
        for source in ("file:///etc/hosts", "ftp://example.com/list"):
            with self.assertRaisesRegex(monitor.SourceError, "unsupported source type"):
                monitor.fetch(source)
        with mock.patch.object(monitor, "MAX_BYTES", 100):
            with self.assertRaisesRegex(monitor.SourceError, "larger than 100 bytes"):
                monitor.fetch(str(FIXTURE))
        big = self.tmp / "big.html"
        big.write_bytes(b" " * 600_000)
        with self.assertRaisesRegex(monitor.SourceError, "larger than 500000 bytes"):
            monitor.fetch(str(big))

    def test_fetch_refuses_files_that_could_block(self):
        with self.assertRaisesRegex(monitor.SourceError, "^fetch failed: not a regular file$"):
            monitor.fetch(str(self.tmp))  # a directory
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo is not available here")
        fifo = self.tmp / "pipe"
        os.mkfifo(fifo)
        # In a child process with a timeout, so a regression fails the test instead of hanging it.
        result = subprocess.run([sys.executable, "-I", "-c", FETCH_CHILD, str(ROOT), str(fifo)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.strip(), "fetch failed: not a regular file", result.stderr)

    def test_fetch_sends_an_honest_user_agent_with_the_timeout(self):
        calls = []

        def fake_open(opener, request, timeout=None):
            calls.append((opener, request, timeout))
            return FakeResponse(b"<ul></ul>")

        with patch_open(side_effect=fake_open):
            self.assertEqual(monitor.fetch("https://example.com/workshops", timeout=7.5), "<ul></ul>")
        (opener, request, timeout), = calls
        self.assertEqual(timeout, 7.5)
        self.assertEqual(request.get_header("User-agent"), monitor.USER_AGENT)
        self.assertTrue(any(isinstance(handler, monitor._HttpOnlyRedirects) for handler in opener.handlers))

    def test_only_a_short_list_of_charsets_is_honored(self):
        for label, codec in (("utf-8", "utf-8"), ("UTF8", "utf-8"), ("us-ascii", "ascii"),
                             ("ISO-8859-1", "iso8859-1"), ("latin-1", "iso8859-1"), ("windows-1252", "cp1252"),
                             ("utf-16", "utf-16"), ("idna", "utf-8"), ("punycode", "utf-8"),
                             ("undefined", "utf-8"), ("rot13", "utf-8"), ("utf-7", "utf-8"),
                             ("shift_jis", "utf-8"), ("no-such-charset", "utf-8"), ("", "utf-8"), (None, "utf-8")):
            self.assertEqual(monitor._charset(label), codec, label)

        def page(body: bytes, charset: str) -> str:
            response = FakeResponse(body, f"text/html; charset={charset}")
            with patch_open(return_value=response):
                return monitor.fetch("https://example.com/workshops")

        self.assertEqual(page("caf\u00e9".encode("latin-1"), "iso-8859-1"), "caf\u00e9")
        self.assertEqual(page("\u20ac5 caf\u00e9".encode("cp1252"), "windows-1252"), "\u20ac5 caf\u00e9")
        self.assertEqual(page("caf\u00e9".encode("utf-16"), "utf-16"), "caf\u00e9")
        # idna raises even when told to replace bad bytes; the name is ignored and the page is read as utf-8
        markup = "<ul><li>caf\u00e9</li></ul>"
        self.assertEqual(page(markup.encode("utf-8"), "idna"), markup)
        # punycode takes time that grows with the square of a body like this one: about half a minute here
        digits = b"9" * monitor.MAX_BYTES
        started = time.monotonic()
        self.assertEqual(page(digits, "punycode"), digits.decode("ascii"))
        self.assertLess(time.monotonic() - started, 5.0)

    def test_a_body_that_cannot_be_decoded_is_a_failed_fetch(self):
        # No listed charset raises with errors="replace", so a codec that does is put in by hand: the error
        # must come out as a SourceError like any other failed fetch, not as an unexpected error and a traceback.
        url = "https://example.com/feeds/private-marker"
        with mock.patch.object(monitor, "_charset", return_value="idna"):
            with patch_open(return_value=FakeResponse(b"\xff\xfe plain bytes", "text/html; charset=idna")):
                with self.assertRaises(monitor.SourceError) as caught:
                    monitor.fetch(url)
            self.assertEqual(str(caught.exception), "fetch failed: UnicodeError")
            with patch_open(return_value=FakeResponse(b"\xff\xfe plain bytes", "text/html; charset=idna")):
                code, out = self.run_monitor(source=url)
        self.assertEqual((code, out), (1, f"{T0} check failed (1 in a row): fetch failed: UnicodeError\n"))
        self.assertEqual(self.record()["error"], "fetch failed: UnicodeError")

    def test_redirects_are_followed_only_to_http(self):
        handler = monitor._HttpOnlyRedirects()
        request = urllib.request.Request("https://example.com/workshops")
        for target in ("ftp://127.0.0.1:1/private-marker", "file:///etc/hosts"):
            with self.assertRaises(monitor.SourceError) as caught:
                handler.redirect_request(request, io.BytesIO(b""), 302, "Found", {}, target)
            self.assertEqual(str(caught.exception), "fetch failed: redirect to a non-http(s) address refused")
        moved = handler.redirect_request(request, io.BytesIO(b""), 302, "Found", {}, "https://example.com/new")
        self.assertEqual(moved.full_url, "https://example.com/new")

    def test_fetch_errors_never_repeat_the_source(self):
        url = "https://example.com/feeds/private-marker"
        cases = [(urllib.error.HTTPError(url, 503, "Unavailable", None, None), "HTTP 503"),
                 (urllib.error.URLError(socket.timeout("timed out")), "timed out"),
                 (urllib.error.URLError(socket.gaierror(8, "name not known")), "name not known"),
                 (ValueError(f"URL can't contain control characters. {url!r}"), "ValueError")]
        for error, expected in cases:
            with patch_open(side_effect=error):
                with self.assertRaises(monitor.SourceError) as caught:
                    monitor.fetch(url)
            self.assertEqual(str(caught.exception), f"fetch failed: {expected}")

    def test_bad_arguments_are_usage_errors(self):
        for argv in (["--cap", "0"], ["--timeout", "nan"], ["--timeout", "1e300"], ["--error-every", "-1"],
                     ["--error-every", "1e12"], ["--now", "yesterday"], ["--seed", "--dry-run"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                monitor.main(argv)
            self.assertEqual(caught.exception.code, 2, argv)

    def test_unusable_state_directory_is_a_clear_error(self):
        blocker = self.tmp / "not-a-dir"
        blocker.write_text("")
        code, out = self.cli(monitor, "--state-dir", blocker, "--now", T0)
        self.assertEqual(code, 2)
        self.assertTrue(out.startswith(f"{T0} cannot use state directory {blocker}: "))


class ParseTimeLimitTests(MonitorCase):
    def test_a_parse_that_runs_too_long_is_stopped_and_recorded(self):
        handler_before = signal.getsignal(signal.SIGALRM)
        with mock.patch.object(monitor, "PARSE_SECONDS", 0.2), \
                mock.patch.object(monitor, "parse", side_effect=lambda *args: time.sleep(3)):
            start = time.monotonic()
            code, out = self.run_monitor()
            elapsed = time.monotonic() - start
        self.assertEqual((code, out), (1, f"{T0} check failed (1 in a row): parse stopped after 0.2 s; "
                                          "the page may be malformed\n"))
        self.assertLess(elapsed, 2.5)
        self.assertEqual(self.record()["error"], "parse stopped after 0.2 s; the page may be malformed")
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler_before)  # the old handler is back
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))  # and no timer is left running
        # The lock was released, so the next run goes ahead as usual.
        self.assertEqual(self.run_monitor(now=at(0.25)), (0, f"{at(0.25)} 3 new items; alert delivered\n"))

    def test_hostile_markup_cannot_hold_the_run(self):
        # html.parser takes minutes on this without the CVE-2025-6069 fix, and milliseconds with it.
        # In a child process with a timeout, so a regression fails the test instead of hanging it.
        page = self.tmp / "hostile.html"
        page.write_text("<a " * 70000, encoding="utf-8")
        start = time.monotonic()
        result = subprocess.run([sys.executable, "-I", "-c", HOSTILE_CHILD, str(ROOT), str(page),
                                 str(self.state_dir)], capture_output=True, text=True, timeout=30)
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(result.stdout.strip(), [
            f"{T0} dry run: check failed (1 in a row): {error}; nothing sent, nothing written"
            for error in ("parse stopped after 1 s; the page may be malformed",
                          "no items found; the page layout may have changed")])

    def test_an_alarm_that_lands_just_after_the_parse_is_ignored(self):
        # The timer can go off after the parse has returned but before cleanup stops it. That
        # parse finished in time, so the run must succeed and the old handler must come back.
        handler_before = signal.getsignal(signal.SIGALRM)
        real_setitimer = signal.setitimer

        def alarm_just_before_the_stop(which, seconds, *rest):
            if seconds == 0:
                signal.getsignal(signal.SIGALRM)(signal.SIGALRM, None)  # the alarm goes off now
            return real_setitimer(which, seconds, *rest)

        with mock.patch.object(monitor.signal, "setitimer", side_effect=alarm_just_before_the_stop):
            self.assertEqual(self.run_monitor(), (0, f"{T0} 3 new items; alert delivered\n"))
        self.assertEqual(self.record()["status"], "ok")
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler_before)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_the_old_handler_comes_back_even_if_stopping_the_timer_fails(self):
        handler_before = signal.getsignal(signal.SIGALRM)
        with mock.patch.object(monitor.signal, "setitimer", side_effect=[None, OSError("stop failed")]):
            with self.assertRaises(OSError):
                with monitor._time_limit(30):
                    pass
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler_before)

    def test_outside_the_main_thread_the_block_runs_without_a_limit(self):
        results = []

        def work():
            try:
                with monitor._time_limit(0.05):
                    time.sleep(0.2)
                results.append("finished")
            except Exception as exc:  # signal.signal would raise ValueError in a thread
                results.append(repr(exc))

        worker = threading.Thread(target=work)
        worker.start()
        worker.join(10)
        self.assertEqual(results, ["finished"])
