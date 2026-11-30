"""CI-safe unit tests for the Phase 1 smoke gate's pure logic (issue #12).

No cluster and no PyIceberg: phase1_roundtrip.py imports neither.

Criteria covered:
- row comparison is a pure function: match, missing row, extra row, value
  mismatch, ordering (plus duplicates, missing column, type mismatch);
- a PermissionError (S3 403) raised in any iteration makes the run fail, on
  the first failure, with no retry, and is reported as a 403;
- the run is 5 round trips, one line per step with the iteration number.
"""

from __future__ import annotations

import io

import pytest
from phase1_roundtrip import (
    ITERATIONS,
    Reporter,
    compare_rows,
    describe,
    expected_rows,
    is_forbidden,
    run_round_trips,
)

# --- compare_rows -----------------------------------------------------------


def test_compare_rows_match_returns_no_problems():
    rows = expected_rows(1)
    assert compare_rows(rows, [dict(r) for r in rows]) == []


def test_compare_rows_ordering_is_ignored():
    rows = expected_rows(2)
    assert compare_rows(rows, list(reversed(rows))) == []


def test_compare_rows_missing_row():
    rows = expected_rows(1)
    assert compare_rows(rows, rows[1:]) == ["missing row id=1"]


def test_compare_rows_extra_row():
    rows = expected_rows(1)
    extra = {**rows[0], "id": 99}
    assert compare_rows(rows, [*rows, extra]) == ["extra row id=99"]


def test_compare_rows_value_mismatch():
    rows = expected_rows(1)
    actual = [dict(r) for r in rows]
    actual[3]["amount"] = 0.0
    assert compare_rows(rows, actual) == ["row id=4: amount expected 5.0, got 0.0"]


def test_compare_rows_type_mismatch_is_a_mismatch():
    rows = expected_rows(1)
    actual = [dict(r) for r in rows]
    actual[0]["even"] = 0  # 0 == False in Python, but it is not the stored bool
    assert compare_rows(rows, actual) == ["row id=1: even expected False, got 0"]


def test_compare_rows_duplicate_key():
    rows = expected_rows(1)
    problems = compare_rows(rows, [*rows, rows[0]])
    assert problems == ["duplicate id=1 in actual rows"]


def test_compare_rows_column_missing_and_unexpected():
    rows = expected_rows(1)[:1]
    actual = [{k: v for k, v in rows[0].items() if k != "label"} | {"extra": 1}]
    assert compare_rows(rows, actual) == [
        "row id=1: unexpected column 'extra'",
        "row id=1: column 'label' missing from actual",
    ]


def test_compare_rows_empty_actual_reports_every_row():
    rows = expected_rows(1)
    assert len(compare_rows(rows, [])) == len(rows)


def test_expected_rows_are_deterministic_and_distinct_per_iteration():
    assert expected_rows(3) == expected_rows(3)
    assert expected_rows(3) != expected_rows(4)
    assert len({r["id"] for r in expected_rows(1)}) == len(expected_rows(1))


# --- run_round_trips: 5 iterations, first failure fails, no retry -----------


def run_with(round_trip, iterations=ITERATIONS):
    out = io.StringIO()
    rc = run_round_trips(
        round_trip, Reporter(out=out, iterations=iterations), iterations
    )
    return rc, out.getvalue()


def test_run_is_five_round_trips():
    assert ITERATIONS == 5


def test_all_round_trips_pass_exit_zero():
    calls = []
    rc, out = run_with(lambda i, rep: calls.append(i))
    assert rc == 0
    assert calls == [1, 2, 3, 4, 5]
    assert "RESULT: PASS, 5/5 round trips" in out


@pytest.mark.parametrize("failing", range(1, ITERATIONS + 1))
def test_permission_error_403_in_any_iteration_fails_the_run(failing):
    calls = []

    def round_trip(i, rep):
        calls.append(i)
        with rep.step(i, "append"):
            if i == failing:
                raise PermissionError("Forbidden")

    rc, out = run_with(round_trip)
    assert rc == 1
    # Stops at the first failure; nothing retried, later iterations never run.
    assert calls == list(range(1, failing + 1))
    assert f"[round trip {failing}/5] FAIL append: PermissionError: Forbidden" in out
    assert f"RESULT: FAIL in round trip {failing}/5 (S3 403/Forbidden)" in out
    assert "PASS" not in out


def test_permission_error_wrapped_by_another_exception_still_counts_as_403():
    def round_trip(i, rep):
        try:
            raise PermissionError("Access Denied")
        except PermissionError as exc:
            raise OSError("read failed") from exc

    rc, out = run_with(round_trip)
    assert rc == 1
    assert "(S3 403/Forbidden)" in out


def test_any_other_failure_also_fails_the_run_without_retry():
    calls = []

    def round_trip(i, rep):
        calls.append(i)
        with rep.step(i, "compare_rows"):
            raise AssertionError("missing row id=1")

    rc, out = run_with(round_trip)
    assert rc == 1
    assert calls == [1]
    assert "403" not in out.split("RESULT:")[1]


def test_step_prints_one_line_per_step_with_iteration_and_reraises():
    out = io.StringIO()
    rep = Reporter(out=out)
    with rep.step(2, "create_table"):
        pass
    with pytest.raises(PermissionError), rep.step(2, "read_back"):
        raise PermissionError("403")
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("[round trip 2/5] ok   create_table")
    assert lines[1].startswith("[round trip 2/5] FAIL read_back: PermissionError: 403")


@pytest.mark.parametrize(
    ("exc", "forbidden"),
    [
        (PermissionError("x"), True),
        (OSError("An error occurred (403) when calling HeadObject"), True),
        (RuntimeError("AccessDenied"), True),
        (RuntimeError("timeout"), False),
        (ValueError("no such table"), False),
    ],
)
def test_is_forbidden(exc, forbidden):
    assert is_forbidden(exc) is forbidden
    assert ("[S3 403/Forbidden" in describe(exc)) is forbidden
