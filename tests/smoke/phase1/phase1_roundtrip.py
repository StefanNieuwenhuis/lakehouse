"""Pure parts of the Phase 1 smoke gate (issue #12): rows, comparison, runner.

Nothing here imports PyIceberg or talks to a cluster, so `make test` runs the
unit tests for this module in CI. phase1_smoke.py supplies the real round trip.

Rules from ADR-0006 (spike #3 amendment) that this module enforces:
- the round trip runs ITERATIONS (5) times in one Job run;
- the run stops and fails on the first failure, in any step of any iteration;
- nothing is retried or swallowed. An S3 403 / Forbidden / Access Denied
  (s3fs raises PermissionError) is a failure like any other, and is named as
  such in the output.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, TextIO

# Changing this needs an amendment to ADR-0006.
ITERATIONS = 5

# Key column of the smoke table; every row has a unique value.
KEY = "id"

# Text that marks an S3 authorization failure in an exception message.
FORBIDDEN_MARKERS = ("403", "forbidden", "accessdenied", "access denied")

Row = Mapping[str, Any]


def expected_rows(iteration: int) -> list[dict[str, Any]]:
    """Deterministic rows for one round trip.

    The same iteration number always gives the same rows. amount is a
    multiple of 0.25, so it is exact in a float64 and compares with ==.
    """
    return [
        {
            KEY: n,
            "label": f"iteration-{iteration}-row-{n:02d}",
            "amount": n * 1.25,
            "even": n % 2 == 0,
            "iteration": iteration,
        }
        for n in range(1, 11)
    ]


def compare_rows(
    expected: Sequence[Row], actual: Sequence[Row], key: str = KEY
) -> list[str]:
    """Compare two row sets by key, ignoring order.

    Returns one message per difference (empty list: the sets are equal).
    Detects missing rows, extra rows, duplicate keys and value mismatches,
    including a column present on one side only. Never raises on bad data.
    """
    problems: list[str] = []

    def index(rows: Sequence[Row], side: str) -> dict[Any, Row]:
        out: dict[Any, Row] = {}
        for pos, row in enumerate(rows):
            if key not in row:
                problems.append(f"{side} row at position {pos} has no {key!r} column")
                continue
            k = row[key]
            if k in out:
                problems.append(f"duplicate {key}={k!r} in {side} rows")
                continue
            out[k] = row
        return out

    exp = index(expected, "expected")
    act = index(actual, "actual")

    for k in sorted(exp.keys() - act.keys(), key=repr):
        problems.append(f"missing row {key}={k!r}")
    for k in sorted(act.keys() - exp.keys(), key=repr):
        problems.append(f"extra row {key}={k!r}")
    for k in sorted(exp.keys() & act.keys(), key=repr):
        e, a = exp[k], act[k]
        for col in sorted(e.keys() | a.keys()):
            if col not in a:
                problems.append(f"row {key}={k!r}: column {col!r} missing from actual")
            elif col not in e:
                problems.append(f"row {key}={k!r}: unexpected column {col!r}")
            elif e[col] != a[col] or type(e[col]) is not type(a[col]):
                problems.append(
                    f"row {key}={k!r}: {col} expected {e[col]!r}, got {a[col]!r}"
                )
    return problems


def is_forbidden(exc: BaseException) -> bool:
    """True if exc, or any exception it was raised from, is an S3 403."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, PermissionError):
            return True
        text = f"{type(cur).__name__} {cur}".lower()
        if any(m in text for m in FORBIDDEN_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def describe(exc: BaseException) -> str:
    """One-line description of a failure, flagging S3 403s."""
    msg = " ".join(str(exc).split()) or "(no message)"
    if len(msg) > 400:
        msg = msg[:400] + "..."
    tag = (
        " [S3 403/Forbidden: unsigned or refused request]" if is_forbidden(exc) else ""
    )
    return f"{type(exc).__name__}: {msg}{tag}"


class Reporter:
    """Prints one line per step, with the iteration number."""

    def __init__(self, out: TextIO | None = None, iterations: int = ITERATIONS) -> None:
        self.out = out if out is not None else sys.stdout
        self.iterations = iterations

    def line(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def _prefix(self, iteration: int | None) -> str:
        return (
            "[setup]"
            if iteration is None
            else f"[round trip {iteration}/{self.iterations}]"
        )

    @contextmanager
    def step(self, iteration: int | None, name: str) -> Iterator[None]:
        """Run one step: print ok or FAIL, and re-raise any failure unchanged."""
        start = time.monotonic()
        try:
            yield
        except BaseException as exc:
            self.line(f"{self._prefix(iteration)} FAIL {name}: {describe(exc)}")
            raise
        self.line(
            f"{self._prefix(iteration)} ok   {name} ({time.monotonic() - start:.2f}s)"
        )

    def info(self, iteration: int | None, text: str) -> None:
        self.line(f"{self._prefix(iteration)} info {text}")


RoundTrip = Callable[[int, Reporter], None]


def run_round_trips(
    round_trip: RoundTrip, reporter: Reporter, iterations: int = ITERATIONS
) -> int:
    """Run round_trip for iterations 1..n; stop at the first failure.

    Returns the process exit code: 0 if every round trip passed, else 1.
    No retry: a failed round trip, whatever the error, fails the run.
    """
    for i in range(1, iterations + 1):
        try:
            round_trip(i, reporter)
        except Exception as exc:  # noqa: BLE001 - every failure fails the run, never retried
            kind = " (S3 403/Forbidden)" if is_forbidden(exc) else ""
            reporter.line(
                f"RESULT: FAIL in round trip {i}/{iterations}{kind}: {describe(exc)}. "
                "Not retried (ADR-0006)."
            )
            return 1
    reporter.line(f"RESULT: PASS, {iterations}/{iterations} round trips")
    return 0
