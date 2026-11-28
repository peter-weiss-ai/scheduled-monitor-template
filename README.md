# Scheduled monitor template

A small, tested template for a scheduled "watch something and tell me when it changes" job: fetch, parse, diff against saved state, alert once, survive failures.

[![tests](https://github.com/peter-weiss-ai/scheduled-monitor-template/actions/workflows/tests.yml/badge.svg)](https://github.com/peter-weiss-ai/scheduled-monitor-template/actions/workflows/tests.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE) ![Python 3.9 to 3.13](https://img.shields.io/badge/python-3.9--3.13-blue.svg)

**Why it matters:** a scheduled job, and above all one run by an AI agent, can crash or never start, which looks just like a quiet day, or it can alert twice. This template guards against each: an alert is never lost to a failed send or repeated by an overlapping run, repeated failures produce a throttled error notice and then one recovery notice, and a separate watchdog reports runs that never happened.

**Measured:** the test suite catches all 31 bugs planted in the code on purpose, so the tests are themselves tested.

It is written against a fictional local page, so everything below runs offline. Standard library only.

## What it does

- Fetches a page (an http(s) URL or a local file), parses its items and sends one email listing the items it has not alerted on before.
- Keeps an item unseen until its alert has actually been delivered, so a failed send is retried on the next run instead of lost.
- Survives the usual ways a scheduled job goes wrong: overlapping runs (an exclusive lock), a crash mid-write (atomic state files), a corrupt state file (set aside, then a fresh start) and a failing source (throttled error notices, then one recovery notice).
- Treats the page as untrusted: titles, details and errors are flattened to one line before they reach a subject or body, error messages never repeat the source URL, redirects are followed only to http(s), a local source must be a regular file, a page over 500 KB is refused, a parse that runs past 30 seconds is stopped, and nothing is passed to a shell or AppleScript.
- Watches the job itself: `watchdog.py` sends one notice for each hour, day or week with no run, and emails any run summary that has not gone out yet. It works with `monitor.py` or with a scheduled AI-agent task that writes the same run record ([examples/agent-task.example.md](examples/agent-task.example.md)).
- `--dry-run` prints what would be sent and writes nothing; `--outbox DIR` writes `.eml` files instead of using SMTP.

## My part

Claude Code wrote most of the code under my direction and review. My part:

- **Silence has to mean something.** I specified that a scheduled job reports two things, what changed and whether it ran at all, so a missed run produces a message instead of silence. That is the watchdog.
- **Failures without noise.** I asked for a failing job to be told apart from a quiet one without a flood of mail: an error notice at most once per period, throttled separately from how often the job checks, and one recovery notice once it works again.
- **Caught: a duplicate alert.** It came from two scheduled runs overlapping, so the template takes an exclusive lock, and a second run can't take it (tested).
- **cron, not launchd.** I chose cron after a test showed launchd jobs were silently denied access to protected folders.

The repository contains only synthetic example data.

## Quick start

From the repository root, with Python 3.9 or later and nothing to install:

```sh
python3 -m unittest discover -s tests
```

```text
.......................................................................................
----------------------------------------------------------------------
Ran 87 tests in 4.080s

OK
```

Check the bundled fictional page without sending or writing anything. `--now` pins the clock so the output matches; leave it out in real use.

```sh
python3 monitor.py --dry-run --now 2031-03-01T09:00:00Z
```

```text
--- dry run: this message would be sent ---
Subject: 3 new items on Northwind Labs workshops

3 new items on Northwind Labs workshops (checked Sat 1 Mar 2031, 09:00 UTC):

- Sensor calibration clinic (Room 2, 9 Apr 2031)
  https://example.com/workshops/sensor-calibration
- Intro to PCB design (Online, 27 Mar 2031)
  https://example.com/workshops/intro-to-pcb-design
- Soldering basics (Room 1, 14 Mar 2031)
  https://example.com/workshops/soldering-basics
--- end of message ---
2031-03-01T09:00:00Z dry run: 3 new items; nothing sent, nothing written
```

Now run it for real, delivering to an outbox folder instead of a mail server. The second run finds nothing new; the third reads the "next day" version of the page, where one workshop was added and one removed:

```sh
python3 monitor.py --outbox state/outbox --now 2031-03-01T09:00:00Z
python3 monitor.py --outbox state/outbox --now 2031-03-01T09:15:00Z
python3 monitor.py --outbox state/outbox --now 2031-03-02T09:00:00Z --source examples/fixture-next.html
```

```text
2031-03-01T09:00:00Z 3 new items; alert delivered
2031-03-01T09:15:00Z no new items
2031-03-02T09:00:00Z 1 new item; alert delivered
```

The watchdog, two days later, notices that the monitor has not run today, and says so once:

```sh
python3 watchdog.py --no-summary --outbox state/outbox --now 2031-03-04T23:30:00Z
python3 watchdog.py --no-summary --outbox state/outbox --now 2031-03-04T23:45:00Z
```

```text
2031-03-04T23:30:00Z sent missed-run notice for 2031-03-04
2031-03-04T23:45:00Z nothing to do
```

The summary it would send for the example AI-agent run record:

```sh
python3 watchdog.py --run-record examples/last_run.example.json --state-dir state/tracker --period weekly --label "Meetup tracker" --dry-run --now 2031-03-08T07:00:00Z
```

```text
--- dry run: this message would be sent ---
Subject: Meetup tracker: run finished, 3 changes

The latest run of Meetup tracker finished Sat 8 Mar 2031, 03:07 UTC (3 hours ago).

Status: ok

Changes:
- added: Harbor Data Summit, online, 12 Jun 2031 (source: https://events.example.com/harbor-data-summit)
- updated: Northwind ML Day, talk proposals due 2 May 2031 -> 9 May 2031 (source: https://example.org/northwind-ml-day)
- not checked: https://example.org/conference-calendar (HTTP 403)
--- end of message ---
2031-03-08T07:00:00Z dry run: would send run summary; nothing sent, nothing written
```

To use it on a real page:

1. Put the mail settings outside the repo, readable only by you, and name them in the environment:

   ```sh
   mkdir -p ~/.config/scheduled-monitor
   cp config.example.json ~/.config/scheduled-monitor/config.json
   chmod 600 ~/.config/scheduled-monitor/config.json
   export MONITOR_CONFIG=~/.config/scheduled-monitor/config.json
   ```

2. Fill in your SMTP host, login and an app password. Use a dedicated alerts-only mail account, not your main one: the password sits in a plain JSON file and the job uses it unattended. Port 465 uses TLS from the start; for port 587 set `"starttls": true`. The `to` field takes exactly one address.
3. Set `SOURCE` and `LABEL` in the marked block at the top of `monitor.py` (or pass `--source` and `--label`), and adapt `parse()` to the page's markup. Pages over 500 KB are refused; raise `MAX_BYTES` if yours really is bigger.
4. Run it once with `--seed`, so the items already listed are recorded without an alert.
5. Add the entries from [examples/cron-entries.txt](examples/cron-entries.txt) with `crontab -e`. Their times are arbitrary examples in UTC. Point them at a fixed copy of the code that you have read (a tagged checkout or a copied folder), not at a clone you pull into: cron runs whatever is in that folder, unattended, with your mail login, so review the diff before you update the copy.

## How it works

```mermaid
flowchart LR
    cron1["cron: every 15 minutes"] --> monitor["monitor.py"]
    monitor -- "fetch and parse" --> page[("page")]
    monitor -- "diff against seen ids" --> st[("state.json")]
    monitor -- "new items, error or recovery notice" --> notify["notify.py"]
    monitor -- "every run" --> record[("last_run.json")]
    agent["scheduled AI-agent task"] -- "every run, even a failed one" --> record
    cron2["cron: after the job is due"] --> watchdog["watchdog.py"]
    record --> watchdog
    watchdog -- "unsent summary, or one missed-run notice" --> notify
    notify --> mail["SMTP, outbox or dry run"]
```

Each `monitor.py` run takes a lock, fetches and parses the source, compares item ids with the ids it has already alerted on, sends one message listing the new ones and marks them seen only if that message was delivered. It then writes its state and a run record (`finished_at`, `status`, `error`, `changes`) with atomic replaces. A failure increments a counter instead; after `--error-after` failures in a row it sends an error notice, at most one per `--error-every` hours, and the first success after a notice sends a recovery notice.

`watchdog.py` knows nothing about the job except its run record. It keeps its own small state file, so each run summary and each missed-period notice goes out once, however many times cron or the job itself starts it. It writes that file after each message, so a crash between two messages cannot resend the first.

## Design decisions

- **Mark items seen only after delivery.** An alert is never lost to a failed send; the next run tries again. The trade-off is at-least-once delivery: if the server accepts a message but the connection drops before it confirms, the alert can arrive twice.
- **Keep seen ids as an ordered, capped list, and never drop an id that is still on the page.** State stays bounded, and the oldest ids go first. A capped set would drop arbitrary ids and re-alert on old items. The trade-off: an item that leaves the page, falls past the cap and later returns is alerted again.
- **Use a kernel lock (`flock`), and skip rather than queue an overlapping run.** The kernel releases the lock however the process dies, so there is no stale lock file to clean up. `monitor.py` skips at once, because the next run is minutes away; `watchdog.py` first waits up to `--wait` seconds (default 30), so an AI agent's own call is not lost when it overlaps the cron copy. The trade-off is POSIX only, and `flock` is unreliable on some network file systems.
- **Bound the parse in time as well as in bytes.** The standard-library HTML parser is quadratic on some malformed markup on Pythons without the CVE-2025-6069 fix; there, 210 KB of repeated `<a ` takes minutes to parse, and the run would hold the lock all that time. So a page over 500 KB is refused, and a parse that runs past 30 seconds (`PARSE_SECONDS`) is stopped and counted as a failed run. The trade-off: the limit uses `SIGALRM`, so it holds only in the main thread of a POSIX process, and a genuinely larger page needs `MAX_BYTES` raised by hand.
- **Throttle error notices and send a recovery notice only after an error notice.** A single network blip sends nothing, and nobody gets a "back online" email about an outage they never heard of. The trade-off: an outage shorter than `--error-after` runs passes silently, though each failed run prints a status line to the cron log and is in the run record until the next run replaces it.
- **Wrap a non-deterministic job in a deterministic watchdog.** A scheduled AI agent can fail, stall or not start at all, so the part that reports on it must not be the agent. The agent's only duty is to write a run record, even on failure; the watchdog decides what to send. The trade-off is a second cron entry and a run-record contract the job must keep.
- **Schedule with cron, and keep the job out of macOS-protected folders.** macOS privacy controls can silently stop a scheduled job from reading `~/Documents`, `~/Desktop` or `~/Downloads`, with no prompt. Keep the code and its state elsewhere (for example under `~/.local/share`), or grant access on purpose, and test the scheduler you pick against that folder. The trade-off: cron does not catch up on runs missed while the machine sleeps, which is one more reason for the watchdog.

## How I know it works

- 87 `unittest` tests, standard library only and no network. They use a fake SMTP class, temp directories, and child processes for the lock, crash, FIFO and hostile-markup cases. What they cover:
  - State: a second process cannot take the lock, a crashed holder leaves no stale lock, and a waiting watchdog gets the lock once the holder finishes; state survives a process killed mid-write; a corrupt state file is set aside.
  - Alerts: each item is alerted exactly once and stays deduped past the cap, in insertion order; items without a link of their own keep distinct ids; a failed send leaves the item unseen and it is retried; error notices are throttled, and a recovery notice follows only an error notice; dry runs send and write nothing, even with a corrupt state file.
  - Mail: missing or incomplete config is skipped with a log line; exactly one address, with no trailing newline; STARTTLS comes before login; subjects and bodies cannot gain headers or lines from page titles or details.
  - Fetching and parsing: the honest user agent and the timeout are passed on; redirects are followed only to http(s); FIFOs, directories and pages over 500 KB are refused; error messages never repeat the source URL; a parse that runs too long is stopped and recorded as a failure, including on the hostile markup behind CVE-2025-6069, and the lock is released and the signal handler restored; a parse that finishes just as the alarm goes off still counts as a success.
  - Watchdog: one notice per period; an unsent summary goes out later; a crash between two messages does not resend the first; run-record times are read the same way on every Python version.
  - Hygiene: dates are formatted without platform-specific `strftime` flags, imports run nothing, and no module calls a shell or AppleScript; the example agent prompt quotes no injection text and asks for where such text was seen, never the text; the CI workflow has read-only permissions and does not keep its token.
- CI runs the suite on Ubuntu with Python 3.10 and 3.13. I also ran it on macOS with Python 3.9 and 3.13.
- The tests are checked against planted bugs. `python3 tests/mutation_check.py` first checks that the unchanged suite passes, then breaks one promised behavior at a time in a temp copy (for example, marking items seen before the send succeeds, or skipping STARTTLS) and confirms that the suite fails. Result: 31 of 31 planted bugs caught. It takes about three minutes.

```sh
python3 tests/mutation_check.py
```

```text
caught  items marked seen even when the send fails
caught  recovery notice without an error notice
caught  error notices not throttled
caught  seen ids kept as an unordered set
caught  ids still on the page dropped at the cap
caught  dry run writes state
caught  dry run quarantines a corrupt state file
caught  dry run sends mail
caught  no lock
caught  state written in place, not atomically
caught  missing config crashes instead of being skipped
caught  subject not sanitized
caught  item details not sanitized
caught  an address with a final newline accepted
caught  STARTTLS skipped before login
caught  platform-specific date format
caught  fetch errors repeat the source URL
caught  fetch timeout ignored
caught  browser user agent sent
caught  redirects to other schemes followed
caught  a FIFO or directory opened as a source
caught  pages up to 2 MB accepted again
caught  a parse that runs too long is not stopped
caught  an alarm just after the parse fails the run
caught  a failed cleanup leaves the alarm handler installed
caught  items without their own link share one id
caught  watchdog resends in the same period
caught  watchdog never records what it sent
caught  watchdog saves its state only at the end
caught  watchdog reports a missed run every time
caught  watchdog skips at once instead of waiting for the lock
31 of 31 planted bugs caught by the tests
```

## Limits

- It is a template. `parse()` reads only the fixture's markup (`<li class="item" data-id="...">`); a real page needs its own parser. There is no RSS or Atom parser, no JavaScript rendering and no login support. Pages that need a browser, cookies or a way around bot protection are out of scope by design.
- Email only, to one recipient, over SMTP with a password login. No OAuth.
- POSIX only (Linux, macOS), because the lock uses `fcntl`.
- Use a Python release that includes the fix for CVE-2025-6069. Without it (Apple's `/usr/bin/python3`, 3.9.6, for example), some malformed pages parse in quadratic time, and only the 30-second limit stops them.
- The fetch timeout applies to each network read, not to the whole request, so a server that trickles bytes can hold a run for a long time. DNS lookups are not covered by the timeout either. Later runs skip while the lock is held, and the watchdog reports the gap.
- Delivery is at least once, not exactly once (see design decisions).
- Run-record times must use the extended ISO 8601 form in the example (`2031-03-08T03:07:12Z`, or an offset such as `+02:00`); the basic form (`20310308T030712Z`) and bare dates are rejected the same way on every Python version, and count as no valid run.
- Watchdog periods are a UTC hour, day or ISO week. It cannot express a schedule like "twice a week", and it must be scheduled after the job is due, or it reports a run that simply has not happened yet.
- The agent prompt is an example. The watchdog makes sure you hear about every run and every missed week, as long as cron starts it and mail gets through; it cannot check that the agent's edits are correct.

## Where to look first

- [monitor.py](monitor.py): `on_success()` and `on_failure()` hold the alert-once, retry, throttling and recovery rules.
- [state.py](state.py): the lock, the atomic write, the capped seen list and corrupt-state recovery.
- [watchdog.py](watchdog.py): `check()` sends each summary once and one missed-run notice per period.
- [examples/agent-task.example.md](examples/agent-task.example.md): guardrails for an AI agent that edits a shared tracker, and its run-record contract.
- [notify.py](notify.py): config validation, the single recipient, subject cleaning and dry runs.
- [tests/test_monitor.py](tests/test_monitor.py): end-to-end runs against a fake SMTP server.

## License

MIT. See [LICENSE](LICENSE).
