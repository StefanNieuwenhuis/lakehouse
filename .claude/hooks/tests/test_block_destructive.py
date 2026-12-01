"""Tests for the PreToolUse guard .claude/hooks/block_destructive.py (issue #13).

Every case drives the hook through its stdin JSON contract and checks the exit
code: 0 allows the command, 2 blocks it. Stdlib unittest only, Python 3.9+.
"""

import tempfile
import unittest
from unittest import mock

from hooktest import load_hook, run_entrypoint, run_hook

HOOK = "block_destructive.py"
ALLOW, BLOCK = 0, 2

# The wrappers and chain operators the hook strips or splits on.
WRAPPED = [
    "env {cmd}",
    "sudo {cmd}",
    "KUBECONFIG=/tmp/kc {cmd}",
    "env A=1 B=2 {cmd}",
    "sudo env X=1 {cmd}",
]
CHAINED = [
    "echo hi && {cmd}",
    "true; {cmd}",
    "echo hi | {cmd}",
    "false || {cmd}",
    "echo hi & {cmd}",
    "cd /tmp && echo ok; true | {cmd}",
    "echo start\n{cmd}",
    "(cd /tmp && {cmd})",
    "echo $({cmd})",
]


class GuardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def payload(self, command):
        return {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": self.cwd,
        }

    def assertExit(self, command, expected):
        proc = run_hook(HOOK, self.payload(command))
        self.assertEqual(
            proc.returncode,
            expected,
            f"command {command!r}: expected exit {expected}, got "
            f"{proc.returncode}; stderr: {proc.stderr.strip()}",
        )
        return proc

    def assertAllowed(self, command):
        return self.assertExit(command, ALLOW)

    def assertBlocked(self, command):
        proc = self.assertExit(command, BLOCK)
        self.assertIn("Blocked by", proc.stderr)
        return proc

    def assertAllowedEverywhere(self, command):
        """Allowed as is, after every wrapper and inside every chain."""
        for form in ["{cmd}"] + WRAPPED + CHAINED:
            with self.subTest(form=form):
                self.assertAllowed(form.format(cmd=command))

    def assertBlockedEverywhere(self, command):
        """Blocked as is, after every wrapper and inside every chain."""
        for form in ["{cmd}"] + WRAPPED + CHAINED:
            with self.subTest(form=form):
                self.assertBlocked(form.format(cmd=command))


class HelmUninstallNamespaceTest(GuardTestCase):
    """AC: helm uninstall|delete|del|un only in a namespace matching ^lh-[a-z]+$."""

    VERBS = ("uninstall", "delete", "del", "un")
    NS_FORMS = ("-n {ns}", "-n={ns}", "--namespace {ns}", "--namespace={ns}")

    def test_allowed_in_lh_namespace_for_every_verb_and_flag_form(self):
        for verb in self.VERBS:
            for form in self.NS_FORMS:
                for ns in ("lh-storage", "lh-catalog", "lh-ops"):
                    with self.subTest(verb=verb, form=form, ns=ns):
                        flag = form.format(ns=ns)
                        self.assertAllowed(f"helm {verb} seaweedfs {flag}")

    def test_allowed_with_namespace_flag_before_the_verb(self):
        self.assertAllowed("helm -n lh-storage uninstall seaweedfs")
        self.assertAllowed("helm --namespace=lh-catalog uninstall lakekeeper --wait")

    def test_blocked_for_non_lh_namespaces(self):
        for ns in (
            "dev",
            "default",
            "kube-system",
            "lh-",
            "lh-Storage",
            "lh-storage-x",
        ):
            for verb in self.VERBS:
                for form in self.NS_FORMS:
                    with self.subTest(ns=ns, verb=verb, form=form):
                        flag = form.format(ns=ns)
                        self.assertBlocked(f"helm {verb} seaweedfs {flag}")

    def test_blocked_for_lookalike_namespaces(self):
        for ns in ("lh-storage1", "xlh-storage", "LH-storage", "lh_storage", ""):
            with self.subTest(ns=ns):
                self.assertBlocked(f"helm uninstall seaweedfs --namespace={ns}")

    def test_blocked_without_namespace(self):
        for verb in self.VERBS:
            with self.subTest(verb=verb):
                self.assertBlocked(f"helm {verb} seaweedfs")

    def test_blocked_when_namespace_flag_has_no_value(self):
        self.assertBlocked("helm uninstall seaweedfs -n")

    def test_blocked_when_any_namespace_flag_is_not_lh(self):
        # Helm uses the last flag; the guard requires every flag to pass.
        self.assertBlocked("helm uninstall x -n lh-storage -n default")
        self.assertBlocked("helm uninstall x -n default --namespace lh-storage")

    def test_block_message_names_the_rule(self):
        proc = self.assertBlocked("helm uninstall x -n default")
        self.assertIn("^lh-[a-z]+$", proc.stderr)
        self.assertIn("'default'", proc.stderr)

    def test_allowed_after_wrappers_and_in_chains(self):
        self.assertAllowedEverywhere("helm uninstall seaweedfs -n lh-storage")

    def test_blocked_after_wrappers_and_in_chains(self):
        for cmd in (
            "helm uninstall seaweedfs -n default",
            "helm uninstall seaweedfs",
            "helm del seaweedfs --namespace=lh-Storage",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd)

    def test_blocked_with_full_path_to_helm(self):
        self.assertBlocked("/usr/local/bin/helm uninstall x -n dev")

    def test_other_helm_commands_are_allowed(self):
        self.assertAllowed("helm list -A")
        self.assertAllowed("helm upgrade --install x charts/x -n default")
        self.assertAllowed("helm template ci charts/seaweedfs")


class MinikubeDeleteProfileTest(GuardTestCase):
    """AC: minikube delete is blocked unless the profile is `spike`."""

    def test_allowed_for_spike_in_every_flag_form(self):
        for flag in ("-p spike", "-p=spike", "--profile spike", "--profile=spike"):
            with self.subTest(flag=flag):
                self.assertAllowed(f"minikube delete {flag}")

    def test_allowed_with_profile_before_the_verb(self):
        self.assertAllowed("minikube -p spike delete")

    def test_blocked_bare(self):
        self.assertBlocked("minikube delete")

    def test_blocked_for_other_profiles(self):
        for profile in ("dev", "minikube", "spike2", "Spike", "spike-x", ""):
            for form in ("-p {p}", "-p={p}", "--profile {p}", "--profile={p}"):
                with self.subTest(profile=profile, form=form):
                    flag = form.format(p=profile)
                    self.assertBlocked(f"minikube delete {flag}")

    def test_blocked_when_profile_flag_has_no_value(self):
        self.assertBlocked("minikube delete -p")

    def test_blocked_when_any_profile_flag_is_not_spike(self):
        self.assertBlocked("minikube delete -p spike -p dev")
        self.assertBlocked("minikube delete --profile=dev -p spike")

    def test_blocked_with_all(self):
        for cmd in (
            "minikube delete --all",
            "minikube delete --all -p spike",
            "minikube delete -p spike --all",
            "minikube delete --profile=spike --all=true",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)

    def test_blocked_with_purge(self):
        # --purge removes ~/.minikube, which every profile, dev included, uses.
        self.assertBlocked("minikube delete -p spike --purge")

    def test_block_message_tells_the_agent_to_ask_the_user(self):
        for cmd in (
            "minikube delete",
            "minikube delete -p dev",
            "minikube delete --all -p spike",
        ):
            with self.subTest(cmd=cmd):
                proc = self.assertBlocked(cmd)
                self.assertIn("Ask the user", proc.stderr)

    def test_allowed_after_wrappers_and_in_chains(self):
        self.assertAllowedEverywhere("minikube delete -p spike")

    def test_blocked_after_wrappers_and_in_chains(self):
        for cmd in (
            "minikube delete",
            "minikube delete -p dev",
            "minikube delete --all -p spike",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd)

    def test_other_minikube_commands_are_allowed(self):
        self.assertAllowed("minikube status -p dev")
        self.assertAllowed("minikube start -p dev --cpus 6")


class FailClosedTest(GuardTestCase):
    """AC: any error in the guard blocks (exit 2); `ls` is allowed (exit 0)."""

    def assertFailsClosed(self, stdin):
        proc = run_hook(HOOK, stdin)
        self.assertEqual(proc.returncode, BLOCK, proc.stderr)
        self.assertIn("Blocked by", proc.stderr)
        self.assertIn("block_destructive.py", proc.stderr)

    def test_malformed_json_blocks(self):
        self.assertFailsClosed('{"tool_input": {"command": "ls"')

    def test_empty_stdin_blocks(self):
        self.assertFailsClosed("")

    def test_whitespace_only_stdin_blocks(self):
        self.assertFailsClosed(" \n")

    def test_payload_without_tool_input_blocks(self):
        self.assertFailsClosed({"tool_name": "Bash", "cwd": self.cwd})

    def test_payload_with_non_object_tool_input_blocks(self):
        self.assertFailsClosed({"tool_input": "ls", "cwd": self.cwd})

    def test_payload_without_command_blocks(self):
        self.assertFailsClosed({"tool_input": {}, "cwd": self.cwd})

    def test_json_that_is_not_an_object_blocks(self):
        self.assertFailsClosed("[]")

    def test_helm_uninstall_in_default_namespace_blocks(self):
        self.assertBlocked("helm uninstall x -n default")

    def test_ls_is_allowed(self):
        self.assertAllowed("ls")

    def test_internal_error_blocks(self):
        module = load_hook(HOOK)
        with mock.patch.object(
            module, "split_commands", side_effect=RuntimeError("injected")
        ):
            code, _, err = run_entrypoint(module, self.payload("ls"))
        self.assertEqual(code, BLOCK)
        self.assertIn("RuntimeError: injected", err)

    def test_unbalanced_quotes_still_check_each_command(self):
        self.assertBlocked("echo 'oops; helm uninstall x -n default")
        self.assertAllowed("echo 'oops; ls")


class EmptyQuotedWordTest(GuardTestCase):
    """Issue #112: an empty quoted word is a word, not a command separator."""

    def test_ac1_rm_rf_empty_word_root_blocked(self):
        # Found while fixing #88: '' was read as a separator, so `rm -rf '' /`
        # was checked as `rm -rf` and `/`, and allowed.
        self.assertBlocked("rm -rf '' /")
        self.assertBlocked('rm -rf "" /')
        self.assertBlockedEverywhere("rm -rf '' /")

    def test_ac2_kubectl_delete_ns_empty_word_blocked(self):
        self.assertBlocked("kubectl delete ns '' lh-storage")
        self.assertBlocked('kubectl delete ns "" lh-storage')

    def test_ac2_helm_uninstall_empty_word_without_lh_namespace_blocked(self):
        self.assertBlocked("helm uninstall '' x")
        self.assertBlocked('helm uninstall "" x')
        self.assertBlocked("helm uninstall '' x -n default")

    def test_ac2_helm_uninstall_empty_word_keeps_namespace_in_command(self):
        # The -n after '' belongs to the same uninstall; before #112 the
        # split left a bare `helm uninstall` and blocked it.
        self.assertAllowed("helm uninstall '' x -n lh-storage")

    def test_ac3_real_separator_after_empty_word_still_splits(self):
        self.assertBlocked("echo '' && kubectl delete ns x")
        self.assertBlocked('echo "" && kubectl delete ns x')
        self.assertBlocked("echo ''; kubectl delete ns x")
        self.assertBlocked("echo '' | rm -rf /")

    def test_ac3_git_commit_with_empty_message_allowed(self):
        self.assertAllowed("git commit -m ''")
        self.assertAllowed('git commit -m ""')
        self.assertAllowed("git commit --allow-empty-message -m '' && git log -1")


class ProcessSubstitutionTest(GuardTestCase):
    """Issue #113: <(...) and >(...) are a word of the command they appear in."""

    def test_ac1_rm_rf_input_process_substitution_root_blocked(self):
        # Before #113, `<(` split the line, so this was checked as `rm -rf`,
        # `true` and `/`, and allowed.
        self.assertBlocked("rm -rf <(true) /")
        self.assertBlockedEverywhere("rm -rf <(true) /")

    def test_ac1_rm_rf_output_process_substitution_root_blocked(self):
        self.assertBlocked("rm -rf >(true) /")
        self.assertBlockedEverywhere("rm -rf >(true) /")

    def test_ac2_helm_uninstall_args_after_substitution_stay_in_command(self):
        self.assertBlocked("helm uninstall <(true) x")
        self.assertBlocked("helm uninstall >(true) x")
        self.assertBlocked("helm uninstall <(true) x -n default")
        # The -n after the substitution belongs to the same uninstall.
        self.assertAllowed("helm uninstall <(true) x -n lh-storage")

    def test_ac3_command_inside_substitution_is_checked(self):
        self.assertBlocked("cat <(kubectl delete ns lh-storage)")
        self.assertBlocked("tee >(kubectl delete ns lh-storage)")
        self.assertBlocked("cat <(echo ok; helm uninstall x)")
        self.assertBlocked("cat <(cat <(kubectl delete ns lh-storage))")
        self.assertBlocked("cat <(echo $(kubectl delete ns lh-storage))")
        self.assertAllowed("cat <(echo ok)")
        self.assertAllowed("diff <(ls) <(ls -a)")

    def test_ac4_unbalanced_process_substitution_blocked(self):
        self.assertBlocked("cat <(ls")
        self.assertBlocked("cat >(ls")
        self.assertBlocked("rm -rf <(true /")
        # The quoted ) does not close the substitution.
        self.assertBlocked("cat <(echo ')'")

    def test_quoted_process_substitution_is_literal_text(self):
        # Inside quotes <( is text, not a substitution, so it is not run.
        self.assertAllowed("echo '<(kubectl delete ns lh-storage)'")
        self.assertAllowed('echo "<(ls"')


class ExistingRulesTest(GuardTestCase):
    """Regression: the rules that predate issue #13 still hold."""

    def test_kubectl_delete_namespace_blocked(self):
        self.assertBlocked("kubectl delete ns lh-storage")
        self.assertBlocked("kubectl delete namespace/lh-ops")
        self.assertAllowed("kubectl delete pod x -n lh-storage")

    def test_git_push_to_main_blocked(self):
        self.assertBlocked("git push origin main")
        self.assertBlocked("git push origin HEAD:main")
        self.assertBlocked("git push --mirror")
        self.assertAllowed("git push -u origin feat/13-hooks-fail-closed-py39")

    def test_rm_rf_outside_repo_blocked(self):
        self.assertBlocked("rm -rf /")
        self.assertBlocked("rm -rf ~")
        self.assertBlocked("rm -rf $UNSET_VAR_FOR_TEST/x")
        self.assertAllowed("rm -rf ./build")
        self.assertAllowed("rm -r /tmp/x")


if __name__ == "__main__":
    unittest.main()
