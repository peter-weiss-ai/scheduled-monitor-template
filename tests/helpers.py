"""Shared test helpers: a fake SMTP server, a temp-dir test case and a CLI runner."""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import smtplib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # lets the tests run from any directory
    sys.path.insert(0, str(ROOT))

import notify  # noqa: E402

FIXTURE = ROOT / "examples" / "fixture.html"
FIXTURE_NEXT = ROOT / "examples" / "fixture-next.html"
T0 = "2031-03-01T09:00:00Z"


class SimulatedCrash(BaseException):
    """Stands in for the process being killed: no `except Exception` catches it."""


class FakeSMTP:
    """Stands in for smtplib.SMTP and smtplib.SMTP_SSL. Records each message
    instead of sending it, and the order of starttls and login calls. Set
    `fail` to make every login fail, `fail_after` to deliver that many messages
    and then drop the connection, or `crash_after` to deliver that many and
    then raise SimulatedCrash."""

    def __init__(self) -> None:
        self.sent: list = []
        self.recipients: list = []
        self.connections: list = []
        self.calls: list = []
        self.fail = False
        self.fail_after: int | None = None  # deliver this many messages, then fail
        self.crash_after: int | None = None  # deliver this many messages, then crash

    def __call__(self, host, port, **options):
        self.connections.append((host, port, options))
        return _Session(self)

    @property
    def subjects(self) -> list:
        return [message["Subject"] for message in self.sent]


class _Session:
    def __init__(self, server: FakeSMTP) -> None:
        self.server = server

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def starttls(self, context=None) -> None:
        self.server.calls.append("starttls")

    def login(self, user, password) -> None:
        self.server.calls.append("login")
        if self.server.fail:
            raise smtplib.SMTPAuthenticationError(535, b"authentication failed")

    def send_message(self, message, from_addr=None, to_addrs=None) -> None:
        limit = self.server.fail_after
        if limit is not None and len(self.server.sent) >= limit:
            raise smtplib.SMTPServerDisconnected("connection lost")
        crash = self.server.crash_after
        if crash is not None and len(self.server.sent) >= crash:
            raise SimulatedCrash("killed while sending")
        self.server.sent.append(message)
        self.server.recipients.append(list(to_addrs or []))


def write_config(path: Path, **changes) -> Path:
    config = {"host": "smtp.example.com", "port": 465, "user": "alerts@example.com",
              "password": "replace-with-an-app-password", "from": "alerts@example.com", "to": "avery.chen@example.com"}
    config.update(changes)
    for key in [key for key, value in config.items() if value is None]:
        del config[key]
    path.write_text(json.dumps(config), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def write_page(path: Path, ids, titles=None) -> Path:
    """A listing page in the fixture's markup, one <li> per id."""
    titles = titles or {}
    rows = "\n".join(f'<li class="item" data-id="{item_id}"><a href="https://example.com/{item_id}">'
                     f'{titles.get(item_id, "Item " + str(item_id))}</a></li>' for item_id in ids)
    path.write_text(f"<html><body><ul>\n{rows}\n</ul></body></html>\n", encoding="utf-8")
    return path


def tree(path: Path) -> dict:
    """Every file under `path` with its bytes, to prove that nothing changed."""
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


class TempCase(unittest.TestCase):
    """A temp dir, a valid mail config in $MONITOR_CONFIG and a fake SMTP server."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state_dir = self.tmp / "state"
        self.config = write_config(self.tmp / "mail.json")
        self.smtp = FakeSMTP()
        for patcher in (mock.patch.object(notify.smtplib, "SMTP", self.smtp),
                        mock.patch.object(notify.smtplib, "SMTP_SSL", self.smtp),
                        mock.patch.dict(os.environ, {notify.CONFIG_ENV: str(self.config)}),
                        mock.patch.object(notify, "setup_logging", lambda verbose: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        handler = logging.NullHandler()  # keeps expected warnings out of the test output
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)

    def cli(self, module, *argv) -> tuple:
        """Run module.main(argv); return (exit code, stdout)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = module.main([str(arg) for arg in argv])
        return code, out.getvalue()
