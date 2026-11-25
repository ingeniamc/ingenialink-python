"""Unit tests for the private TSN timespec helpers, exercised through ctypes."""

from __future__ import annotations

import ctypes
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

TSN_DIR = Path(__file__).resolve().parent.parent / "ingenialink" / "tsn"
NANOSECONDS_PER_SECOND = 1_000_000_000
UINT64_MAX = 2**64 - 1
IS_LINUX_AARCH64 = sys.platform.startswith("linux") and platform.machine().lower() == "aarch64"
# Boundary tests assume time_t is a signed 64-bit long, as on the validated AArch64 target.
requires_validated_time_t = pytest.mark.skipif(
    not IS_LINUX_AARCH64,
    reason="Boundary tests assume the validated Linux AArch64 time_t ABI.",
)


class Timespec(ctypes.Structure):
    """Mirror of the C struct timespec for the current platform."""

    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


@pytest.fixture(scope="module")
def timespec_library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ctypes.CDLL]:
    """Compile tsn_timespec.c into a shared library and load it.

    Yields:
        The loaded shared library with the timespec signatures declared.
    """
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("A C compiler is required to build the timespec helpers.")

    build_dir = tmp_path_factory.mktemp("tsn_timespec")
    library_path = build_dir / "libtsn_timespec.so"
    subprocess.run(
        [
            compiler,
            "-shared",
            "-fPIC",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            str(TSN_DIR),
            str(TSN_DIR / "tsn_timespec.c"),
            "-o",
            str(library_path),
        ],
        check=True,
    )

    library = ctypes.CDLL(str(library_path))
    _declare_signatures(library)
    yield library


def _declare_signatures(library: ctypes.CDLL) -> None:
    """Declare argument and return types for each helper."""
    library.tsn_timespec_add_ns.argtypes = [ctypes.POINTER(Timespec), ctypes.c_uint64]
    library.tsn_timespec_add_ns.restype = ctypes.c_bool
    library.tsn_timespec_difference_ns.argtypes = [
        ctypes.POINTER(Timespec),
        ctypes.POINTER(Timespec),
    ]
    library.tsn_timespec_difference_ns.restype = ctypes.c_uint64
    library.tsn_timespec_advance_deadline.argtypes = [
        ctypes.POINTER(Timespec),
        ctypes.POINTER(Timespec),
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_uint64),
    ]
    library.tsn_timespec_advance_deadline.restype = ctypes.c_bool
    library.tsn_timespec_next_cycle_deadline.argtypes = [
        ctypes.POINTER(Timespec),
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.POINTER(Timespec),
    ]
    library.tsn_timespec_next_cycle_deadline.restype = ctypes.c_bool
    library.tsn_timespec_send_limit_ns.argtypes = [
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint64,
    ]
    library.tsn_timespec_send_limit_ns.restype = ctypes.c_uint64
    library.tsn_timespec_send_is_late.argtypes = [
        ctypes.POINTER(Timespec),
        ctypes.POINTER(Timespec),
        ctypes.c_uint64,
    ]
    library.tsn_timespec_send_is_late.restype = ctypes.c_bool


def _ts(seconds: int, nanoseconds: int = 0) -> Timespec:
    """Build a normalized timespec from seconds and nanoseconds.

    Returns:
        The timespec built from the given values.
    """
    return Timespec(seconds, nanoseconds)


def test_add_ns_carries_into_seconds(timespec_library: ctypes.CDLL) -> None:
    """Verify that a nanosecond addition carries correctly into tv_sec."""
    point = _ts(1, 900_000_000)

    assert timespec_library.tsn_timespec_add_ns(ctypes.byref(point), 200_000_000)
    assert (point.tv_sec, point.tv_nsec) == (2, 100_000_000)


def test_add_ns_without_carry(timespec_library: ctypes.CDLL) -> None:
    """Verify that a sub-second addition does not carry into tv_sec."""
    point = _ts(1, 100)

    assert timespec_library.tsn_timespec_add_ns(ctypes.byref(point), 200)
    assert (point.tv_sec, point.tv_nsec) == (1, 300)


def test_difference_of_equal_points_is_zero(timespec_library: ctypes.CDLL) -> None:
    """Verify that identical time points produce a zero difference."""
    earlier = _ts(7, 500)
    later = _ts(7, 500)

    assert (
        timespec_library.tsn_timespec_difference_ns(ctypes.byref(later), ctypes.byref(earlier)) == 0
    )


def test_difference_without_borrow(timespec_library: ctypes.CDLL) -> None:
    """Verify a difference whose nanoseconds field does not need borrowing."""
    earlier = _ts(2, 300)
    later = _ts(5, 800)

    assert (
        timespec_library.tsn_timespec_difference_ns(ctypes.byref(later), ctypes.byref(earlier))
        == 3_000_000_500
    )


def test_helpers_reject_non_normalized_input(timespec_library: ctypes.CDLL) -> None:
    """Verify that inputs outside the normalized contract are rejected deterministically."""
    invalid = _ts(1, NANOSECONDS_PER_SECOND)
    valid = _ts(1, 0)
    skipped = ctypes.c_uint64(7)

    assert not timespec_library.tsn_timespec_add_ns(ctypes.byref(invalid), 1)
    assert (
        timespec_library.tsn_timespec_difference_ns(ctypes.byref(invalid), ctypes.byref(valid)) == 0
    )
    assert not timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(valid), ctypes.byref(invalid), 1, ctypes.byref(skipped)
    )
    assert skipped.value == 7


@requires_validated_time_t
def test_add_ns_rejects_time_t_overflow_and_keeps_input(timespec_library: ctypes.CDLL) -> None:
    """Verify that an overflowing addition fails and leaves the timespec unchanged."""
    max_seconds = 2**63 - 1
    point = _ts(max_seconds, 0)

    assert not timespec_library.tsn_timespec_add_ns(ctypes.byref(point), UINT64_MAX)
    assert (point.tv_sec, point.tv_nsec) == (max_seconds, 0)


def test_difference_returns_zero_when_later_precedes_earlier(
    timespec_library: ctypes.CDLL,
) -> None:
    """Verify that a reversed difference is reported as zero."""
    earlier = _ts(5, 0)
    later = _ts(4, NANOSECONDS_PER_SECOND - 1)

    assert (
        timespec_library.tsn_timespec_difference_ns(ctypes.byref(later), ctypes.byref(earlier)) == 0
    )


def test_difference_handles_seconds_and_nanoseconds(timespec_library: ctypes.CDLL) -> None:
    """Verify a positive difference across a second boundary."""
    earlier = _ts(10, 999_999_999)
    later = _ts(12, 1)

    assert (
        timespec_library.tsn_timespec_difference_ns(ctypes.byref(later), ctypes.byref(earlier))
        == 1_000_000_002
    )


def test_difference_saturates_instead_of_wrapping(timespec_library: ctypes.CDLL) -> None:
    """Verify that a difference too large for uint64 saturates to UINT64_MAX."""
    earlier = _ts(0, 0)
    later = _ts(2**62, 0)

    assert (
        timespec_library.tsn_timespec_difference_ns(ctypes.byref(later), ctypes.byref(earlier))
        == UINT64_MAX
    )


def test_advance_deadline_skips_stale_ticks(timespec_library: ctypes.CDLL) -> None:
    """Verify that a late wake-up moves to the next grid tick and counts skipped ticks."""
    period_ns = 1_000_000
    deadline = _ts(0, 0)
    now = _ts(0, 3_500_000)
    skipped = ctypes.c_uint64(0)

    assert timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), period_ns, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (0, 4_000_000)
    assert skipped.value == 3


def test_advance_deadline_rejects_zero_period(timespec_library: ctypes.CDLL) -> None:
    """Verify that a zero period fails without touching the deadline or skip count."""
    deadline = _ts(1, 0)
    now = _ts(2, 0)
    skipped = ctypes.c_uint64(7)

    assert not timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), 0, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (1, 0)
    assert skipped.value == 7


def test_advance_deadline_when_on_time(timespec_library: ctypes.CDLL) -> None:
    """Verify that an on-time wake-up advances by one period with no skipped ticks."""
    period_ns = 1_000_000
    deadline = _ts(1, 0)
    now = _ts(1, 0)
    skipped = ctypes.c_uint64(7)

    assert timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), period_ns, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (1, 1_000_000)
    assert skipped.value == 0


def test_advance_deadline_before_current_deadline(timespec_library: ctypes.CDLL) -> None:
    """Verify that an early wake-up keeps the current deadline as the next tick."""
    period_ns = 1_000_000
    deadline = _ts(2, 0)
    now = _ts(1, 500_000_000)
    skipped = ctypes.c_uint64(7)

    assert timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), period_ns, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (2, 0)
    assert skipped.value == 0


@pytest.mark.parametrize(
    ("deadline_ns", "now_ns", "expected_next_ns", "expected_skipped"),
    [
        (10_000_000, 10_000_000, 11_000_000, 0),
        (10_000_000, 10_050_000, 11_000_000, 0),
        (10_000_000, 10_999_999, 11_000_000, 0),
        (10_000_000, 11_000_000, 12_000_000, 1),
        (10_000_000, 11_050_000, 12_000_000, 1),
        (10_000_000, 13_200_000, 14_000_000, 3),
        # Same boundaries on a grid shifted by a 500 us TX offset.
        (10_500_000, 10_550_000, 11_500_000, 0),
        (10_500_000, 11_500_000, 12_500_000, 1),
    ],
)
def test_advance_deadline_reports_skipped_cycle_boundaries(
    timespec_library: ctypes.CDLL,
    deadline_ns: int,
    now_ns: int,
    expected_next_ns: int,
    expected_skipped: int,
) -> None:
    """Verify the skipped-tick boundaries used by the worker's send-or-skip policy."""
    period_ns = 1_000_000
    deadline = _ts(*divmod(deadline_ns, NANOSECONDS_PER_SECOND))
    now = _ts(*divmod(now_ns, NANOSECONDS_PER_SECOND))
    skipped = ctypes.c_uint64(7)

    assert timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), period_ns, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == divmod(expected_next_ns, NANOSECONDS_PER_SECOND)
    assert skipped.value == expected_skipped


def test_helpers_reject_null_pointers(timespec_library: ctypes.CDLL) -> None:
    """Verify that NULL pointer arguments are rejected without modifying valid outputs."""
    valid = _ts(1, 0)
    other = _ts(2, 0)
    skipped = ctypes.c_uint64(7)

    assert not timespec_library.tsn_timespec_add_ns(None, 1)
    assert timespec_library.tsn_timespec_difference_ns(None, ctypes.byref(valid)) == 0
    assert timespec_library.tsn_timespec_difference_ns(ctypes.byref(valid), None) == 0

    assert not timespec_library.tsn_timespec_advance_deadline(
        None, ctypes.byref(other), 1, ctypes.byref(skipped)
    )
    assert not timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(valid), None, 1, ctypes.byref(skipped)
    )
    assert not timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(valid), ctypes.byref(other), 1, None
    )
    assert (valid.tv_sec, valid.tv_nsec) == (1, 0)
    assert (other.tv_sec, other.tv_nsec) == (2, 0)
    assert skipped.value == 7


@requires_validated_time_t
def test_advance_deadline_overflow_preserves_outputs(timespec_library: ctypes.CDLL) -> None:
    """Verify that an advance past time_t max fails and leaves the deadline and skip count."""
    max_seconds = 2**63 - 1
    deadline = _ts(max_seconds, 0)
    now = _ts(max_seconds, 0)
    skipped = ctypes.c_uint64(7)

    assert not timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), NANOSECONDS_PER_SECOND, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (max_seconds, 0)
    assert skipped.value == 7


@requires_validated_time_t
def test_advance_deadline_rejects_saturated_difference_and_preserves_outputs(
    timespec_library: ctypes.CDLL,
) -> None:
    """Verify that a difference beyond UINT64_MAX nanoseconds fails and keeps the outputs."""
    deadline = _ts(0, 0)
    now = _ts(2**62, 0)
    skipped = ctypes.c_uint64(7)

    assert not timespec_library.tsn_timespec_advance_deadline(
        ctypes.byref(deadline), ctypes.byref(now), 1_000_000, ctypes.byref(skipped)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (0, 0)
    assert skipped.value == 7


def test_send_limit_leaves_guard_before_next_tick(timespec_library: ctypes.CDLL) -> None:
    """Test that the send limit keeps the guard before the next tick."""
    assert timespec_library.tsn_timespec_send_limit_ns(1_000_000, 0, 300_000) == 700_000


def test_send_limit_is_zero_when_offset_and_guard_fill_period(
    timespec_library: ctypes.CDLL,
) -> None:
    """Test that the send limit is zero when the offset and guard fill the period."""
    # 700 us offset plus 300 us guard equals the 1 ms period, so no send window remains.
    assert timespec_library.tsn_timespec_send_limit_ns(1_000_000, 700_000, 300_000) == 0


def test_send_limit_is_zero_without_overflow_when_sum_exceeds_period(
    timespec_library: ctypes.CDLL,
) -> None:
    """Test that an oversized offset and guard give a zero send limit without overflow."""
    # 2**63 + 2**63 wraps to 0 in uint64, so a naive sum would look like a valid limit.
    huge = 2**63
    assert timespec_library.tsn_timespec_send_limit_ns(1_000_000, huge, huge) == 0


def test_send_is_late_only_past_limit(timespec_library: ctypes.CDLL) -> None:
    """Test that a send is late only when it starts after the limit."""
    deadline = _ts(0, 0)
    limit = 700_000
    assert not timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(_ts(0, 0)), limit
    )
    assert not timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(_ts(0, 700_000)), limit
    )
    assert timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(_ts(0, 700_001)), limit
    )


def test_send_is_late_with_zero_limit_only_after_deadline(timespec_library: ctypes.CDLL) -> None:
    """Test that with no send window a send is late only after its deadline."""
    deadline = _ts(3, 500)
    assert not timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(_ts(3, 500)), 0
    )
    assert timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(_ts(3, 501)), 0
    )


def test_send_is_late_across_second_boundary(timespec_library: ctypes.CDLL) -> None:
    """Test that the lateness check handles a deadline in the previous second."""
    deadline = _ts(5, 999_999_900)
    # now is exactly 200 ns after the deadline, across the second boundary.
    now = _ts(6, 100)
    assert not timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(now), 200
    )
    assert timespec_library.tsn_timespec_send_is_late(
        ctypes.byref(deadline), ctypes.byref(now), 199
    )


def _timespec_from_ns(nanoseconds: int) -> Timespec:
    """Build a normalized timespec from an absolute nanosecond count.

    Returns:
        The timespec representing the given instant.
    """
    seconds, nanos = divmod(nanoseconds, NANOSECONDS_PER_SECOND)
    return _ts(seconds, nanos)


def _next_cycle_deadline(
    library: ctypes.CDLL,
    now: Timespec,
    period_ns: int,
    offset_ns: int,
    deadline: Timespec,
) -> bool:
    """Call the next-deadline helper with pointers to the given timespecs.

    Returns:
        The helper's success flag.
    """
    return bool(
        library.tsn_timespec_next_cycle_deadline(
            ctypes.byref(now), period_ns, offset_ns, ctypes.byref(deadline)
        )
    )


def _reference_next_deadline(now_ns: int, period_ns: int, offset_ns: int) -> int:
    """Find the smallest grid deadline strictly after now by linear search.

    Returns:
        The reference deadline in nanoseconds.
    """
    index = max(0, (now_ns - offset_ns) // period_ns - 1)
    while index * period_ns + offset_ns <= now_ns:
        index += 1
    return index * period_ns + offset_ns


@pytest.mark.parametrize(
    ("now_ns", "period_ns", "offset_ns", "expected_ns"),
    [
        (1_150_000, 1_000_000, 200_000, 1_200_000),
        (1_200_000, 1_000_000, 200_000, 2_200_000),
        (1_250_000, 1_000_000, 200_000, 2_200_000),
        (1_500_000, 1_000_000, 0, 2_000_000),
        (0, 1_000_000, 999_999, 999_999),
        (999_999, 1_000_000, 999_999, 1_999_999),
        (999_900_000, 1_000_000, 500_000, 1_000_500_000),
        (1_000_000_000, 333_333, 100, 1_000_332_433),
        (1_000_000_123_456_789, 1_000_000, 200_000, 1_000_000_124_200_000),
    ],
)
def test_next_cycle_deadline_returns_first_strictly_future_tick(
    timespec_library: ctypes.CDLL,
    now_ns: int,
    period_ns: int,
    offset_ns: int,
    expected_ns: int,
) -> None:
    """Verify that the helper returns the first global deadline strictly after now."""
    deadline = _ts(0, 0)

    assert _next_cycle_deadline(
        timespec_library, _timespec_from_ns(now_ns), period_ns, offset_ns, deadline
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == divmod(expected_ns, NANOSECONDS_PER_SECOND)


@pytest.mark.parametrize(
    ("period_ns", "offset_ns"),
    [(1, 0), (7, 0), (7, 6), (10, 3), (333_333, 100), (1_000_000, 0), (1_000_000, 999_999)],
)
def test_next_cycle_deadline_matches_reference_grid(
    timespec_library: ctypes.CDLL,
    period_ns: int,
    offset_ns: int,
) -> None:
    """Verify the helper against a linear search around several grid ticks."""
    samples: set[int] = set()
    for cycle in range(4):
        tick = cycle * period_ns + offset_ns
        samples.update(range(max(0, tick - 2), tick + 3))

    for now_ns in sorted(samples):
        deadline = _ts(0, 0)
        assert _next_cycle_deadline(
            timespec_library, _timespec_from_ns(now_ns), period_ns, offset_ns, deadline
        )
        expected_ns = _reference_next_deadline(now_ns, period_ns, offset_ns)
        assert (deadline.tv_sec, deadline.tv_nsec) == divmod(expected_ns, NANOSECONDS_PER_SECOND)


@pytest.mark.parametrize(
    ("now", "period_ns", "offset_ns"),
    [
        pytest.param(None, 1_000_000, 0, id="null-now"),
        pytest.param(_ts(1, 0), 0, 0, id="zero-period"),
        pytest.param(_ts(1, 0), 1_000_000, 1_000_000, id="offset-equal-to-period"),
        pytest.param(_ts(1, 0), 1_000_000, 1_000_001, id="offset-above-period"),
        pytest.param(_ts(1, NANOSECONDS_PER_SECOND), 1_000_000, 0, id="nanoseconds-at-second"),
        pytest.param(_ts(1, -1), 1_000_000, 0, id="negative-nanoseconds"),
        pytest.param(_ts(-1, 0), 1_000_000, 0, id="negative-seconds"),
    ],
)
def test_next_cycle_deadline_rejects_invalid_input_and_keeps_output(
    timespec_library: ctypes.CDLL,
    now: Timespec | None,
    period_ns: int,
    offset_ns: int,
) -> None:
    """Verify that invalid inputs fail and leave the caller's deadline unchanged."""
    deadline = _ts(123, 456)
    now_pointer = None if now is None else ctypes.byref(now)

    assert not timespec_library.tsn_timespec_next_cycle_deadline(
        now_pointer, period_ns, offset_ns, ctypes.byref(deadline)
    )
    assert (deadline.tv_sec, deadline.tv_nsec) == (123, 456)


def test_next_cycle_deadline_rejects_null_deadline(timespec_library: ctypes.CDLL) -> None:
    """Verify that a NULL output pointer is rejected without touching the input."""
    now = _ts(1, 0)

    assert not timespec_library.tsn_timespec_next_cycle_deadline(
        ctypes.byref(now), 1_000_000, 0, None
    )
    assert (now.tv_sec, now.tv_nsec) == (1, 0)


@requires_validated_time_t
def test_next_cycle_deadline_detects_nanosecond_overflow(
    timespec_library: ctypes.CDLL,
) -> None:
    """Verify that a now value whose nanosecond count overflows uint64 is rejected."""
    now = _ts(2**35, 0)
    deadline = _ts(123, 456)

    assert not _next_cycle_deadline(timespec_library, now, 1_000_000_000, 0, deadline)
    assert (deadline.tv_sec, deadline.tv_nsec) == (123, 456)


@requires_validated_time_t
def test_next_cycle_deadline_detects_candidate_overflow(
    timespec_library: ctypes.CDLL,
) -> None:
    """Verify that a deadline beyond UINT64_MAX nanoseconds is rejected."""
    now = _ts(18_446_744_073, 709_551_615)
    deadline = _ts(123, 456)

    assert not _next_cycle_deadline(timespec_library, now, 1_000_000_000, 0, deadline)
    assert (deadline.tv_sec, deadline.tv_nsec) == (123, 456)
