"""CI-safe tests for the sops and age installs in tests/charts/ensure_tool.sh (#50).

No network is used. `make check-sops` and `make check-age` run with an empty
TOOLS_DIR in a temp dir, a PATH without sops, age or age-keygen, and a curl
stub that logs each URL and serves a local fake release (a bare sops binary,
or an age tarball holding age/age and age/age-keygen). The fakes are shell
scripts that print the pinned versions. The real downloads are shown in the
PR verify output.

Test names map to the acceptance criteria of #50:
- a fresh run installs sops, age and age-keygen into TOOLS_DIR from the pinned
  release URLs, and a second run downloads nothing;
- a wrong digest fails with an ERROR line naming tool, found and required,
  exits non-zero and leaves no binary in TOOLS_DIR;
- TOOLS_DOWNLOAD=0 with no local binary fails the same way.

Review follow-ups on PR #63:
- a `companions` variable in the environment does not change what is installed;
- the age install is all-or-nothing: age is never left without age-keygen.
"""

import hashlib
import io
import os
import platform
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKE = shutil.which("make")
BASE_PATH = "/usr/bin:/bin"

pytestmark = pytest.mark.skipif(
    MAKE is None or shutil.which("bash") is None, reason="make or bash not found"
)


def pinned_version(name: str) -> str:
    """Read `<name> := <value>` from infra/minikube/versions.mk, the single source."""
    text = (REPO_ROOT / "infra" / "minikube" / "versions.mk").read_text()
    m = re.search(rf"^{name}\s*:=\s*(\S+)\s*$", text, re.MULTILINE)
    assert m, f"{name} := ... not found in infra/minikube/versions.mk"
    return m.group(1)


# The versions the fakes print and the ERROR lines must name.
SOPS_WANT = pinned_version("SOPS_VERSION")
AGE_WANT = pinned_version("AGE_VERSION")
# A made-up kubeconform release, pinned on the make command line.
KUBECONFORM_FAKE = "v0.0.0-fake"

# Same mapping as TOOLS_OS and TOOLS_ARCH in mk/helm.mk.
OS = platform.system().lower()
ARCH = {"x86_64": "amd64", "aarch64": "arm64"}.get(
    platform.machine(), platform.machine()
)

CURL_STUB = """#!/bin/sh
# Logs the URL (last argument) and writes $FAKE_DOWNLOAD_DIR/<basename> to -o.
out=""
while [ $# -gt 1 ]; do
  [ "$1" = "-o" ] && out="$2"
  shift
done
echo "$1" >> "$CURL_LOG"
cp "$FAKE_DOWNLOAD_DIR/${1##*/}" "$out"
"""


def script(text: str) -> bytes:
    return f"#!/bin/sh\necho '{text}'\n".encode()


def tarball(members=("age/age", "age/age-keygen"), text=AGE_WANT) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in members:
            data = script(text)
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


SOPS_ASSET = f"sops-v{SOPS_WANT}.{OS}.{ARCH}"
AGE_ASSET = f"age-{AGE_WANT}-{OS}-{ARCH}.tar.gz"
SOPS_URL = (
    f"https://github.com/getsops/sops/releases/download/v{SOPS_WANT}/{SOPS_ASSET}"
)
AGE_URL = f"https://github.com/FiloSottile/age/releases/download/{AGE_WANT}/{AGE_ASSET}"
KUBECONFORM_ASSET = f"kubeconform-{OS}-{ARCH}.tar.gz"


@pytest.fixture
def sandbox(tmp_path):
    """Empty TOOLS_DIR, curl stub and fake releases; returns a run helper."""
    tools_dir = tmp_path / "tools" / "bin"
    stub_dir = tmp_path / "stub"
    downloads = tmp_path / "downloads"
    for d in (stub_dir, downloads):
        d.mkdir()
    curl = stub_dir / "curl"
    curl.write_text(CURL_STUB)
    curl.chmod(0o755)
    (downloads / SOPS_ASSET).write_bytes(script(f"sops {SOPS_WANT}"))
    (downloads / AGE_ASSET).write_bytes(tarball())
    (downloads / KUBECONFORM_ASSET).write_bytes(
        tarball(members=("kubeconform",), text=KUBECONFORM_FAKE)
    )
    log = tmp_path / "curl.log"
    log.touch()

    path = f"{stub_dir}:{BASE_PATH}"
    for tool in ("sops", "age", "age-keygen", "kubeconform"):
        found = shutil.which(tool, path=BASE_PATH)
        assert found is None, (
            f"precondition: {tool} must not be on {BASE_PATH}, found {found}"
        )

    env = {k: v for k, v in os.environ.items() if not k.startswith(("MAKE", "TOOLS_"))}
    env.update(PATH=path, CURL_LOG=str(log), FAKE_DOWNLOAD_DIR=str(downloads))

    def run(*targets, download=True, pins=(), extra_env=None):
        e = dict(env)
        e.update(extra_env or {})
        if not download:
            e["TOOLS_DOWNLOAD"] = "0"
        cmd = [
            MAKE,
            "-C",
            str(REPO_ROOT),
            "--no-print-directory",
            *targets,
            f"TOOLS_DIR={tools_dir}",
            *pins,
        ]
        return subprocess.run(cmd, env=e, capture_output=True, text=True, check=False)

    def fake_pins():
        """Command-line pins matching the fake releases, so the checksum passes."""

        def sha(name):
            return hashlib.sha256((downloads / name).read_bytes()).hexdigest()

        return (
            f"SOPS_SHA256_{OS}_{ARCH}={sha(SOPS_ASSET)}",
            f"AGE_SHA256_{OS}_{ARCH}={sha(AGE_ASSET)}",
            f"KUBECONFORM_VERSION={KUBECONFORM_FAKE}",
            f"KUBECONFORM_SHA256_{OS}_{ARCH}={sha(KUBECONFORM_ASSET)}",
        )

    def downloads_logged():
        return log.read_text().split()

    def installed():
        return sorted(p.name for p in tools_dir.iterdir()) if tools_dir.exists() else []

    run.downloads = downloads
    return run, fake_pins, downloads_logged, installed, tools_dir


def test_fresh_install_puts_sops_age_and_age_keygen_in_tools_dir(sandbox):
    run, fake_pins, downloads_logged, installed, tools_dir = sandbox
    res = run("check-sops", "check-age", pins=fake_pins())
    assert res.returncode == 0, res.stdout + res.stderr
    assert installed() == ["age", "age-keygen", "sops"]
    # One download each: age-keygen comes from the same age tarball.
    assert downloads_logged() == [SOPS_URL, AGE_URL]
    assert f"==> sops {SOPS_WANT}: {tools_dir}/sops" in res.stdout
    assert f"==> age {AGE_WANT}: {tools_dir}/age" in res.stdout
    assert f"==> age-keygen {AGE_WANT}: {tools_dir}/age-keygen" in res.stdout


def test_second_run_downloads_nothing(sandbox):
    run, fake_pins, downloads_logged, installed, _ = sandbox
    assert run("check-sops", "check-age", pins=fake_pins()).returncode == 0
    before = downloads_logged()
    res = run("check-sops", "check-age", pins=fake_pins())
    assert res.returncode == 0, res.stdout + res.stderr
    assert downloads_logged() == before
    assert "Fetching" not in res.stderr
    assert installed() == ["age", "age-keygen", "sops"]


@pytest.mark.parametrize(
    ("target", "tool", "want"),
    [("check-sops", "sops", SOPS_WANT), ("check-age", "age", AGE_WANT)],
)
def test_wrong_digest_fails_and_leaves_no_binary(sandbox, target, tool, want):
    # The fake release does not match the real pinned digest in mk/lint.mk.
    run, _, downloads_logged, installed, _ = sandbox
    res = run(target)
    assert res.returncode != 0
    assert f"ERROR: {tool} {want} is required, found: not installed." in res.stderr
    assert "Checksum mismatch" in res.stderr
    assert len(downloads_logged()) == 1
    assert installed() == []


@pytest.mark.parametrize(
    ("target", "tool", "want"),
    [("check-sops", "sops", SOPS_WANT), ("check-age", "age", AGE_WANT)],
)
def test_download_disabled_without_local_binary_fails(sandbox, target, tool, want):
    run, _, downloads_logged, installed, _ = sandbox
    res = run(target, download=False)
    assert res.returncode != 0
    assert f"ERROR: {tool} {want} is required, found: not installed." in res.stderr
    assert downloads_logged() == []
    assert installed() == []


def test_download_disabled_without_age_keygen_fails(sandbox):
    # age is present at the pinned version, age-keygen is missing.
    run, _, downloads_logged, installed, tools_dir = sandbox
    tools_dir.mkdir(parents=True)
    age = tools_dir / "age"
    age.write_bytes(script(AGE_WANT))
    age.chmod(0o755)
    res = run("check-age", download=False)
    assert res.returncode != 0
    assert f"==> age {AGE_WANT}: {age}" in res.stdout
    assert (
        f"ERROR: age-keygen {AGE_WANT} is required, found: not installed." in res.stderr
    )
    assert downloads_logged() == []
    assert installed() == ["age"]


@pytest.mark.parametrize("leaked", ["bogus/member", "age/age age/age-keygen"])
def test_companions_in_env_has_no_effect(sandbox, leaked):
    # kubeconform installs only its own member; an inherited `companions`
    # must not change which archive members are extracted or installed.
    run, fake_pins, _, installed, tools_dir = sandbox
    res = run("check-kubeconform", pins=fake_pins(), extra_env={"companions": leaked})
    assert res.returncode == 0, res.stdout + res.stderr
    assert installed() == ["kubeconform"]
    assert f"==> kubeconform {KUBECONFORM_FAKE}: {tools_dir}/kubeconform" in res.stdout


def test_age_tarball_without_age_keygen_installs_nothing(sandbox):
    run, fake_pins, _, installed, _ = sandbox
    (run.downloads / AGE_ASSET).write_bytes(tarball(members=("age/age",)))
    res = run("check-age", pins=fake_pins())
    assert res.returncode != 0
    assert "ERROR:" in res.stderr
    assert "age-keygen" in res.stderr
    assert installed() == []


def test_age_keygen_install_failure_removes_age(sandbox):
    # Block the second install: a directory in the way of age-keygen that
    # itself holds a directory named age-keygen, so neither install nor a
    # copy into it can succeed.
    run, fake_pins, _, installed, tools_dir = sandbox
    (tools_dir / "age-keygen" / "age-keygen").mkdir(parents=True)
    res = run("check-age", pins=fake_pins())
    assert res.returncode != 0
    assert (
        f"ERROR: age {AGE_WANT} is required, found: not installed. "
        f"Could not install age-keygen into {tools_dir}. Nothing was installed."
    ) in res.stderr
    assert installed() == ["age-keygen"]
    assert not (tools_dir / "age").exists()
