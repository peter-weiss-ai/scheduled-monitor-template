"""State for a scheduled job: an exclusive lock, atomic JSON files and a capped seen list."""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

try:  # POSIX only; exclusive_lock() gives a clear error where it is missing.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)


class LockHeld(RuntimeError):
    """Another process holds the lock."""


LOCK_RETRY = 0.25  # seconds between attempts while waiting for a lock


@contextmanager
def exclusive_lock(path: Path | str, wait: float = 0.0) -> Iterator[None]:
    """Hold an exclusive lock on `path` for the length of the block.

    If another process holds it, try again for up to `wait` seconds, then
    raise LockHeld. The kernel drops the lock when the process exits, however
    it exits, so a crashed run can never leave a stale lock behind. The lock
    file itself is left in place: deleting it would let two runs lock two
    different files.
    """
    if fcntl is None:
        raise OSError(errno.ENOSYS, "file locking needs the fcntl module (Linux, macOS, BSD)")
    deadline = time.monotonic() + max(wait, 0.0)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    raise
                left = deadline - time.monotonic()
                if left <= 0:
                    raise LockHeld(str(path)) from None
                time.sleep(min(LOCK_RETRY, left))
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def run_job(args: Any, lock_name: str, job: Callable[[datetime], tuple], wait: float = 0.0) -> int:
    """Run job(now) under the lock in args.state_dir, print one status line and
    return the exit code: the shared main loop of monitor.py and watchdog.py.

    If another run holds the lock, wait up to `wait` seconds for it, then skip
    this run (it is never queued). A dry run takes no lock and creates
    nothing, so it can never block or be blocked by a real run. The clock is
    read once the lock is held, so a run that waited works with the time it
    really ran. `args.now` pins the clock for demos and tests.
    """
    state_dir = Path(args.state_dir)
    now = args.now
    try:
        if args.dry_run:
            now = now or utc_now()
            code, message = job(now)
        else:
            state_dir.mkdir(parents=True, exist_ok=True)
            with exclusive_lock(state_dir / lock_name, wait):
                now = now or utc_now()
                code, message = job(now)
    except LockHeld:
        code, message = 0, "skipped: another run holds the lock"
    except OSError as exc:
        code, message = 2, f"cannot use state directory {state_dir}: {exc.strerror or exc}"
    print(f"{to_iso(now or utc_now())} {message}")
    return code


def write_json_atomic(path: Path | str, data: Any) -> None:
    """Write JSON so that a reader sees the old file or the new one, never half of one."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _valid(data: Any, defaults: dict) -> bool:
    """True when `data` is an object whose known keys have the type of their default.

    A default of None stands for "a timestamp string, or None".
    """
    if not isinstance(data, dict):
        return False
    for key, default in defaults.items():
        if key not in data:
            continue
        value = data[key]
        if default is None:
            if value is not None and not isinstance(value, str):
                return False
        elif type(value) is not type(default):
            return False
        elif isinstance(default, list) and not all(isinstance(entry, str) for entry in value):
            return False
    return True


def load_state(path: Path | str, defaults: dict, quarantine: bool = True) -> dict:
    """Read a state file, falling back to `defaults` when it is missing or corrupt.

    A corrupt file is moved to `<name>.corrupt` (kept for inspection) unless
    `quarantine` is False, which dry runs use so that they write nothing.
    Starting again from defaults can repeat an alert; it cannot lose one.
    """
    path = Path(path)
    fresh = json.loads(json.dumps(defaults))  # a deep copy the caller may change
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return fresh
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # bad JSON, bad UTF-8 or absurd nesting
        data = None
    if not _valid(data, defaults):
        log.warning("state file %s is corrupt; starting from an empty state", path)
        if quarantine:
            os.replace(path, path.with_name(path.name + ".corrupt"))
        return fresh
    fresh.update(data)
    return fresh


def remember(seen: Iterable[str], new_ids: Iterable[str], cap: int, keep: Iterable[str] = ()) -> list[str]:
    """Return `seen` plus `new_ids`, in insertion order, trimmed to `cap` entries.

    The oldest ids are dropped first. Ids in `keep` (the ids on the page right
    now) are never dropped, even if that leaves the list longer than `cap`:
    forgetting an id that is still listed would alert on it again every run.
    """
    out = list(dict.fromkeys(seen))
    known = set(out)
    for item_id in new_ids:
        if item_id not in known:
            known.add(item_id)
            out.append(item_id)
    excess = len(out) - cap
    if excess <= 0:
        return out
    protected = set(keep)
    trimmed = []
    for item_id in out:
        if excess > 0 and item_id not in protected:
            excess -= 1
        else:
            trimmed.append(item_id)
    return trimmed


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def to_iso(when: datetime) -> str:
    """UTC timestamp such as 2031-03-01T09:00:00Z (a naive value is taken as UTC)."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + "Z"


_TIMESTAMP = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?"
    r"(?:([Zz])|([+-])(\d{2}):(\d{2}))?", re.ASCII)


def from_iso(text: Any) -> datetime | None:
    """Parse a UTC timestamp such as to_iso() writes; None for anything else.

    Accepted on every Python version alike: YYYY-MM-DDTHH:MM[:SS[.fraction]]
    followed by Z, an offset such as +02:00, or nothing (taken as UTC). The
    parsing is done here, not by datetime.fromisoformat, because what that
    accepts changed in Python 3.11; a run record written by an agent must mean
    the same thing to every interpreter.
    """
    if not isinstance(text, str):
        return None
    match = _TIMESTAMP.fullmatch(text.strip())
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, _zulu, sign, off_h, off_m = match.groups()
    try:
        offset = timedelta(0)
        if sign:
            offset = timedelta(hours=int(off_h), minutes=int(off_m)) * (-1 if sign == "-" else 1)
        when = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0),
                        int((fraction or "").ljust(6, "0")[:6]), tzinfo=timezone(offset))
        return when.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def utc_timestamp(text: str) -> datetime:
    """argparse type for --now; argparse turns the ValueError into a usage error."""
    when = from_iso(text)
    if when is None:
        raise ValueError(text)
    return when
