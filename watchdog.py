"""Watchdog for a scheduled job: one notice per period when a run was missed,
and the summary of a finished run if it has not been sent yet.

The job can be monitor.py or a scheduled AI-agent task (see
examples/agent-task.example.md). All it has to do is leave a run record:

    {"finished_at": "2031-03-01T09:00:00Z", "status": "ok", "error": null, "changes": ["..."]}

Schedule it with cron for some time after the job is due. Running it more than
once is safe: a lock stops two copies from overlapping (a second copy waits up
to --wait seconds for the first, then skips), and a small state file remembers
what has already been sent. Give each watched job its own --state-dir.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import notify
import state

HERE = Path(__file__).resolve().parent
STATE_NAME, LOCK_NAME, RUN_RECORD_NAME = "watchdog.json", "watchdog.lock", "last_run.json"
DEFAULTS = {"summary_sent_for": None, "missed_notice_for": None}
PERIODS = {"hourly": "hour", "daily": "day", "weekly": "week"}
MAX_CHANGES = 50  # lines of a run record repeated in a summary
MAX_WAIT = 600.0  # seconds; the longest --wait for another watchdog run


def period_key(when: datetime, period: str) -> str:
    """Name the UTC hour, day or ISO week that `when` falls in."""
    when = when.astimezone(timezone.utc)
    if period == "hourly":
        return f"{when.date().isoformat()}T{when.hour:02d}"
    if period == "daily":
        return when.date().isoformat()
    if period == "weekly":
        year, week = when.isocalendar()[:2]
        return f"{year}-W{week:02d}"
    raise ValueError(f"unknown period: {period}")


def _ago(then: datetime, now: datetime) -> str:
    """Age worked out when the message is written, so a late message is still right."""
    hours = int((now - then).total_seconds() // 3600)
    if hours < 1:
        return "a time in the future; check the clock" if then > now else "less than an hour ago"
    return f"{hours} hour{'' if hours == 1 else 's'} ago" if hours < 48 else f"{hours // 24} days ago"


def read_run_record(path: Path) -> tuple[dict | None, str]:
    """Return (record, "") or (None, reason).

    The record may have been written by an AI agent from web pages, so every
    field is treated as untrusted text: cleaned to one line and capped.
    """
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None, "No run record has been written yet."
    except (OSError, ValueError, RecursionError):
        return None, "A run record exists but could not be read."
    finished = state.from_iso(data.get("finished_at")) if isinstance(data, dict) else None
    if finished is None:
        return None, "The run record has no valid finished_at time."
    changes = data.get("changes")
    changes = changes if isinstance(changes, list) else []
    return {
        "finished_at": finished,
        "ok": data.get("status") == "ok",
        "error": notify.clean_text(data.get("error") or "no error text was recorded", 300),
        "changes": [notify.clean_text(entry) for entry in changes[:MAX_CHANGES]],
        "more": max(len(changes) - MAX_CHANGES, 0),
    }, ""


def compose_summary(record: dict, label: str, now: datetime) -> tuple[str, str]:
    finished = record["finished_at"]
    count = len(record["changes"]) + record["more"]
    lines = [f"The latest run of {label} finished {notify.format_when(finished)} ({_ago(finished, now)}).", ""]
    if record["ok"]:
        subject = f"{label}: run finished, {count} change{'' if count == 1 else 's'}"
        lines.append("Status: ok")
    else:
        subject = f"{label}: run FAILED"
        lines += ["Status: failed", f"Error: {record['error']}"]
    lines.append("")
    if count:
        lines.append("Changes:")
        lines += [f"- {entry}" for entry in record["changes"]]
        if record["more"]:
            lines.append(f"... and {record['more']} more")
    else:
        lines.append("No changes were recorded.")
    return subject, "\n".join(lines) + "\n"


def compose_missed(record: dict | None, problem: str, label: str, period: str, key: str,
                   now: datetime) -> tuple[str, str]:
    if record:
        finished = record["finished_at"]
        problem = f"The last finished run was {notify.format_when(finished)} ({_ago(finished, now)})."
    body = (f"No run of {label} has finished in the current UTC {PERIODS[period]} ({key}), "
            f"as of {notify.format_when(now)}.\n\n{problem}\n\n"
            f"This notice is sent once per {PERIODS[period]}.\n")
    return f"{label}: no run this {PERIODS[period]} ({key})", body


def check(args: argparse.Namespace, now: datetime) -> tuple[int, str]:
    state_dir = Path(args.state_dir)
    saved = state.load_state(state_dir / STATE_NAME, DEFAULTS, quarantine=not args.dry_run)
    record, problem = read_run_record(Path(args.run_record) if args.run_record else state_dir / RUN_RECORD_NAME)
    current = period_key(now, args.period)
    sent: list[str] = []
    unsent: list[str] = []

    def send_once(slot: str, key: str, subject: str, body: str, what: str) -> None:
        if saved[slot] == key:
            return  # already sent for this run or this period
        if notify.deliver(args, subject, body, now):
            saved[slot] = key
            state.write_json_atomic(state_dir / STATE_NAME, saved)  # at once: never resend this one
            sent.append(what)
        else:
            unsent.append(what)

    if record and args.summary:
        send_once("summary_sent_for", state.to_iso(record["finished_at"]),
                  *compose_summary(record, args.label, now), "run summary")
    if not record or period_key(record["finished_at"], args.period) != current:
        send_once("missed_notice_for", current,
                  *compose_missed(record, problem, args.label, args.period, current, now),
                  f"missed-run notice for {current}")
    if args.dry_run:
        would = f"would send {', '.join(unsent)}" if unsent else "nothing to send"
        return 0, f"dry run: {would}; nothing sent, nothing written"
    parts = [f"sent {', '.join(sent)}"] if sent else []
    if unsent:
        parts.append(f"NOT delivered: {', '.join(unsent)}; will retry on the next run")
    return (1 if unsent else 0), "; ".join(parts) or "nothing to do"


def _wait_seconds(text: str) -> float:
    """argparse type for --wait: seconds from 0 to MAX_WAIT."""
    value = float(text)  # a ValueError here becomes "invalid float value: ..."
    if not 0 <= value <= MAX_WAIT:  # also rejects nan
        raise argparse.ArgumentTypeError(f"must be from 0 to {MAX_WAIT:g} seconds, not {text!r}")
    return value


_wait_seconds.__name__ = "float"  # argparse names it in "invalid float value"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Send one notice per period when a scheduled run was missed, and any unsent run summary.")
    add = parser.add_argument
    add("--state-dir", default=str(HERE / "state"), metavar="DIR",
        help="state and lock directory, one per watched job (default: state/ next to this script)")
    add("--run-record", metavar="PATH", help="the job's run record (default: last_run.json in --state-dir)")
    add("--period", choices=sorted(PERIODS), default="daily",
        help="how often the job should finish, counted in UTC (default: %(default)s)")
    add("--label", default="scheduled job", help="name used in messages (default: %(default)s)")
    add("--no-summary", dest="summary", action="store_false",
        help="only watch for missed runs; use this when the job sends its own alerts")
    add("--wait", type=_wait_seconds, default=30.0, metavar="SECONDS",
        help="if another watchdog run holds the lock, wait this long for it before skipping "
             "(default: %(default)s, at most 600)")
    add("--now", type=state.utc_timestamp, metavar="TIME", help="UTC time to use as now (demos and tests)")
    add("-v", "--verbose", action="store_true", help="log progress, not only problems")
    notify.add_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    notify.setup_logging(args.verbose)
    return state.run_job(args, LOCK_NAME, lambda now: check(args, now), wait=args.wait)


if __name__ == "__main__":
    sys.exit(main())
