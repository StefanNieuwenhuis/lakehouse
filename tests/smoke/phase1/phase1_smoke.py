"""Phase 1 smoke gate (issue #12, ADR-0005, ADR-0006): PyIceberg round trips.

Runs in the smoke Job in lh-ops, with no credentials. Talks to Lakekeeper in
lh-catalog by its full DNS name; S3 requests are signed by Lakekeeper (remote
signing) and sent by FsspecFileIO, set explicitly.

Each of the 5 round trips, with a fresh unique namespace and table:
  create_namespace, create_table, check_fileio_remote_signing, append,
  read_back, compare_rows, purge_table, drop_namespace, verify_dropped.

purge_table asks Lakekeeper to drop the table and delete its files (warehouse
delete profile `hard`). The script never calls FileIO.delete() or s3fs rm,
which can't be remote-signed (ADR-0005 amendment). If a round trip fails, it
still tries to purge what it created, through Lakekeeper, and the run fails.

Environment (set by the Job, rendered by `make smoke-phase1`):
  PYICEBERG_MAX_WORKERS  read by PyIceberg itself; printed as the first step.
  SMOKE_CATALOG_URI      Lakekeeper REST catalog URI.
  SMOKE_WAREHOUSE        Lakekeeper warehouse name.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from phase1_roundtrip import (
    ITERATIONS,
    Reporter,
    compare_rows,
    expected_rows,
    run_round_trips,
)

FSSPEC_FILE_IO = "pyiceberg.io.fsspec.FsspecFileIO"
REMOTE_SIGNER = "S3V4RestSigner"
# Client-side S3 credential properties; none may be set on the table's FileIO.
CREDENTIAL_PROPERTIES = (
    "s3.access-key-id",
    "s3.secret-access-key",
    "s3.session-token",
    "client.access-key-id",
    "client.secret-access-key",
    "client.session-token",
)
CREDENTIAL_ENV_PREFIXES = ("AWS_", "S3_")


def require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set; the Job manifest must set it")
    return value


def step_max_workers(rep: Reporter) -> None:
    from pyiceberg.utils.concurrent import ExecutorFactory

    with rep.step(None, "max_workers"):
        env_value = os.environ.get("PYICEBERG_MAX_WORKERS")
        effective = ExecutorFactory.max_workers()
        rep.info(
            None, f"PYICEBERG_MAX_WORKERS={env_value} effective max-workers={effective}"
        )
        if env_value is None:
            raise RuntimeError(
                "PYICEBERG_MAX_WORKERS is not set in the pod env (ADR-0005)"
            )
        if effective != int(env_value):
            raise RuntimeError(
                f"PyIceberg uses max-workers={effective}, not {env_value}"
            )


def step_no_client_credentials(rep: Reporter) -> None:
    with rep.step(None, "no_client_credentials"):
        names = sorted(k for k in os.environ if k.startswith(CREDENTIAL_ENV_PREFIXES))
        if names:
            raise RuntimeError(f"credential-like env vars present: {names}")
        home = Path.home()
        files = [p for p in (home / ".aws", home / ".s3cfg") if p.exists()]
        if files:
            raise RuntimeError(f"credential files present: {[str(p) for p in files]}")


def load_catalog(rep: Reporter, uri: str, warehouse: str):
    from pyiceberg.catalog import load_catalog as pyiceberg_load_catalog

    with rep.step(None, "load_catalog"):
        rep.info(
            None, f"catalog uri={uri} warehouse={warehouse} py-io-impl={FSSPEC_FILE_IO}"
        )
        return pyiceberg_load_catalog(
            "lakekeeper",
            type="rest",
            uri=uri,
            warehouse=warehouse,
            # ADR-0005: FsspecFileIO with remote signing, set explicitly.
            **{
                "py-io-impl": FSSPEC_FILE_IO,
                "header.X-Iceberg-Access-Delegation": "remote-signing",
            },
        )


def make_round_trip(catalog, run_id: str):
    import pyarrow as pa
    from pyiceberg.io.fsspec import FsspecFileIO

    arrow_schema = pa.schema(
        [
            pa.field("id", pa.int64(), nullable=False),
            pa.field("label", pa.string(), nullable=False),
            pa.field("amount", pa.float64(), nullable=False),
            pa.field("even", pa.bool_(), nullable=False),
            pa.field("iteration", pa.int64(), nullable=False),
        ]
    )

    def round_trip(i: int, rep: Reporter) -> None:
        namespace = f"smoke_phase1_{run_id}_{i}"
        ident = (namespace, "roundtrip")
        rep.info(i, f"table {namespace}.roundtrip")
        created_ns = created_table = False
        try:
            with rep.step(i, "create_namespace"):
                catalog.create_namespace(namespace)
                created_ns = True
            with rep.step(i, "create_table"):
                table = catalog.create_table(ident, schema=arrow_schema)
                created_table = True
            with rep.step(i, "check_fileio_remote_signing"):
                io = table.io
                if not isinstance(io, FsspecFileIO):
                    raise TypeError(
                        f"table FileIO is {type(io).__name__}, not FsspecFileIO"
                    )
                if io.properties.get("s3.signer") != REMOTE_SIGNER:
                    raise RuntimeError(
                        "remote signing is not on: s3.signer is not S3V4RestSigner"
                    )
                leaked = sorted(
                    p for p in CREDENTIAL_PROPERTIES if io.properties.get(p)
                )
                if leaked:
                    raise RuntimeError(
                        f"client FileIO holds credential properties: {leaked}"
                    )
            rows = expected_rows(i)
            with rep.step(i, "append"):
                table.append(pa.Table.from_pylist(rows, schema=arrow_schema))
            with rep.step(i, "read_back"):
                actual = catalog.load_table(ident).scan().to_arrow().to_pylist()
                rep.info(i, f"read {len(actual)} rows, expected {len(rows)}")
            with rep.step(i, "compare_rows"):
                problems = compare_rows(rows, actual)
                if problems:
                    raise AssertionError("; ".join(problems[:10]))
            with rep.step(i, "purge_table"):
                catalog.purge_table(ident)
                created_table = False
            with rep.step(i, "drop_namespace"):
                catalog.drop_namespace(namespace)
                created_ns = False
            with rep.step(i, "verify_dropped"):
                if catalog.table_exists(ident):
                    raise RuntimeError(f"table {namespace}.roundtrip still exists")
                if catalog.namespace_exists(namespace):
                    raise RuntimeError(f"namespace {namespace} still exists")
        finally:
            cleanup(catalog, rep, i, ident, namespace, created_table, created_ns)

    return round_trip


def cleanup(
    catalog, rep: Reporter, i: int, ident, namespace: str, table: bool, ns: bool
) -> None:
    """After a failure, remove what this round trip created, through Lakekeeper.

    The round trip has already failed; cleanup errors are printed, never
    raised, so the original failure stays the reported cause.
    """
    for needed, name, action in (
        (table, "cleanup_purge_table", lambda: catalog.purge_table(ident)),
        (ns, "cleanup_drop_namespace", lambda: catalog.drop_namespace(namespace)),
    ):
        if not needed:
            continue
        try:
            with rep.step(i, name):
                action()
        except Exception:  # noqa: BLE001, S110 - reported by rep.step; the run already fails
            pass


def main() -> int:
    rep = Reporter(iterations=ITERATIONS)
    run_id = datetime.now(UTC).strftime("%Y%m%d%H%M%S") + "_" + uuid.uuid4().hex[:8]
    rep.line(
        f"smoke-phase1: {ITERATIONS} round trips, run id {run_id} (issue #12, ADR-0006)"
    )
    try:
        step_max_workers(rep)
        step_no_client_credentials(rep)
        catalog = load_catalog(
            rep, require_env("SMOKE_CATALOG_URI"), require_env("SMOKE_WAREHOUSE")
        )
    except Exception:  # noqa: BLE001 - the failed step printed its cause
        rep.line("RESULT: FAIL during setup, no round trip ran")
        return 1
    return run_round_trips(make_round_trip(catalog, run_id), rep)


if __name__ == "__main__":
    sys.exit(main())
