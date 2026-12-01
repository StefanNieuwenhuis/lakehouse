"""CI-safe tests for the `make bootstrap` Job flow in mk/deploy.mk (#11).

No cluster is needed. HELM and KUBECTL are stubs that append their arguments
to one shared log. The helm stub answers `history` with FAKE_HISTORY, by
default revision 7, so the Job is lakekeeper-bootstrap-7. The kubectl stub
answers `get job` with FAKE_JOB_CONDS and `logs` with a fixed line (or fails
when FAKE_LOGS_EXIT is set). CLUSTER_LOCK_DIR points at a temp dir, so the
real host lock is never touched.

Test names map to the acceptance criteria of #11:
- Job Complete: exit 0 and the Job's logs are printed;
- Job Failed or not finished in time: non-zero, and the logs are still printed;
- bootstrap takes the cluster lock, and `deploy` runs it last under its own
  lock (re-entrant), so a failed bootstrap fails `make deploy`.
And from #67: a helm history without a revision (read with the pinned jq)
fails with the existing `no revision` error and waits for no Job.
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

JOB = "lakekeeper-bootstrap-7"
LOG_LINE = "bootstrap-job: warehouse lakehouse already exists"
HISTORY = '[{"revision":7,"status":"deployed","chart":"lakekeeper-bootstrap-0.1.0"}]'

UPGRADE = (
    "helm upgrade --install lakekeeper-bootstrap charts/lakekeeper-bootstrap"
    " -n lh-catalog --reset-values --timeout 2m"
)
HISTORY_CALL = "helm history lakekeeper-bootstrap -n lh-catalog --max 1 -o json"
LOGS_CALL = f"kubectl -n lh-catalog logs job/{JOB} --all-containers"


@pytest.fixture
def boot_env(tmp_path):
    """Env for `make bootstrap` with logging helm/kubectl stubs; returns (env, log)."""
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("CLUSTER_LOCK_", "MAKE", "FAKE_")):
            del env[key]
    log = tmp_path / "calls.log"
    fake_helm = tmp_path / "helm"
    fake_helm.write_text(
        f'#!/bin/sh\necho "helm $*" >> "{log}"\n'
        '[ "$1" = history ] && printf \'%s\\n\' "$FAKE_HISTORY"\nexit 0\n'
    )
    fake_kubectl = tmp_path / "kubectl"
    fake_kubectl.write_text(
        f'#!/bin/sh\necho "kubectl $*" >> "{log}"\n'
        'case "$3" in\n'
        '  get) [ "$4" = job ] && printf "%s" "$FAKE_JOB_CONDS" ;;\n'
        f'  logs) [ -n "$FAKE_LOGS_EXIT" ] && exit "$FAKE_LOGS_EXIT"; echo "{LOG_LINE}" ;;\n'
        "esac\nexit 0\n"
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
        FAKE_JOB_CONDS="Complete",
        FAKE_HISTORY=HISTORY,
    )
    return env, log


def make(env, *args):
    return subprocess.run(
        [MAKE, "-s", "-C", str(REPO_ROOT), *args],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


def test_job_complete_exits_zero_and_prints_logs(boot_env):
    env, log = boot_env
    # Kubernetes >= 1.31 also sets SuccessCriteriaMet next to Complete.
    res = make({**env, "FAKE_JOB_CONDS": "SuccessCriteriaMet Complete"}, "bootstrap")
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("acquired for 'bootstrap'") == 1
    assert LOG_LINE in res.stdout
    assert f"==> bootstrap: job/{JOB} Complete" in res.stdout
    log_calls = calls(log)
    assert log_calls[:2] == [UPGRADE, HISTORY_CALL]
    assert f"kubectl -n lh-catalog get job {JOB}" in log_calls[2]
    assert log_calls[3:] == [LOGS_CALL]
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


def test_job_failed_exits_nonzero_and_still_prints_logs(boot_env):
    env, log = boot_env
    res = make({**env, "FAKE_JOB_CONDS": "FailureTarget Failed"}, "bootstrap")
    assert res.returncode != 0
    assert LOG_LINE in res.stdout
    assert f"ERROR: bootstrap: job/{JOB} Failed" in res.stderr
    assert calls(log)[-1] == LOGS_CALL
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


def test_job_not_finished_in_time_exits_nonzero_and_still_prints_logs(boot_env):
    env, log = boot_env
    # BOOTSTRAP_TIMEOUT=0 skips the poll loop, so no real 2s sleep runs.
    res = make({**env, "FAKE_JOB_CONDS": ""}, "bootstrap", "BOOTSTRAP_TIMEOUT=0")
    assert res.returncode != 0
    assert LOG_LINE in res.stdout
    assert f"ERROR: bootstrap: job/{JOB} did not finish within 0s" in res.stderr
    assert calls(log)[-1] == LOGS_CALL


def test_unreadable_logs_list_the_job_pods_instead(boot_env):
    env, log = boot_env
    res = make({**env, "FAKE_JOB_CONDS": "Failed", "FAKE_LOGS_EXIT": "1"}, "bootstrap")
    assert res.returncode != 0
    assert calls(log)[-2:] == [
        LOGS_CALL,
        f"kubectl -n lh-catalog get pods -l batch.kubernetes.io/job-name={JOB} -o wide",
    ]


def test_deploy_runs_bootstrap_last_and_reuses_its_lock(boot_env):
    env, log = boot_env
    res = make(env, "deploy", "DEPLOY_RELEASES=a:ops", "DEPLOY_READY=")
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("acquired for") == 1
    assert "re-entrant: 'bootstrap' reuses the lock held for 'deploy'" in res.stderr
    log_calls = calls(log)
    assert log_calls[:3] == [
        "helm dependency build --skip-refresh charts/a",
        "helm upgrade --install a charts/a -n lh-ops --reset-values --wait --timeout 10m",
        UPGRADE,
    ]
    assert log_calls[-1] == LOGS_CALL
    assert res.stdout.index("deploy: a") < res.stdout.index("bootstrap:")
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


def test_failed_bootstrap_fails_deploy_and_releases_the_lock(boot_env):
    env, _ = boot_env
    res = make(
        {**env, "FAKE_JOB_CONDS": "Failed"},
        "deploy",
        "DEPLOY_RELEASES=a:ops",
        "DEPLOY_READY=",
    )
    assert res.returncode != 0
    assert LOG_LINE in res.stdout
    assert f"job/{JOB} Failed" in res.stderr
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()


@pytest.mark.parametrize(
    "history",
    ["[]", '[{"status":"deployed","chart":"lakekeeper-bootstrap-0.1.0"}]', ""],
    ids=["empty-list", "no-revision-field", "no-output"],
)
def test_helm_history_without_revision_fails_with_no_revision_error(boot_env, history):
    env, log = boot_env
    res = make({**env, "FAKE_HISTORY": history}, "bootstrap")
    assert res.returncode != 0
    assert (
        "ERROR: bootstrap: no revision for release lakekeeper-bootstrap" in res.stderr
    )
    assert calls(log) == [UPGRADE, HISTORY_CALL]
    assert not Path(env["CLUSTER_LOCK_DIR"]).exists()
