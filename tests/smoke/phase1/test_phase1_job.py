"""CI-safe checks of the Phase 1 smoke Job, image and script (issue #12).

Renders the Job with `make smoke-phase1-render` (no cluster) and checks the
static parts of the acceptance criteria. The live behaviour is proven by
`make smoke-phase1` against the cluster.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
PHASE1 = Path(__file__).resolve().parent
SCRIPT = (PHASE1 / "phase1_smoke.py").read_text()


def render(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("MAKE")}
    run_env.pop("PYICEBERG_MAX_WORKERS", None)
    run_env.pop("SMOKE_WAREHOUSE", None)
    run_env.update(env or {})
    return subprocess.run(
        ["make", "--no-print-directory", "-C", str(REPO), "smoke-phase1-render", *args],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )


def job(*args: str, env: dict[str, str] | None = None) -> dict:
    res = render(*args, env=env)
    assert res.returncode == 0, res.stderr
    return yaml.safe_load(res.stdout)


def container(doc: dict) -> dict:
    (c,) = doc["spec"]["template"]["spec"]["containers"]
    return c


def env_of(doc: dict) -> dict[str, str]:
    return {e["name"]: e["value"] for e in container(doc)["env"]}


def test_job_runs_in_lh_ops_without_retries():
    doc = job()
    assert doc["kind"] == "Job"
    assert doc["metadata"]["namespace"] == "lh-ops"
    assert doc["spec"]["backoffLimit"] == 0
    assert doc["spec"]["template"]["spec"]["restartPolicy"] == "Never"


def test_job_references_no_secrets():
    doc = job()
    text = yaml.safe_dump(doc)
    for word in (
        "secretKeyRef",
        "secretRef",
        "envFrom",
        "secret:",
        "serviceAccountName",
    ):
        assert word not in text, word
    assert doc["spec"]["template"]["spec"]["automountServiceAccountToken"] is False
    assert all("value" in e and "valueFrom" not in e for e in container(doc)["env"])


def test_job_reaches_lakekeeper_by_full_dns_name():
    uri = env_of(job())["SMOKE_CATALOG_URI"]
    assert uri == "http://lakekeeper.lh-catalog.svc.cluster.local:8181/catalog"


def test_image_is_content_hash_tagged_and_never_pulled():
    c = container(job())
    assert re.fullmatch(r"lakehouse/smoke-phase1:[0-9a-f]{16}", c["image"])
    assert c["imagePullPolicy"] == "Never"


def test_resources_fit_the_smoke_job_budget():
    res = container(job())["resources"]
    assert res["limits"] == {"cpu": "1", "memory": "1Gi"}
    assert res["requests"] == {"cpu": "250m", "memory": "512Mi"}


def test_max_workers_defaults_to_1():
    assert env_of(job())["PYICEBERG_MAX_WORKERS"] == "1"


def test_max_workers_override_reaches_pod_env():
    assert env_of(job("PYICEBERG_MAX_WORKERS=8"))["PYICEBERG_MAX_WORKERS"] == "8"


def test_max_workers_from_environment_is_ignored():
    doc = job(env={"PYICEBERG_MAX_WORKERS": "8"})
    assert env_of(doc)["PYICEBERG_MAX_WORKERS"] == "1"


@pytest.mark.parametrize("bad", ["0", "", "x", "1;id", "$(shell id)", "-1", "08"])
def test_max_workers_override_must_be_positive_integer(bad):
    res = render(f"PYICEBERG_MAX_WORKERS={bad}")
    assert res.returncode != 0
    assert "PYICEBERG_MAX_WORKERS must be a positive integer" in res.stderr


def test_warehouse_defaults_and_override():
    assert env_of(job())["SMOKE_WAREHOUSE"] == "lakehouse"
    assert (
        env_of(job("SMOKE_WAREHOUSE=no-such-warehouse"))["SMOKE_WAREHOUSE"]
        == "no-such-warehouse"
    )
    assert render("SMOKE_WAREHOUSE=a|b").returncode != 0


def test_dockerfile_pins_python_312_by_digest_and_uses_uv_sync_frozen():
    text = (PHASE1 / "Dockerfile").read_text()
    froms = re.findall(r"^FROM (\S+)", text, re.MULTILINE)
    assert froms, "no FROM lines"
    assert all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms), froms
    assert any(f.startswith("docker.io/library/python:3.12.") for f in froms)
    assert "uv sync --frozen" in text
    assert "pip install" not in text


def test_pyiceberg_pinned_with_pyarrow_and_s3fs_in_lockfile():
    pyproject = (PHASE1 / "pyproject.toml").read_text()
    assert '"pyiceberg[pyarrow,s3fs]==0.12.0"' in pyproject
    lock = (PHASE1 / "uv.lock").read_text()
    for pkg in ("pyiceberg", "pyarrow", "s3fs", "fsspec"):
        assert f'name = "{pkg}"' in lock, pkg


def test_script_sets_fsspec_fileio_with_remote_signing_explicitly():
    assert '"pyiceberg.io.fsspec.FsspecFileIO"' in SCRIPT
    assert '"py-io-impl": FSSPEC_FILE_IO' in SCRIPT
    assert '"header.X-Iceberg-Access-Delegation": "remote-signing"' in SCRIPT


def test_script_drops_through_lakekeeper_only():
    assert "catalog.purge_table(" in SCRIPT
    assert "catalog.drop_namespace(" in SCRIPT
    # FileIO.delete() and s3fs rm can't be remote-signed (ADR-0005 amendment).
    called = {
        node.func.attr
        for node in ast.walk(ast.parse(SCRIPT))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    forbidden = {"delete", "rm", "rm_file", "delete_objects", "drop_table"}
    assert not called & forbidden, called & forbidden


def test_script_prints_max_workers_as_first_step():
    main = SCRIPT[SCRIPT.index("def main(") :]
    assert main.index("step_max_workers(") < main.index("step_no_client_credentials(")
    assert main.index("step_max_workers(") < main.index("load_catalog(")
