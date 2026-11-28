"""Lock, atomic writes, corrupt-state recovery and the capped seen list."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from helpers import ROOT, TempCase

import state

LOCK_CHILD = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, sys.argv[1])
    import state
    try:
        with state.exclusive_lock(sys.argv[2]):
            print("acquired", flush=True)
            if sys.argv[3] == "crash":
                os._exit(9)  # die while holding the lock, skipping all cleanup
    except state.LockHeld:
        print("held", flush=True)
""")

CRASH_CHILD = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, sys.argv[1])
    import state
    os.replace = lambda *args, **kwargs: os._exit(3)  # the process dies just before the swap
    state.write_json_atomic(sys.argv[2], {"seen": ["new-1", "new-2"], "failures": 0})
""")

DEFAULTS = {"seen": [], "failures": 0, "failing_since": None}


def child(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", "-c", script, str(ROOT), *args],
                          capture_output=True, text=True, timeout=60)


class LockTests(TempCase):
    def test_second_process_cannot_take_the_lock(self):
        lock = self.tmp / "job.lock"
        with state.exclusive_lock(lock):
            self.assertEqual(child(LOCK_CHILD, str(lock), "normal").stdout.strip(), "held")
        self.assertEqual(child(LOCK_CHILD, str(lock), "normal").stdout.strip(), "acquired")

    def test_a_crashed_holder_leaves_no_stale_lock(self):
        lock = self.tmp / "job.lock"
        result = child(LOCK_CHILD, str(lock), "crash")
        self.assertEqual((result.returncode, result.stdout.strip()), (9, "acquired"))
        with state.exclusive_lock(lock):  # would raise LockHeld if the lock had survived
            pass

    def test_a_waiting_run_gets_the_lock_once_the_holder_finishes(self):
        lock = self.tmp / "job.lock"
        entered = threading.Event()

        def hold_briefly():
            with state.exclusive_lock(lock):
                entered.set()
                time.sleep(0.3)

        holder = threading.Thread(target=hold_briefly)
        holder.start()
        self.addCleanup(holder.join)
        self.assertTrue(entered.wait(10))
        start = time.monotonic()
        with state.exclusive_lock(lock, wait=10):
            waited = time.monotonic() - start
        self.assertGreater(waited, 0.1)
        self.assertLess(waited, 5)

    def test_a_waiting_run_gives_up_after_its_wait(self):
        lock = self.tmp / "job.lock"
        with state.exclusive_lock(lock):
            start = time.monotonic()
            with self.assertRaises(state.LockHeld):
                with state.exclusive_lock(lock, wait=0.3):
                    pass
            self.assertGreaterEqual(time.monotonic() - start, 0.3)

    def test_run_job_skips_while_the_lock_is_held_except_in_a_dry_run(self):
        now = datetime(2031, 3, 1, 9, 0, tzinfo=timezone.utc)
        args = SimpleNamespace(now=now, dry_run=False, state_dir=str(self.state_dir))
        job = lambda when: (0, f"ran at {state.to_iso(when)}")  # noqa: E731
        self.state_dir.mkdir()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with state.exclusive_lock(self.state_dir / "job.lock"):
                self.assertEqual(state.run_job(args, "job.lock", job), 0)
                state.run_job(SimpleNamespace(now=now, dry_run=True, state_dir="unused"), "job.lock", job)
            state.run_job(args, "job.lock", job)
        self.assertEqual(out.getvalue().splitlines(), [
            "2031-03-01T09:00:00Z skipped: another run holds the lock",
            "2031-03-01T09:00:00Z ran at 2031-03-01T09:00:00Z",
            "2031-03-01T09:00:00Z ran at 2031-03-01T09:00:00Z"])


class AtomicWriteTests(TempCase):
    def test_state_survives_a_process_crash_mid_write(self):
        path = self.tmp / "state.json"
        state.write_json_atomic(path, {"seen": ["old-1"], "failures": 0})
        result = child(CRASH_CHILD, str(path))
        self.assertEqual(result.returncode, 3)
        self.assertEqual(state.load_state(path, DEFAULTS)["seen"], ["old-1"])

    def test_an_exception_mid_write_keeps_the_old_file_and_no_temp_file(self):
        path = self.tmp / "state.json"
        state.write_json_atomic(path, {"seen": ["old-1"]})

        def half_then_fail(data, handle, **kwargs):
            handle.write('{"seen": ["new')
            raise KeyboardInterrupt

        with mock.patch.object(state.json, "dump", half_then_fail), self.assertRaises(KeyboardInterrupt):
            state.write_json_atomic(path, {"seen": ["new-1"]})
        self.assertEqual(json.loads(path.read_text()), {"seen": ["old-1"]})
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["mail.json", "state.json"])


class LoadStateTests(TempCase):
    def test_missing_file_gives_a_fresh_copy_of_the_defaults(self):
        loaded = state.load_state(self.tmp / "none.json", DEFAULTS)
        loaded["seen"].append("x")
        self.assertEqual(DEFAULTS["seen"], [])

    def test_corrupt_file_is_quarantined_and_defaults_used(self):
        for raw in (b"{not json", b'{"seen": "not-a-list"}', b'{"seen": [1, 2]}', b'["a"]',
                    b'{"failing_since": 5}', b'{"failures": true}', b"\xff\xfe not utf-8", b""):
            path = self.tmp / "state.json"
            path.write_bytes(raw)
            with self.assertLogs("state", "WARNING"):
                self.assertEqual(state.load_state(path, DEFAULTS), DEFAULTS, raw)
            self.assertFalse(path.exists())
            self.assertEqual((self.tmp / "state.json.corrupt").read_bytes(), raw)

    def test_dry_run_load_does_not_quarantine(self):
        path = self.tmp / "state.json"
        path.write_text("{not json")
        with self.assertLogs("state", "WARNING"):
            state.load_state(path, DEFAULTS, quarantine=False)
        self.assertEqual(path.read_text(), "{not json")

    def test_valid_file_is_merged_over_defaults(self):
        path = self.tmp / "state.json"
        state.write_json_atomic(path, {"seen": ["a"], "failing_since": "2031-03-01T09:00:00Z"})
        self.assertEqual(state.load_state(path, DEFAULTS),
                         {"seen": ["a"], "failures": 0, "failing_since": "2031-03-01T09:00:00Z"})


class RememberTests(unittest.TestCase):
    def test_keeps_insertion_order_and_drops_the_oldest(self):
        self.assertEqual(state.remember(["a", "b", "c"], ["d", "e"], cap=3), ["c", "d", "e"])

    def test_ignores_duplicates(self):
        self.assertEqual(state.remember(["a", "b", "a"], ["b", "c"], cap=10), ["a", "b", "c"])

    def test_never_drops_ids_that_are_still_listed(self):
        self.assertEqual(state.remember(["a", "b", "c"], ["d"], cap=2, keep=["a", "b", "d"]),
                         ["a", "b", "d"])


class TimeTests(unittest.TestCase):
    def test_iso_round_trip_is_utc(self):
        when = datetime(2031, 3, 1, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(state.to_iso(when), "2031-03-01T09:00:00Z")
        self.assertEqual(state.from_iso("2031-03-01T09:00:00Z"), when)
        self.assertEqual(state.from_iso("2031-03-01T11:00:00+02:00"), when)

    def test_bad_timestamps_are_none(self):
        for value in (None, 5, "", "yesterday", "2031-13-01T00:00:00Z", "2031-03-01T24:00:00Z",
                      "2031-03-01T09:00:00+24:00", "9999-12-31T23:59:59-01:00"):
            self.assertIsNone(state.from_iso(value), value)

    def test_timestamps_mean_the_same_on_every_python_version(self):
        # datetime.fromisoformat accepts more formats from Python 3.11 on; from_iso must not.
        utc = timezone.utc
        accepted = {"2031-03-01T08:00:00.12Z": datetime(2031, 3, 1, 8, 0, 0, 120000, tzinfo=utc),
                    "2031-03-01T08:00:00.1234567Z": datetime(2031, 3, 1, 8, 0, 0, 123456, tzinfo=utc),
                    "2031-03-01T08:00Z": datetime(2031, 3, 1, 8, 0, tzinfo=utc),
                    "2031-03-01 08:00:00": datetime(2031, 3, 1, 8, 0, tzinfo=utc),
                    "2031-03-01T03:30:00-04:30": datetime(2031, 3, 1, 8, 0, tzinfo=utc)}
        for text, expected in accepted.items():
            self.assertEqual(state.from_iso(text), expected, text)
        for text in ("20310301T080000Z", "2031-03-01", "2031-03-01T08:00:00+0200",
                     "2031-03-01T08", "\u0662031-03-01T08:00:00Z"):
            self.assertIsNone(state.from_iso(text), text)


if __name__ == "__main__":
    unittest.main()
