"""Email delivery: one recipient, settings from a file that lives outside the repo.

send() returns True only when the message was handed over, so callers can keep
an item unseen until its alert has really gone out.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import smtplib
import ssl
import stat
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Any

log = logging.getLogger(__name__)

CONFIG_ENV = "MONITOR_CONFIG"  # the path of the real config file; never a file in the repo
REQUIRED_KEYS = ("host", "port", "user", "password", "from", "to")
SMTP_TIMEOUT = 30.0  # seconds; without one a stalled server would hang the job
OUTBOX_ADDRESS = "monitor@example.com"
_ADDRESS = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+")  # used with fullmatch: "$" would allow a final newline
_UNSAFE = ("Cc", "Cf", "Cs", "Zl", "Zp")  # control, invisible format, surrogate, line and paragraph breaks
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def format_when(when: datetime) -> str:
    """'Sat 1 Mar 2031, 09:00 UTC', built by hand because the strftime flags
    that drop a leading zero differ between platforms."""
    when = when.astimezone(timezone.utc)
    return (f"{_DAYS[when.weekday()]} {when.day} {_MONTHS[when.month - 1]} {when.year}, "
            f"{when.hour:02d}:{when.minute:02d} UTC")


def clean_text(text: object, limit: int = 200) -> str:
    """One safe line: control, invisible and line-break characters become spaces.

    Everything scraped from a page passes through here before it reaches a
    subject line or a message body, so page text cannot add headers or lines.
    """
    spaced = "".join(" " if unicodedata.category(ch) in _UNSAFE else ch for ch in str(text))
    line = " ".join(spaced.split())
    return line if len(line) <= limit else line[: max(limit - 3, 0)].rstrip() + "..."


def _config_problem(config: Any) -> str | None:
    """The first thing wrong with a parsed config, or None. Names keys, never values."""
    if not isinstance(config, dict):
        return "the file must hold a JSON object"
    missing = [key for key in REQUIRED_KEYS if not config.get(key)]
    if missing:
        return f"missing {', '.join(missing)}"
    if type(config["port"]) is not int or not 0 < config["port"] < 65536:
        return "'port' must be a number from 1 to 65535"
    for key in REQUIRED_KEYS:
        if key != "port" and not isinstance(config[key], str):
            return f"'{key}' must be text"
    for key in ("from", "to"):
        if not (config[key].isascii() and _ADDRESS.fullmatch(config[key])):
            return f"'{key}' must be exactly one address"
    if not isinstance(config.get("starttls", False), bool):
        return "'starttls' must be true or false"
    return None


def load_config(path: str | None = None) -> dict | None:
    """Read SMTP settings from `path` or $MONITOR_CONFIG; None (with a log line) if unusable.

    The file holds a mail password, so one that group or others can read is not
    used: the send is skipped until it is made private (chmod 600). Only key
    names are ever logged, never values.
    """
    path = path or os.environ.get(CONFIG_ENV)
    if not path:
        log.warning("no mail config: set %s or pass --config; notification skipped", CONFIG_ENV)
        return None
    path = os.path.expanduser(path)
    try:
        with open(path, encoding="utf-8") as handle:
            mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
            if os.name == "posix" and mode & 0o077:
                log.warning("mail config %s can be read by other users, so it was not used; "
                            "run chmod 600 on it; notification skipped", path)
                return None
            config = json.load(handle)
    except OSError as exc:
        log.warning("mail config %s could not be read (%s); notification skipped",
                    path, exc.strerror or type(exc).__name__)
        return None
    except (ValueError, RecursionError):
        log.warning("mail config %s is not valid JSON; notification skipped", path)
        return None
    problem = _config_problem(config)
    if problem:
        log.warning("mail config %s: %s; notification skipped", path, problem)
        return None
    return config


def build_message(sender: str, recipient: str, subject: str, body: str, now: datetime) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = clean_text(subject, 150)
    message["From"] = sender
    message["To"] = recipient
    message["Date"] = format_datetime(now)
    # An explicit domain keeps this machine's hostname out of the message.
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
    message.set_content(body)
    return message


def _write_outbox(message: EmailMessage, outbox: str, now: datetime) -> bool:
    """Save the message as a new .eml file, named by time; used by demos in place of SMTP."""
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    try:
        os.makedirs(outbox, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=outbox, prefix=stamp, suffix=".eml")  # a new name every time
        with os.fdopen(fd, "wb") as handle:
            handle.write(bytes(message))
    except OSError as exc:
        log.error("could not write to outbox %s (%s)", outbox, exc.strerror or type(exc).__name__)
        return False
    log.info("message written to %s", path)
    return True


def send(subject: str, body: str, *, config_path: str | None = None, dry_run: bool = False,
         outbox: str | None = None, now: datetime | None = None) -> bool:
    """Deliver one message; True only if it was handed to the server (or the outbox).

    A dry run prints the message and returns False: nothing was delivered.
    """
    now = now or datetime.now(timezone.utc)
    subject = clean_text(subject, 150)
    if dry_run:
        print(f"--- dry run: this message would be sent ---\nSubject: {subject}\n\n{body.rstrip()}\n"
              "--- end of message ---")
        return False
    if outbox:
        return _write_outbox(build_message(OUTBOX_ADDRESS, OUTBOX_ADDRESS, subject, body, now), outbox, now)
    config = load_config(config_path)
    if config is None:
        return False
    message = build_message(config["from"], config["to"], subject, body, now)
    context = ssl.create_default_context()
    starttls = config.get("starttls", False)
    # local_hostname stops smtplib from looking up and announcing this machine's name.
    options = {"local_hostname": "localhost", "timeout": SMTP_TIMEOUT}
    if not starttls:
        options["context"] = context
    smtp_class = smtplib.SMTP if starttls else smtplib.SMTP_SSL
    try:
        with smtp_class(config["host"], config["port"], **options) as server:
            if starttls:
                server.starttls(context=context)
            server.login(config["user"], config["password"])
            server.send_message(message, from_addr=config["from"], to_addrs=[config["to"]])
    except (OSError, smtplib.SMTPException, ValueError) as exc:  # ValueError: a password it cannot encode
        # The exception text can quote server replies, so only its type and code are logged.
        code = getattr(exc, "smtp_code", None)
        log.error("mail not sent (%s%s); it will be retried on a later run",
                  type(exc).__name__, f" {code}" if code else "")
        return False
    return True


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Delivery options shared by monitor.py and watchdog.py."""
    add = parser.add_argument
    add("--config", metavar="PATH", help=f"mail settings file (default: the path in ${CONFIG_ENV})")
    add("--outbox", metavar="DIR", help="write each message to DIR as an .eml file instead of sending it")
    add("--dry-run", action="store_true", help="print what would be sent; send nothing and write nothing")


def deliver(args: argparse.Namespace, subject: str, body: str, now: datetime) -> bool:
    return send(subject, body, config_path=args.config, dry_run=args.dry_run, outbox=args.outbox, now=now)


def setup_logging(verbose: bool) -> None:
    """Log to stderr with UTC timestamps; problems only unless `verbose`."""
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%dT%H:%M:%S")
