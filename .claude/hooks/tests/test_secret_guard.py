"""Tests for the secret-leak rules in .claude/hooks/block_destructive.py (issue #15).

Each test name maps to an acceptance criterion of #15 (see ADR-0005). The cases
only feed command strings to the hook; no test reads, writes or decrypts a real
secret file. Most cases call the hook in-process (fast); `SubprocessContractTest`
runs a sample through the real stdin/exit-code contract. Stdlib unittest only,
Python 3.9+.
"""

import os
import unittest
from unittest import mock

from hooktest import load_hook, run_entrypoint, run_hook
from test_block_destructive import ALLOW, BLOCK, CHAINED, HOOK, WRAPPED

# Extra wrappers that only the secret rules unwrap.
NESTED = [
    "sh -c '{cmd}'",
    'bash -c "{cmd}"',
    "bash -lc '{cmd}'",
    "eval '{cmd}'",
]


class SecretGuardTestCase(unittest.TestCase):
    module = None

    @classmethod
    def setUpClass(cls):
        cls.module = load_hook(HOOK)

    def exit_code(self, command):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        payload["cwd"] = os.getcwd()
        code, _, err = run_entrypoint(self.module, payload)
        return code, err

    def assertBlocked(self, command):
        code, err = self.exit_code(command)
        self.assertEqual(code, BLOCK, f"expected {command!r} to be blocked")
        self.assertIn("Blocked by", err)
        self.assertNotIn("the guard failed", err, "blocked by an error, not a rule")
        return err

    def assertAllowed(self, command):
        code, err = self.exit_code(command)
        self.assertEqual(code, ALLOW, f"expected {command!r} allowed; {err.strip()}")

    def assertBlockedEverywhere(self, command, nested=True):
        forms = ["{cmd}"] + WRAPPED + CHAINED + (NESTED if nested else [])
        for form in forms:
            with self.subTest(form=form):
                self.assertBlocked(form.format(cmd=command))

    def assertAllowedEverywhere(self, command):
        for form in ["{cmd}"] + WRAPPED + CHAINED + NESTED:
            with self.subTest(form=form):
                self.assertAllowed(form.format(cmd=command))


class KubectlSecretsTest(SecretGuardTestCase):
    """AC: kubectl get/describe/edit on secrets in every form, any order, -n, -A."""

    RESOURCES = (
        "secret",
        "secrets",
        "secret/x",
        "secrets/x",
        "Secrets",
        "secrets.v1",
        "secret,configmap",
        "cm,secrets",
        "configmaps,secret/x",
    )
    NS_FORMS = (
        "kubectl {verb} {res}",
        "kubectl {verb} {res} -n lh-ops",
        "kubectl -n lh-ops {verb} {res}",
        "kubectl --namespace lh-ops {verb} {res}",
        "kubectl --namespace=lh-ops {verb} {res}",
        "kubectl {verb} -n lh-ops {res}",
        "kubectl {verb} {res} -A",
        "kubectl {verb} -A {res}",
        "kubectl {verb} {res} --all-namespaces -o yaml",
        "kubectl --context minikube -n lh-ops {verb} {res} -o jsonpath='{{.data}}'",
        "/usr/local/bin/kubectl {verb} {res}",
    )

    def test_get_describe_edit_secrets_blocked_in_every_form_and_order(self):
        for verb in ("get", "describe", "edit"):
            for res in self.RESOURCES:
                for form in self.NS_FORMS:
                    cmd = form.format(verb=verb, res=res)
                    with self.subTest(cmd=cmd):
                        self.assertBlocked(cmd)

    def test_get_secrets_without_output_flag_is_also_blocked(self):
        # Consistent with the deny rule Bash(kubectl get secret*); agents check
        # existence with `make secrets-verify`.
        err = self.assertBlocked("kubectl get secrets")
        self.assertIn("make secrets-verify", err)
        self.assertBlocked("kubectl get secrets -n lh-storage")

    def test_get_secrets_blocked_after_wrappers_in_chains_and_shells(self):
        self.assertBlockedEverywhere("kubectl -n lh-ops get secret x -o yaml")
        self.assertBlockedEverywhere("kubectl describe cm,secrets -A")

    def test_wrapper_options_do_not_hide_kubectl(self):
        for cmd in (
            "env -i kubectl -n lh-ops get secrets -o yaml",
            "env -u HOME kubectl get secret x",
            "env --unset=HOME -- kubectl get secrets",
            "sudo -n kubectl -n lh-ops get secrets -o yaml",
            "sudo -u root kubectl get secrets",
            "sudo --user=root env -i kubectl get secrets",
            "time -p kubectl get secrets",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)
        self.assertAllowed("env -i kubectl get pods")
        self.assertAllowed("sudo -u root kubectl get pods")

    def test_quoted_command_substitutions_checked(self):
        for cmd in (
            'echo "$(kubectl -n lh-ops get secrets -o yaml)"',
            'echo "`kubectl get secrets`"',
            "echo `kubectl get secrets`",
            'echo "$(echo "$(kubectl get secrets)")"',
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)
        self.assertAllowed("echo '$(kubectl get secrets)'")
        self.assertAllowed("echo '`kubectl get secrets`'")
        self.assertAllowed('echo "$(kubectl get pods)"')

    def test_namespace_named_secrets_is_not_a_resource(self):
        self.assertAllowed("kubectl -n secrets get pods")

    def test_resources_after_option_terminator_are_checked(self):
        for cmd in (
            "kubectl get -o yaml -- secrets",
            "kubectl describe -- secret/x",
            "kubectl edit -- secrets",
            "kubectl create -- secret generic x",
            "kubectl get all -o yaml -- all",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)
        self.assertAllowed("kubectl get -o yaml -- pods")

    def test_get_raw_secrets_path_blocked(self):
        for cmd in (
            "kubectl get --raw /api/v1/namespaces/lh-ops/secrets",
            "kubectl get --raw=/api/v1/namespaces/lh-ops/secrets/x",
            "kubectl get --raw /api/v1/secrets",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd)
        self.assertAllowed("kubectl get --raw /readyz")

    def test_create_secret_blocked(self):
        for cmd in (
            "kubectl create secret generic x --from-literal=k=v",
            "kubectl -n lh-ops create secret generic x --from-env-file=a",
            "kubectl create -n lh-ops secret tls x --cert=a --key=b",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd)
        self.assertAllowed("kubectl create namespace lh-test")

    def test_get_all_with_dump_output_blocked(self):
        outputs = (
            "-o yaml",
            "-o json",
            "-oyaml",
            "-o=json",
            "--output yaml",
            "--output=json",
            "-o jsonpath='{.items}'",
            "-o=jsonpath-as-json='{.items}'",
            "-o go-template='{{.}}'",
            "-o go-template-file=t.tmpl",
            "-o custom-columns=N:.metadata.name",
            "-o custom-columns-file=c.txt",
        )
        for out in outputs:
            for form in ("kubectl get all {o}", "kubectl {o} -n lh-ops get all -A"):
                cmd = form.format(o=out)
                with self.subTest(cmd=cmd):
                    self.assertBlocked(cmd)
        self.assertBlockedEverywhere("kubectl get all -A -o yaml")
        self.assertBlocked("kubectl get pods,all -o json")

    def test_get_all_without_dump_output_allowed(self):
        self.assertAllowed("kubectl get all -n lh-ops")
        self.assertAllowed("kubectl get all -A -o wide")
        self.assertAllowed("kubectl get all -o name")


class KubectlExecEnvTest(SecretGuardTestCase):
    """AC: kubectl exec ... -- env, printenv, or /proc/ plus environ."""

    def test_exec_env_and_printenv_blocked(self):
        for cmd in (
            "kubectl exec x -- env",
            "kubectl exec -n lh-ops x -- printenv",
            "kubectl -n lh-ops exec -it deploy/x -c app -- printenv AWS_SECRET",
            "kubectl exec x -- /usr/bin/env",
            "kubectl exec x -- sh -c 'env | grep KEY'",
            "kubectl exec x -- sh -c printenv",
            "kubectl exec x -- cat /proc/1/environ",
            "kubectl exec x -- sh -c 'cat /proc/self/environ'",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd, nested=False)

    def test_command_after_dashdash_is_checked_by_every_rule(self):
        self.assertBlocked("kubectl exec x -- kubectl get secrets")
        self.assertBlocked("kubectl exec x -- cat /app/.env")
        self.assertBlocked("kubectl exec x -- sops -d f")

    def test_harmless_exec_allowed(self):
        self.assertAllowed("kubectl exec x -n lh-ops -- ls /data")
        self.assertAllowed("kubectl exec x -- cat /proc/1/status")


class HelmGetTest(SecretGuardTestCase):
    """AC: helm get values, helm get all and helm get manifest."""

    def test_helm_get_values_all_manifest_blocked(self):
        for sub in ("values", "all", "manifest"):
            for form in (
                "helm get {s} seaweedfs -n lh-storage",
                "helm -n lh-storage get {s} seaweedfs",
                "helm --kube-context minikube get {s} x --revision 2",
                "/opt/homebrew/bin/helm get {s} x",
            ):
                cmd = form.format(s=sub)
                with self.subTest(cmd=cmd):
                    self.assertBlocked(cmd)
            self.assertBlockedEverywhere(f"helm get {sub} x -n lh-ops")

    def test_other_helm_get_and_helm_commands_allowed(self):
        self.assertAllowed("helm get notes x -n lh-ops")
        self.assertAllowedEverywhere("helm template ci charts/seaweedfs")
        self.assertAllowedEverywhere("helm list -n lh-ops")


class SecretPathTest(SecretGuardTestCase):
    """AC: arguments or redirections naming .env*, ~/.config/sops, ~/.config/lakehouse."""

    PATHS = (
        ".env",
        ".env.dev",
        ".env.dev.sops",
        "./.env.dev",
        "../lakehouse/.env.dev.sops",
        "/repo/.env.dev",
        "~/.config/sops/age/keys.txt",
        "$HOME/.config/sops/age/keys.txt",
        "${HOME}/.config/sops",
        "~/.config/lakehouse/etcd/encryption-config.yaml",
        "$HOME/.config/lakehouse",
        "/Users/someone/.config/lakehouse/x",
        "~/.minikube/files/var/lib/minikube/certs/encryption-config.yaml",
        "$MINIKUBE_HOME/files/var/lib/minikube/certs/encryption-config.yaml",
    )
    READERS = (
        "cat {p}",
        "less {p}",
        "head -n 5 {p}",
        "tail -f {p}",
        "grep KEY {p}",
        "source {p}",
        ". {p}",
        "cp {p} /tmp/x",
        "mv {p} /tmp/x",
        "cp /tmp/x {p}",
        "xxd {p}",
        "base64 {p}",
    )

    def test_readers_of_secret_paths_blocked(self):
        for p in self.PATHS:
            for form in self.READERS:
                cmd = form.format(p=p)
                with self.subTest(cmd=cmd):
                    self.assertBlocked(cmd)

    def test_home_expanded_absolute_path_blocked(self):
        home = os.path.expanduser("~")
        self.assertBlocked(f"cat {home}/.config/sops/age/keys.txt")
        self.assertBlocked(f"cat {home}/.config/lakehouse/etcd/encryption-config.yaml")

    def test_normalized_protected_directories_blocked(self):
        for cmd in (
            "cat ~/.config/./sops/age/keys.txt",
            "cat ~/.config//lakehouse/etcd/encryption-config.yaml",
            "cat ~/.minikube/./files/var/lib/minikube/certs/x",
            "cat ~/.minikube//files/var/lib/minikube/certs/x",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)

    def test_configured_minikube_home_files_blocked(self):
        with mock.patch.dict(os.environ, {"MINIKUBE_HOME": "/tmp/lh-hook-minikube"}):
            self.assertBlocked(
                "cat /tmp/lh-hook-minikube/files/var/lib/minikube/certs/"
                "encryption-config.yaml"
            )
            self.assertBlocked("cat /tmp/lh-hook-minikube/./files/x")
            self.assertBlocked("cat /tmp/lh-hook-minikube/files")
            self.assertAllowed("cat /tmp/lh-hook-minikube/files-other/x")

    def test_redirections_blocked(self):
        for cmd in (
            "cat < .env.dev",
            "cat <.env.dev",
            "cat<.env.dev",
            "wc -l 0<.env.dev.sops",
            "echo x>.env.dev",
            "while read l; do echo $l; done < .env.dev",
            "echo x > ~/.config/lakehouse/x",
            "echo x >> .env.dev",
            "echo x 2>.env",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd)
        self.assertAllowed("cat<docs/architecture.md")

    def test_flag_values_and_refspecs_naming_secret_paths_blocked(self):
        self.assertBlocked("docker run --env-file=.env.dev alpine")
        self.assertBlocked("git show HEAD:.env.dev")
        self.assertBlocked("tar czf /tmp/k.tgz ~/.config/sops")

    def test_globs_matching_env_files_blocked(self):
        self.assertBlocked("cat .env*")
        self.assertBlocked("cat .e*")
        self.assertBlocked("head .*")

    def test_secret_paths_blocked_after_wrappers_in_chains_and_shells(self):
        self.assertBlockedEverywhere("cat .env.dev.sops")
        self.assertBlockedEverywhere("grep -r x ~/.config/lakehouse/")
        self.assertBlockedEverywhere("cat ~/.minikube/files/etc/x")

    def test_ls_test_stat_and_git_check_ignore_allowed(self):
        for cmd in (
            "ls -la .env.dev.sops",
            "ls ~/.config/sops/age",
            "test -f .env.dev.sops",
            "[ -f ~/.config/lakehouse/etcd/encryption-config.yaml ]",
            "stat .env.dev",
            "git check-ignore .env.dev.sops",
            "git -C /repo check-ignore -q .env.dev",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowedEverywhere(cmd)

    def test_nested_scripts_are_checked_word_by_word(self):
        self.assertBlocked("eval cat .env.dev")
        self.assertBlocked("bash -c 'ls .env.dev; cat .env.dev'")
        self.assertBlocked("bash -c 'echo ok' .env.dev")
        self.assertAllowed("bash -c 'ls .env.dev && echo found'")

    def test_exception_does_not_cover_a_chained_reader(self):
        self.assertBlocked("test -f .env.dev && source .env.dev")
        self.assertBlocked("ls .env.dev; cat .env.dev")

    def test_other_git_commands_naming_env_files_blocked(self):
        self.assertBlocked("git add .env.dev")
        self.assertBlocked("git diff -- .env.dev.sops")

    def test_lookalike_names_allowed(self):
        for cmd in (
            "ls .venv",
            "uv venv .venv",
            "cat env.txt",
            "cat docs/environment.md",
            "cat .sops.yaml",
            "cat ~/.config/git/config",
            "cat ~/.minikube/profiles/dev/config.json",
            "grep -rn secretKeyRef charts/",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)


class SopsAgeTest(SecretGuardTestCase):
    """AC: sops except --version/--help; age -d and age --decrypt."""

    def test_sops_blocked_except_version_and_help(self):
        for cmd in (
            "sops -d .env.dev.sops",
            "sops --decrypt secrets.yaml",
            "sops -e -i x.yaml",
            "sops edit x.yaml",
            "sops exec-env x.yaml 'env'",
            "sops exec-file x.yaml 'cat {}'",
            "sops x.yaml",
            "sops",
            "sops --version --decrypt x",
            "/opt/homebrew/bin/sops -d x",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd, nested=False)

    def test_sops_version_and_help_allowed(self):
        self.assertAllowedEverywhere("sops --version")
        self.assertAllowedEverywhere("sops --help")

    def test_age_decrypt_blocked(self):
        for cmd in (
            "age -d -i key.txt secret.age",
            "age --decrypt -i key.txt secret.age",
            "age -i key.txt -d secret.age",
            "age -decrypt secret.age",
            "age --decrypt=true secret.age",
        ):
            with self.subTest(cmd=cmd):
                self.assertBlockedEverywhere(cmd, nested=False)

    def test_age_encrypt_and_version_allowed(self):
        self.assertAllowed("age --version")
        self.assertAllowed("age -r age1xyz -o out.age in.txt")


class AllowedFormsTest(SecretGuardTestCase):
    """AC: the allowed forms stay allowed, also after wrappers and in chains."""

    def test_kubectl_read_only_forms_allowed(self):
        for cmd in (
            "kubectl get pods -o yaml",
            "kubectl get configmaps -o yaml",
            "kubectl -n lh-ops get configmaps -o json",
            "kubectl describe pod x",
            "kubectl get events",
            "kubectl logs x",
            "kubectl get pods -A",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowedEverywhere(cmd)

    def test_helm_template_and_list_allowed(self):
        self.assertAllowedEverywhere("helm template ci charts/seaweedfs")
        self.assertAllowedEverywhere("helm list -n lh-ops")

    def test_make_secret_targets_allowed(self):
        for cmd in ("make secrets", "make secrets-verify", "make secrets-log-scan"):
            with self.subTest(cmd=cmd):
                self.assertAllowedEverywhere(cmd)

    def test_ls_and_git_check_ignore_on_env_file_allowed(self):
        self.assertAllowedEverywhere("ls -la .env.dev.sops")
        self.assertAllowedEverywhere("git check-ignore .env.dev.sops")


class MakeTargetsNotInspectedTest(SecretGuardTestCase):
    """By design the hook does not look inside make recipes (ADR-0005).

    `make secrets` runs sops on .env.dev.sops, but the hook only sees the words
    `make secrets`. Recipes are guarded by review, by `make secrets` being the
    only decryption path, and by gitleaks, not by this hook.
    """

    def test_make_targets_are_not_inspected(self):
        self.assertAllowed("make secrets")
        self.assertAllowed("make deploy")
        self.assertAllowed("make -C /repo secrets-verify")

    def test_make_arguments_are_still_checked(self):
        # Only the recipe is opaque; arguments on the make line are not.
        self.assertBlocked("make secrets ENV_FILE=.env.dev")


class SubprocessContractTest(unittest.TestCase):
    """A sample of the rules through the real stdin JSON and exit-code contract."""

    def run_cmd(self, command):
        payload = {"tool_input": {"command": command}, "cwd": os.getcwd()}
        return run_hook(HOOK, payload)

    def test_blocked_sample_exits_2(self):
        for cmd in (
            "kubectl get secrets",
            "cat .env.dev.sops",
            "sops -d .env.dev.sops",
            "helm get values x -n lh-ops",
        ):
            with self.subTest(cmd=cmd):
                proc = self.run_cmd(cmd)
                self.assertEqual(proc.returncode, BLOCK, proc.stderr)
                self.assertIn("Blocked by", proc.stderr)

    def test_allowed_sample_exits_0(self):
        for cmd in ("kubectl get pods -o yaml", "make secrets-verify", "ls -la .env"):
            with self.subTest(cmd=cmd):
                proc = self.run_cmd(cmd)
                self.assertEqual(proc.returncode, ALLOW, proc.stderr)


if __name__ == "__main__":
    unittest.main()
