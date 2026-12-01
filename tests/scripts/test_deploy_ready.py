"""CI-safe tests for the DEPLOY_READY wait loop in mk/deploy.mk (#46).

No cluster is needed. `make deploy` runs with stubbed HELM, KUBECTL and
SECRETS_SCRIPT commands. The helm and kubectl stubs append their arguments to
one shared log, so the test sees the order of every call. CLUSTER_LOCK_DIR
points at a temp dir, so the real host lock is never touched.

Test names map to the acceptance criteria of #46:
- the wait runs only for the matching release, in its lh-<ns> namespace;
- the wait runs right after that release's install and before the next one;
- a failing wait fails `make deploy` and installs no later release;
- a release without a DEPLOY_READY entry gets no wait.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKE = shutil.which("make")

pytestmark = pytest.mark.skipif(
    MAKE is None or shutil.which("bash") is None, reason="make or bash not found"
)

RELEASES = "a:ops b:storage c:catalog"


@pytest.fixture
def deploy_env(tmp_path):
    """Env for `make deploy` with logging helm/kubectl stubs; returns (env, log)."""
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("CLUSTER_LOCK_", "MAKE", "FAKE_KUBECTL_")):
            del env[key]
    log = tmp_path / "calls.log"
    fake_helm = tmp_path / "helm"
    fake_helm.write_text(f'#!/bin/sh\necho "helm $*" >> "{log}"\n')
    fake_kubectl = tmp_path / "kubectl"
    fake_kubectl.write_text(
        f'#!/bin/sh\necho "kubectl $*" >> "{log}"\nexit "${{FAKE_KUBECTL_EXIT:-0}}"\n'
    )
    fake_secrets = tmp_path / "secrets"
    fake_secrets.write_text('#!/bin/sh\necho "==> secrets: stubbed"\n')
    for stub in (fake_helm, fake_kubectl, fake_secrets):
        stub.chmod(0o755)
    env.update(
        CLUSTER_LOCK_DIR=str(tmp_path / "cluster.lock"),
        CLUSTER_LOCK_POLL="0.05",
        CLUSTER_LOCK_TIMEOUT="10",
        HELM=str(fake_helm),
        KUBECTL=str(fake_kubectl),
        SECRETS_SCRIPT=str(fake_secrets),
    )
    return env, log


def make_deploy(env, *overrides):
    # These tests cover the DEPLOY_READY loop only. An empty BOOTSTRAP_RELEASE
    # keeps the bootstrap Job's helm/kubectl calls out of the log; that flow
    # has its own tests in test_bootstrap.py (#11).
    return subprocess.run(
        [MAKE, "-s", "-C", str(REPO_ROOT), "deploy", "BOOTSTRAP_RELEASE=", *overrides],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


def install(rel, ns):
    return [
        f"helm dependency build --skip-refresh charts/{rel}",
        f"helm upgrade --install {rel} charts/{rel} -n lh-{ns} --reset-values --wait --timeout 10m",
    ]


def wait(ns, resource):
    return f"kubectl -n lh-{ns} wait --for=condition=Ready {resource} --timeout 10m"


def test_wait_runs_only_for_matching_release_in_its_lh_namespace(deploy_env):
    env, log = deploy_env
    res = make_deploy(env, f"DEPLOY_RELEASES={RELEASES}", "DEPLOY_READY=b=cluster/bee")
    assert res.returncode == 0, res.stderr
    waits = [c for c in calls(log) if c.startswith("kubectl ")]
    assert waits == [wait("storage", "cluster/bee")]
    assert "==> deploy: waiting for cluster/bee Ready in lh-storage" in res.stdout


def test_wait_runs_right_after_its_install_and_before_the_next_install(deploy_env):
    env, log = deploy_env
    res = make_deploy(env, f"DEPLOY_RELEASES={RELEASES}", "DEPLOY_READY=b=cluster/bee")
    assert res.returncode == 0, res.stderr
    assert calls(log) == [
        *install("a", "ops"),
        *install("b", "storage"),
        wait("storage", "cluster/bee"),
        *install("c", "catalog"),
    ]
    assert "bootstrap:" in res.stdout


def test_each_entry_waits_after_its_own_release(deploy_env):
    env, log = deploy_env
    res = make_deploy(
        env,
        f"DEPLOY_RELEASES={RELEASES}",
        "DEPLOY_READY=c=cluster/sea a=deployment/ay",
    )
    assert res.returncode == 0, res.stderr
    assert calls(log) == [
        *install("a", "ops"),
        wait("ops", "deployment/ay"),
        *install("b", "storage"),
        *install("c", "catalog"),
        wait("catalog", "cluster/sea"),
    ]


def test_failing_wait_fails_deploy_and_installs_no_later_release(deploy_env):
    env, log = deploy_env
    res = make_deploy(
        {**env, "FAKE_KUBECTL_EXIT": "1"},
        f"DEPLOY_RELEASES={RELEASES}",
        "DEPLOY_READY=b=cluster/bee",
    )
    assert res.returncode != 0
    assert calls(log) == [
        *install("a", "ops"),
        *install("b", "storage"),
        wait("storage", "cluster/bee"),
    ]
    assert "deploy: c" not in res.stdout
    assert "bootstrap:" not in res.stdout
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


def test_release_without_deploy_ready_entry_gets_no_wait(deploy_env):
    env, log = deploy_env
    res = make_deploy(env, f"DEPLOY_RELEASES={RELEASES}", "DEPLOY_READY=")
    assert res.returncode == 0, res.stderr
    assert calls(log) == [
        *install("a", "ops"),
        *install("b", "storage"),
        *install("c", "catalog"),
    ]


def test_entry_matches_the_release_name_exactly_not_a_prefix(deploy_env):
    env, log = deploy_env
    res = make_deploy(
        env, "DEPLOY_RELEASES=bb:ops b2:storage", "DEPLOY_READY=b=cluster/bee"
    )
    assert res.returncode == 0, res.stderr
    assert not [c for c in calls(log) if c.startswith("kubectl ")]


def test_default_config_waits_for_postgres_cluster_after_postgres_install(
    deploy_env,
):
    env, log = deploy_env
    res = make_deploy(env)
    assert res.returncode == 0, res.stderr
    # Other releases may gain entries later; only the postgres one is pinned here.
    log_calls = calls(log)
    pg_wait = wait("storage", "cluster/postgres")
    assert log_calls.count(pg_wait) == 1
    i = log_calls.index(pg_wait)
    assert log_calls[i - 1] == install("postgres", "storage")[1]
