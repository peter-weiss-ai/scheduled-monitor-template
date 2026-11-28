"""Plant one known bug at a time in a temp copy of the repo and check that the tests fail.

Each mutation undoes one behavior the template promises. The unchanged suite
must pass first; otherwise the results would mean nothing and the script
exits 2. A mutation that the suite does not catch is reported as MISSED, and
one that breaks the import of a test module (so no assertion ever ran) as
BROKEN; either makes the script exit 1.

    python3 tests/mutation_check.py
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITE = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]

# (what the bug breaks, [(file, exact original text, replacement), ...])
MUTATIONS = [
    ("items marked seen even when the send fails", [
        ("monitor.py", "    if not delivered:  # leave the items unseen", "    if False:  # leave the items unseen")]),
    ("recovery notice without an error notice", [
        ("monitor.py", '    if saved["error_notice_at"]:', "    if True:")]),
    ("error notices not throttled", [
        ("monitor.py", "    throttled = last is not None and now - last < timedelta(hours=args.error_every)",
         "    throttled = False")]),
    ("seen ids kept as an unordered set", [
        ("state.py", "    out = list(dict.fromkeys(seen))", "    out = sorted(set(seen), reverse=True)")]),
    ("ids still on the page dropped at the cap", [
        ("state.py", "        if excess > 0 and item_id not in protected:", "        if excess > 0:")]),
    ("dry run writes state", [
        ("monitor.py", '    if args.dry_run:\n        return code, f"dry run', '    if False:\n        return code, f"dry run')]),
    ("dry run quarantines a corrupt state file", [
        ("monitor.py", "quarantine=not args.dry_run)", "quarantine=True)")]),
    ("dry run sends mail", [
        ("notify.py", "    if dry_run:\n        print(", "    if False:\n        print(")]),
    ("no lock", [
        ("state.py", "                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)", "                pass")]),
    ("state written in place, not atomically", [
        ("state.py", '    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")',
         "    fd, tmp = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), str(path)")]),
    ("missing config crashes instead of being skipped", [
        ("notify.py", '        log.warning("no mail config: set %s or pass --config; notification skipped", CONFIG_ENV)',
         '        raise SystemExit("no mail config")')]),
    ("subject not sanitized", [  # it is cleaned in two places; both copies go
        ("notify.py", "    subject = clean_text(subject, 150)\n", ""),
        ("notify.py", '    message["Subject"] = clean_text(subject, 150)', '    message["Subject"] = subject')]),
    ("item details not sanitized", [
        ("monitor.py", 'notify.clean_text("".join(raw["detail"]))', '"".join(raw["detail"])')]),
    ("an address with a final newline accepted", [
        ("notify.py", "_ADDRESS.fullmatch(config[key])", 're.match(_ADDRESS.pattern + "$", config[key])')]),
    ("STARTTLS skipped before login", [
        ("notify.py", "            if starttls:\n                server.starttls(context=context)\n", "")]),
    ("platform-specific date format", [
        ("notify.py", "    when = when.astimezone(timezone.utc)\n    return (",
         '    when = when.astimezone(timezone.utc)\n    return when.strftime("%a %-d %b %Y, %H:%M UTC")\n    return (')]),
    ("fetch errors repeat the source URL", [
        ("monitor.py", '        raise SourceError(f"fetch failed: {_why(exc)}") from None',
         '        raise SourceError(f"fetch failed: {exc}") from None')]),
    ("fetch timeout ignored", [
        ("monitor.py", "opener.open(request, timeout=timeout)", "opener.open(request)")]),
    ("browser user agent sent", [
        ("monitor.py", 'headers={"User-Agent": USER_AGENT}', 'headers={"User-Agent": "Mozilla/5.0"}')]),
    ("redirects to other schemes followed", [
        ("monitor.py", '        if urlsplit(newurl).scheme.lower() not in ("http", "https"):', "        if False:")]),
    ("a FIFO or directory opened as a source", [
        ("monitor.py", "    if not regular:\n", "    if False:\n")]),
    ("pages up to 2 MB accepted again", [
        ("monitor.py", "MAX_BYTES = 500_000", "MAX_BYTES = 2_000_000")]),
    ("a parse that runs too long is not stopped", [
        ("monitor.py", "    signal.setitimer(signal.ITIMER_REAL, seconds)\n", "")]),
    ("an alarm just after the parse fails the run", [
        ("monitor.py", "        running = False\n", "")]),
    ("a failed cleanup leaves the alarm handler installed", [
        ("monitor.py", "        try:\n            signal.setitimer(signal.ITIMER_REAL, 0)\n        finally:\n",
         "        signal.setitimer(signal.ITIMER_REAL, 0)\n        if True:\n")]),
    ("items without their own link share one id", [
        ("monitor.py", '            url = urljoin(base, href) if href and not href.startswith("#") else ""\n',
         "            url = urljoin(base, href)\n"),
        ("monitor.py", '            url = "" if page and urldefrag(url).url == page else url\n', "")]),
    ("watchdog resends in the same period", [
        ("watchdog.py", "        if saved[slot] == key:", "        if False:")]),
    ("watchdog never records what it sent", [
        ("watchdog.py", "            state.write_json_atomic(state_dir / STATE_NAME, saved)  # at once",
         "            pass  # at once")]),
    ("watchdog saves its state only at the end", [
        ("watchdog.py", "            state.write_json_atomic(state_dir / STATE_NAME, saved)  # at once: never resend this one\n",
         ""),
        ("watchdog.py", "    if args.dry_run:\n        would =",
         "    if not args.dry_run:\n        state.write_json_atomic(state_dir / STATE_NAME, saved)\n"
         "    if args.dry_run:\n        would =")]),
    ("watchdog reports a missed run every time", [
        ("watchdog.py", '    if not record or period_key(record["finished_at"], args.period) != current:', "    if True:")]),
    ("watchdog skips at once instead of waiting for the lock", [
        ("state.py", "with exclusive_lock(state_dir / lock_name, wait):", "with exclusive_lock(state_dir / lock_name):")]),
]


def fresh_copy(scratch: str) -> Path:
    copy = Path(scratch) / "repo"
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "state", "__pycache__"))
    return copy


def apply(copy: Path, name: str, edits: list) -> None:
    for filename, before, after in edits:
        path = copy / filename
        text = path.read_text(encoding="utf-8")
        if text.count(before) != 1:
            raise SystemExit(f"mutation '{name}': its original text is no longer in {filename}; update MUTATIONS")
        path.write_text(text.replace(before, after), encoding="utf-8")


def run_suite(copy: Path, timeout: float) -> tuple:
    """(exit code, output) of the suite in `copy`; a run that hangs counts as a failure."""
    try:
        result = subprocess.run(SUITE, cwd=copy, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    return result.returncode, result.stdout + result.stderr


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that the test suite catches each planted bug.")
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds allowed per test run")
    args = parser.parse_args(argv)
    missed = 0
    with tempfile.TemporaryDirectory() as scratch:
        code, output = run_suite(fresh_copy(scratch), args.timeout)
        if code != 0:
            print(output, file=sys.stderr)
            print("baseline suite fails; mutation results would be meaningless", file=sys.stderr)
            return 2
        for name, edits in MUTATIONS:
            copy = fresh_copy(scratch)
            apply(copy, name, edits)
            code, output = run_suite(copy, args.timeout)
            if "unittest.loader._FailedTest" in output:
                verdict = "BROKEN"  # a test module failed to import, so no assertion caught it
            else:
                verdict = "caught" if code != 0 else "MISSED"
            missed += verdict != "caught"
            print(f"{verdict}  {name}")
    print(f"{len(MUTATIONS) - missed} of {len(MUTATIONS)} planted bugs caught by the tests")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
