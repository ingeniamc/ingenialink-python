"""Unit tests for the TX timestamp correlation ring, run through ctypes."""

from __future__ import annotations

import ctypes
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

TSN_DIR = Path(__file__).resolve().parent.parent / "ingenialink" / "tsn"

# Mirrors TSN_TX_CORRELATION_CAPACITY in tsn_tx_correlation.h.
CAPACITY = 256
UINT32_MAX = 0xFFFFFFFF

# Mirrors tsn_tx_correlation_result_t in tsn_tx_correlation.h.
OK = 0
INVALID_ARGUMENT = 1
FULL = 2
UNKNOWN_ID = 3
DUPLICATE_ID = 4

SENTINEL_ID = 0xDEADBEEF
SENTINEL_CYCLE = 0xABCDEF
SENTINEL_DEADLINE = (-1, -1)

# Adds accessors the production header does not export. They read and write the real struct.
WRAPPER_SOURCE = """
#include <stddef.h>
#include "tsn_tx_correlation.c"

size_t tsn_tx_correlation_test_size(void)
{
    return sizeof(tsn_tx_correlation_t);
}

void tsn_tx_correlation_test_set_next_id(tsn_tx_correlation_t *correlation, uint32_t next_id)
{
    correlation->next_timestamp_id = next_id;
}
"""


class Timespec(ctypes.Structure):
    """Mirror of struct timespec on LP64 Linux."""

    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_nsec", ctypes.c_long),
    ]


def _deadline(seconds: int = 1, nanoseconds: int = 0) -> Timespec:
    return Timespec(seconds, nanoseconds)


@pytest.fixture(scope="module")
def tx_library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ctypes.CDLL]:
    """Compile tsn_tx_correlation.c with a test wrapper into a shared library and load it.

    Yields:
        The loaded shared library with the correlation signatures declared.
    """
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("A C compiler is required to build the TX correlation helpers.")

    build_dir = tmp_path_factory.mktemp("tsn_tx_correlation")
    wrapper_path = build_dir / "tsn_tx_correlation_wrapper.c"
    wrapper_path.write_text(WRAPPER_SOURCE, encoding="utf-8")
    library_path = build_dir / "libtsn_tx_correlation.so"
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
            str(wrapper_path),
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
    library.tsn_tx_correlation_test_size.argtypes = []
    library.tsn_tx_correlation_test_size.restype = ctypes.c_size_t

    library.tsn_tx_correlation_test_set_next_id.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    library.tsn_tx_correlation_test_set_next_id.restype = None

    library.tsn_tx_correlation_init.argtypes = [ctypes.c_void_p]
    library.tsn_tx_correlation_init.restype = None

    library.tsn_tx_correlation_reset.argtypes = [ctypes.c_void_p]
    library.tsn_tx_correlation_reset.restype = None

    library.tsn_tx_correlation_record.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint64,
        ctypes.POINTER(Timespec),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    library.tsn_tx_correlation_record.restype = ctypes.c_int

    library.tsn_tx_correlation_resolve.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(Timespec),
    ]
    library.tsn_tx_correlation_resolve.restype = ctypes.c_int

    library.tsn_tx_correlation_pending_count.argtypes = [ctypes.c_void_p]
    library.tsn_tx_correlation_pending_count.restype = ctypes.c_uint64


class Correlator:
    """Owns one correlation table and forwards calls to the C library."""

    def __init__(self, library: ctypes.CDLL) -> None:
        self.library = library
        self.buffer = ctypes.create_string_buffer(library.tsn_tx_correlation_test_size())
        self.handle = ctypes.cast(self.buffer, ctypes.c_void_p)
        library.tsn_tx_correlation_init(self.handle)

    def record(
        self,
        cycle_sequence: int = 1,
        deadline: Timespec | None = None,
    ) -> tuple[int, int]:
        """Record a transmission.

        Returns:
            Tuple of the C result code and the assigned timestamp ID.
        """
        if deadline is None:
            deadline = _deadline()
        timestamp_id = ctypes.c_uint32(SENTINEL_ID)
        result = self.library.tsn_tx_correlation_record(
            self.handle,
            cycle_sequence,
            ctypes.byref(deadline),
            ctypes.byref(timestamp_id),
        )
        return int(result), timestamp_id.value

    def resolve(self, timestamp_id: int) -> tuple[int, int, tuple[int, int]]:
        """Resolve a timestamp ID.

        Returns:
            Tuple of the C result code, the cycle sequence, and (tv_sec, tv_nsec).
        """
        cycle = ctypes.c_uint64(SENTINEL_CYCLE)
        deadline = _deadline(*SENTINEL_DEADLINE)
        result = self.library.tsn_tx_correlation_resolve(
            self.handle,
            timestamp_id,
            ctypes.byref(cycle),
            ctypes.byref(deadline),
        )
        return int(result), cycle.value, (deadline.tv_sec, deadline.tv_nsec)

    def reset(self) -> None:
        """Clear all entries and restart IDs at zero."""
        self.library.tsn_tx_correlation_reset(self.handle)

    def pending_count(self) -> int:
        """Return the number of pending entries."""
        return int(self.library.tsn_tx_correlation_pending_count(self.handle))

    def set_next_id(self, next_id: int) -> None:
        """Force the next timestamp ID through the test wrapper."""
        self.library.tsn_tx_correlation_test_set_next_id(self.handle, next_id)


@pytest.fixture
def correlator(tx_library: ctypes.CDLL) -> Correlator:
    return Correlator(tx_library)


# Init and reset


def test_init_leaves_no_pending_entries(correlator: Correlator) -> None:
    assert correlator.pending_count() == 0
    assert correlator.resolve(0)[0] == UNKNOWN_ID


def test_init_and_pending_count_accept_null(correlator: Correlator) -> None:
    library = correlator.library
    library.tsn_tx_correlation_init(None)
    library.tsn_tx_correlation_reset(None)
    assert library.tsn_tx_correlation_pending_count(None) == 0


def test_reset_drops_pending_entries(correlator: Correlator) -> None:
    _, timestamp_id = correlator.record()
    correlator.reset()
    assert correlator.pending_count() == 0
    assert correlator.resolve(timestamp_id)[0] == UNKNOWN_ID


def test_reset_drops_resolved_entries(correlator: Correlator) -> None:
    _, timestamp_id = correlator.record()
    correlator.resolve(timestamp_id)
    correlator.reset()
    assert correlator.resolve(timestamp_id)[0] == UNKNOWN_ID


def test_reset_restarts_ids_at_zero(correlator: Correlator) -> None:
    for _ in range(3):
        correlator.record()
    correlator.reset()
    assert correlator.record() == (OK, 0)


def test_reset_after_wrap_restarts_ids_at_zero(correlator: Correlator) -> None:
    correlator.set_next_id(UINT32_MAX)
    correlator.record()
    correlator.reset()
    assert correlator.record() == (OK, 0)


# Recording


def test_first_and_second_ids_are_zero_and_one(correlator: Correlator) -> None:
    assert correlator.record() == (OK, 0)
    assert correlator.record() == (OK, 1)


def test_record_stores_sequence_and_deadline(correlator: Correlator) -> None:
    _, timestamp_id = correlator.record(cycle_sequence=42, deadline=_deadline(7, 500))
    assert correlator.resolve(timestamp_id) == (OK, 42, (7, 500))


def test_largest_valid_nanoseconds_is_accepted(correlator: Correlator) -> None:
    assert correlator.record(deadline=_deadline(5, 999_999_999))[0] == OK


@pytest.mark.parametrize(
    ("seconds", "nanoseconds"),
    [(1, 1_000_000_000), (1, -1), (-1, 0)],
)
def test_unnormalized_deadline_is_rejected(
    correlator: Correlator,
    seconds: int,
    nanoseconds: int,
) -> None:
    result, timestamp_id = correlator.record(deadline=_deadline(seconds, nanoseconds))
    assert result == INVALID_ARGUMENT
    assert timestamp_id == SENTINEL_ID
    assert correlator.pending_count() == 0
    assert correlator.record() == (OK, 0)


def test_null_pointers_are_rejected(correlator: Correlator) -> None:
    library = correlator.library
    timestamp_id = ctypes.c_uint32(SENTINEL_ID)
    cycle = ctypes.c_uint64(SENTINEL_CYCLE)
    deadline = _deadline()

    assert (
        library.tsn_tx_correlation_record(
            None, 1, ctypes.byref(deadline), ctypes.byref(timestamp_id)
        )
        == INVALID_ARGUMENT
    )
    assert (
        library.tsn_tx_correlation_record(correlator.handle, 1, None, ctypes.byref(timestamp_id))
        == INVALID_ARGUMENT
    )
    assert (
        library.tsn_tx_correlation_record(correlator.handle, 1, ctypes.byref(deadline), None)
        == INVALID_ARGUMENT
    )
    assert timestamp_id.value == SENTINEL_ID
    assert correlator.pending_count() == 0

    _, known_id = correlator.record()
    assert (
        library.tsn_tx_correlation_resolve(
            None, known_id, ctypes.byref(cycle), ctypes.byref(deadline)
        )
        == INVALID_ARGUMENT
    )
    assert (
        library.tsn_tx_correlation_resolve(
            correlator.handle, known_id, None, ctypes.byref(deadline)
        )
        == INVALID_ARGUMENT
    )
    assert (
        library.tsn_tx_correlation_resolve(correlator.handle, known_id, ctypes.byref(cycle), None)
        == INVALID_ARGUMENT
    )
    assert correlator.pending_count() == 1


# Resolution


def test_resolve_decrements_pending_count(correlator: Correlator) -> None:
    _, first_id = correlator.record()
    correlator.record()
    assert correlator.pending_count() == 2
    assert correlator.resolve(first_id)[0] == OK
    assert correlator.pending_count() == 1


def test_resolving_twice_reports_duplicate(correlator: Correlator) -> None:
    _, timestamp_id = correlator.record()
    correlator.resolve(timestamp_id)
    assert correlator.resolve(timestamp_id)[0] == DUPLICATE_ID


def test_unrecorded_id_is_unknown(correlator: Correlator) -> None:
    correlator.record()
    assert correlator.resolve(5)[0] == UNKNOWN_ID


def test_overwritten_id_is_unknown(correlator: Correlator) -> None:
    for _ in range(CAPACITY):
        _, timestamp_id = correlator.record()
        correlator.resolve(timestamp_id)

    assert correlator.record() == (OK, CAPACITY)
    assert correlator.resolve(0)[0] == UNKNOWN_ID
    assert correlator.resolve(CAPACITY)[0] == OK


def test_failed_resolve_preserves_outputs(correlator: Correlator) -> None:
    _, timestamp_id = correlator.record(cycle_sequence=9, deadline=_deadline(3, 4))
    correlator.resolve(timestamp_id)

    assert correlator.resolve(timestamp_id) == (DUPLICATE_ID, SENTINEL_CYCLE, SENTINEL_DEADLINE)
    assert correlator.resolve(99) == (UNKNOWN_ID, SENTINEL_CYCLE, SENTINEL_DEADLINE)


# Capacity


def test_capacity_pending_entries_are_accepted(correlator: Correlator) -> None:
    results = [correlator.record() for _ in range(CAPACITY)]
    assert results == [(OK, timestamp_id) for timestamp_id in range(CAPACITY)]
    assert correlator.pending_count() == CAPACITY


def test_record_beyond_capacity_returns_full(correlator: Correlator) -> None:
    for _ in range(CAPACITY):
        correlator.record()
    assert correlator.record() == (FULL, SENTINEL_ID)
    assert correlator.pending_count() == CAPACITY


def test_full_ring_keeps_pending_entries_intact(correlator: Correlator) -> None:
    for index in range(CAPACITY):
        correlator.record(cycle_sequence=100 + index)

    assert correlator.record(cycle_sequence=999)[0] == FULL
    assert correlator.resolve(0)[:2] == (OK, 100)


def test_full_ring_does_not_advance_next_id(correlator: Correlator) -> None:
    for _ in range(CAPACITY):
        correlator.record()

    assert correlator.record()[0] == FULL
    assert correlator.resolve(0)[0] == OK
    assert correlator.record() == (OK, CAPACITY)


# Wrap


def test_max_id_is_recorded_and_resolved(correlator: Correlator) -> None:
    correlator.set_next_id(UINT32_MAX)
    assert correlator.record() == (OK, UINT32_MAX)
    assert correlator.resolve(UINT32_MAX)[0] == OK


def test_next_id_after_max_is_zero(correlator: Correlator) -> None:
    correlator.set_next_id(UINT32_MAX)
    correlator.record()
    assert correlator.record() == (OK, 0)


def test_old_pending_entry_survives_wrap(correlator: Correlator) -> None:
    correlator.set_next_id(UINT32_MAX)
    _, old_id = correlator.record(cycle_sequence=1)
    for _ in range(CAPACITY - 1):
        assert correlator.record()[0] == OK

    # The next ID maps to the slot of the old pending entry.
    assert correlator.record() == (FULL, SENTINEL_ID)
    assert correlator.resolve(old_id)[:2] == (OK, 1)


def test_wrapped_ids_are_not_confused(correlator: Correlator) -> None:
    correlator.set_next_id(UINT32_MAX)
    _, old_id = correlator.record(cycle_sequence=1)
    _, new_id = correlator.record(cycle_sequence=2)

    assert (old_id, new_id) == (UINT32_MAX, 0)
    assert correlator.resolve(new_id)[:2] == (OK, 2)
    assert correlator.resolve(old_id)[:2] == (OK, 1)
