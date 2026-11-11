"""Unit tests for the private TSN clock synchronization helpers, exercised through ctypes."""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

TSN_DIR = Path(__file__).resolve().parent.parent / "ingenialink" / "tsn"
UINT64_MAX = 2**64 - 1
WARNING_SIZE = 1024
IS_LINUX = sys.platform.startswith("linux")
requires_linux = pytest.mark.skipif(
    not IS_LINUX, reason="The clock sync helpers use Linux-only headers."
)


class SyncStatus(ctypes.Structure):
    """Mirror of tsn_clock_sync_status_t."""

    _fields_ = [
        ("system_clock_synchronized", ctypes.c_bool),
        ("tai_offset_configured", ctypes.c_bool),
        ("clock_tai_readable", ctypes.c_bool),
        ("phc_readable", ctypes.c_bool),
        ("tai_phc_sampled", ctypes.c_bool),
        ("tai_matches_phc", ctypes.c_bool),
        ("tai_phc_offset_ns", ctypes.c_int64),
        ("tai_phc_uncertainty_ns", ctypes.c_uint64),
        ("pmc_executed", ctypes.c_bool),
        ("grandmaster_present", ctypes.c_bool),
        ("master_offset_available", ctypes.c_bool),
        ("phc_matches_grandmaster", ctypes.c_bool),
        ("phc_grandmaster_offset_ns", ctypes.c_int64),
        ("synchronization_verified", ctypes.c_bool),
    ]


class PmcFields(ctypes.Structure):
    """Mirror of tsn_clock_sync_pmc_fields_t."""

    _fields_ = [
        ("grandmaster_present_seen", ctypes.c_bool),
        ("grandmaster_present", ctypes.c_bool),
        ("master_offset_seen", ctypes.c_bool),
        ("master_offset_ns", ctypes.c_int64),
    ]


def _verified_status() -> SyncStatus:
    """Return a status with every condition satisfied."""
    return SyncStatus(
        system_clock_synchronized=True,
        tai_offset_configured=True,
        clock_tai_readable=True,
        phc_readable=True,
        tai_phc_sampled=True,
        tai_matches_phc=True,
        tai_phc_offset_ns=100,
        tai_phc_uncertainty_ns=200,
        pmc_executed=True,
        grandmaster_present=True,
        master_offset_available=True,
        phc_matches_grandmaster=True,
        phc_grandmaster_offset_ns=50,
        synchronization_verified=True,
    )


@pytest.fixture(scope="module")
def clock_sync_library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ctypes.CDLL]:
    """Compile tsn_clock_sync.c into a shared library and load it.

    Yields:
        The loaded shared library with the clock sync signatures declared.
    """
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("A C compiler is required to build the clock sync helpers.")

    build_dir = tmp_path_factory.mktemp("tsn_clock_sync")
    library_path = build_dir / "libtsn_clock_sync.so"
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
            str(TSN_DIR / "tsn_clock_sync.c"),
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
    library.tsn_clock_sync_offset_within.argtypes = [ctypes.c_int64, ctypes.c_uint64]
    library.tsn_clock_sync_offset_within.restype = ctypes.c_bool

    library.tsn_clock_sync_midpoint_offset.argtypes = [
        ctypes.c_int64,
        ctypes.c_int64,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    library.tsn_clock_sync_midpoint_offset.restype = ctypes.c_bool

    library.tsn_clock_sync_select_sample.argtypes = [
        ctypes.POINTER(ctypes.c_int64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    library.tsn_clock_sync_select_sample.restype = ctypes.c_bool

    library.tsn_clock_sync_parse_pmc_line.argtypes = [ctypes.c_char_p, ctypes.POINTER(PmcFields)]
    library.tsn_clock_sync_parse_pmc_line.restype = ctypes.c_bool

    library.tsn_clock_sync_format_warning.argtypes = [
        ctypes.POINTER(SyncStatus),
        ctypes.POINTER(ctypes.c_char),
        ctypes.c_size_t,
    ]
    library.tsn_clock_sync_format_warning.restype = ctypes.c_size_t


def _format(library: ctypes.CDLL, status: SyncStatus) -> tuple[int, str]:
    """Run the warning formatter and return the failure count and message.

    Args:
        library: The loaded shared library.
        status: The status to format.

    Returns:
        A tuple with the failure count and the formatted message.
    """
    buffer = ctypes.create_string_buffer(WARNING_SIZE)
    count = library.tsn_clock_sync_format_warning(ctypes.byref(status), buffer, WARNING_SIZE)
    return count, buffer.value.decode()


@requires_linux
class TestMidpointOffset:
    """Tests for tsn_clock_sync_midpoint_offset()."""

    def test_offset_uses_midpoint_of_tai_samples(self, clock_sync_library: ctypes.CDLL) -> None:
        offset = ctypes.c_int64()
        uncertainty = ctypes.c_uint64()

        ok = clock_sync_library.tsn_clock_sync_midpoint_offset(
            1000, 1500, 1200, ctypes.byref(offset), ctypes.byref(uncertainty)
        )

        assert ok
        assert offset.value == 400
        assert uncertainty.value == 200

    def test_rejects_reversed_samples(self, clock_sync_library: ctypes.CDLL) -> None:
        offset = ctypes.c_int64()
        uncertainty = ctypes.c_uint64()

        ok = clock_sync_library.tsn_clock_sync_midpoint_offset(
            1200, 1500, 1000, ctypes.byref(offset), ctypes.byref(uncertainty)
        )

        assert not ok

    def test_rejects_negative_timestamps(self, clock_sync_library: ctypes.CDLL) -> None:
        offset = ctypes.c_int64()
        uncertainty = ctypes.c_uint64()

        ok = clock_sync_library.tsn_clock_sync_midpoint_offset(
            -1, 1500, 1200, ctypes.byref(offset), ctypes.byref(uncertainty)
        )

        assert not ok


@requires_linux
class TestSelectSample:
    """Tests for tsn_clock_sync_select_sample()."""

    @staticmethod
    def _select(
        library: ctypes.CDLL, offsets: list[int], uncertainties: list[int]
    ) -> tuple[bool, int, int]:
        offset_array = (ctypes.c_int64 * len(offsets))(*offsets)
        uncertainty_array = (ctypes.c_uint64 * len(uncertainties))(*uncertainties)
        offset = ctypes.c_int64()
        uncertainty = ctypes.c_uint64()
        ok = library.tsn_clock_sync_select_sample(
            offset_array,
            uncertainty_array,
            len(offsets),
            ctypes.byref(offset),
            ctypes.byref(uncertainty),
        )
        return ok, offset.value, uncertainty.value

    def test_prefers_lowest_uncertainty_within_limit(self, clock_sync_library: ctypes.CDLL) -> None:
        ok, offset, uncertainty = self._select(clock_sync_library, [10, -20, 30], [20000, 500, 300])

        assert ok
        assert offset == 30
        assert uncertainty == 300

    def test_reports_failure_when_no_sample_within_limit(
        self, clock_sync_library: ctypes.CDLL
    ) -> None:
        ok, offset, uncertainty = self._select(clock_sync_library, [10, -20], [20000, 15000])

        assert not ok
        assert offset == -20
        assert uncertainty == 15000

    def test_accepts_uncertainty_at_limit(self, clock_sync_library: ctypes.CDLL) -> None:
        ok, offset, uncertainty = self._select(clock_sync_library, [7], [10000])

        assert ok
        assert offset == 7
        assert uncertainty == 10000

    def test_rejects_empty_input(self, clock_sync_library: ctypes.CDLL) -> None:
        ok, _, _ = self._select(clock_sync_library, [], [])

        assert not ok


@requires_linux
class TestOffsetWithin:
    """Tests for tsn_clock_sync_offset_within() boundaries."""

    @pytest.mark.parametrize(
        ("offset", "limit", "expected"),
        [
            (5000, 5000, True),
            (5001, 5000, False),
            (-5000, 5000, True),
            (-5001, 5000, False),
            (1000, 1000, True),
            (-1001, 1000, False),
            (0, 0, True),
            (1, 0, False),
            (-(2**63), UINT64_MAX, True),
        ],
    )
    def test_boundaries(
        self,
        clock_sync_library: ctypes.CDLL,
        offset: int,
        limit: int,
        expected: bool,
    ) -> None:
        assert clock_sync_library.tsn_clock_sync_offset_within(offset, limit) is expected


@requires_linux
class TestParsePmcLine:
    """Tests for tsn_clock_sync_parse_pmc_line()."""

    @staticmethod
    def _parse(library: ctypes.CDLL, line: str) -> tuple[bool, PmcFields]:
        fields = PmcFields()
        ok = library.tsn_clock_sync_parse_pmc_line(line.encode(), ctypes.byref(fields))
        return ok, fields

    @pytest.mark.parametrize(
        ("line", "expected_present"),
        [
            ("gmPresent true\n", True),
            ("gmPresent 1\n", True),
            ("\tgmPresent  true  \n", True),
            ("gmPresent false\n", False),
            ("gmPresent 0\n", False),
        ],
    )
    def test_grandmaster_present(
        self,
        clock_sync_library: ctypes.CDLL,
        line: str,
        expected_present: bool,
    ) -> None:
        ok, fields = self._parse(clock_sync_library, line)

        assert ok
        assert fields.grandmaster_present_seen
        assert fields.grandmaster_present is expected_present

    @pytest.mark.parametrize("line", ["gmPresent maybe\n", "gmPresent true extra\n", "gmPresent\n"])
    def test_malformed_grandmaster_present(
        self, clock_sync_library: ctypes.CDLL, line: str
    ) -> None:
        ok, fields = self._parse(clock_sync_library, line)

        assert not ok
        assert not fields.grandmaster_present_seen
        assert fields.grandmaster_present is False

    def test_master_offset_negative(self, clock_sync_library: ctypes.CDLL) -> None:
        ok, fields = self._parse(clock_sync_library, "master_offset -123\n")

        assert ok
        assert fields.master_offset_seen
        assert fields.master_offset_ns == -123

    @pytest.mark.parametrize(
        "line",
        [
            "master_offset abc\n",
            "master_offset 5 extra\n",
            "master_offset 99999999999999999999999999\n",
            "master_offset \n",
        ],
    )
    def test_malformed_master_offset(self, clock_sync_library: ctypes.CDLL, line: str) -> None:
        ok, fields = self._parse(clock_sync_library, line)

        assert not ok
        assert not fields.master_offset_seen

    @pytest.mark.parametrize("line", ["portIdentity foo\n", "\n", ""])
    def test_unrelated_lines_are_ignored(self, clock_sync_library: ctypes.CDLL, line: str) -> None:
        ok, fields = self._parse(clock_sync_library, line)

        assert ok
        assert not fields.grandmaster_present_seen
        assert not fields.master_offset_seen


@requires_linux
class TestFormatWarning:
    """Tests for tsn_clock_sync_format_warning()."""

    def test_verified_status_produces_no_message(self, clock_sync_library: ctypes.CDLL) -> None:
        count, message = _format(clock_sync_library, _verified_status())

        assert count == 0
        assert message == ""

    def test_counts_and_describes_each_failure(self, clock_sync_library: ctypes.CDLL) -> None:
        status = _verified_status()
        status.tai_matches_phc = False
        status.tai_phc_offset_ns = 7000
        status.tai_phc_uncertainty_ns = 100
        status.phc_matches_grandmaster = False
        status.phc_grandmaster_offset_ns = 2000
        status.synchronization_verified = False

        count, message = _format(clock_sync_library, status)

        assert count == 2
        assert "CLOCK_TAI differs from /dev/ptp1 by 7000 ns (limit: 5000 ns)" in message
        assert "PHC differs from the grandmaster by 2000 ns (limit: 1000 ns)" in message
        assert message.endswith("cannot be guaranteed.\n")

    def test_missing_pmc_reports_unavailable(self, clock_sync_library: ctypes.CDLL) -> None:
        status = _verified_status()
        status.pmc_executed = False
        status.grandmaster_present = False
        status.master_offset_available = False
        status.phc_matches_grandmaster = False
        status.synchronization_verified = False

        count, message = _format(clock_sync_library, status)

        assert count == 1
        assert "ptp4l time status is unavailable" in message

    def test_sampling_uncertainty_is_reported(self, clock_sync_library: ctypes.CDLL) -> None:
        status = _verified_status()
        status.tai_matches_phc = False
        status.tai_phc_uncertainty_ns = 15000
        status.synchronization_verified = False

        count, message = _format(clock_sync_library, status)

        assert count == 1
        assert "sampling uncertainty is 15000 ns (limit: 10000 ns)" in message
