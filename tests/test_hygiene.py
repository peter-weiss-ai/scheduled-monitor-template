"""Repository-wide checks: no shell calls, portable dates, safe examples, quiet imports, least-privilege CI."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT

import monitor
import notify
import watchdog

MODULES = sorted(ROOT.glob("*.py"))


class SourceTests(unittest.TestCase):
    def test_the_template_modules_are_all_checked(self):
        self.assertEqual([path.name for path in MODULES], ["monitor.py", "notify.py", "state.py", "watchdog.py"])

    def test_no_shell_or_applescript_anywhere(self):
        banned_imports = {"subprocess", "pty", "pipes", "commands"}
        banned_calls = {"system", "popen", "spawnl", "spawnlp", "spawnv", "spawnvp", "execl", "execv",
                        "execvp", "startfile"}
        for path in MODULES:
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("osascript", source.lower(), path.name)
            self.assertNotIn("shell=", source, path.name)
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    names = {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names = {(node.module or "").split(".")[0]}
                else:
                    names = set()
                self.assertFalse(names & banned_imports, f"{path.name}: imports {names & banned_imports}")
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
                    self.assertNotIn(node.attr, banned_calls, f"{path.name}: os.{node.attr}")

    def test_no_platform_specific_strftime_flags(self):
        for path in MODULES:
            source = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"%[-#_^]", source), path.name)

    def test_importing_the_modules_runs_nothing(self):
        with tempfile.TemporaryDirectory() as scratch:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import monitor, notify, state, watchdog",
                 str(ROOT)], cwd=scratch, capture_output=True, text=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_both_commands_have_help(self):
        for module in (monitor, watchdog):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                module.main(["--help"])
            self.assertEqual(caught.exception.code, 0)
            self.assertIn("--dry-run", out.getvalue())


class ExampleFileTests(unittest.TestCase):
    def test_config_example_holds_placeholders_only(self):
        config = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        self.assertTrue(set(notify.REQUIRED_KEYS) <= set(config))
        self.assertTrue(config["password"].startswith("replace-with-"))
        for key in ("host", "user", "from", "to"):
            self.assertTrue(config[key].endswith("example.com"), key)

    def test_gitignore_keeps_config_state_and_locks_out(self):
        lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        for pattern in ("config.json", "state/", "outbox/", "*.lock", "*.corrupt", "*.tmp"):
            self.assertIn(pattern, lines)

    def test_example_run_record_matches_the_watchdog_contract(self):
        record, problem = watchdog.read_run_record(ROOT / "examples" / "last_run.example.json")
        self.assertEqual(problem, "")
        self.assertTrue(record["ok"])
        self.assertEqual(len(record["changes"]), 3)

    def test_cron_entries_use_placeholders_and_a_fixed_copy(self):
        text = (ROOT / "examples" / "cron-entries.txt").read_text(encoding="utf-8")
        for line in text.splitlines():
            if line and not line.startswith("#") and "/" in line:
                self.assertIn("/path/to/", line)
        self.assertIn("a fixed copy of the code", text)  # cron runs whatever is there, unattended

    def test_agent_prompt_quotes_no_injection_text_and_asks_for_places_only(self):
        # A quoted override phrase in the prompt trips scanners of scheduled-task prompts, and an
        # agent that copies instruction-like text into the run record passes it on to the email.
        text = (ROOT / "examples" / "agent-task.example.md").read_text(encoding="utf-8")
        prompt = text.split("~~~text\n", 1)[1].split("\n~~~", 1)[0]
        self.assertIsNone(re.search(r"ignore\s+(?:your|all|any|previous|prior|the|these)\b", prompt, re.I))
        rule5 = re.search(r"^5\. \*\*Page text.*?(?=^6\. )", prompt, re.M | re.S).group(0)
        self.assertNotIn('"', rule5)
        contract = re.search(r"^- `changes`:.*?(?=^\S|\Z)", prompt, re.M | re.S).group(0)
        for passage in (rule5, contract):
            self.assertIn("without copying the text itself", " ".join(passage.split()))

    def test_ci_workflows_have_least_privilege(self):
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
        self.assertTrue(workflows)
        for path in workflows:
            text = path.read_text(encoding="utf-8")
            lines = text.splitlines()
            self.assertIn("permissions:", lines, path.name)  # top level, so it covers every job
            self.assertEqual(lines[lines.index("permissions:") + 1], "  contents: read", path.name)
            self.assertNotIn(": write", text, path.name)
            for number, line in enumerate(lines):
                if "actions/checkout@" in line:
                    self.assertEqual(lines[number + 1:number + 3],
                                     ["        with:", "          persist-credentials: false"], path.name)


if __name__ == "__main__":
    unittest.main()
