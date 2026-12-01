"""Tests for the bare `git push` effective-directory check (issue #88).

The guard blocks a bare `git push` while on main. It must look at the directory
the push runs in: the hook input's cwd, moved by a preceding cd or pushd in the
same line and by every `git -C <path>`. Directories it cannot resolve block.

Each test uses temporary git repositories, never the real checkouts: `main`, a
repository on branch main, and `wt`, a worktree of it on a feature branch, both
under one parent directory. Stdlib unittest only, Python 3.9+.
"""

import os
import subprocess
import tempfile
import unittest

from hooktest import load_hook, run_hook

HOOK = "block_destructive.py"
ALLOW, BLOCK = 0, 2


def git(*args, cwd):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        timeout=30,
    )


class RepoTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.parent = os.path.realpath(cls._tmp.name)
        cls.main = os.path.join(cls.parent, "main")
        cls.wt = os.path.join(cls.parent, "wt")
        os.mkdir(cls.main)
        git("init", "-q", cwd=cls.main)
        git("checkout", "-q", "-b", "main", cwd=cls.main)
        git("commit", "-q", "--allow-empty", "-m", "init", cwd=cls.main)
        git("worktree", "add", "-q", "-b", "feat/88-x", cls.wt, cwd=cls.main)
        os.mkdir(os.path.join(cls.main, "sub"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def assertExit(self, command, cwd, expected):
        proc = run_hook(
            HOOK,
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd},
        )
        self.assertEqual(
            proc.returncode,
            expected,
            f"command {command!r} in {cwd}: expected exit {expected}, got "
            f"{proc.returncode}; stderr: {proc.stderr.strip()}",
        )
        return proc

    def assertAllowedIn(self, cwd, command):
        return self.assertExit(command, cwd, ALLOW)

    def assertBlockedIn(self, cwd, command):
        return self.assertExit(command, cwd, BLOCK)


BRANCH_CHANGERS = (
    "switch --ignore-other-worktrees main",
    "checkout --ignore-other-worktrees main",
    "symbolic-ref HEAD refs/heads/main",
)


class BranchChangeTest(RepoTestCase):
    """Review r3 of PR #102: the guard reads a worktree's branch when the hook
    runs. A command earlier in the line, or running at the same time, may change
    that branch before the push runs, so then a bare push is blocked."""

    def test_branch_change_then_push_via_cd_is_blocked(self):
        for change in BRANCH_CHANGERS:
            cmd = f"cd {self.wt} && git {change} && git push"
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd)

    def test_branch_change_then_push_via_git_C_is_blocked(self):
        for change in BRANCH_CHANGERS:
            cmd = f"git -C {self.wt} {change} && git -C {self.wt} push"
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd)

    def test_branch_change_then_push_via_env_C_is_blocked(self):
        for change in BRANCH_CHANGERS:
            cmd = f"env -C {self.wt} git {change} && env -C {self.wt} git push"
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd)

    def test_branch_change_in_the_session_cwd_is_blocked(self):
        for change in BRANCH_CHANGERS + (
            "branch -M main",
            "stash branch main",
            "rebase origin/x main",
            "worktree add ../y main",
            "update-ref HEAD HEAD",
            "reset --hard main",
            "config push.default matching",
            "pull",
            "some-unknown-subcommand",
        ):
            for sep in (" && ", "; ", "\n"):
                cmd = f"git {change}{sep}git push"
                with self.subTest(cmd=cmd):
                    self.assertBlockedIn(self.wt, cmd)

    def test_branch_change_in_a_nested_script_is_blocked(self):
        for cmd in (
            "sh -c 'git switch --ignore-other-worktrees main' && git push",
            "eval 'git switch --ignore-other-worktrees main' && git push",
            "echo $(git switch --ignore-other-worktrees main) && git push",
            "gh pr checkout 1 && git push",
            "echo 'ref: refs/heads/main' > .git; git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.wt, cmd)

    def test_concurrent_branch_change_is_blocked(self):
        change = "git switch --ignore-other-worktrees main"
        for cmd in (
            f"git push & {change}",
            f"git push | {change}",
            f"git push |& {change}",
            f"{change} | git push",
            f"cat <({change}) | git push",
            f"({change}) & git push",
            f"while true; do git push; {change}; done",
            f"f() {{ git push; }}; {change}; f",
            f"trap 'git push' EXIT; {change}",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.wt, cmd)

    def test_push_config_in_the_command_is_blocked(self):
        for cmd in (
            "git -c push.default=matching push",
            f"GIT_DIR={self.main}/.git git push",
            f"GIT_WORK_TREE={self.main} git push",
            f"export GIT_DIR={self.main}/.git; git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.wt, cmd)

    def test_safe_commands_before_a_push_are_allowed(self):
        for cmd in (
            "git status && git push",
            "git add -A && git commit -m x && git push",
            "git fetch && git rebase origin/main && git push",
            "echo hi; git push",
            "git push; git switch --ignore-other-worktrees main",
            "git push | cat",
            f"cd {self.wt} && git log -1 && git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowedIn(self.wt, cmd)
        # An explicit refspec is unaffected by any of this.
        self.assertAllowedIn(
            self.wt, "git switch --ignore-other-worktrees main; git push origin x"
        )


class PrintfAndProcessSubstitutionTest(RepoTestCase):
    def test_printf_v_taints_a_later_cd(self):
        for form in ("printf -v HOME %s {d}", "printf -vHOME %s {d}"):
            cmd = form.format(d=self.wt) + "; cd ~ && git push"
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd)
            cmd = form.format(d=self.main) + "; cd ~ && git push"
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.wt, cmd)

    def test_process_substitution_keeps_the_outer_command_whole(self):
        # Before: `<(` split the command, so rm saw no `/` and was allowed.
        self.assertBlockedIn(self.main, "rm -rf <(true) /")
        self.assertBlockedIn(self.main, "cat <(kubectl get secret x)")


class PushConfigTest(unittest.TestCase):
    """A bare push from a feature branch reaches main through git config."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(os.path.realpath(self._tmp.name), "r")
        os.mkdir(self.repo)
        git("init", "-q", cwd=self.repo)
        git("checkout", "-q", "-b", "feat/x", cwd=self.repo)
        git("commit", "-q", "--allow-empty", "-m", "init", cwd=self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def exit_code(self, command):
        return run_hook(
            HOOK,
            {
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "cwd": self.repo,
            },
        ).returncode

    def test_default_config_is_allowed(self):
        self.assertEqual(self.exit_code("git push"), ALLOW)

    def test_simple_with_upstream_main_is_allowed(self):
        # push.default=simple refuses an upstream with another name.
        git("config", "branch.feat/x.merge", "refs/heads/main", cwd=self.repo)
        self.assertEqual(self.exit_code("git push"), ALLOW)

    def test_push_config_that_may_reach_main_is_blocked(self):
        for keys in (
            [("push.default", "matching")],
            [("remote.origin.push", "HEAD:main")],
            [("push.default", "upstream"), ("branch.feat/x.merge", "refs/heads/main")],
            [
                ("push.default", "tracking"),
                ("branch.feat/x.merge", "refs/heads/master"),
            ],
        ):
            with self.subTest(keys=keys):
                for k, v in keys:
                    git("config", k, v, cwd=self.repo)
                try:
                    self.assertEqual(self.exit_code("git push"), BLOCK)
                    self.assertEqual(self.exit_code("git push origin feat/x"), ALLOW)
                finally:
                    for k, _ in keys:
                        git("config", "--unset", k, cwd=self.repo)


class ReproducerTest(RepoTestCase):
    """AC: the three reproducers from issue #88."""

    def test_case1_cd_to_feature_worktree_then_push_is_allowed(self):
        self.assertAllowedIn(self.main, f"cd {self.wt} && git push")

    def test_case2_git_C_main_checkout_push_is_blocked(self):
        proc = self.assertBlockedIn(self.wt, f"git -C {self.main} push")
        self.assertIn("while on main", proc.stderr)

    def test_case3_cd_to_main_checkout_then_push_is_blocked(self):
        proc = self.assertBlockedIn(self.wt, f"cd {self.main} && git push")
        self.assertIn("while on main", proc.stderr)


class EffectiveDirTest(RepoTestCase):
    """AC: git -C (in order, each relative to the last) and a preceding cd or
    pushd set the directory the bare push check uses."""

    def test_baseline_cwd_still_decides_without_cd(self):
        self.assertAllowedIn(self.wt, "git push")
        self.assertAllowedIn(self.wt, "git push -u origin")
        self.assertBlockedIn(self.main, "git push")

    def test_git_C_applied_in_order_relative_to_the_last(self):
        self.assertBlockedIn(self.wt, f"git -C {self.parent} -C main push")
        self.assertAllowedIn(self.main, f"git -C {self.parent} -C wt push")
        self.assertBlockedIn(self.wt, "git -C .. -C main push")
        self.assertAllowedIn(self.main, "git -C .. -C wt push")
        self.assertBlockedIn(self.wt, f"git -C {self.main} -C sub push")

    def test_git_C_empty_path_keeps_the_directory(self):
        self.assertAllowedIn(self.wt, "git -C '' push")
        self.assertBlockedIn(self.main, "git -C '' push")

    def test_env_chdir_sets_the_directory(self):
        for form in ("env -C {d}", "env --chdir {d}", "env --chdir={d}", "env -C{d}"):
            with self.subTest(form=form):
                self.assertBlockedIn(self.wt, form.format(d=self.main) + " git push")
                self.assertAllowedIn(self.main, form.format(d=self.wt) + " git push")
        self.assertBlockedIn(self.wt, f"env -C {self.parent} git -C main push")
        self.assertBlockedIn(self.wt, f"env -C {self.parent} env -C main git push")

    def test_git_C_is_relative_to_a_preceding_cd(self):
        self.assertBlockedIn(self.wt, f"cd {self.parent} && git -C main push")
        self.assertAllowedIn(self.main, f"cd {self.parent} && git -C wt push")

    def test_cd_forms(self):
        for cmd in (
            "cd {d} && git push",
            "cd -- {d} && git push",
            "cd -P {d} && git push",
            "cd {d} 2>/dev/null && git push",
            "builtin cd {d} && git push",
            "command cd {d} && git push",
            "pushd {d} && git push",
            "pushd {d} >/dev/null && git push",
            "chdir {d} && git push",
            "cd {d} && git status && git push",
            "eval cd {d} && git push",
            "(cd {d} && git push)",
            "sh -c 'cd {d} && git push'",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowedIn(self.main, cmd.format(d=self.wt))
                self.assertBlockedIn(self.wt, cmd.format(d=self.main))

    def test_relative_cd(self):
        self.assertAllowedIn(self.main, "cd ../wt && git push")
        self.assertBlockedIn(self.wt, "cd ../main && git push")
        self.assertBlockedIn(self.wt, "cd ../main/sub/.. && git push")

    def test_last_cd_wins(self):
        self.assertAllowedIn(self.wt, f"cd {self.main} && cd {self.wt} && git push")
        self.assertBlockedIn(self.main, f"cd {self.wt} && cd {self.main} && git push")

    def test_push_runs_where_a_failed_cd_leaves_it(self):
        # `||` runs the push only when cd failed, so in the old directory.
        missing = os.path.join(self.parent, "missing")
        self.assertAllowedIn(self.wt, f"cd {missing} || git push")
        self.assertBlockedIn(self.main, f"cd {missing} || git push")
        # Any cd may fail, so `||`, `;` and newline after it keep the old
        # directory too: from main they block even when the cd target exists.
        self.assertAllowedIn(self.wt, f"cd {self.main} || git push")
        for sep in (" || ", "; ", "\n", " && false; "):
            with self.subTest(sep=sep):
                self.assertBlockedIn(self.main, f"cd {self.wt}{sep}git push")
                if sep != " || ":
                    self.assertBlockedIn(self.wt, f"cd {self.main}{sep}git push")

    def test_subshell_cd_does_not_outlast_the_subshell(self):
        self.assertBlockedIn(self.main, f"(cd {self.wt}) && git push")
        self.assertBlockedIn(self.main, f"sh -c 'cd {self.wt}' && git push")
        self.assertBlockedIn(self.main, f"cd {self.wt} | true; git push")

    def test_substitution_after_a_cd_is_checked_closed(self):
        self.assertBlockedIn(self.wt, f"cd {self.main} && echo $(git push)")
        self.assertBlockedIn(self.wt, f"cd {self.wt} && echo $(git push)")
        self.assertAllowedIn(self.wt, "echo $(git push)")


class ChildProcessCdTest(RepoTestCase):
    """Review of PR #102: a cd that runs in a child process (behind env, nohup,
    sudo or exec, or called by path) does not move the shell, so a bare push
    after it is still checked in the session's directory."""

    def test_child_process_cd_does_not_move_the_push_from_main(self):
        for wrap in (
            "env cd {wt}",
            "nohup cd {wt}",
            "sudo cd {wt}",
            "exec cd {wt}",
            "/usr/bin/cd {wt}",
            "env builtin cd {wt}",
            "/usr/bin/builtin cd {wt}",
            "env eval 'cd {wt}'",
            "sudo eval 'cd {wt}'",
            "env pushd {wt}",
            "env chdir {wt}",
            "env FOO=1 cd {wt}",
            "/usr/bin/env cd {wt}",
            "/usr/bin/time cd {wt}",
            "builtin /usr/bin/cd {wt}",
        ):
            for sep in ("; ", " && "):
                cmd = wrap.format(wt=self.wt) + sep + "git push"
                with self.subTest(cmd=cmd):
                    self.assertBlockedIn(self.main, cmd)

    def test_shell_builtin_forms_still_move_it(self):
        for wrap in (
            "builtin cd {wt}",
            "command cd {wt}",
            "time cd {wt}",
            "FOO=1 cd {wt}",
            "eval 'cd {wt}'",
            "builtin eval 'cd {wt}'",
        ):
            cmd = wrap.format(wt=self.wt) + " && git push"
            with self.subTest(cmd=cmd):
                self.assertAllowedIn(self.main, cmd)

    def test_wrapped_commands_keep_their_other_rules(self):
        for cmd in (
            "sudo rm -rf /",
            "env rm -rf /",
            "nohup git push origin main",
            "env git push",
            "sudo cd {wt} && rm -rf /",
            "env cd {wt} && git push origin main",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd.format(wt=self.wt))

    def test_redefined_cd_is_unresolvable(self):
        for cmd in (
            "cd() {{ :; }}; cd {wt} && git push",
            "cd() ( : ); cd {wt} && git push",
            "function cd {{ :; }}; cd {wt} && git push",
            "alias cd=true\ncd {wt} && git push",
            "enable -n cd; cd {wt} && git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd.format(wt=self.wt))

    def test_zsh_redefined_cd_is_unresolvable(self):
        # Review r2 of PR #102: zsh forms that make a later cd not the builtin.
        for cmd in (
            "disable cd; cd {wt} && git push",
            "functions[cd]=true; cd {wt} && git push",
            "X=1 functions[cd]=true; cd {wt} && git push",
            "trap 'cd {main}' DEBUG; cd {wt} && git push",
            "setopt AUTO_PUSHD; cd {wt} && git push",
            "unsetopt CHASE_LINKS; cd {wt} && git push",
            "zmodload zsh/parameter; cd {wt} && git push",
            "functions -c true cd; cd {wt} && git push",
            "unfunction cd; cd {wt} && git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd.format(wt=self.wt, main=self.main))

    def test_cd_function_defined_in_eval_is_unresolvable(self):
        for cmd in (
            "eval 'cd() {{ :; }}'; cd {wt} && git push",
            "eval 'function cd {{ :; }}' && cd {wt} && git push",
            "sh -c 'alias cd=true; cd {wt} && git push'",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(self.main, cmd.format(wt=self.wt))

    def test_cd_after_a_command_that_may_repoint_it_is_unresolvable(self):
        link = os.path.join(self.parent, "link")
        os.symlink(self.wt, link)
        self.addCleanup(os.remove, link)
        for cmd in (
            # The symlink still points at wt when the hook runs.
            "ln -sfn {main} {link}; cd {link} && git push",
            "mv {link} {link}.old && ln -s {main} {link}; cd {link} && git push",
            "./script.sh; cd {wt} && git push",
            "make x && cd {wt} && git push",
            "(ln -sfn {main} {link}); cd {link} && git push",
            "ln -sfn {main} {link}; sh -c 'cd {link} && git push'",
            "ln -sfn {main} {link}; eval 'cd {link} && git push'",
            "ln -sfn {main} {link}; echo $(cd {link} && git push)",
            "git worktree remove {wt}; cd {wt} && git push",
            "git -c alias.x='!true' x; cd {wt} && git push",
            "sudo ls; cd {wt} && git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(
                    self.main, cmd.format(wt=self.wt, main=self.main, link=link)
                )

    def test_cd_after_an_assignment_that_may_move_it_is_unresolvable(self):
        for cmd in (
            "HOME={wt}; cd ~ && git push",
            "HOME={wt} cd ~ && git push",
            "export HOME={wt}; cd ~ && git push",
            "CDPATH={parent}; cd {wt} && git push",
            "X=1; cd {wt} && git push",
            "hash -d w={wt}; cd ~w && git push",
            "cd ~w && git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedIn(
                    self.main, cmd.format(wt=self.wt, parent=self.parent)
                )

    def test_safe_commands_before_cd_keep_it_resolvable(self):
        for cmd in (
            "true; cd {wt} && git push",
            "echo hi && cd {wt} && git push",
            "git status && cd {wt} && git push",
            "git fetch -q; cd {wt} && git push",
            "X=1 cd {wt} && git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowedIn(self.main, cmd.format(wt=self.wt))

    def test_message_text_does_not_move_the_push(self):
        # A multi-line message is checked as a command line, in the session cwd.
        msg = f"x\ncd {self.wt} && git push"
        self.assertBlockedIn(self.main, f"git commit -m '{msg}'")
        self.assertBlockedIn(self.main, f"cd {self.wt} && git commit -m '{msg}'")


class FailClosedTest(RepoTestCase):
    """AC: a directory the guard cannot resolve blocks a following bare push."""

    def test_unresolvable_directory_blocks(self):
        missing = os.path.join(self.parent, "missing")
        for cmd in (
            "cd - && git push",
            "cd && git push",
            "cd; git push",
            "popd && git push",
            "pushd && git push",
            "pushd -n {wt} && git push",
            "pushd +1 && git push",
            "cd $HOME && git push",
            "cd ${{WT}} && git push",
            'cd "$(git rev-parse --show-toplevel)" && git push',
            "cd `pwd` && git push",
            "cd {missing} && git push",
            "cd {wt}/* && git push",
            "cd a b && git push",
            "cd wt-relative-without-dot && git push",
            "git -C $WT push",
            "git -C {missing} push",
            "git -C push",
            "git --git-dir={main}/.git push",
            "git --work-tree {main} push",
            "source ./env.sh && git push",
            ". ./env.sh; git push",
            "if true; then cd {wt}; fi; git push",
            "for d in x; do cd {wt}; done; git push",
            "{{ cd {wt}; }} && git push",
            "! cd {wt} || git push",
        ):
            with self.subTest(cmd=cmd):
                command = cmd.format(wt=self.wt, main=self.main, missing=missing)
                proc = self.assertBlockedIn(self.wt, command)
                self.assertIn("Blocked", proc.stderr)

    def test_explicit_refspec_after_unresolvable_cd_is_allowed(self):
        # Fail closed applies to the bare push only: naming the branch is the way out.
        self.assertAllowedIn(self.wt, "cd - && git push origin feat/88-x")
        self.assertAllowedIn(self.wt, "popd && git push -u origin feat/88-x")

    def test_keyword_without_cd_keeps_the_directory(self):
        self.assertAllowedIn(self.wt, "if true; then git push; fi")
        self.assertBlockedIn(self.main, "if true; then git push; fi")
        self.assertBlockedIn(self.main, "{ git push; }")


class RefspecUnchangedTest(RepoTestCase):
    """AC: explicit refspec-to-main blocking is unchanged, wherever the push runs."""

    def test_refspec_to_main_blocked_from_a_feature_worktree(self):
        for push in (
            "git push origin main",
            "git push origin HEAD:main",
            "git push origin +HEAD:refs/heads/main",
            "git push origin master",
            "git push --mirror",
            "git push --all",
        ):
            for prefix in ("", f"cd {self.wt} && ", f"git -C {self.wt} x; "):
                with self.subTest(cmd=prefix + push):
                    self.assertBlockedIn(self.wt, prefix + push)

    def test_feature_refspec_allowed_from_main(self):
        self.assertAllowedIn(self.main, "git push origin feat/88-x")
        self.assertAllowedIn(self.main, "git push -u origin HEAD:feat/88-x")


class ResolverUnitTest(unittest.TestCase):
    """Unit tests of the resolver functions, without running the hook."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_hook(HOOK)
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = os.path.realpath(cls._tmp.name)
        os.makedirs(os.path.join(cls.root, "a", "b"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_cd_target(self):
        cd, root, unknown = self.mod.cd_target, self.root, self.mod.UNKNOWN
        a = os.path.join(root, "a")
        self.assertEqual(cd("cd", [a], "/"), a)
        self.assertEqual(cd("cd", ["./a/b/.."], root), a)
        self.assertEqual(cd("cd", ["-L", "--", "a/b/.."], root), unknown)
        self.assertEqual(cd("pushd", ["../a"], a), a)
        for args in ([], ["-"], ["+1"], ["-n", a], ["$X"], [a, a], ["a"], ["nope/"]):
            with self.subTest(args=args):
                self.assertIs(cd("cd", args, root), unknown)
        self.assertIs(cd("popd", [], root), unknown)
        self.assertIs(cd("cd", [a], unknown), unknown)

    def test_git_push_dirs(self):
        dirs, root, unknown = self.mod.git_push_dirs, self.root, self.mod.UNKNOWN
        a, b = os.path.join(root, "a"), os.path.join(root, "a", "b")
        self.assertEqual(dirs(["push"], {root}), {root})
        self.assertEqual(dirs(["-C", "a", "-C", "b", "push"], {root}), {b})
        # Round 3 of the PR #102 review: `-c` may set push.default or
        # branch.<b>.merge, so the push target is unresolvable.
        self.assertEqual(dirs(["-c", "x=y", "-C", "a", "push"], {root}), {unknown})
        self.assertEqual(dirs(["-C", "", "push"], {a}), {a})
        self.assertEqual(dirs(["-C", "a", "push"], {root, a}), {a, unknown})
        self.assertEqual(dirs(["-C", "b", "push"], {a, unknown}), {b, unknown})
        self.assertEqual(dirs(["-C", "nope", "push"], {root}), {unknown})
        self.assertEqual(dirs(["--git-dir=x", "push"], {root}), {unknown})


if __name__ == "__main__":
    unittest.main()
