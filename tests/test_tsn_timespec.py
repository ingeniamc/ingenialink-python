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
