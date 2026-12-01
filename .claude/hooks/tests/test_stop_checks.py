"""Tests for the Stop/SubagentStop hook .claude/hooks/stop_checks.py (#13, #83).

The hook fails open on its own bugs (exit 1, a warning on stderr) and blocks when
`make -j lint test` really fails (exit 2). The real-failure tests run the hook
against a throwaway project whose Makefile passes or fails on purpose. The cache
tests (#83, ADR-0008) run it in a throwaway git repository whose Makefile logs
each run, and check when the hook reruns the checks and when it skips them.
Stdlib only, Python 3.9+.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hooktest import (
    MAKE_ENV,
    hook_env,
    load_hook,
    run_entrypoint,
    run_hook,
    write_executable,
)

HOOK = "stop_checks.py"
PASS, INTERNAL_ERROR, CHECKS_FAILED = 0, 1, 2


def makefile(lint_ok=True, test_ok=True):
    def recipe(name, ok):
        cmd = "@echo ok" if ok else f"@echo '{name} is broken'; exit 3"
        return f"{name}:\n\t{cmd}\n"

    return ".PHONY: lint test\n" + recipe("lint", lint_ok) + recipe("test", test_ok)


class StopChecksTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def payload(self, **extra):
        data = {"hook_event_name": "Stop", "cwd": str(self.project)}
        data.update(extra)
        return data

    def with_makefile(self, **kwargs):
        (self.project / "Makefile").write_text(makefile(**kwargs))


class InternalErrorFailsOpenTest(StopChecksTestCase):
    """AC: a crashing stop_checks.py exits 1, not 2, with a warning on stderr."""

    def assertFailsOpen(self, code, err):
        self.assertEqual(code, INTERNAL_ERROR, err)
        self.assertIn("stop_checks.py", err)
        self.assertIn("warning", err)

    def test_injected_internal_error_exits_1_with_warning(self):
        self.with_makefile(lint_ok=False)
        module = load_hook(HOOK)
        with mock.patch.object(
            module, "run_checks", side_effect=RuntimeError("injected")
        ):
            code, _, err = run_entrypoint(module, self.payload())
        self.assertFailsOpen(code, err)
        self.assertIn("RuntimeError: injected", err)

    def test_malformed_json_exits_1_with_warning(self):
        proc = run_hook(HOOK, "{not json")
        self.assertFailsOpen(proc.returncode, proc.stderr)

    def test_empty_stdin_exits_1_with_warning(self):
        proc = run_hook(HOOK, "")
        self.assertFailsOpen(proc.returncode, proc.stderr)

    def test_make_not_installed_exits_1_with_warning(self):
        self.with_makefile()
        empty_bin = self.project / "empty-bin"
        empty_bin.mkdir()
        proc = run_hook(HOOK, self.payload(), path=str(empty_bin))
        self.assertFailsOpen(proc.returncode, proc.stderr)


class RealFailureBlocksTest(StopChecksTestCase):
    """AC: `make -j lint test` runs in one call and fails if either target fails."""

    def test_make_lint_failure_exits_2(self):
        self.with_makefile(lint_ok=False)
        proc = run_hook(HOOK, self.payload())
        self.assertEqual(proc.returncode, CHECKS_FAILED, proc.stderr)
        self.assertIn("## make -j lint test (exit", proc.stderr)
        self.assertIn("lint is broken", proc.stderr)

    def test_make_test_failure_exits_2(self):
        self.with_makefile(test_ok=False)
        proc = run_hook(HOOK, self.payload())
        self.assertEqual(proc.returncode, CHECKS_FAILED, proc.stderr)
        self.assertIn("## make -j lint test (exit", proc.stderr)
        self.assertIn("test is broken", proc.stderr)
        self.assertNotIn("lint is broken", proc.stderr)

    def test_subagent_stop_failure_exits_2(self):
        self.with_makefile(lint_ok=False, test_ok=False)
        proc = run_hook(HOOK, self.payload(hook_event_name="SubagentStop"))
        self.assertEqual(proc.returncode, CHECKS_FAILED, proc.stderr)
        self.assertIn("## make -j lint test (exit", proc.stderr)
        self.assertIn("is broken", proc.stderr)

    def fake_make(self, body):
        """Put a fake `make` first on PATH; it logs its arguments to make.args."""
        fake_bin = self.project / "fake-bin"
        fake_bin.mkdir()
        log = self.project / "make.args"
        write_executable(fake_bin / "make", f'echo "$*" >> "{log}"\n{body}')
        return f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}", log

    def test_runs_make_j_lint_test_in_one_call(self):
        self.with_makefile()
        path, log = self.fake_make("exit 0")
        proc = run_hook(HOOK, self.payload(), path=path)
        self.assertEqual(proc.returncode, PASS, proc.stderr)
        self.assertEqual(log.read_text().splitlines(), ["-j lint test"])

    def test_make_381_fails_with_the_check_make_message(self):
        # What mk/lint.mk's check-make (#82) prints on make 3.81: the hook must
        # block and pass the message on, not hide it or fail open.
        message = "ERROR: GNU make 4.0 or later is required, found: 3.81"
        self.with_makefile()
        path, _ = self.fake_make(f'echo "{message}" >&2; exit 2')
        proc = run_hook(HOOK, self.payload(), path=path)
        self.assertEqual(proc.returncode, CHECKS_FAILED, proc.stderr)
        self.assertIn(message, proc.stderr)


class PassingCasesTest(StopChecksTestCase):
    def test_green_checks_exit_0(self):
        self.with_makefile()
        proc = run_hook(HOOK, self.payload())
        self.assertEqual(proc.returncode, PASS, proc.stderr)

    def test_second_block_lets_claude_stop_with_a_visible_warning(self):
        self.with_makefile(lint_ok=False)
        proc = run_hook(HOOK, self.payload(stop_hook_active=True))
        self.assertEqual(proc.returncode, PASS, proc.stderr)
        self.assertIn("STILL FAILING", json.loads(proc.stdout)["systemMessage"])

    def test_no_makefile_exits_0(self):
        proc = run_hook(HOOK, self.payload())
        self.assertEqual(proc.returncode, PASS, proc.stderr)


GIT_CFG = (
    "-c", "user.name=stop-checks-test",
    "-c", "user.email=stop-checks-test@example.invalid",
    "-c", "commit.gpgsign=false",
    "-c", "core.hooksPath=/dev/null",
)  # fmt: skip
BINARY = bytes(range(256))
SKIPPED = "skipping `make -j lint test`"


class CacheTestCase(unittest.TestCase):
    """A git repo (`repo`) whose `make lint` and `make test` log to runs.log.

    runs.log lives outside the repo, so the log itself never changes the key.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.repo = self.base / "repo"
        self.runs = self.base / "runs.log"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        self.write_makefile(self.repo)
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        (self.repo / "notes.txt").write_text("first\n")
        (self.repo / "blob.bin").write_bytes(BINARY)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", *GIT_CFG, *args],
            cwd=cwd,
            env=hook_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def write_makefile(self, where, lint_ok=True):
        fail = "" if lint_ok else "; exit 3"
        (where / "Makefile").write_text(
            ".PHONY: lint test\n"
            f"lint:\n\t@echo lint >> '{self.runs}'{fail}\n"
            f"test:\n\t@echo test >> '{self.runs}'\n"
        )

    def stop(self, where=None, env=None):
        """Run the hook in `where`. Return (exit code, stderr, did make run?)."""
        before = self.run_count()
        payload = {"hook_event_name": "Stop", "cwd": str(where or self.repo)}
        proc = run_hook(HOOK, payload, env=env)
        ran = self.run_count() > before
        self.assertEqual(ran, SKIPPED not in proc.stderr, proc.stderr)
        return proc.returncode, proc.stderr, ran

    def run_count(self):
        if not self.runs.exists():
            return 0
        return self.runs.read_text().splitlines().count("lint")

    def stamp(self, where=None):
        git_dir = self.git(where or self.repo, "rev-parse", "--absolute-git-dir")
        return Path(git_dir.strip()) / "stop-checks.stamp"

    def assertRuns(self, where=None, env=None, code=PASS):
        got, err, ran = self.stop(where, env)
        self.assertEqual(got, code, err)
        self.assertTrue(ran, f"expected a full run, the hook skipped: {err}")

    def assertSkips(self, where=None):
        got, err, ran = self.stop(where)
        self.assertEqual(got, PASS, err)
        self.assertFalse(ran, "expected a skip, the hook ran make")
        self.assertIn("unchanged since the last passing run", err)

    def passed_once(self):
        """A first passing run, which writes the stamp."""
        self.assertRuns()
        self.assertTrue(self.stamp().is_file())


class CacheSkipTest(CacheTestCase):
    """AC: a matching key skips make; any change to the tree runs the checks."""

    def test_unchanged_tree_skips_the_checks(self):
        self.passed_once()
        self.assertSkips()
        self.assertSkips()

    def test_stamp_lives_in_the_git_dir_not_the_working_tree(self):
        self.passed_once()
        self.assertEqual(self.stamp().parent, self.repo / ".git")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_tracked_edit_runs_the_checks(self):
        (self.repo / "notes.txt").write_text("second\n")
        self.passed_once()
        # Same `git status` line ( M notes.txt) as before: only the diff differs.
        (self.repo / "notes.txt").write_text("third\n")
        self.assertRuns()
        self.assertSkips()

    def test_staged_edit_runs_the_checks(self):
        (self.repo / "notes.txt").write_text("second\n")
        self.git(self.repo, "add", "notes.txt")
        self.passed_once()
        (self.repo / "notes.txt").write_text("third\n")
        self.git(self.repo, "add", "notes.txt")
        self.assertRuns()

    def test_staging_an_unstaged_edit_runs_the_checks(self):
        (self.repo / "notes.txt").write_text("second\n")
        self.passed_once()
        self.git(self.repo, "add", "notes.txt")
        self.assertRuns()

    def test_tracked_binary_edit_runs_the_checks(self):
        (self.repo / "blob.bin").write_bytes(BINARY[::-1])
        self.passed_once()
        # Same size and the same status line ( M blob.bin) as the stamped run:
        # only the binary diff's contents tell the two edits apart.
        (self.repo / "blob.bin").write_bytes(BINARY[1:] + BINARY[:1])
        self.assertRuns()

    def test_new_untracked_file_runs_the_checks(self):
        self.passed_once()
        (self.repo / "new.txt").write_text("new\n")
        self.assertRuns()
        self.assertSkips()

    def test_changed_untracked_contents_run_the_checks(self):
        (self.repo / "new.txt").write_text("one\n")
        self.passed_once()
        (self.repo / "new.txt").write_text("two\n")
        self.assertRuns()

    def test_untracked_file_in_a_new_dir_runs_the_checks(self):
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "a.py").write_text("x = 1\n")
        self.passed_once()
        # `git status` shows only `?? pkg/`; the contents must still count.
        (self.repo / "pkg" / "a.py").write_text("x = 2\n")
        self.assertRuns()

    def test_new_commit_runs_the_checks(self):
        self.passed_once()
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "empty")
        self.assertRuns()

    def test_ignored_file_change_only_does_not_run_the_checks(self):
        (self.repo / "ignored.txt").write_text("one\n")
        self.passed_once()
        (self.repo / "ignored.txt").write_text("two\n")
        self.assertSkips()

    def test_a_tampered_stamp_runs_the_checks(self):
        self.passed_once()
        self.stamp().write_text("0" * 64 + "\n")
        self.assertRuns()
        self.assertSkips()

    def test_no_git_repo_runs_the_checks_and_writes_no_stamp(self):
        plain = self.base / "plain"
        plain.mkdir()
        self.write_makefile(plain)
        self.assertRuns(plain)
        self.assertRuns(plain)
        self.assertFalse((plain / ".git").exists())

    def test_uncomputable_key_runs_the_checks(self):
        self.passed_once()
        module = load_hook(HOOK)
        payload = {"hook_event_name": "Stop", "cwd": str(self.repo)}
        failing = mock.patch.object(module, "tree_key", side_effect=OSError("gone"))
        with failing, mock.patch.object(module, "run_checks", return_value=None) as run:
            code, _, err = run_entrypoint(module, payload)
        self.assertEqual(code, PASS, err)
        run.assert_called_once()
        self.assertIn("cannot compute the result-cache key", err)
        self.assertFalse(self.stamp().exists())


class CacheFailureTest(CacheTestCase):
    """AC: a failed or timed-out run writes no stamp and removes an old one."""

    def test_failed_run_leaves_no_stamp(self):
        self.passed_once()
        self.write_makefile(self.repo, lint_ok=False)
        self.assertRuns(code=CHECKS_FAILED)
        self.assertFalse(self.stamp().exists())
        # The failure is not cached: the next stop runs (and fails) again.
        self.assertRuns(code=CHECKS_FAILED)
        self.assertFalse(self.stamp().exists())

    def test_failed_first_run_writes_no_stamp(self):
        self.write_makefile(self.repo, lint_ok=False)
        self.git(self.repo, "commit", "-q", "-am", "break lint")
        self.assertRuns(code=CHECKS_FAILED)
        self.assertFalse(self.stamp().exists())

    def test_timed_out_run_leaves_no_stamp(self):
        self.passed_once()
        (self.repo / "Makefile").write_text(
            ".PHONY: lint test\nlint test:\n\t@sleep 5\n"
        )
        module = load_hook(HOOK)
        payload = {"hook_event_name": "Stop", "cwd": str(self.repo)}
        with mock.patch.dict(os.environ), mock.patch.object(module, "MAKE_TIMEOUT", 1):
            for name in MAKE_ENV + ("STOP_CHECKS_NO_CACHE",):
                os.environ.pop(name, None)
            code, _, err = run_entrypoint(module, payload)
        self.assertEqual(code, CHECKS_FAILED, err)
        self.assertIn("timed out after 1s", err)
        self.assertFalse(self.stamp().exists())


class CacheStampErrorTest(CacheTestCase):
    """Stamp I/O errors and a tree that changes during the run (#83, PR #99 review)."""

    def run_in_process(self, module):
        payload = {"hook_event_name": "Stop", "cwd": str(self.repo)}
        with mock.patch.dict(os.environ):
            for name in MAKE_ENV + ("STOP_CHECKS_NO_CACHE",):
                os.environ.pop(name, None)
            code, _, err = run_entrypoint(module, payload)
        return code, err

    def test_stamp_that_cannot_be_removed_still_runs_the_checks(self):
        # A directory at the stamp path makes os.remove raise an OSError other
        # than FileNotFoundError. The hook must warn and still run make.
        self.stamp().mkdir()
        got, err, ran = self.stop()
        self.assertEqual(got, PASS, err)
        self.assertTrue(ran, err)
        self.assertIn("cannot remove the result-cache stamp", err)
        self.assertNotIn("did not run", err)
        # A real failure still blocks, even though the stamp cannot be removed.
        self.write_makefile(self.repo, lint_ok=False)
        self.assertRuns(code=CHECKS_FAILED)

    def test_stamp_that_cannot_be_written_lets_a_passing_stop_succeed(self):
        module = load_hook(HOOK)
        broken = mock.patch.object(
            module, "write_stamp", side_effect=OSError("disk full")
        )
        with broken:
            code, err = self.run_in_process(module)
        self.assertEqual(code, PASS, err)
        self.assertEqual(self.run_count(), 1)
        self.assertIn("the checks passed, but the stamp", err)
        self.assertIn("disk full", err)
        self.assertNotIn("did not run", err)
        self.assertFalse(self.stamp().exists())

    def test_tree_changed_during_the_run_writes_no_stamp(self):
        # `make lint` edits a tracked file, so the pre-run key is stale afterwards.
        (self.repo / "Makefile").write_text(
            ".PHONY: lint test\n"
            f"lint:\n\t@echo lint >> '{self.runs}'; echo changed >> notes.txt\n"
            f"test:\n\t@echo test >> '{self.runs}'\n"
        )
        self.git(self.repo, "commit", "-q", "-am", "lint edits the tree")
        got, err, ran = self.stop()
        self.assertEqual(got, PASS, err)
        self.assertTrue(ran, err)
        self.assertIn("the tree changed during the run; no stamp written", err)
        self.assertFalse(self.stamp().exists())
        # The next stop runs the full checks again instead of trusting a stale key.
        self.assertRuns()

    def test_unchanged_tree_after_the_run_writes_the_stamp(self):
        # The post-run key check must not stop a normal pass from being cached.
        self.passed_once()
        self.assertSkips()


class CacheNoCacheTest(CacheTestCase):
    """AC: STOP_CHECKS_NO_CACHE=1 forces a full run."""

    def test_no_cache_forces_a_full_run(self):
        self.passed_once()
        self.assertRuns(env={"STOP_CHECKS_NO_CACHE": "1"})
        self.assertRuns(env={"STOP_CHECKS_NO_CACHE": "1"})
        # A forced run that passes still leaves a valid stamp behind.
        self.assertSkips()

    def test_no_cache_0_keeps_the_cache(self):
        self.passed_once()
        got, err, ran = self.stop(env={"STOP_CHECKS_NO_CACHE": "0"})
        self.assertEqual(got, PASS, err)
        self.assertFalse(ran, err)


class CacheWorktreeTest(CacheTestCase):
    """AC: two worktrees keep separate stamps."""

    def test_two_worktrees_keep_separate_stamps(self):
        other = self.base / "other"
        self.git(self.repo, "worktree", "add", "-q", "-b", "other", str(other))
        self.passed_once()
        # Same commit, same clean tree, but no stamp of its own yet: it runs.
        self.assertRuns(other)
        self.assertNotEqual(self.stamp(), self.stamp(other))
        self.assertTrue(self.stamp(other).is_file())
        self.assertSkips()
        self.assertSkips(other)
        # A change in one worktree reruns only that worktree.
        (other / "notes.txt").write_text("other edit\n")
        self.assertRuns(other)
        self.assertSkips()
        # A failure in one worktree removes only that worktree's stamp.
        self.write_makefile(other, lint_ok=False)
        self.assertRuns(other, code=CHECKS_FAILED)
        self.assertFalse(self.stamp(other).exists())
        self.assertTrue(self.stamp().is_file())
        self.assertSkips()


if __name__ == "__main__":
    unittest.main()
