"""CI-safe unit tests for charts/lakekeeper-bootstrap/files/bootstrap.sh (#67).

No cluster and no network. bootstrap.sh runs under `sh` with curl_stub.py
installed as `curl` first on PATH: the stub records the argv and stdin of
every call and answers from a per-test route table (see curl_stub.py). JQ is
the pinned jq that `make check-jq` installs (JQ_VERSION in mk/lint.mk), and
the tests fail, not skip, without it. TMPDIR points into the test's tmp_path,
so the script's `mktemp -d` leaves nothing behind.

Only fake keys appear here. Every run goes through run_bootstrap(), which
asserts that neither key value reaches stdout, stderr or any curl argv.

Test names map to the acceptance criteria of #67:
- nasty keys: test_nasty_keys_*;
- control characters: test_control_character_in_key_fails_before_any_curl;
- no leaks: run_bootstrap() in every test, plus test_failed_*_shows_redacted_body;
- jq parsing: test_bootstrapped_*, test_warehouse_matched_by_exact_name_*,
  test_empty_warehouse_list_creates_warehouse, test_wrong_profile_field_*;
- credential sync: test_existing_warehouse_syncs_credential_once,
  test_failed_credential_sync_*;
- idempotency: test_everything_exists_creates_nothing.
The helm `no revision` case of mk/deploy.mk lives in test_bootstrap.py.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "charts" / "lakekeeper-bootstrap" / "files" / "bootstrap.sh"
STUB = Path(__file__).with_name("curl_stub.py")

CATALOG = "http://catalog.test"
MGMT = f"{CATALOG}/management/v1"
S3 = "http://s3.test"
BUCKET = "lakehouse"
WAREHOUSE = "lakehouse"
WH_ID = "wh-0001"

# Fake keys only (never values from .env.dev.sops).
PLAIN_ID = "FAKEACCESSKEYID00067"
PLAIN_SECRET = "fakeSecretAccessKey/067+notreal"
# `"`, `\` and spaces in both; `:` only in the secret, since the script
# rejects a colon in the access key id (curl splits user at the first colon).
NASTY_ID = 'FAKE "id" back\\slash with space'
NASTY_SECRET = 'fake:secret "q" \\ \\" sp:ace\\'

GOOD_WAREHOUSE = {
    "id": WH_ID,
    "name": WAREHOUSE,
    "project-id": "00000000-0000-0000-0000-000000000000",
    "status": "active",
    "delete-profile": {"type": "hard"},
    "storage-profile": {
        "type": "s3",
        "bucket": BUCKET,
        "key-prefix": "warehouse",
        "endpoint": f"{S3}/",
        "region": "us-east-1",
        "flavor": "s3-compat",
        "path-style-access": True,
        "sts-enabled": False,
        "remote-signing-enabled": True,
        "remote-signing-url-style": "path",
    },
}


def _pinned_jq_version():
    if os.environ.get("JQ_VERSION"):
        return os.environ["JQ_VERSION"]
    text = (REPO_ROOT / "mk" / "lint.mk").read_text()
    return re.search(r"^JQ_VERSION\s*:=\s*(\S+)", text, re.MULTILINE).group(1)


def _find_pinned_jq():
    """Path of the pinned jq, or None: $TOOLS_DIR (or .tools/bin), then PATH."""
    want = f"jq-{_pinned_jq_version()}"
    tools_dir = os.environ.get("TOOLS_DIR") or str(REPO_ROOT / ".tools" / "bin")
    for cand in (os.path.join(tools_dir, "jq"), shutil.which("jq")):
        if cand and os.access(cand, os.X_OK):
            out = subprocess.run(
                [cand, "--version"], capture_output=True, text=True, check=False
            ).stdout.strip()
            if out == want:
                return cand
    return None


JQ = _find_pinned_jq()


@pytest.fixture(autouse=True)
def _require_tools():
    # Fail, not skip: a runner without the pinned jq must not go green.
    if JQ is None:
        pytest.fail(
            f"pinned jq {_pinned_jq_version()} not found; run `make check-jq` "
            "(or run the tests through `make test`)"
        )
    if shutil.which("sh") is None or shutil.which("awk") is None:
        pytest.fail("sh and awk are required to run bootstrap.sh")


def routes(
    *,
    head=200,
    put=200,
    bootstrapped=True,
    bootstrap_code=204,
    warehouses=None,
    create_code=201,
    cred_code=200,
    cred_body=None,
):
    """Route table for curl_stub.py; defaults describe a fully bootstrapped stack."""
    if warehouses is None:
        warehouses = [[GOOD_WAREHOUSE]]
    return {
        f"HEAD {S3}/{BUCKET}": {"code": head, "body": ""},
        f"PUT {S3}/{BUCKET}": {"code": put, "body": ""},
        f"GET {MGMT}/info": {"code": 200, "body": {"bootstrapped": bootstrapped}},
        f"POST {MGMT}/bootstrap": {"code": bootstrap_code, "body": ""},
        f"GET {MGMT}/warehouse": [
            {"code": 200, "body": {"warehouses": w}} for w in warehouses
        ],
        f"POST {MGMT}/warehouse": {
            "code": create_code,
            "body": {"warehouse-id": WH_ID},
        },
        f"POST {MGMT}/warehouse/{WH_ID}/storage-credential": {
            "code": cred_code,
            "body": GOOD_WAREHOUSE if cred_body is None else cred_body,
        },
    }


class Run:
    def __init__(self, proc, calls):
        self.proc = proc
        self.calls = calls
        self.returncode = proc.returncode
        self.stdout = proc.stdout
        self.stderr = proc.stderr
        self.output = proc.stdout + proc.stderr
        self.lines = proc.stdout.splitlines()

    def requests(self, method, url):
        return [c for c in self.calls if c["method"] == method and c["url"] == url]

    def writes(self):
        """Every call that would change state on S3 or Lakekeeper."""
        return [c for c in self.calls if c["method"] in ("PUT", "POST", "DELETE")]


@pytest.fixture
def run_bootstrap(tmp_path):
    """Run bootstrap.sh with the curl stub; asserts no key leaks on every run."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n" + STUB.read_text())
    curl.chmod(0o755)
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    log = tmp_path / "curl.log"
    routes_file = tmp_path / "routes.json"

    def run(table, key_id=PLAIN_ID, secret=PLAIN_SECRET, leak_fragments=()):
        routes_file.write_text(json.dumps(table))
        env = {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "TMPDIR": str(tmp),
            "CURL_STUB_LOG": str(log),
            "CURL_STUB_ROUTES": str(routes_file),
            "JQ": JQ,
            "CATALOG_URL": CATALOG,
            "S3_ENDPOINT": S3,
            "S3_REGION": "us-east-1",
            "BUCKET": BUCKET,
            "WAREHOUSE": WAREHOUSE,
            "KEY_PREFIX": "warehouse",
            "DELETE_PROFILE": "hard",
            "READY_TIMEOUT": "10",
            "AWS_ACCESS_KEY_ID": key_id,
            "AWS_SECRET_ACCESS_KEY": secret,
        }
        proc = subprocess.run(
            ["sh", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        calls = (
            [json.loads(line) for line in log.read_text().splitlines()]
            if log.exists()
            else []
        )
        # No leaks, in every test case: neither key (nor any listed fragment
        # of it) in stdout, stderr or any curl argv.
        for secret_text in (key_id, secret, *leak_fragments):
            assert secret_text not in proc.stdout, "key leaked to stdout"
            assert secret_text not in proc.stderr, "key leaked to stderr"
            for call in calls:
                assert all(secret_text not in a for a in call["argv"]), (
                    f"key leaked into curl argv: {call['method']} {call['url']}"
                )
        return Run(proc, calls)

    return run


def jq_json(text, filter_="."):
    """Parse text with the pinned jq (proves valid JSON); returns the filter result."""
    proc = subprocess.run(
        [JQ, "-c", filter_], input=text, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"not valid JSON for jq: {proc.stderr}"
    return json.loads(proc.stdout)


def curl_config_user(cfg):
    """Value of the single `user = "..."` line, unescaped the way curl -K does."""
    lines = cfg.splitlines()
    assert len(lines) == 1, f"expected one curl config line, got {len(lines)}"
    m = re.fullmatch(r'user = "(.*)"', lines[0])
    assert m, 'curl config line is not `user = "..."`'
    raw, out, i = m.group(1), [], 0
    special = {"t": "\t", "n": "\n", "r": "\r", "v": "\v"}
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            out.append(special.get(raw[i + 1], raw[i + 1]))
            i += 2
            continue
        # An unescaped quote would end curl's value early.
        assert ch != '"', "unescaped double quote in the curl config"
        out.append(ch)
        i += 1
    return "".join(out)


def credential(key_id, secret):
    return {
        "type": "s3",
        "credential-type": "access-key",
        "aws-access-key-id": key_id,
        "aws-secret-access-key": secret,
    }


def expected_create_body(key_id, secret):
    sp = {k: v for k, v in GOOD_WAREHOUSE["storage-profile"].items() if k != "endpoint"}
    sp["endpoint"] = S3
    return {
        "warehouse-name": WAREHOUSE,
        "delete-profile": {"type": "hard"},
        "storage-profile": sp,
        "storage-credential": credential(key_id, secret),
    }


# --- nasty keys ---------------------------------------------------------------


def test_nasty_keys_curl_config_parses_back_to_the_original_user(run_bootstrap):
    res = run_bootstrap(
        routes(head=404, warehouses=[[], [GOOD_WAREHOUSE]]),
        key_id=NASTY_ID,
        secret=NASTY_SECRET,
    )
    assert res.returncode == 0, res.output
    s3_calls = [c for c in res.calls if c["url"].startswith(S3) and "-K" in c["argv"]]
    assert [c["method"] for c in s3_calls] == ["HEAD", "PUT"]
    for call in s3_calls:
        assert curl_config_user(call["stdin"]) == f"{NASTY_ID}:{NASTY_SECRET}"


def test_nasty_keys_warehouse_create_body_holds_exactly_the_keys(run_bootstrap):
    res = run_bootstrap(
        routes(warehouses=[[], [GOOD_WAREHOUSE]]), key_id=NASTY_ID, secret=NASTY_SECRET
    )
    assert res.returncode == 0, res.output
    (create,) = res.requests("POST", f"{MGMT}/warehouse")
    assert jq_json(create["stdin"]) == expected_create_body(NASTY_ID, NASTY_SECRET)
    assert (
        jq_json(create["stdin"], '."storage-credential"."aws-access-key-id"')
        == NASTY_ID
    )
    assert (
        jq_json(create["stdin"], '."storage-credential"."aws-secret-access-key"')
        == NASTY_SECRET
    )


def test_nasty_keys_storage_credential_body_holds_exactly_the_keys(run_bootstrap):
    res = run_bootstrap(routes(), key_id=NASTY_ID, secret=NASTY_SECRET)
    assert res.returncode == 0, res.output
    (sync,) = res.requests("POST", f"{MGMT}/warehouse/{WH_ID}/storage-credential")
    assert jq_json(sync["stdin"]) == {
        "new-storage-credential": credential(NASTY_ID, NASTY_SECRET)
    }


# --- control characters -------------------------------------------------------


@pytest.mark.parametrize("var", ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
@pytest.mark.parametrize(
    "ctrl", ["\n", "\r", "\x1b", "\t"], ids=["LF", "CR", "ESC", "TAB"]
)
def test_control_character_in_key_fails_before_any_curl(run_bootstrap, var, ctrl):
    head, tail = "fakectrlhead067", "fakectrltail067"
    bad = f"{head}{ctrl}{tail}"
    keys = {"key_id": PLAIN_ID, "secret": PLAIN_SECRET}
    keys["key_id" if var == "AWS_ACCESS_KEY_ID" else "secret"] = bad
    res = run_bootstrap(routes(), **keys, leak_fragments=(head, tail))
    assert res.returncode != 0
    assert res.calls == [], "curl ran before the control character check"
    assert f"FAIL: {var} contains a control character" in res.output


def test_colon_in_access_key_id_fails_before_any_curl(run_bootstrap):
    res = run_bootstrap(routes(), key_id="FAKEID:067", leak_fragments=("FAKEID",))
    assert res.returncode != 0
    assert res.calls == []
    assert "FAIL: AWS_ACCESS_KEY_ID contains a colon" in res.output


# --- jq parsing: server bootstrap ---------------------------------------------


def test_bootstrapped_true_skips_server_bootstrap(run_bootstrap):
    res = run_bootstrap(routes(bootstrapped=True))
    assert res.returncode == 0, res.output
    assert res.requests("POST", f"{MGMT}/bootstrap") == []
    assert "server bootstrap: already exists (server is bootstrapped)" in res.lines


def test_bootstrapped_false_runs_server_bootstrap(run_bootstrap):
    res = run_bootstrap(routes(bootstrapped=False))
    assert res.returncode == 0, res.output
    (boot,) = res.requests("POST", f"{MGMT}/bootstrap")
    assert jq_json(boot["stdin"]) == {"accept-terms-of-use": True}
    assert "server bootstrap: done (HTTP 204)" in res.lines


@pytest.mark.parametrize("value", ["true", None, 1])
def test_bootstrapped_not_a_boolean_fails(run_bootstrap, value):
    res = run_bootstrap(routes(bootstrapped=value))
    assert res.returncode != 0
    assert 'no boolean "bootstrapped"' in res.output
    assert res.writes() == []


# --- jq parsing: warehouse lookup ---------------------------------------------


def _named(name, wid):
    return {**copy.deepcopy(GOOD_WAREHOUSE), "name": name, "id": wid}


def test_warehouse_matched_by_exact_name_not_by_prefix_or_suffix(run_bootstrap):
    near = [_named("lakehouse2", "wh-near-1"), _named("xlakehouse", "wh-near-2")]
    res = run_bootstrap(routes(warehouses=[near, [*near, GOOD_WAREHOUSE]]))
    assert res.returncode == 0, res.output
    assert len(res.requests("POST", f"{MGMT}/warehouse")) == 1
    assert f"warehouse {WAREHOUSE}: created (HTTP 201)" in res.lines
    assert not [c for c in res.calls if "wh-near" in c["url"]]


def test_warehouse_matched_by_exact_name_among_near_names(run_bootstrap):
    near = [_named("lakehouse2", "wh-near-1"), _named("xlakehouse", "wh-near-2")]
    res = run_bootstrap(routes(warehouses=[[near[0], GOOD_WAREHOUSE, near[1]]]))
    assert res.returncode == 0, res.output
    assert res.requests("POST", f"{MGMT}/warehouse") == []
    assert (
        len(res.requests("POST", f"{MGMT}/warehouse/{WH_ID}/storage-credential")) == 1
    )
    assert not [c for c in res.calls if "wh-near" in c["url"]]


def test_empty_warehouse_list_creates_warehouse(run_bootstrap):
    res = run_bootstrap(routes(warehouses=[[], [GOOD_WAREHOUSE]]))
    assert res.returncode == 0, res.output
    (create,) = res.requests("POST", f"{MGMT}/warehouse")
    assert jq_json(create["stdin"]) == expected_create_body(PLAIN_ID, PLAIN_SECRET)
    assert f"warehouse {WAREHOUSE}: created (HTTP 201)" in res.lines
    # A new warehouse gets its credential in the create body, no sync call.
    assert res.requests("POST", f"{MGMT}/warehouse/{WH_ID}/storage-credential") == []
    assert f"warehouse {WAREHOUSE}: profile checked" in res.stdout


def test_duplicate_warehouse_name_fails(run_bootstrap):
    res = run_bootstrap(routes(warehouses=[[GOOD_WAREHOUSE, GOOD_WAREHOUSE]]))
    assert res.returncode != 0
    assert f"{WAREHOUSE} is not unique" in res.output
    assert res.writes() == []


# --- jq parsing: profile check --------------------------------------------------


def _set(wh, path, value):
    target = wh
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value


@pytest.mark.parametrize(
    ("path", "value", "named"),
    [
        (("status",), "inactive", "status active"),
        (("storage-profile", "type"), "gcs", "storage-profile type s3"),
        (("storage-profile", "bucket"), "otherbucket", f"bucket {BUCKET}"),
        (("storage-profile", "endpoint"), "http://elsewhere.test/", f"endpoint {S3}"),
        (("storage-profile", "flavor"), "aws", "flavor s3-compat"),
        (("storage-profile", "path-style-access"), False, "path-style-access true"),
        (("storage-profile", "sts-enabled"), True, "sts-enabled false"),
        (
            ("storage-profile", "remote-signing-enabled"),
            False,
            "remote-signing-enabled true",
        ),
        (
            ("storage-profile", "remote-signing-url-style"),
            "virtual-host",
            "remote-signing-url-style path",
        ),
        (("delete-profile", "type"), "soft", "delete-profile hard"),
    ],
    ids=[
        "status",
        "type",
        "bucket",
        "endpoint",
        "flavor",
        "path-style",
        "sts",
        "remote-signing",
        "url-style",
        "delete-profile",
    ],
)
def test_wrong_profile_field_fails_naming_the_field(run_bootstrap, path, value, named):
    wh = copy.deepcopy(GOOD_WAREHOUSE)
    _set(wh, path, value)
    res = run_bootstrap(routes(warehouses=[[wh]]))
    assert res.returncode != 0
    # Exactly the wrong field is named, nothing else.
    assert f"FAIL: warehouse {WAREHOUSE}: expected {named}" in res.lines
    assert "profile checked" not in res.stdout


# --- credential sync ----------------------------------------------------------


def test_existing_warehouse_syncs_credential_once(run_bootstrap):
    res = run_bootstrap(routes())
    assert res.returncode == 0, res.output
    (sync,) = res.requests("POST", f"{MGMT}/warehouse/{WH_ID}/storage-credential")
    assert jq_json(sync["stdin"]) == {
        "new-storage-credential": credential(PLAIN_ID, PLAIN_SECRET)
    }
    assert "storage credential: synced" in res.lines


@pytest.mark.parametrize("code", [400, 401, 404, 500])
def test_failed_credential_sync_fails_and_shows_redacted_body(run_bootstrap, code):
    body = json.dumps(
        {
            "error": {
                "code": code,
                "message": "rejected",
                "type": "FakeError",
                "echo": [PLAIN_ID, PLAIN_SECRET],
            }
        }
    )
    res = run_bootstrap(routes(cred_code=code, cred_body=body))
    assert res.returncode != 0
    assert (
        f"FAIL: POST /management/v1/warehouse/{WH_ID}/storage-credential: HTTP {code}"
        in res.lines
    )
    assert '"message": "rejected"' in res.stdout
    assert res.stdout.count("[REDACTED]") == 2
    assert "storage credential: synced" not in res.stdout


@pytest.mark.xfail(
    strict=True,
    reason=(
        "redact() replaces the raw key only; a response body that echoes a key "
        'JSON-escaped (\\" or \\\\) is printed unredacted (bug reported on #67)'
    ),
)
def test_failed_credential_sync_redacts_json_escaped_keys(run_bootstrap):
    body = json.dumps({"echo": [NASTY_ID, NASTY_SECRET]})
    escaped_id = json.dumps(NASTY_ID)[1:-1]
    res = run_bootstrap(
        routes(cred_code=500, cred_body=body),
        key_id=NASTY_ID,
        secret=NASTY_SECRET,
    )
    assert res.returncode != 0
    assert escaped_id not in res.stdout


# --- idempotency --------------------------------------------------------------


def test_everything_exists_creates_nothing(run_bootstrap):
    res = run_bootstrap(routes(head=200, bootstrapped=True))
    assert res.returncode == 0, res.output
    assert [(c["method"], c["url"]) for c in res.writes()] == [
        ("POST", f"{MGMT}/warehouse/{WH_ID}/storage-credential")
    ]
    for line in (
        f"bucket {BUCKET}: already exists",
        "server bootstrap: already exists (server is bootstrapped)",
        f"warehouse {WAREHOUSE}: already exists",
        "storage credential: synced",
        "==> bootstrap: done",
    ):
        assert line in res.lines, f"missing log line: {line}"
    assert res.stdout.count("already exists") == 3


def test_missing_bucket_is_created(run_bootstrap):
    res = run_bootstrap(routes(head=404))
    assert res.returncode == 0, res.output
    assert len(res.requests("PUT", f"{S3}/{BUCKET}")) == 1
    assert f"bucket {BUCKET}: created (HTTP 200)" in res.lines
