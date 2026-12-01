"""Scheduled monitor: fetch a page, parse its items, alert once on each new one.

Meant to be started by cron every few minutes. Each run:
  1. takes an exclusive lock, so two runs can never overlap;
  2. fetches and parses the source, within a size and a time limit;
  3. compares the item ids with the ids it has already alerted on;
  4. sends one message that lists the new items;
  5. marks them seen only if that message was delivered;
  6. writes a run record, which watchdog.py reads.
A failing source produces a throttled error notice, and a recovery notice only
if an error notice went out first.
"""
from __future__ import annotations

import argparse
import codecs
import hashlib
import http.client
import logging
import math
import os
import signal
import socket
import stat
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urldefrag, urljoin, urlsplit

import notify
import state

log = logging.getLogger("monitor")
HERE = Path(__file__).resolve().parent

# ---- PLUG IN YOUR TARGET HERE ---------------------------------------------
# The defaults watch a fixture file so that the demo runs offline. To watch a
# real page: set SOURCE to its http(s) URL (or pass --source), give it a LABEL,
# and adapt parse() below to that page's markup.
SOURCE = str(HERE / "examples" / "fixture.html")
LABEL = "Northwind Labs workshops"
# ---------------------------------------------------------------------------

USER_AGENT = "scheduled-monitor-template/1.0"  # says what it is; no browser disguise
MAX_BYTES = 500_000  # refuse anything larger; raise it if your page really is bigger
# The text encodings a page may name, as Python calls them (utf-8, ascii, iso-8859-1 or latin-1, windows-1252,
# utf-16). Any other name a server sends is ignored and the page is read as utf-8.
CHARSETS = ("utf-8", "ascii", "iso8859-1", "cp1252", "utf-16")
PARSE_SECONDS = 30.0  # stop a parse that runs longer than this (see _time_limit)
MAX_LISTED = 50  # items listed in one message
STATE_NAME, LOCK_NAME, RUN_RECORD_NAME = "state.json", "monitor.lock", "last_run.json"
DEFAULTS = {"seen": [], "failures": 0, "failing_since": None, "error_notice_at": None}


class SourceError(Exception):
    """The source could not be fetched, or did not parse into items."""


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    url: str = ""
    detail: str = ""


def _why(exc: BaseException) -> str:
    """A short reason for a failed fetch. It never quotes the source: some
    exception texts repeat the URL, and a real URL may carry a key."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    reason = getattr(exc, "reason", None)  # URLError wraps the real cause
    if isinstance(reason, str) and isinstance(exc, urllib.error.URLError):
        return reason
    if isinstance(reason, BaseException):
        exc = reason
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timed out"
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return type(exc).__name__


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another http(s) address.

    urllib's own handler also follows redirects to ftp://, which would let a
    listed page make the monitor open connections anywhere.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if urlsplit(newurl).scheme.lower() not in ("http", "https"):
            if fp is not None:
                fp.close()
            raise SourceError("fetch failed: redirect to a non-http(s) address refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_local(path: str) -> bytes:
    """Read a regular file. A FIFO or a device could block forever, and a plain
    open() has no timeout, so anything else is refused before it is read."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))  # a FIFO opens without waiting
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        os.close(fd)
        raise
    if not regular:
        os.close(fd)
        raise SourceError("fetch failed: not a regular file")
    with os.fdopen(fd, "rb") as handle:
        return handle.read(MAX_BYTES + 1)


def _charset(label: object) -> str:
    """The codec to read a page with: the charset it names if that is one of CHARSETS, else utf-8.

    The name comes from the server. Python has codecs under other names that
    are not for web pages: some raise even when told to replace bad bytes
    (idna), and some take time that grows with the square of the input
    (punycode). So only a short list is honored.
    """
    try:
        name = codecs.lookup(label).name if isinstance(label, str) else ""
    except (LookupError, ValueError):  # a name Python does not know, or cannot look up
        name = ""
    return name if name in CHARSETS else "utf-8"


def fetch(source: str, timeout: float = 20.0) -> str:
    """Return the text of an http(s) URL or of a local regular file; nothing else is opened.

    `timeout` applies to each network operation (DNS lookups are not covered).
    Redirects are followed only to http(s). The body is decoded with one of
    CHARSETS, utf-8 unless the server names another of them. Error messages
    never repeat the source, because they end up in emails and run records.
    """
    charset = "utf-8"
    try:
        scheme = urlsplit(source).scheme.lower()
        if scheme in ("http", "https"):
            request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
            opener = urllib.request.build_opener(_HttpOnlyRedirects)
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_BYTES + 1)
                charset = _charset(response.headers.get_content_charset())
        elif len(scheme) > 1:  # a one-letter "scheme" is a Windows drive letter
            raise SourceError(f"unsupported source type '{scheme}': use an http(s) URL or a file path")
        else:
            raw = _read_local(source)
        if len(raw) > MAX_BYTES:
            raise SourceError(f"fetch failed: the source is larger than {MAX_BYTES} bytes")
        return raw.decode(charset, errors="replace")  # inside the try: a decoding error is a failed fetch too
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise SourceError(f"fetch failed: {_why(exc)}") from None


class _ItemParser(HTMLParser):
    """Collects <li class="item" data-id="..."> entries. The first link gives the
    title and URL; an optional <span class="meta"> gives the detail line."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[dict] = []
        self._item: dict | None = None
        self._field: str | None = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "li":
            self._finish()  # tolerate a missing </li>
            if "item" in classes:
                self._item = {"id": attributes.get("data-id") or "", "href": "", "title": [], "detail": []}
        elif self._item is not None:
            if tag == "a" and not self._item["title"]:
                self._item["href"] = attributes.get("href") or ""
                self._field = "title"
            elif tag == "span" and "meta" in classes:
                self._field = "detail"

    def handle_endtag(self, tag: str) -> None:
        if tag in ("a", "span"):
            self._field = None
        elif tag in ("li", "ul", "ol"):
            self._finish()

    def handle_data(self, data: str) -> None:
        if self._item is not None and self._field:
            self._item[self._field].append(data)

    def _finish(self) -> None:
        if self._item is not None:
            self.found.append(self._item)
        self._item, self._field = None, None

    def close(self) -> None:
        super().close()
        self._finish()  # an item left open at the end of the page


@contextmanager
def _time_limit(seconds: float) -> Iterator[None]:
    """Raise SourceError if the block runs longer than `seconds`.

    The standard-library HTML parser is quadratic on some malformed markup on
    Pythons without the CVE-2025-6069 fix, so one hostile page could otherwise
    hold a run, and with it the lock, for many minutes. The limit uses SIGALRM, so it
    applies only in the main thread of a POSIX process; anywhere else the
    block runs without it. An alarm that lands once the block has finished is
    ignored, and the old handler is put back whatever happens during cleanup.
    """
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return
    running = True

    def expired(signum, frame):
        if running:  # otherwise the block finished just before the timer was stopped
            raise SourceError(f"parse stopped after {seconds:g} s; the page may be malformed")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        running = False
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            signal.signal(signal.SIGALRM, previous if previous is not None else signal.SIG_DFL)


def parse(text: str, base: str = "") -> list[Item]:
    """PLUG IN: turn the fetched text into Items.

    The id decides whether an item is "the same one" on the next run, so use an
    id the site provides where there is one. Without it the link is hashed, then
    the title. A missing, empty or "#" link counts as no link, and so does a
    link back to the listing page itself: otherwise every such item would share
    one fallback id, and the source address would be copied into messages.
    All page text is cleaned to single safe lines here.
    """
    parser = _ItemParser()
    parser.feed(text)
    parser.close()
    try:
        page = urldefrag(base).url if base else ""
    except ValueError:  # a malformed base: links are then kept or dropped on their own merits
        page = ""
    items: list[Item] = []
    used: set[str] = set()
    for raw in parser.found:
        title = notify.clean_text("".join(raw["title"]))
        href = "".join(raw["href"].split())
        try:
            url = urljoin(base, href) if href and not href.startswith("#") else ""
            url = url if urlsplit(url).scheme in ("http", "https") and url.isprintable() else ""
            url = "" if page and urldefrag(url).url == page else url
        except ValueError:
            url = ""
        if not (title or url):
            continue
        fallback = hashlib.sha256((url or title).encode("utf-8")).hexdigest()[:16]
        item_id = notify.clean_text(raw["id"], 120) or fallback
        if item_id not in used:
            used.add(item_id)
            items.append(Item(item_id, title or url, url, notify.clean_text("".join(raw["detail"]))))
    return items


def _count(number: int) -> str:
    return f"{number} new item" + ("" if number == 1 else "s")


def compose_alert(new: list[Item], label: str, now: datetime) -> tuple[str, str]:
    """Subject and plain-text body for one message that lists every new item."""
    subject = f"New on {label}: {new[0].title}" if len(new) == 1 else f"{_count(len(new))} on {label}"
    lines = [f"{_count(len(new))} on {label} (checked {notify.format_when(now)}):", ""]
    for item in new[:MAX_LISTED]:
        lines.append(f"- {item.title}" + (f" ({item.detail})" if item.detail else ""))
        if item.url:
            lines.append(f"  {item.url}")
    if len(new) > MAX_LISTED:
        lines.append(f"... and {len(new) - MAX_LISTED} more")
    return subject, "\n".join(lines) + "\n"


def on_failure(saved: dict, error: str, now: datetime, args: argparse.Namespace) -> str:
    """Count the failure and send an error notice if one is due."""
    saved["failures"] += 1
    saved["failing_since"] = saved["failing_since"] or state.to_iso(now)
    last = state.from_iso(saved["error_notice_at"])
    throttled = last is not None and now - last < timedelta(hours=args.error_every)
    if saved["failures"] >= args.error_after and not throttled:
        since = state.from_iso(saved["failing_since"]) or now
        body = (f"Checking {args.label} has failed {saved['failures']} times in a row, "
                f"since {notify.format_when(since)}.\n\nLatest error: {error}\n\n"
                f"If it keeps failing, the next notice comes in {args.error_every:g} hours. "
                "A recovery notice follows when it works again.\n")
        if notify.deliver(args, f"Monitor failing: {args.label}", body, now):
            saved["error_notice_at"] = state.to_iso(now)
    return f"check failed ({saved['failures']} in a row): {error}"


def on_success(saved: dict, items: list[Item], now: datetime, args: argparse.Namespace,
               record: dict) -> tuple[int, str]:
    """Send a recovery notice if one is owed, then alert on items not seen before."""
    if saved["error_notice_at"]:  # only an outage the user was told about gets a recovery notice
        since = state.from_iso(saved["failing_since"])
        body = (f"{args.label} could be checked again at {notify.format_when(now)}."
                + (f" It had been failing since {notify.format_when(since)}." if since else "") + "\n")
        if notify.deliver(args, f"Monitor recovered: {args.label}", body, now):
            saved["error_notice_at"] = None
    saved["failures"], saved["failing_since"] = 0, None
    current = [item.id for item in items]
    known = set(saved["seen"])
    new = [item for item in items if item.id not in known]
    if args.seed:
        saved["seen"] = state.remember(saved["seen"], current, args.cap, keep=current)
        return 0, f"seeded: {len(new)} items recorded as seen, no alert sent"
    if not new:
        return 0, "no new items"
    delivered = notify.deliver(args, *compose_alert(new, args.label, now), now)
    if args.dry_run:
        return 0, _count(len(new))
    if not delivered:  # leave the items unseen so that the next run tries again
        record.update(status="error", error=f"alert not delivered; {_count(len(new))} will be retried")
        return 1, f"{_count(len(new))}; alert NOT delivered, will retry on the next run"
    saved["seen"] = state.remember(saved["seen"], [item.id for item in new], args.cap, keep=current)
    record["changes"] = [f"new: {item.title}" for item in new]
    return 0, f"{_count(len(new))}; alert delivered"


def check(args: argparse.Namespace, now: datetime) -> tuple[int, str]:
    """One fetch-parse-diff-notify pass. Always leaves a run record (except in a dry run)."""
    state_dir = Path(args.state_dir)
    saved = state.load_state(state_dir / STATE_NAME, DEFAULTS, quarantine=not args.dry_run)
    record = {"finished_at": state.to_iso(now), "status": "ok", "error": None, "changes": []}
    try:
        text = fetch(args.source, args.timeout)
        with _time_limit(PARSE_SECONDS):
            items = parse(text, args.source if urlsplit(args.source).scheme in ("http", "https") else "")
        if not items and not args.allow_empty:
            raise SourceError("no items found; the page layout may have changed")
        code, message = on_success(saved, items, now, args, record)
    except Exception as exc:  # whatever went wrong, the run record must still be written
        if not isinstance(exc, SourceError):
            log.exception("unexpected error while checking %s", args.label)
        error = notify.clean_text(exc if isinstance(exc, SourceError) else f"{type(exc).__name__}: {exc}", 300)
        record.update(status="error", error=error, changes=[])
        code, message = 1, on_failure(saved, error, now, args)
    if args.dry_run:
        return code, f"dry run: {message}; nothing sent, nothing written"
    state.write_json_atomic(state_dir / STATE_NAME, saved)
    state.write_json_atomic(state_dir / RUN_RECORD_NAME, record)
    return code, message


def _positive(kind: type, maximum: float | None = None) -> Callable[[str], float]:
    """argparse type: a finite number above zero (and at most `maximum`), of the given kind."""
    def convert(text: str) -> float:
        value = kind(text)  # a ValueError here becomes "invalid int value: ..."
        if not (value > 0 and math.isfinite(value)):
            raise argparse.ArgumentTypeError(f"must be a number above 0, not {text!r}")
        if maximum is not None and value > maximum:
            raise argparse.ArgumentTypeError(f"must be at most {maximum:g}, not {text!r}")
        return value
    convert.__name__ = kind.__name__  # argparse names it in "invalid int value"
    return convert


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check a page and send one alert for each new item.")
    add = parser.add_argument
    add("--source", default=SOURCE, help="http(s) URL or file to check (default: examples/fixture.html)")
    add("--label", default=LABEL, help="name used in messages (default: %(default)s)")
    add("--state-dir", default=str(HERE / "state"), metavar="DIR",
        help="where state, lock and run record are kept (default: state/ next to this script)")
    add("--cap", type=_positive(int), default=500, metavar="N",
        help="how many seen ids to remember (default: %(default)s)")
    add("--timeout", type=_positive(float, 3600), default=20.0, metavar="SECONDS",
        help="network timeout for each read, at most 3600 (default: %(default)s)")
    add("--error-after", type=_positive(int), default=3, metavar="N",
        help="failed runs in a row before the first error notice (default: %(default)s)")
    add("--error-every", type=_positive(float, 8760), default=24.0, metavar="HOURS",
        help="minimum gap between error notices, at most 8760 (default: %(default)s)")
    add("--allow-empty", action="store_true", help="accept a page with no items instead of failing")
    add("--seed", action="store_true", help="record the page's items as seen without alerting (first run)")
    add("--now", type=state.utc_timestamp, metavar="TIME", help="UTC time to use as now (demos and tests)")
    add("-v", "--verbose", action="store_true", help="log progress, not only problems")
    notify.add_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.seed and args.dry_run:
        parser.error("--seed and --dry-run cannot be combined")
    notify.setup_logging(args.verbose)
    return state.run_job(args, LOCK_NAME, lambda now: check(args, now))


if __name__ == "__main__":
    sys.exit(main())
