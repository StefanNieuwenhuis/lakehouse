"""CI-safe tests for tests/smoke/secrets_log_scan.sh (issue #12, ADR-0005).

Runs the real script with stub `sops`, `kubectl` and cluster lock on PATH,
so no cluster and no real credentials are involved. Proves that the scan:
- fails (exit 1) on any value match and names only the matching key;
- never prints a value or a matching log line;
- scans init containers and the previous instance of restarted containers;
- fails when a started container's logs can't be read;
- passes (exit 0) on clean logs, and refuses to run without the lock.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCAN = REPO / "tests" / "smoke" / "secrets_log_scan.sh"

# Dummy values only; never real credentials.
VALUES = {
    "DUMMY_ACCESS_KEY": "AKDUMMY0123456789XYZ",
    "DUMMY_PASSWORD": "f00dfeedcafe1234deadbeef5678",
}

SOPS_STUB = """#!/bin/sh
case "$1" in
  --version) echo "sops 3.13.3 (latest)"; exit 0 ;;
  decrypt) printf '%s\\n' "$STUB_PLAIN"; exit 0 ;;
esac
exit 1
"""

KUBECTL_STUB = r"""#!/usr/bin/env python3
import json, os, sys
pods = json.loads(os.environ["STUB_PODS"])
args = sys.argv[1:]
if args[:2] == ["--context", "dev"]:
    args = args[2:]
def opt(name):
    return args[args.index(name) + 1] if name in args else None
ns = opt("-n")
if args[:2] == ["get", "pods"]:
    if "-l" in args:
        job = opt("-l").split("=", 1)[1]
        names = [p for p, d in pods.get(ns, {}).items() if d.get("job") == job]
    else:
        names = list(pods.get(ns, {}))
    print("\n".join(names))
elif args[:2] == ["get", "pod"]:
    d = pods[ns][args[2]]
    print("\n".join(" ".join(map(str, c)) for c in d["containers"]))
elif args[:2] == ["get", "jobs"]:
    print("\n".join(json.loads(os.environ.get("STUB_JOBS", "{}")).get(ns, [])))
elif args[0] == "logs":
    key = opt("-c") + (":previous" if "--previous" in args else "")
    logs = pods[ns][args[3]]["logs"]
    if key not in logs:
        sys.exit(1)
    sys.stdout.write(logs[key])
else:
    sys.exit(3)
"""

LOCK_STUB = """#!/bin/sh
[ "$1" = held ] && [ "${STUB_LOCK_HELD:-1}" = 1 ]
"""


def write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def scan_env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    write_exec(bindir / "sops", SOPS_STUB)
    write_exec(bindir / "kubectl", KUBECTL_STUB)
    write_exec(tmp_path / "lock.sh", LOCK_STUB)
    creds = tmp_path / "creds.sops"
    creds.write_text("ciphertext placeholder\n")
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SOPS_", "SECRETS_", "SCAN_"))
    }
    base.update(
        PATH=f"{bindir}:{os.environ['PATH']}",
        SOPS_VERSION="3.13.3",
        KUBE_CONTEXT="dev",
        CLUSTER_LOCK=str(tmp_path / "lock.sh"),
        SECRETS_ENV_FILE=str(creds),
        SOPS_AGE_KEY_FILE=str(tmp_path / "keys.txt"),
        SCAN_NAMESPACES="lh-storage lh-ops",
        STUB_PLAIN="\n".join(f"{k}={v}" for k, v in VALUES.items()),
    )
    return base


def run_scan(env: dict, pods: dict, jobs: dict | None = None, **extra: str):
    env = {
        **env,
        "STUB_PODS": json.dumps(pods),
        "STUB_JOBS": json.dumps(jobs or {}),
        **extra,
    }
    return subprocess.run(
        ["bash", str(SCAN)],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        check=False,
    )


def assert_no_values(res: subprocess.CompletedProcess) -> None:
    for value in VALUES.values():
        assert value not in res.stdout
        assert value not in res.stderr


def clean_pod(**logs: str) -> dict:
    return {
        "containers": [["main", 0, "started"]],
        "logs": {"main": "starting\nready\n", **logs},
    }


def test_clean_logs_pass(scan_env):
    pods = {
        "lh-storage": {"seaweedfs-s3": clean_pod()},
        "lh-ops": {"smoke-phase1-x": {**clean_pod(), "job": "smoke-phase1"}},
    }
    res = run_scan(scan_env, pods, jobs={"lh-ops": ["smoke-phase1"]})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS lh-storage/seaweedfs-s3 (1 log streams)" in res.stdout
    assert "JOB  lh-ops/job/smoke-phase1: 1 pod(s), scanned above" in res.stdout
    assert "secrets-log-scan: PASS, 2 pods" in res.stdout
    assert_no_values(res)


def test_planted_value_fails_and_names_only_the_key(scan_env):
    leak = f"config loaded password={VALUES['DUMMY_PASSWORD']}\n"
    pods = {
        "lh-storage": {"ok": clean_pod()},
        "lh-ops": {
            "planted": {"containers": [["main", 0, "started"]], "logs": {"main": leak}}
        },
    }
    res = run_scan(scan_env, pods)
    assert res.returncode == 1
    assert (
        "FAIL lh-ops/planted (1 log streams): matching keys: DUMMY_PASSWORD"
        in res.stdout
    )
    assert "PASS lh-storage/ok" in res.stdout
    assert "config loaded" not in res.stdout + res.stderr
    assert_no_values(res)


def test_value_in_init_container_logs_is_found(scan_env):
    pod = {
        "containers": [["init", 0, "started"], ["main", 0, "started"]],
        "logs": {"init": VALUES["DUMMY_ACCESS_KEY"], "main": "fine"},
    }
    res = run_scan(scan_env, {"lh-ops": {"p": pod}})
    assert res.returncode == 1
    assert "matching keys: DUMMY_ACCESS_KEY" in res.stdout
    assert_no_values(res)


def test_value_in_previous_container_logs_is_found(scan_env):
    pod = {
        "containers": [["main", 2, "started"]],
        "logs": {
            "main": "clean restart",
            "main:previous": "crash " + VALUES["DUMMY_ACCESS_KEY"],
        },
    }
    res = run_scan(scan_env, {"lh-ops": {"p": pod}})
    assert res.returncode == 1
    assert (
        "FAIL lh-ops/p (2 log streams): matching keys: DUMMY_ACCESS_KEY" in res.stdout
    )
    assert_no_values(res)


def test_unreadable_logs_of_started_container_fail(scan_env):
    pod = {"containers": [["main", 0, "started"]], "logs": {}}
    res = run_scan(scan_env, {"lh-ops": {"p": pod}})
    assert res.returncode == 1
    assert "FAIL lh-ops/p (0 log streams): unreadable logs: main" in res.stdout


def test_waiting_container_without_restarts_is_skipped(scan_env):
    pod = {"containers": [["main", 0, "waiting"]], "logs": {}}
    res = run_scan(scan_env, {"lh-ops": {"p": pod}})
    assert res.returncode == 0
    assert "PASS lh-ops/p (0 log streams)" in res.stdout


def test_job_without_pods_is_noted(scan_env):
    res = run_scan(scan_env, {"lh-ops": {}}, jobs={"lh-ops": ["old-job"]})
    assert res.returncode == 0
    assert "NOTE lh-ops/job/old-job: no pods left, no logs to scan" in res.stdout


def test_refuses_to_run_without_the_cluster_lock(scan_env):
    res = run_scan(scan_env, {}, STUB_LOCK_HELD="0")
    assert res.returncode == 2
    assert "must run under the cluster lock" in res.stderr


def test_wrong_sops_version_is_rejected(scan_env):
    res = run_scan(scan_env, {}, SOPS_VERSION="9.9.9")
    assert res.returncode == 2
    assert "sops 9.9.9 is required" in res.stderr


def test_planted_dummy_values_file_is_searched_too(scan_env, tmp_path):
    planted = tmp_path / "planted-values.txt"
    planted.write_text("PLANTED_DUMMY=plantedDummy0123456789\n")
    pod = {
        "containers": [["main", 0, "started"]],
        "logs": {"main": "x plantedDummy0123456789 y"},
    }
    res = run_scan(
        scan_env, {"lh-ops": {"planted": pod}}, SCAN_EXTRA_VALUES_FILE=str(planted)
    )
    assert res.returncode == 1
    assert (
        "FAIL lh-ops/planted (1 log streams): matching keys: PLANTED_DUMMY"
        in res.stdout
    )
    assert "plantedDummy0123456789" not in res.stdout + res.stderr


def test_planted_values_file_must_hold_only_planted_keys(scan_env, tmp_path):
    planted = tmp_path / "planted-values.txt"
    planted.write_text("PLANTED_DUMMY=abc\nS3_SECRET_ACCESS_KEY=xyz\n")
    res = run_scan(scan_env, {}, SCAN_EXTRA_VALUES_FILE=str(planted))
    assert res.returncode == 2
    assert "must start with PLANTED_" in res.stderr
