"""CI-safe tests for scripts/cluster-lock.sh and the mk/deploy.mk skeleton (#18).

No cluster is needed. Every test points CLUSTER_LOCK_DIR at a temp dir, so the
real host lock is never touched, and uses short poll/timeout values. Test names
map to the acceptance criteria: concurrent acquires serialise, stale takeover,
re-entrant nesting, release on failure, and deploy/undeploy take the lock.
"""

import contextlib
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCK_SH = REPO_ROOT / "scripts" / "cluster-lock.sh"
BASH = shutil.which("bash")
MAKE = shutil.which("make")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not found")


@pytest.fixture
def lock_env(tmp_path):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("CLUSTER_LOCK_", "MAKE")):
            del env[key]
    env.update(
        CLUSTER_LOCK_DIR=str(tmp_path / "cluster.lock"),
        CLUSTER_LOCK_POLL="0.05",
        CLUSTER_LOCK_TIMEOUT="10",
    )
    return env


def lock_dir(env):
    return Path(env["CLUSTER_LOCK_DIR"])


def run(env, *args, **kwargs):
    return subprocess.run(
        [BASH, str(LOCK_SH), *args],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        **kwargs,
    )


def read_owner(env):
    owner = lock_dir(env) / "owner"
    return dict(
        line.split("=", 1) for line in owner.read_text().splitlines() if "=" in line
    )


def write_owner(env, **fields):
    d = lock_dir(env)
    d.mkdir(parents=True)
    defaults = {
        "holder": "someone",
        "host": "elsewhere",
        "target": "old-target",
        "worktree": "/nowhere",
        "pid": str(os.getpid()),
        "started": str(int(time.time())),
        "started_iso": "2026-01-01T00:00:00Z",
        "token": "old-token",
    }
    defaults.update(fields)
    (d / "owner").write_text("".join(f"{k}={v}\n" for k, v in defaults.items()))


def dead_pid():
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


# --- acquire / release ----------------------------------------------------


def test_acquire_records_owner_and_release_removes_it(lock_env):
    res = run(lock_env, "acquire", "deploy")
    assert res.returncode == 0, res.stderr
    token = res.stdout.strip()
    assert token
    owner = read_owner(lock_env)
    assert owner["target"] == "deploy"
    assert owner["token"] == token
    assert owner["pid"] == str(os.getpid())  # default: the caller ($PPID)
    for key in ("holder", "host", "worktree", "started", "started_iso"):
        assert owner[key], key
    assert owner["worktree"] == str(REPO_ROOT)

    res = run(lock_env, "release", "wrong-token")
    assert res.returncode == 1
    assert "not releasing" in res.stderr
    assert lock_dir(lock_env).is_dir()

    assert run(lock_env, "release", "").returncode == 0  # empty token: no-op
    assert lock_dir(lock_env).is_dir()

    res = run(lock_env, "release", token)
    assert res.returncode == 0, res.stderr
    assert not lock_dir(lock_env).exists()
    assert run(lock_env, "status").stdout.strip() == "free"


def test_release_defaults_to_the_exported_marker(lock_env):
    token = run(lock_env, "acquire", "x").stdout.strip()
    res = run({**lock_env, "CLUSTER_LOCK_HELD": token}, "release")
    assert res.returncode == 0, res.stderr
    assert not lock_dir(lock_env).exists()


def test_lock_path_must_be_absolute_and_end_in_lock(lock_env):
    for bad in ("relative/cluster.lock", "/tmp/not-a-lock-dir", "/"):
        res = run({**lock_env, "CLUSTER_LOCK_DIR": bad}, "status")
        assert res.returncode != 0
        assert "lock path must be absolute" in res.stderr


# --- serialisation and waiting --------------------------------------------


def test_two_concurrent_acquires_serialise(lock_env, tmp_path):
    log = tmp_path / "events.log"
    body = f'echo "start $0" >> {log}; sleep 0.5; echo "end $0" >> {log}'
    procs = [
        subprocess.Popen(
            [BASH, str(LOCK_SH), "with", name, "--", "sh", "-c", body, name],
            env=lock_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for name in ("a", "b")
    ]
    outputs = [p.communicate(timeout=30) for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outputs
    events = log.read_text().split("\n")[:-1]
    assert len(events) == 4
    first, second = events[0].split()[1], events[2].split()[1]
    assert {first, second} == {"a", "b"}
    # No interleaving: each holder finishes before the other starts.
    assert events == [
        f"start {first}",
        f"end {first}",
        f"start {second}",
        f"end {second}",
    ]
    # The second one waited and said who held the lock.
    assert any("waiting up to" in err for _, err in outputs)
    assert not lock_dir(lock_env).exists()


def test_timeout_fails_and_names_the_holder(lock_env, tmp_path):
    # The holder sleeps far longer than any run of this test, so it still holds
    # the lock when the waiter gives up: the result does not depend on how long
    # bash takes to start. The test ends the hold itself. bash runs the TERM
    # trap only after the foreground command ends, so TERM goes to the holder's
    # whole process group (its own session), which stops the sleep at once.
    holder = subprocess.Popen(
        [BASH, str(LOCK_SH), "with", "holder-target", "--", "sleep", "60"],
        env=lock_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        wait_for(lambda: (lock_dir(lock_env) / "owner").exists())
        owner_pid = read_owner(lock_env)["pid"]
        res = run({**lock_env, "CLUSTER_LOCK_TIMEOUT": "1"}, "acquire", "waiter")
        assert res.returncode == 75
        assert "timed out after 1s" in res.stderr
        assert "target 'holder-target'" in res.stderr
        assert f"pid {owner_pid}" in res.stderr
        assert read_owner(lock_env)["target"] == "holder-target"
    finally:
        # The holder may exit between poll() and killpg(); don't let that
        # ProcessLookupError hide a failing assertion above.
        if holder.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(holder.pid, signal.SIGTERM)
        holder.wait(timeout=10)
    # 143 is the TERM trap's exit code: the holder was still holding the lock
    # when signalled (not a normal exit after its command) and released it
    # from that trap.
    assert holder.returncode == 143
    assert not lock_dir(lock_env).exists()


# --- stale takeover -------------------------------------------------------


def test_stale_takeover_dead_pid(lock_env):
    write_owner(lock_env, pid=str(dead_pid()))
    res = run(lock_env, "with", "new", "--", "true")
    assert res.returncode == 0, res.stderr
    assert "WARNING: taking over stale lock" in res.stderr
    assert "is not running" in res.stderr
    assert "target 'old-target'" in res.stderr
    assert not lock_dir(lock_env).exists()


def test_stale_takeover_older_than_default_30_min(lock_env):
    write_owner(lock_env, started=str(int(time.time()) - 31 * 60))
    res = run(lock_env, "acquire", "new")
    assert res.returncode == 0, res.stderr
    assert "WARNING: taking over stale lock" in res.stderr
    assert "CLUSTER_LOCK_STALE_MIN=30" in res.stderr
    assert read_owner(lock_env)["target"] == "new"


def test_live_lock_within_stale_min_is_not_taken_over(lock_env):
    write_owner(lock_env, started=str(int(time.time()) - 31 * 60))
    env = {**lock_env, "CLUSTER_LOCK_STALE_MIN": "60", "CLUSTER_LOCK_TIMEOUT": "1"}
    res = run(env, "acquire", "new")
    assert res.returncode == 75
    assert "WARNING" not in res.stderr
    assert read_owner(lock_env)["target"] == "old-target"


def test_incomplete_lock_without_owner_file_is_taken_over(lock_env):
    lock_dir(lock_env).mkdir(parents=True)
    env = {**lock_env, "CLUSTER_LOCK_INCOMPLETE_SEC": "1"}
    res = run(env, "acquire", "new")
    assert res.returncode == 0, res.stderr
    assert "taking over incomplete lock" in res.stderr
    assert read_owner(lock_env)["target"] == "new"


def test_concurrent_stale_takeover_has_one_winner_at_a_time(lock_env, tmp_path):
    write_owner(lock_env, pid=str(dead_pid()))
    log = tmp_path / "events.log"
    body = f'echo "start $0" >> {log}; sleep 0.3; echo "end $0" >> {log}'
    procs = [
        subprocess.Popen(
            [BASH, str(LOCK_SH), "with", name, "--", "sh", "-c", body, name],
            env=lock_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for name in ("a", "b", "c")
    ]
    assert [p.wait(timeout=30) for p in procs] == [0, 0, 0]
    events = log.read_text().split("\n")[:-1]
    assert len(events) == 6
    for i in range(0, 6, 2):
        name = events[i].split()[1]
        assert events[i : i + 2] == [f"start {name}", f"end {name}"]


# --- re-entrancy ----------------------------------------------------------


def test_reentrant_nesting_reuses_the_lock(lock_env):
    inner = f"{BASH} {LOCK_SH} with inner -- {BASH} {LOCK_SH} held"
    res = run(lock_env, "with", "outer", "--", "sh", "-c", inner)
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("acquired for") == 1
    assert "re-entrant: 'inner' reuses the lock held for 'outer'" in res.stderr
    assert res.stderr.count("released for 'outer'") == 1
    assert not lock_dir(lock_env).exists()


def test_reentrant_acquire_prints_no_token_and_keeps_outer_lock(lock_env):
    script = (
        f'tok="$({BASH} {LOCK_SH} acquire nested)" || exit 1; '
        f'[ -z "$tok" ] || exit 2; '
        f'{BASH} {LOCK_SH} release "$tok" || exit 3; '
        f"{BASH} {LOCK_SH} held || exit 4"
    )
    res = run(lock_env, "with", "outer", "--", "sh", "-c", script)
    assert res.returncode == 0, res.stderr
    assert not lock_dir(lock_env).exists()


def test_foreign_marker_does_not_bypass_the_lock(lock_env):
    write_owner(lock_env)
    env = {
        **lock_env,
        "CLUSTER_LOCK_HELD": "some-other-token",
        "CLUSTER_LOCK_TIMEOUT": "1",
    }
    res = run(env, "with", "x", "--", "true")
    assert res.returncode == 75
    assert run(env, "held").returncode == 1


# --- release on failure ---------------------------------------------------


def test_release_on_command_failure(lock_env):
    res = run(lock_env, "with", "x", "--", "sh", "-c", "exit 7")
    assert res.returncode == 7
    assert "released for 'x'" in res.stderr
    assert not lock_dir(lock_env).exists()


@pytest.mark.parametrize(("signal", "code"), [("TERM", 143), ("INT", 130)])
def test_release_on_signal(lock_env, signal, code):
    res = run(lock_env, "with", "x", "--", "sh", "-c", f"kill -{signal} $PPID")
    assert res.returncode == code
    assert not lock_dir(lock_env).exists()


# --- mk/deploy.mk skeleton ------------------------------------------------


@pytest.fixture
def make_env(lock_env, tmp_path):
    if MAKE is None:
        pytest.skip("make not found")
    fake_helm = tmp_path / "helm"
    calls = tmp_path / "helm.log"
    fake_helm.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    fake_helm.chmod(0o755)
    fake_secrets = tmp_path / "secrets"
    fake_secrets.write_text(
        '#!/bin/sh\n"$CLUSTER_LOCK" held || exit 1\necho "==> secrets: stubbed"\n'
    )
    fake_secrets.chmod(0o755)
    return {
        **lock_env,
        "HELM": str(fake_helm),
        "SECRETS_SCRIPT": str(fake_secrets),
    }, calls


def make(env, *args):
    return subprocess.run(
        [MAKE, "-s", "-C", str(REPO_ROOT), *args],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_deploy_takes_the_lock_and_nested_targets_reuse_it(make_env):
    env, calls = make_env
    # The bootstrap Job flow has its own tests (test_bootstrap.py); here an
    # empty BOOTSTRAP_RELEASE keeps the helm log to the DEPLOY_RELEASES loop.
    res = make(
        env, "deploy", "DEPLOY_RELEASES=a:ops b:storage c:catalog", "BOOTSTRAP_RELEASE="
    )
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("acquired for 'deploy'") == 1
    assert res.stderr.count("acquired for") == 1
    assert "re-entrant: 'secrets' reuses the lock held for 'deploy'" in res.stderr
    assert "re-entrant: 'bootstrap' reuses the lock held for 'deploy'" in res.stderr
    out = res.stdout
    assert out.index("secrets:") < out.index("deploy: a") < out.index("bootstrap:")
    assert calls.read_text().splitlines() == [
        call
        for r, ns in (("a", "ops"), ("b", "storage"), ("c", "catalog"))
        for call in (
            f"dependency build --skip-refresh charts/{r}",
            f"upgrade --install {r} charts/{r} -n lh-{ns} --reset-values --wait --timeout 10m",
        )
    ]
    assert not lock_dir(env).exists()


def test_undeploy_uninstalls_in_reverse_order_with_lh_namespace(make_env):
    env, calls = make_env
    # Empty UNDEPLOY_TEST_PODS: its default entries name releases that are
    # not in this custom list, which undeploy rejects (#74).
    res = make(
        env,
        "undeploy",
        "DEPLOY_RELEASES=a:ops b:storage c:catalog",
        "UNDEPLOY_TEST_PODS=",
    )
    assert res.returncode == 0, res.stderr
    assert "acquired for 'undeploy'" in res.stderr
    # The default BOOTSTRAP_RELEASE goes first: its Job depends on all the
    # others (#11).
    assert calls.read_text().splitlines() == [
        f"uninstall {r} -n lh-{ns} --ignore-not-found --wait"
        for r, ns in (
            ("lakekeeper-bootstrap", "catalog"),
            ("c", "catalog"),
            ("b", "storage"),
            ("a", "ops"),
        )
    ]
    assert not lock_dir(env).exists()


def test_empty_release_list_is_a_noop(make_env):
    env, calls = make_env
    for target in ("deploy", "undeploy"):
        # Pass the empty lists explicitly: the defaults are no longer empty
        # (#8, #11).
        res = make(
            env,
            target,
            "DEPLOY_RELEASES=",
            "BOOTSTRAP_RELEASE=",
            "UNDEPLOY_TEST_PODS=",
        )
        assert res.returncode == 0, res.stderr
        assert f"{target}: no releases in DEPLOY_RELEASES yet" in res.stdout
    assert not calls.exists()


@pytest.mark.parametrize(
    "bad", ["a:Ops", "a:o-ps", "A:ops", "a:b:c", ":ops", "a:", "a"]
)
def test_bad_release_entry_fails_before_any_helm_call(make_env, bad):
    env, calls = make_env
    for target in ("deploy", "undeploy"):
        res = make(env, target, f"DEPLOY_RELEASES=ok:ops {bad}")
        assert res.returncode != 0
        assert "ERROR: bad" in res.stderr
    assert not calls.exists()
    assert not lock_dir(env).exists()


@pytest.mark.parametrize("target", ["deploy", "undeploy", "secrets", "bootstrap"])
def test_cluster_targets_wait_for_a_foreign_holder(make_env, target):
    env, calls = make_env
    write_owner(env)
    res = make({**env, "CLUSTER_LOCK_TIMEOUT": "1"}, target, "DEPLOY_RELEASES=a:ops")
    assert res.returncode != 0
    assert "target 'old-target'" in res.stderr
    assert not calls.exists()


@pytest.mark.parametrize(
    "target", ["deploy-locked", "undeploy-locked", "secrets-locked", "bootstrap-locked"]
)
def test_internal_targets_refuse_to_run_without_the_lock(make_env, target):
    env, calls = make_env
    res = make(env, target, "DEPLOY_RELEASES=a:ops")
    assert res.returncode != 0
    assert "is internal" in res.stderr
    assert not calls.exists()
