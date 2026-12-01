"""Tests for bracket ranges in arguments in .claude/hooks/block_destructive.py (#87).

On Python 3.9, `fnmatch` turns an invalid or reversed bracket range such as
`[z-a]` into a regex class that `re.compile` rejects, and the guard used to
crash and fail closed on legitimate commands. Each test name maps to an
acceptance criterion of #87. The suite runs under pytest in `make test`
(Python 3.12) and under `/usr/bin/python3 -m unittest discover` (Python 3.9),
so every case is proven on both versions. Stdlib unittest only.
"""

import os
import re
import unittest
from unittest import mock

from hooktest import load_hook, run_entrypoint, run_hook
from test_block_destructive import ALLOW, BLOCK, CHAINED, HOOK, WRAPPED

REVERSED_RANGES = ("[z-a]", "[R-0]", "[^-+]")

# Reproducer 1: a `gh issue create` whose heredoc body holds a reversed range.
GH_HEREDOC = (
    "gh issue create --title 'fix(hooks): x' --body \"$(cat <<'EOF'\n"
    "## Evidence\n"
    "fnmatch turns [^-+] or [R-0] or [z-a] into a bad regex class.\n"
    "EOF\n"
    ')"'
)
# Reproducer 2: a `grep -E` whose pattern holds a reversed range.
GREP_E = "grep -E 'a[^-+]b|x[z-a]y' .claude/hooks/block_destructive.py"


class BracketRangeTestCase(unittest.TestCase):
    module = None

    @classmethod
    def setUpClass(cls):
        cls.module = load_hook(HOOK)

    def exit_code(self, command):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        payload["cwd"] = os.getcwd()
        code, _, err = run_entrypoint(self.module, payload)
        return code, err

    def assertAllowed(self, command):
        code, err = self.exit_code(command)
        self.assertNotIn("the guard failed", err, f"guard crashed on {command!r}")
        self.assertEqual(code, ALLOW, f"expected {command!r} allowed; {err.strip()}")

    def assertBlockedByRule(self, command):
        code, err = self.exit_code(command)
        self.assertEqual(code, BLOCK, f"expected {command!r} to be blocked")
        self.assertIn("Blocked by", err)
        self.assertNotIn("the guard failed", err, "blocked by an error, not a rule")
        return err


class ReversedRangeNoCrashTest(BracketRangeTestCase):
    """AC1: invalid or reversed bracket ranges are "no glob match", not a crash."""

    def test_ac1_env_glob_matches_treats_reversed_range_as_no_match(self):
        for r in REVERSED_RANGES:
            for pattern in (r, "." + r, ".e" + r, "x" + r + "y", "." + r + "*"):
                with self.subTest(pattern=pattern):
                    self.assertEqual(self.module.env_glob_matches(pattern), [])

    def test_ac1_secret_path_reason_returns_none_for_reversed_range(self):
        for r in REVERSED_RANGES:
            for token in (r, "." + r, "x/" + r, "dir/." + r, "a" + r + "b"):
                with self.subTest(token=token):
                    self.assertIsNone(self.module.secret_path_reason(token))

    def test_ac1_reversed_range_arguments_allowed(self):
        for r in REVERSED_RANGES:
            for form in ("cat {r}", "echo x/{r}", "grep '{r}' f.txt", "cat .{r}"):
                cmd = form.format(r=r)
                with self.subTest(cmd=cmd):
                    self.assertAllowed(cmd)

    def test_ac1_reversed_range_allowed_in_wrappers_and_chains(self):
        for form in ["{cmd}"] + WRAPPED + CHAINED:
            cmd = form.format(cmd="echo x/[R-0]")
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)

    def test_ac1_reproducer_gh_issue_create_heredoc_body_allowed(self):
        self.assertAllowed(GH_HEREDOC)

    def test_ac1_reproducer_grep_extended_pattern_allowed(self):
        self.assertAllowed(GREP_E)
        self.assertAllowed("grep -E '[^-+]' f.txt")

    def test_ac1_reproducers_allowed_through_subprocess_contract(self):
        for cmd in (GH_HEREDOC, GREP_E):
            with self.subTest(cmd=cmd[:30]):
                payload = {"tool_input": {"command": cmd}, "cwd": os.getcwd()}
                proc = run_hook(HOOK, payload)
                self.assertNotIn("the guard failed", proc.stderr)
                self.assertEqual(proc.returncode, ALLOW, proc.stderr)


class NarrowCatchTest(BracketRangeTestCase):
    """AC1: `re.error` is caught only at the fnmatch call; fail-closed stays."""

    def test_ac1_re_error_outside_the_fnmatch_call_still_fails_closed(self):
        payload = {"tool_input": {"command": "cat README.md"}, "cwd": os.getcwd()}
        with mock.patch.object(
            self.module, "secret_path_reason", side_effect=re.error("injected")
        ):
            code, _, err = run_entrypoint(self.module, payload)
        self.assertEqual(code, BLOCK)
        self.assertIn("the guard failed", err)

    def test_ac1_other_errors_from_fnmatch_still_fail_closed(self):
        payload = {"tool_input": {"command": "cat README.md"}, "cwd": os.getcwd()}
        with mock.patch.object(
            self.module.fnmatch, "fnmatchcase", side_effect=ValueError("injected")
        ):
            code, _, err = run_entrypoint(self.module, payload)
        self.assertEqual(code, BLOCK)
        self.assertIn("the guard failed", err)


class EnvGlobsStillBlockedTest(BracketRangeTestCase):
    """AC2: real .env* globs, including bracket sets that match .env, still block."""

    GLOBS = (".e*", ".env.*", ".env*", ".[e]nv", ".[e]nv*", ".[a-z]nv", ".*", ".en?")

    def test_ac2_env_glob_matches_finds_env_samples(self):
        for pattern in (".e*", ".[e]nv", ".[a-z]nv", ".en?", ".*"):
            with self.subTest(pattern=pattern):
                self.assertIn(".env", self.module.env_glob_matches(pattern))

    def test_ac2_env_globs_blocked(self):
        for glob in self.GLOBS:
            for form in ("cat {g}", "grep KEY {g}", "cp {g} /tmp/x", "cat ./{g}"):
                cmd = form.format(g=glob)
                with self.subTest(cmd=cmd):
                    self.assertBlockedByRule(cmd)

    def test_ac2_env_glob_next_to_a_reversed_range_still_blocked(self):
        self.assertBlockedByRule("cat [z-a] .e*")
        self.assertBlockedByRule("grep -E '[^-+]' .[e]nv")
        self.assertBlockedByRule("cat .[e]nv x/[R-0]")


if __name__ == "__main__":
    unittest.main()
