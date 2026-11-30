"""CI-safe tests for the UNDEPLOY_TEST_PODS delete loop in mk/deploy.mk (#60).

No cluster is needed. `make undeploy` runs with stubbed HELM and KUBECTL
commands that append their arguments to one shared log, so the tests see the
order of every call. CLUSTER_LOCK_DIR points at a temp dir, so the real host
lock is never touched.

Test names map to the acceptance criteria of #60:
- the default entry deletes postgres-check in lh-catalog once, right after
  the postgres uninstall in lh-storage;
- a release without a matching entry gets no kubectl delete;
- two entries for one release both run, in list order, after its uninstall;
- a bad namespace fails `make undeploy` before any helm or kubectl call;
- every kubectl call uses `-n lh-<ns>` with <ns> in [a-z]+;
- a failing kubectl delete fails `make undeploy`.
"""

import os
import re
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
KUBECTL_NS = re.compile(r"^kubectl -n lh-[a-z]+ ")


@pytest.fixture
def undeploy_env(tmp_path):
    """Env for `make undeploy` with logging helm/kubectl stubs; returns (env, log)."""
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
    for stub in (fake_helm, fake_kubectl):
        stub.chmod(0o755)
    env.update(
        CLUSTER_LOCK_DIR=str(tmp_path / "cluster.lock"),
        CLUSTER_LOCK_POLL="0.05",
        CLUSTER_LOCK_TIMEOUT="10",
        HELM=str(fake_helm),
        KUBECTL=str(fake_kubectl),
    )
    return env, log


def make_undeploy(env, *overrides):
    return subprocess.run(
        [MAKE, "-s", "-C", str(REPO_ROOT), "undeploy", *overrides],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def make_undeploy_list(env, test_pods, **extra_env):
    # An empty BOOTSTRAP_RELEASE keeps the bootstrap release out of the log;
    # its uninstall order is covered in test_cluster_lock.py.
    return make_undeploy(
        {**env, **extra_env},
        "BOOTSTRAP_RELEASE=",
        f"DEPLOY_RELEASES={RELEASES}",
        f"UNDEPLOY_TEST_PODS={test_pods}",
    )


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


def kubectl_calls(log):
    return [c for c in calls(log) if c.startswith("kubectl ")]


def uninstall(rel, ns):
    return f"helm uninstall {rel} -n lh-{ns} --ignore-not-found --wait"


def delete_pod(ns, pod):
    return f"kubectl -n lh-{ns} delete pod {pod} --ignore-not-found --wait"


def assert_kubectl_uses_lh_namespace(log):
    for call in kubectl_calls(log):
        assert KUBECTL_NS.match(call), call


def test_default_entry_deletes_postgres_check_once_after_postgres_uninstall(
    undeploy_env,
):
    env, log = undeploy_env
    res = make_undeploy(env)
    assert res.returncode == 0, res.stderr
    log_calls = calls(log)
    pg_delete = delete_pod("catalog", "postgres-check")
    assert log_calls.count(pg_delete) == 1
    i = log_calls.index(pg_delete)
    assert log_calls[i - 1] == uninstall("postgres", "storage")
    assert "==> undeploy: test pod postgres-check from lh-catalog" in res.stdout
    assert_kubectl_uses_lh_namespace(log)
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


def test_release_without_matching_entry_gets_no_kubectl_delete(undeploy_env):
    env, log = undeploy_env
    res = make_undeploy_list(env, "")
    assert res.returncode == 0, res.stderr
    assert calls(log) == [
        uninstall("c", "catalog"),
        uninstall("b", "storage"),
        uninstall("a", "ops"),
    ]


def test_entry_runs_only_after_its_own_release(undeploy_env):
    env, log = undeploy_env
    res = make_undeploy_list(env, "b=catalog/bee")
    assert res.returncode == 0, res.stderr
    assert calls(log) == [
        uninstall("c", "catalog"),
        uninstall("b", "storage"),
        delete_pod("catalog", "bee"),
        uninstall("a", "ops"),
    ]
    assert_kubectl_uses_lh_namespace(log)


def test_entry_matches_the_release_name_exactly_not_a_prefix(undeploy_env):
    env, log = undeploy_env
    res = make_undeploy(
        env,
        "BOOTSTRAP_RELEASE=",
        "DEPLOY_RELEASES=bb:ops b2:storage",
        "UNDEPLOY_TEST_PODS=b=catalog/bee",
    )
    assert res.returncode == 0, res.stderr
    assert kubectl_calls(log) == []


def test_two_entries_for_one_release_run_in_list_order_after_its_uninstall(
    undeploy_env,
):
    env, log = undeploy_env
    res = make_undeploy_list(env, "b=catalog/second-pod a=ops/ay b=ops/first-pod")
    assert res.returncode == 0, res.stderr
    assert calls(log) == [
        uninstall("c", "catalog"),
        uninstall("b", "storage"),
        delete_pod("catalog", "second-pod"),
        delete_pod("ops", "first-pod"),
        uninstall("a", "ops"),
        delete_pod("ops", "ay"),
    ]
    assert_kubectl_uses_lh_namespace(log)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("c=/bee", id="empty"),
        pytest.param("c=Catalog/bee", id="uppercase"),
        pytest.param("c=cat-alog/bee", id="hyphen"),
        pytest.param("c=lh-catalog/bee", id="lh-prefixed"),
        pytest.param(
            "c=cat/alog/bee",
            id="slash",
            marks=pytest.mark.xfail(
                strict=True,
                reason=(
                    "mk/deploy.mk takes the namespace up to the first '/' and "
                    "the rest as the pod name, so 'cat/alog' is accepted as "
                    "lh-cat plus pod 'alog/bee'; follow-up issue for "
                    "platform-engineer"
                ),
            ),
        ),
    ],
)
def test_bad_namespace_fails_undeploy_before_any_helm_or_kubectl_call(
    undeploy_env, bad
):
    env, log = undeploy_env
    # The bad entry is last and targets the first release uninstalled (c is
    # last in DEPLOY_RELEASES), so a late check would show up as calls.
    res = make_undeploy_list(env, f"a=ops/ay {bad}")
    assert res.returncode != 0
    assert "bad UNDEPLOY_TEST_PODS entry" in res.stderr
    assert calls(log) == []
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("c=catalog", id="no-slash"),
        pytest.param("catalog/bee", id="no-equals"),
        pytest.param("c=catalog/", id="empty-pod"),
    ],
)
@pytest.mark.xfail(
    strict=True,
    reason=(
        "mk/deploy.mk checks only the namespace part: an entry without '=' is "
        "ignored, one without '/' deletes a pod named after the whole entry, "
        "and an empty pod name reaches kubectl; follow-up issue for "
        "platform-engineer"
    ),
)
def test_malformed_entry_fails_undeploy_before_any_helm_or_kubectl_call(
    undeploy_env, bad
):
    env, log = undeploy_env
    res = make_undeploy_list(env, bad)
    assert res.returncode != 0
    assert "bad UNDEPLOY_TEST_PODS entry" in res.stderr
    assert calls(log) == []


@pytest.mark.parametrize(
    "test_pods",
    [
        "a=ops/ay",
        "c=catalog/sea b=storage/bee a=ops/ay",
        "b=catalog/one b=ops/two",
    ],
)
def test_every_kubectl_call_uses_lh_namespace(undeploy_env, test_pods):
    env, log = undeploy_env
    res = make_undeploy_list(env, test_pods)
    assert res.returncode == 0, res.stderr
    assert len(kubectl_calls(log)) == len(test_pods.split())
    assert_kubectl_uses_lh_namespace(log)


def test_failing_kubectl_delete_fails_undeploy_and_uninstalls_no_later_release(
    undeploy_env,
):
    env, log = undeploy_env
    res = make_undeploy_list(env, "b=catalog/bee", FAKE_KUBECTL_EXIT="1")
    assert res.returncode != 0
    assert calls(log) == [
        uninstall("c", "catalog"),
        uninstall("b", "storage"),
        delete_pod("catalog", "bee"),
    ]
    assert "undeploy: a from" not in res.stdout
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()
