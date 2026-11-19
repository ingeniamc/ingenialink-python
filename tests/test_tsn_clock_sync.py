"""Tests for the native TSN clock synchronization check, exercised through ctypes on Linux.

The check runs the real ``timeout 2 pmc ...`` pipeline. A fake ``pmc`` placed first in ``PATH``
records its arguments and prints the response under test.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

TSN_DIR = Path(__file__).resolve().parent.parent / "ingenialink" / "tsn"
IS_LINUX = sys.platform.startswith("linux")
INT64_MIN = -(2**63)
GRANDMASTER_LIMIT_NS = 1000
EXPECTED_PMC_ARGS = [
    "-u",
    "-b",
    "0",
    "-d",
    "0",
    "-t",
    "1",
    "-s",
    "/run/tsncfg/ptp4l.sock",
    "GET TIME_STATUS_NP",
]

pytestmark = pytest.mark.skipif(
    not IS_LINUX,
    reason="The clock synchronization check is compiled for Linux only.",
)


class ClockSyncStatus(ctypes.Structure):
    """Mirror of the C tsn_clock_sync_status_t structure."""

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
    """Mirror of the C tsn_clock_sync_pmc_fields_t structure."""

    _fields_ = [
        ("grandmaster_present_seen", ctypes.c_bool),
        ("grandmaster_present", ctypes.c_bool),
        ("master_offset_seen", ctypes.c_bool),
        ("master_offset_ns", ctypes.c_int64),
    ]


@pytest.fixture(scope="module")
def clock_sync_library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ctypes.CDLL]:
    """Compile tsn_clock_sync.c into a shared library and load it.

    Yields:
        The loaded shared library with the clock synchronization signatures declared.
    """
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("A C compiler is required to build the clock synchronization check.")
    if shutil.which("timeout") is None:
        pytest.skip("The timeout utility is required by the pmc command.")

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
    """Declare argument and return types for each exported helper."""
    library.tsn_clock_sync_check.argtypes = [ctypes.POINTER(ClockSyncStatus)]
    library.tsn_clock_sync_check.restype = None
    library.tsn_clock_sync_offset_within.argtypes = [ctypes.c_int64, ctypes.c_uint64]
    library.tsn_clock_sync_offset_within.restype = ctypes.c_bool
    library.tsn_clock_sync_parse_pmc_line.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(PmcFields),
    ]
    library.tsn_clock_sync_parse_pmc_line.restype = ctypes.c_bool


def _time_status_response(offset_ns: int = -28, gm_present: str = "true") -> str:
    """Build a TIME_STATUS_NP response in the format printed by LinuxPTP pmc.

    Returns:
        The stable fixture text with the given master offset and gmPresent value.
    """
    return (
        "sending: GET TIME_STATUS_NP\n"
        "        00049f.fffe.0ada31-0 seq 0 RESPONSE MANAGEMENT TIME_STATUS_NP\n"
        f"                master_offset              {offset_ns}\n"
        "                ingress_time               1150978322633\n"
        "                cumulativeScaledRateOffset +0.000000000\n"
        "                scaledLastGmPhaseChange    0\n"
        "                gmTimeBaseIndicator        0\n"
        "                lastGmPhaseChange          0x0000'0000000000000000.0000\n"
        f"                gmPresent                  {gm_present}\n"
        "                gmIdentity                 7ac6bb.1111.110000\n"
    )


def _run_check(
    library: ctypes.CDLL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    response: str = "",
    exit_code: int = 0,
    body: str | None = None,
) -> tuple[ClockSyncStatus, list[str]]:
    """Run the native check with a fake pmc placed first in PATH.

    Returns:
        The check status and the arguments that pmc received.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args_file = tmp_path / "pmc-args.txt"
    response_file = tmp_path / "pmc-response.txt"
    response_file.write_text(response, encoding="utf-8")

    script_body = body if body is not None else f'cat "{response_file}"\nexit {exit_code}'
    pmc = bin_dir / "pmc"
    pmc.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{args_file}"\n{script_body}\n',
        encoding="utf-8",
    )
    pmc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    status = ClockSyncStatus()
    library.tsn_clock_sync_check(ctypes.byref(status))

    args = args_file.read_text(encoding="utf-8").splitlines() if args_file.exists() else []
    return status, args


def test_pmc_command_targets_tsncfg_socket_domain_and_transport(
    clock_sync_library: ctypes.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that pmc receives the full tsncfg argv for TIME_STATUS_NP."""
    status, args = _run_check(
        clock_sync_library, tmp_path, monkeypatch, response=_time_status_response()
    )

    assert args == EXPECTED_PMC_ARGS
    assert status.pmc_executed


@pytest.mark.parametrize("offset_ns", [-28, 25])
def test_offset_within_limit_is_synchronized(
    clock_sync_library: ctypes.CDLL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    offset_ns: int,
) -> None:
    """Verify that negative and positive offsets within the limit are accepted."""
    status, _ = _run_check(
        clock_sync_library,
        tmp_path,
        monkeypatch,
        response=_time_status_response(offset_ns=offset_ns),
    )

    assert status.pmc_executed
    assert status.grandmaster_present
    assert status.master_offset_available
    assert status.phc_grandmaster_offset_ns == offset_ns
    assert status.phc_matches_grandmaster


def test_offset_outside_limit_is_not_synchronized(
    clock_sync_library: ctypes.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that an offset above the 1000 ns limit is reported as not synchronized."""
    status, _ = _run_check(
        clock_sync_library,
        tmp_path,
        monkeypatch,
        response=_time_status_response(offset_ns=1500),
    )

    assert status.pmc_executed
    assert not status.phc_matches_grandmaster


def test_grandmaster_absent_is_not_synchronized(
    clock_sync_library: ctypes.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that gmPresent false prevents a synchronized result."""
    status, _ = _run_check(
        clock_sync_library,
        tmp_path,
        monkeypatch,
        response=_time_status_response(offset_ns=10, gm_present="false"),
    )

    assert status.pmc_executed
    assert not status.grandmaster_present
    assert not status.phc_matches_grandmaster


@pytest.mark.parametrize(
    "response",
    [
        pytest.param("sending: GET TIME_STATUS_NP\n", id="send-line-only"),
        pytest.param("", id="empty-output"),
        pytest.param(
            _time_status_response().replace(
                "RESPONSE MANAGEMENT TIME_STATUS_NP", "RESPONSE MANAGEMENT PORT_DATA_SET"
            ),
            id="other-management-dataset",
        ),
        pytest.param(_time_status_response(gm_present="maybe"), id="malformed-gm-present"),
    ],
)
def test_unusable_pmc_output_is_not_verified(
    clock_sync_library: ctypes.CDLL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: str,
) -> None:
    """Verify that output without a usable TIME_STATUS_NP response is not verified."""
    status, _ = _run_check(clock_sync_library, tmp_path, monkeypatch, response=response)

    assert not status.pmc_executed
    assert not status.synchronization_verified


def test_nonzero_exit_is_not_verified(
    clock_sync_library: ctypes.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that a failing pmc is not accepted even when its output looks valid."""
    status, _ = _run_check(
        clock_sync_library,
        tmp_path,
        monkeypatch,
        response=_time_status_response(),
        exit_code=1,
    )

    assert not status.pmc_executed


def test_timeout_is_not_verified(
    clock_sync_library: ctypes.CDLL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that a pmc that does not finish within the timeout is not verified."""
    status, args = _run_check(
        clock_sync_library,
        tmp_path,
        monkeypatch,
        body="exec sleep 5",
    )

    assert args == EXPECTED_PMC_ARGS
    assert not status.pmc_executed


def test_offset_limit_handles_int64_minimum(clock_sync_library: ctypes.CDLL) -> None:
    """Verify that the limit check does not overflow for the most negative offset."""
    assert not clock_sync_library.tsn_clock_sync_offset_within(INT64_MIN, GRANDMASTER_LIMIT_NS)
    assert clock_sync_library.tsn_clock_sync_offset_within(
        -GRANDMASTER_LIMIT_NS, GRANDMASTER_LIMIT_NS
    )
    assert not clock_sync_library.tsn_clock_sync_offset_within(
        GRANDMASTER_LIMIT_NS + 1, GRANDMASTER_LIMIT_NS
    )


def test_parser_rejects_malformed_master_offset(clock_sync_library: ctypes.CDLL) -> None:
    """Verify that an out-of-range master_offset value is rejected by the parser."""
    fields = PmcFields()

    accepted = clock_sync_library.tsn_clock_sync_parse_pmc_line(
        b"master_offset 9223372036854775808\n", ctypes.byref(fields)
    )

    assert not accepted
