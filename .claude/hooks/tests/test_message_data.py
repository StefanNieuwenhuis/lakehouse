"""Tests for the message data rule in .claude/hooks/block_destructive.py (issue #52).

A single-line quoted `git commit -m` or `gh issue|pr create|comment|edit
--title/--body` value is data: it may mention a guarded command. Every real call
stays blocked, heredocs stay checked as commands, and the guard fails closed. Each
class maps to one acceptance criterion of #52; the test names say which.

Most cases call the hook in-process (fast); `SubprocessContractTest` runs a sample
through the real stdin/exit-code contract. Stdlib unittest only, Python 3.9+.
"""

import os
import shlex
import unittest
from unittest import mock

from hooktest import load_hook, run_entrypoint, run_hook
from test_block_destructive import ALLOW, BLOCK, CHAINED, HOOK, WRAPPED
from test_secret_guard import NESTED

# Guarded commands as message text. Each is blocked when run for real.
MENTIONS = (
    "helm uninstall foo",
    "helm uninstall foo -n default",
    "kubectl delete ns lh-ops",
    "minikube delete --all",
    "git push origin main",
    "rm -rf /",
    "sops -d secrets.yaml",
    "kubectl get secrets -n lh-ops",
    "remove the release: helm uninstall foo; then minikube delete",
)
# The real call the mentions describe: blocked today, must stay blocked.
GUARDED = "helm uninstall foo"
GH_DATA_FORMS = (
    "gh issue create --title {q} --body x",
    "gh issue create --title x --body {q}",
    "gh issue comment 52 --body {q}",
    "gh issue edit 52 --title {q}",
    "gh issue edit 52 --body {q}",
    "gh pr create --title {q} --body x",
    "gh pr create --title x --body {q}",
    "gh pr create -t {q} -b x",
    "gh pr comment 76 --body {q}",
    "gh pr comment 76 -b {q}",
    "gh pr edit 76 --title {q}",
    "gh pr edit 76 --body {q}",
    "gh pr create -R owner/repo --title {q} --body x",
)


def dq(text):
    return f'"{text}"'


def sq(text):
    return f"'{text}'"


class MessageDataTestCase(unittest.TestCase):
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
        self.assertEqual(code, ALLOW, f"expected {command!r} allowed; {err.strip()}")

    def assertBlocked(self, command):
        code, err = self.exit_code(command)
        self.assertEqual(code, BLOCK, f"expected {command!r} to be blocked")
        self.assertIn("Blocked by", err)
        return err

    def assertAllBlocked(self, commands):
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)

    def assertAllAllowed(self, commands):
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)


class AllowedMessageTextTest(MessageDataTestCase):
    """AC: text that only mentions a guarded command is allowed."""

    def test_ac_allowed_git_commit_double_quoted_message(self):
        self.assertAllAllowed(f"git commit -m {dq(m)}" for m in MENTIONS)

    def test_ac_allowed_git_commit_single_quoted_message(self):
        self.assertAllAllowed(f"git commit -m {sq(m)}" for m in MENTIONS)

    def test_ac_allowed_git_commit_long_and_attached_message_flags(self):
        for m in MENTIONS:
            self.assertAllAllowed(
                (
                    f"git commit --message {dq(m)}",
                    f"git commit --message={sq(m)}",
                    f"git commit -m{dq(m)}",
                    f"git commit -s -m 'subject' -m {dq(m)}",
                    f"git -C /tmp/repo commit -m {sq(m)}",
                )
            )

    def test_ac_allowed_git_commit_message_in_chained_segment(self):
        for m in MENTIONS:
            self.assertAllAllowed(
                (
                    f"git add -A && git commit -m {dq(m)}",
                    f"git add -A && git commit -m {sq(m)}",
                    f"git add -A; git commit -m {dq(m)} && git log -1",
                )
            )

    def test_ac_allowed_git_commit_message_inside_nested_shell(self):
        self.assertAllowed(f"bash -c 'git commit -m {dq(GUARDED)}'")

    def test_ac_allowed_double_quoted_message_with_harmless_substitution(self):
        self.assertAllowed('git commit -m "helm uninstall foo, built $(date +%F)"')

    def test_ac_allowed_gh_issue_and_pr_title_and_body(self):
        for m in MENTIONS:
            for form in GH_DATA_FORMS:
                self.assertAllAllowed((form.format(q=dq(m)), form.format(q=sq(m))))

    def test_ac_allowed_gh_message_in_chained_segment(self):
        self.assertAllowed(
            f"git push -u origin feat/x && gh pr create --title {dq(GUARDED)} --body x"
        )

    def test_ac_allowed_message_file_flags_with_non_secret_paths(self):
        self.assertAllAllowed(
            (
                "git commit -F /tmp/msg.txt",
                "git commit --file=/tmp/msg.txt",
                "git add -A && git commit -F /tmp/msg.txt",
                "gh issue create --title x --body-file /tmp/body.md",
                "gh issue comment 52 --body-file /tmp/body.md",
                "gh pr create --title x --body-file /tmp/body.md",
                "gh pr edit 76 --body-file=/tmp/body.md",
            )
        )


class StillBlockedRealCallsTest(MessageDataTestCase):
    """AC: every real call blocked today stays blocked."""

    REAL_CALLS = (
        "helm uninstall foo",
        "helm uninstall foo -n default",
        "helm uninstall foo -n lh-storage -n kube-system",
    )

    def test_ac_blocked_real_call_everywhere(self):
        for call in self.REAL_CALLS:
            forms = ["{cmd}"] + WRAPPED + CHAINED + NESTED + ["echo `{cmd}`"]
            self.assertAllBlocked(form.format(cmd=call) for form in forms)

    def test_ac_blocked_real_call_chained_after_a_commit_or_gh_message(self):
        self.assertAllBlocked(
            (
                f"git commit -m 'ok' && {GUARDED}",
                f"git commit -m {dq(GUARDED)}; {GUARDED}",
                f"gh pr create --title x --body 'ok' || {GUARDED}",
                f"{GUARDED} && git commit -m 'ok'",
            )
        )

    def test_ac_blocked_substitution_inside_double_quoted_message(self):
        self.assertAllBlocked(
            (
                f'git commit -m "x $({GUARDED})"',
                f'git commit -m "x `{GUARDED}`"',
                f'git commit --message="$({GUARDED})"',
                f'git add -A && git commit -m "`{GUARDED}`"',
                f'gh pr create --title "$({GUARDED})" --body x',
                f'gh pr create --title x --body "`{GUARDED}`"',
                f'gh issue comment 52 --body "x $({GUARDED} -n default)"',
                f'gh issue edit 52 -t "`{GUARDED}`"',
            )
        )


class StillBlockedHeredocTest(MessageDataTestCase):
    """AC: any heredoc whose body holds a guarded command, whatever its consumer."""

    def test_ac_blocked_heredoc_for_every_consumer(self):
        body = f"subject\n\n{GUARDED}\n"
        self.assertAllBlocked(
            (
                f"git commit -F - <<'EOF'\n{body}EOF",
                f"git commit -F - <<EOF\n{body}EOF",
                f"git commit -F - <<-EOF\n{body}EOF",
                f'git commit -F - <<"EOF"\n{body}EOF',
                f"gh pr create --title x --body-file - <<'EOF'\n{body}EOF",
                f"gh issue comment 52 --body-file - <<'EOF'\n{body}EOF",
                f"bash <<'EOF'\n{body}EOF",
                f"cat <<'EOF' | bash\n{body}EOF",
                f"git commit -m \"$(cat <<'EOF'\n{body}EOF\n)\"",
                f"gh pr create --title x --body \"$(cat <<'EOF'\n{body}EOF\n)\"",
            )
        )

    def test_ac_blocked_heredoc_with_an_apostrophe_in_the_body(self):
        self.assertAllBlocked(
            (
                f"git commit -F - <<'EOF'\nit's done\n{GUARDED}\nEOF",
                f"cat <<'EOF' | bash\ndon't\n{GUARDED}\nEOF",
            )
        )

    def test_ac_blocked_b1_quoted_delimiter_mismatch(self):
        # The delimiter is EOF after quote removal, so the body ends at line 4.
        for opener in ("<<'E'OF", '<<"E"OF', "<<E\\OF"):
            cmd = f"git commit -F - {opener}\nEOF\n{GUARDED}\nE"
            with self.subTest(opener=opener):
                self.assertBlocked(cmd)

    def test_ac_blocked_b2_heredoc_opener_inside_multiline_message(self):
        self.assertAllBlocked(
            (
                f"git commit -m \"a\n<<'EOF'\n\"; {GUARDED}\nEOF",
                f"git commit -m 'a\n<<EOF\n'; {GUARDED}\nEOF",
                f"gh pr create --title x --body \"a\n<<'EOF'\n\"; {GUARDED}\nEOF",
            )
        )

    def test_ac_blocked_b2_multiline_quoted_message_is_not_data(self):
        self.assertAllBlocked(
            (
                f'git commit -m "subject\n\n{GUARDED}"',
                f"git commit -m 'subject\n{GUARDED}\n'",
                f'git commit -am "subject\n{GUARDED}"',
                f'git commit --message="subject\n{GUARDED}"',
                f'gh pr create --title x --body "intro\n{GUARDED}"',
                f"gh issue comment 52 -b 'intro\n{GUARDED}'",
            )
        )


class StillBlockedOtherGhCommandsTest(MessageDataTestCase):
    """AC B3: no data rule outside gh issue|pr create|comment|edit."""

    def test_ac_blocked_b3_gh_extension_with_guarded_body(self):
        self.assertAllBlocked(
            (
                f"gh myext --body {dq(GUARDED)}",
                f"gh myext --body {sq(GUARDED)}",
                f"gh myext --body={dq(GUARDED)}",
                f"gh myext -b{dq(GUARDED)}",
                f"gh myext --title {dq(GUARDED)}",
                f"git add -A && gh myext --body {dq(GUARDED)}",
            )
        )

    def test_ac_blocked_b3_gh_alias_call_with_guarded_text(self):
        self.assertAllBlocked(
            (
                f"gh myalias {dq(GUARDED)}",
                f"gh myalias --body {dq(GUARDED)}",
                f"gh co {sq(GUARDED)}",
            )
        )

    def test_ac_blocked_b3_other_issue_and_pr_subcommands(self):
        self.assertAllBlocked(
            (
                f"gh pr review 76 --body {dq(GUARDED)}",
                f"gh pr merge 76 --body {dq(GUARDED)}",
                f"gh issue close 52 --comment {dq(GUARDED)}",
                f"gh release create v1 --notes {dq(GUARDED)}",
            )
        )

    def test_harmless_gh_commands_stay_allowed(self):
        self.assertAllAllowed(
            (
                "gh pr view 76 --json body -q .body",
                "gh issue view 52 --comments",
                "gh pr diff 76 --name-only",
                "gh pr checks 76",
                "gh --version",
                "gh api repos/o/r/pulls --jq '.[] | .number'",
            )
        )


class StillBlockedSecretPathsTest(MessageDataTestCase):
    """AC: message text, flag values or file paths naming secret paths (#15)."""

    SECRET_MENTIONS = (
        ".env.dev.sops",
        "see .env.dev.sops for the values",
        "the .env file",
        "keys live in ~/.config/sops/age/keys.txt",
        "config in ~/.config/lakehouse/etcd",
        "copied to ~/.minikube/files/etc/x",
    )

    def test_ac_blocked_message_text_naming_a_secret_path(self):
        for m in self.SECRET_MENTIONS:
            self.assertAllBlocked(
                (
                    f"git commit -m {dq(m)}",
                    f"git commit -m {sq(m)}",
                    f"git add -A && git commit -m {dq(m)}",
                    f"gh pr create --title {dq(m)} --body x",
                    f"gh issue comment 52 --body {sq(m)}",
                )
            )

    def test_ac_blocked_message_file_naming_a_secret_path(self):
        self.assertAllBlocked(
            (
                "git commit -F .env.dev",
                "git commit --file=.env.dev.sops",
                "git commit -F ~/.config/lakehouse/msg",
                "gh pr create --title x --body-file .env",
                "gh issue create --title x --body-file=~/.config/sops/age/keys.txt",
                "gh pr comment 76 --body-file ~/.minikube/files/x",
            )
        )


class FailClosedTest(MessageDataTestCase):
    """AC: unterminated quotes, parse errors and unknown input still block."""

    def test_ac_fail_closed_unterminated_quoted_message(self):
        self.assertAllBlocked(
            (
                f'git commit -m "{GUARDED}',
                f"git commit -m '{GUARDED}",
                f'git add -A && git commit -m "{GUARDED}',
                f"gh pr create --title x --body '{GUARDED}",
                f'gh issue comment 52 --body "{GUARDED}',
                f"git commit -m 'it' && echo \"{GUARDED}",
            )
        )

    def test_ac_fail_closed_unterminated_substitution_in_message(self):
        self.assertAllBlocked(
            (
                'git commit -m "x $(echo hi"',
                'git commit -m "x `echo hi"',
                'gh pr create --title x --body "$(echo hi"',
            )
        )

    def test_ac_fail_closed_nesting_too_deep(self):
        inner = "echo hi"
        for _ in range(8):
            inner = "bash -c " + shlex.quote(inner)
        self.assertBlocked(f"git commit -m 'x' && {inner}")
        self.assertBlocked(f'git commit -m "$({inner})"')

    def test_ac_fail_closed_internal_error_in_the_data_rule(self):
        module = load_hook(HOOK)
        payload = {"tool_input": {"command": "gh pr create --title x --body y"}}
        payload["cwd"] = os.getcwd()
        with mock.patch.object(
            module, "gh_subcommand", side_effect=RuntimeError("injected")
        ):
            code, _, err = run_entrypoint(module, payload)
        self.assertEqual(code, BLOCK)
        self.assertIn("RuntimeError: injected", err)


class SubprocessContractTest(unittest.TestCase):
    """A sample through the real stdin JSON and exit-code contract."""

    def run_cmd(self, command):
        return run_hook(HOOK, {"tool_input": {"command": command}, "cwd": os.getcwd()})

    def test_allowed_message_sample_exits_0(self):
        for cmd in (
            f"git commit -m {dq(GUARDED)}",
            f"git add -A && git commit -m {sq(GUARDED)}",
            f"gh pr create --title {dq(GUARDED)} --body {sq(GUARDED)}",
        ):
            with self.subTest(cmd=cmd):
                proc = self.run_cmd(cmd)
                self.assertEqual(proc.returncode, ALLOW, proc.stderr)

    def test_blocked_sample_exits_2(self):
        for cmd in (
            f'git commit -m "$({GUARDED})"',
            f"git commit -F - <<'EOF'\n{GUARDED}\nEOF",
            f"gh myext --body {dq(GUARDED)}",
            f'git commit -m "{GUARDED}',
        ):
            with self.subTest(cmd=cmd):
                proc = self.run_cmd(cmd)
                self.assertEqual(proc.returncode, BLOCK, proc.stderr)
                self.assertIn("Blocked by", proc.stderr)

    def test_unknown_input_blocks(self):
        for stdin in (
            '{"tool_input": {"command": "git commit -m x"',
            {"tool_input": {"command": ["git", "commit", "-m", "x"]}},
            {"tool_input": {"cmd": "git commit -m x"}},
        ):
            with self.subTest(stdin=stdin):
                proc = run_hook(HOOK, stdin)
                self.assertEqual(proc.returncode, BLOCK, proc.stderr)
                self.assertIn("Blocked by", proc.stderr)


if __name__ == "__main__":
    unittest.main()
