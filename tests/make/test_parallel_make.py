"""CI-safe tests for the parallel `make lint` and `make test` (#82, ADR-0008).

No cluster and no linters run here. The version check runs with MAKE_VERSION
overridden on the command line (and with the host's own make 3.x, if it has
one). Failure propagation and parallelism run `make lint` and `make test` with
LINT_TARGETS or TEST_TARGETS pointed at throwaway targets, read through the
MAKEFILES environment variable so the sub-make sees them too.

Test names map to the acceptance criteria of #82:
- a make version check fails on GNU make below 4.0 with an install hint and
  passes for 4.x, and `make lint` and `make test` depend on it;
- lint and test run their sub-targets through
  `$(MAKE) -j --output-sync=target ...` (in parallel, output grouped per target);
- a failing sub-target makes the parent target exit non-zero;
- -j is not set globally, so cluster targets stay serial.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MK_FILES = [REPO_ROOT / "Makefile", *sorted((REPO_ROOT / "mk").glob("*.mk"))]


def make_major(path: str) -> int:
    """Major version a make binary reports, or 0 if it is not GNU make."""
    out = subprocess.run(
        [path, "--version"], capture_output=True, text=True, check=False
    ).stdout
    m = re.match(r"GNU Make (\d+)\.", out)
    return int(m.group(1)) if m else 0


def find_make(new: bool) -> str | None:
    """First gmake or make on PATH that is GNU make >= 4 (new) or < 4 (old)."""
    for name in ("gmake", "make", "/usr/bin/make"):
        path = shutil.which(name)
        if path is None:
            continue
        major = make_major(path)
        if major and (major >= 4) == new:
            return path
    return None


GMAKE = find_make(new=True)
OLD_MAKE = find_make(new=False)

needs_gmake = pytest.mark.skipif(GMAKE is None, reason="GNU make 4 or later not found")

INSTALL_HINT = ("brew install make", "gmake lint", "gnubin")

# Throwaway targets for LINT_TARGETS and TEST_TARGETS. fake-a and fake-b each
# create their marker and then wait for the other's: run one after the other,
# the first one times out and fails. Each prints two lines with a wait between
# them, so interleaved output would show without --output-sync.
FAKE_MK = """\
fake-ok:
\t@echo "fake-ok ran"
fake-fail:
\t@echo "fake-fail ran"; exit 3
fake-a fake-b:
\t@echo "$@ start"
\t@touch "$(MARKERS)/$@"
\t@other=$(if $(filter fake-a,$@),fake-b,fake-a); i=0; \\
\twhile [ ! -e "$(MARKERS)/$$other" ]; do \\
\t  i=$$((i+1)); [ $$i -le 200 ] || { echo "$@: $$other never started"; exit 1; }; \\
\t  sleep 0.05; done
\t@echo "$@ end"
"""


@pytest.fixture
def run_make(tmp_path):
    """Run a make binary in the repo with a clean env and the fake targets."""
    fake_mk = tmp_path / "fake.mk"
    fake_mk.write_text(FAKE_MK)
    markers = tmp_path / "markers"
    markers.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MAKE", "MFLAGS"))}

    def run(make, *args, fakes=False):
        e = dict(env)
        if fakes:
            e["MAKEFILES"] = str(fake_mk)
        cmd = [make, "-C", str(REPO_ROOT), "--no-print-directory", *args]
        if fakes:
            cmd.append(f"MARKERS={markers}")
        return subprocess.run(
            cmd, env=e, capture_output=True, text=True, check=False, timeout=120
        )

    return run


def assert_version_error(res, found):
    assert res.returncode != 0, res.stdout + res.stderr
    assert f"ERROR: GNU make 4.0 or later is required, found: {found}" in res.stderr
    for hint in INSTALL_HINT:
        assert hint in res.stderr, res.stderr


# --- make version check -----------------------------------------------------


@needs_gmake
def test_check_make_fails_for_make_3_81(run_make):
    assert_version_error(run_make(GMAKE, "check-make", "MAKE_VERSION=3.81"), "3.81")


@needs_gmake
@pytest.mark.parametrize("version", ["", "bsd"])
def test_check_make_fails_for_unknown_version(run_make, version):
    res = run_make(GMAKE, "check-make", f"MAKE_VERSION={version}")
    assert res.returncode != 0
    assert "GNU make 4.0 or later is required" in res.stderr


@needs_gmake
@pytest.mark.parametrize("version", ["4.0", "4.3", "4.4.1"])
def test_check_make_passes_for_make_4(run_make, version):
    res = run_make(GMAKE, "check-make", f"MAKE_VERSION={version}")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ERROR" not in res.stderr


@needs_gmake
def test_check_make_passes_for_this_gmake(run_make):
    res = run_make(GMAKE, "check-make")
    assert res.returncode == 0, res.stdout + res.stderr


@needs_gmake
@pytest.mark.parametrize("target", ["lint", "test"])
def test_lint_and_test_depend_on_check_make(run_make, target):
    # The check stops the target before any sub-target runs.
    res = run_make(
        GMAKE,
        target,
        "MAKE_VERSION=3.81",
        "LINT_TARGETS=fake-ok",
        "TEST_TARGETS=fake-ok",
        fakes=True,
    )
    assert_version_error(res, "3.81")
    assert "fake-ok ran" not in res.stdout


@pytest.mark.skipif(OLD_MAKE is None, reason="no GNU make 3.x on this host")
@pytest.mark.parametrize("target", ["lint", "test"])
def test_lint_and_test_fail_clearly_on_real_old_make(run_make, target):
    # The host's own make 3.81 (macOS) parses the makefiles and prints the
    # message: no 4.x-only syntax stands before the check.
    res = run_make(
        OLD_MAKE, target, "LINT_TARGETS=fake-ok", "TEST_TARGETS=fake-ok", fakes=True
    )
    assert_version_error(res, "3.")
    assert "fake-ok ran" not in res.stdout


# --- parallel sub-targets and failure propagation ---------------------------


@needs_gmake
@pytest.mark.parametrize(
    ("target", "var"), [("lint", "LINT_TARGETS"), ("test", "TEST_TARGETS")]
)
def test_sub_targets_run_in_parallel_with_grouped_output(run_make, target, var):
    res = run_make(GMAKE, target, f"{var}=fake-a fake-b", fakes=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert f"==> {target}: all checks passed" in res.stdout
    lines = res.stdout.splitlines()
    # --output-sync=target: each target's two lines are adjacent.
    for name in ("fake-a", "fake-b"):
        i = lines.index(f"{name} start")
        assert lines[i + 1] == f"{name} end", res.stdout


@needs_gmake
@pytest.mark.parametrize(
    ("target", "var"), [("lint", "LINT_TARGETS"), ("test", "TEST_TARGETS")]
)
def test_failing_sub_target_fails_parent(run_make, target, var):
    res = run_make(GMAKE, target, f"{var}=fake-ok fake-fail", fakes=True)
    assert res.returncode != 0, res.stdout + res.stderr
    assert "fake-fail ran" in res.stdout
    assert f"==> {target}: all checks passed" not in res.stdout


@pytest.mark.parametrize("target", ["lint", "test"])
def test_lint_and_test_use_parallel_sub_make(target):
    text = (REPO_ROOT / "mk" / "lint.mk").read_text()
    assert re.search(
        r"^PARALLEL_MAKE\s*=\s*\$\(MAKE\) --no-print-directory -j --output-sync=target$",
        text,
        re.MULTILINE,
    )
    recipe = re.search(rf"^{target}: check-make\n((?:\t.*\n)+)", text, re.MULTILINE)
    assert recipe, f"{target}: check-make not found in mk/lint.mk"
    var = "LINT_TARGETS" if target == "lint" else "TEST_TARGETS"
    assert f"$(PARALLEL_MAKE) $({var})" in recipe.group(1)


# --- -j stays local -----------------------------------------------------------


def test_no_global_j_in_makeflags():
    for path in MK_FILES:
        for n, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            assert not re.search(r"MAKEFLAGS\s*[:+?]?=.*(-j|\bj)", code), (
                f"{path.relative_to(REPO_ROOT)}:{n} sets -j in MAKEFLAGS: {line}"
            )


def test_parallel_make_used_only_by_lint_and_test():
    # Cluster targets (deploy, undeploy, bootstrap, secrets, smoke-phase*)
    # must not reach a -j sub-make.
    users = []
    for path in MK_FILES:
        target = None
        for line in path.read_text().splitlines():
            m = re.match(r"^([A-Za-z0-9_.%-]+(?: [A-Za-z0-9_.%-]+)*):(?!=)", line)
            if m:
                target = m.group(1)
            code = line.split("#", 1)[0]
            if line.startswith("\t") and (
                "$(PARALLEL_MAKE)" in code or re.search(r"\$\(MAKE\).*\s-j", code)
            ):
                users.append(target)
    assert sorted(users) == ["lint", "test"]
