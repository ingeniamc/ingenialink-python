"""Unit tests for hardware TX timestamping lifecycle, run through ctypes with mocked syscalls."""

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
    from collections.abc import Callable, Iterator

TSN_DIR = Path(__file__).resolve().parent.parent / "ingenialink" / "tsn"
IS_LINUX = sys.platform.startswith("linux")
requires_linux = pytest.mark.skipif(
    not IS_LINUX, reason="The hardware timestamp helpers use Linux-only headers."
)

SIOCSHWTSTAMP = 0x89B0
SIOCGHWTSTAMP = 0x89B1
HWTSTAMP_TX_OFF = 0
HWTSTAMP_TX_ON = 1
HWTSTAMP_FILTER_NONE = 0
HWTSTAMP_FILTER_PTP_V2_EVENT = 12
# Policy left by ptp4l as (flags, tx_type, rx_filter). Setup must keep the RX filter.
PREVIOUS_POLICY = (0, HWTSTAMP_TX_OFF, HWTSTAMP_FILTER_PTP_V2_EVENT)
SO_SOCKET_LEVEL = 1
SO_TIMESTAMPING = 37
TIMESTAMPING_FLAGS = 2241
# O_CLOEXEC is POSIX-only; the value is unused on platforms without it.
PHC_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
SOCKET_FD = 7
PHC_FD = 100
INTERFACE = b"eth1"
PHC_DEVICE = b"/dev/ptp1"
IFNAMSIZ = 16

# Mirrors tsn_backend_error_t in tsn_backend.h.
ERROR_OK = 0
ERROR_INVALID_ARGUMENT = 1
ERROR_INVALID_STATE = 2
ERROR_ALLOCATION = 3
ERROR_TIMESTAMP_INTERFACE = 15
ERROR_TIMESTAMP_CONFIG = 16
ERROR_TIMESTAMP_SOCKET = 17
ERROR_PHC = 18
ERROR_TIMESTAMP_CLEANUP = 19

IOCTL_T = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p)
SETSOCKOPT_T = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_uint32,
)
OPEN_T = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
CLOSE_T = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)


class OpsStruct(ctypes.Structure):
    """Mirror of tsn_hw_timestamp_ops_t."""

    _fields_ = [
        ("ioctl_fn", IOCTL_T),
        ("setsockopt_fn", SETSOCKOPT_T),
        ("open_fn", OPEN_T),
        ("close_fn", CLOSE_T),
    ]


class HwTxConfig(ctypes.Structure):
    """Mirror of tsn_backend_hw_tx_timestamp_config_t."""

    _fields_ = [
        ("enabled", ctypes.c_bool),
    ]


class HwtstampConfig(ctypes.Structure):
    """Mirror of struct hwtstamp_config."""

    _fields_ = [
        ("flags", ctypes.c_int),
        ("tx_type", ctypes.c_int),
        ("rx_filter", ctypes.c_int),
    ]


class HwState(ctypes.Structure):
    """Mirror of tsn_hw_timestamp_t."""

    _fields_ = [
        ("enabled", ctypes.c_bool),
        ("phc_fd", ctypes.c_int),
        ("previous_interface_config", HwtstampConfig),
        ("previous_interface_config_valid", ctypes.c_bool),
        ("interface_configuration_changed", ctypes.c_bool),
        ("socket_configured", ctypes.c_bool),
    ]


class IfReq(ctypes.Structure):
    """Mirror of the leading fields of struct ifreq (ifr_name and ifr_data)."""

    _fields_ = [
        ("ifr_name", ctypes.c_char * IFNAMSIZ),
        ("ifr_data", ctypes.c_void_p),
    ]


def _c_string(field: ctypes.Array[ctypes.c_char]) -> bytes:
    """Return the bytes of a fixed-size char array up to its first NUL."""
    return bytes(field).split(b"\x00", 1)[0]


class FakeSystem:
    """Simulates the driver policy, records system calls, and injects failures."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.failures: set[str] = set()
        self.driver_tx_type: int | None = None
        self.policy: tuple[int, int, int] = PREVIOUS_POLICY
        self.set_count = 0
        self._ioctl_cb = IOCTL_T(self._ioctl)
        self._setsockopt_cb = SETSOCKOPT_T(self._setsockopt)
        self._open_cb = OPEN_T(self._open)
        self._close_cb = CLOSE_T(self._close)
        self.ops = OpsStruct(
            ioctl_fn=self._ioctl_cb,
            setsockopt_fn=self._setsockopt_cb,
            open_fn=self._open_cb,
            close_fn=self._close_cb,
        )

    def _ioctl(self, fd: int, request: int, argument: int | None) -> int:
        request_data = ctypes.cast(argument, ctypes.POINTER(IfReq)).contents
        config = ctypes.cast(request_data.ifr_data, ctypes.POINTER(HwtstampConfig)).contents
        name = _c_string(request_data.ifr_name).decode()
        if request == SIOCGHWTSTAMP:
            self.calls.append(("get", fd, name))
            if "get" in self.failures:
                return -1
            config.flags, config.tx_type, config.rx_filter = self.policy
            return 0

        self.set_count += 1
        self.calls.append((
            "ioctl",
            fd,
            request,
            name,
            config.flags,
            config.tx_type,
            config.rx_filter,
        ))
        # The first SET enables TX; every later SET is a restore.
        key = "set_enable" if self.set_count == 1 else "set_restore"
        if key in self.failures:
            return -1
        if self.set_count == 1 and self.driver_tx_type is not None:
            config.tx_type = self.driver_tx_type
        self.policy = (config.flags, config.tx_type, config.rx_filter)
        return 0

    def _setsockopt(self, fd: int, level: int, name: int, value: int | None, length: int) -> int:
        flags = ctypes.cast(value, ctypes.POINTER(ctypes.c_int)).contents.value
        self.calls.append(("setsockopt", fd, level, name, flags, length))
        key = "setsockopt_on" if flags else "setsockopt_off"
        return -1 if key in self.failures else 0

    def _open(self, path: bytes, flags: int) -> int:
        self.calls.append(("open", path.decode(), flags))
        return -1 if "open" in self.failures else PHC_FD

    def _close(self, fd: int) -> int:
        self.calls.append(("close", fd))
        return -1 if "close" in self.failures else 0


@pytest.fixture(scope="module")
def hw_library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ctypes.CDLL]:
    """Compile tsn_hw_timestamp.c into a shared library and load it.

    Yields:
        The loaded shared library with the hardware timestamp signatures declared.
    """
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("A C compiler is required to build the hardware timestamp helpers.")

    build_dir = tmp_path_factory.mktemp("tsn_hw_timestamp")
    library_path = build_dir / "libtsn_hw_timestamp.so"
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
            str(TSN_DIR / "tsn_hw_timestamp.c"),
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
    library.tsn_hw_timestamp_init.argtypes = [
        ctypes.POINTER(HwState),
        ctypes.POINTER(HwTxConfig),
    ]
    library.tsn_hw_timestamp_init.restype = ctypes.c_int

    library.tsn_hw_timestamp_free.argtypes = [ctypes.POINTER(HwState)]
    library.tsn_hw_timestamp_free.restype = None

    library.tsn_hw_timestamp_setup.argtypes = [
        ctypes.POINTER(OpsStruct),
        ctypes.POINTER(HwState),
        ctypes.c_int,
    ]
    library.tsn_hw_timestamp_setup.restype = ctypes.c_int

    library.tsn_hw_timestamp_release.argtypes = [
        ctypes.POINTER(OpsStruct),
        ctypes.POINTER(HwState),
        ctypes.c_int,
    ]
    library.tsn_hw_timestamp_release.restype = ctypes.c_int


@pytest.fixture
def system() -> FakeSystem:
    """Return a fresh fake system for each test.

    Returns:
        A recorder with no injected failures.
    """
    return FakeSystem()


@pytest.fixture
def make_state(hw_library: ctypes.CDLL) -> Iterator[Callable[..., HwState]]:
    """Initialize states and free them on teardown.

    Yields:
        A factory that initializes a state from keyword overrides.
    """
    states: list[HwState] = []

    def create(enabled: bool = True) -> HwState:
        config = HwTxConfig(enabled=enabled)
        state = HwState()
        error = hw_library.tsn_hw_timestamp_init(ctypes.byref(state), ctypes.byref(config))
        assert error == ERROR_OK
        states.append(state)
        return state

    yield create
    for state in states:
        hw_library.tsn_hw_timestamp_free(ctypes.byref(state))


def _setup(hw_library: ctypes.CDLL, system: FakeSystem, state: HwState) -> int:
    return int(
        hw_library.tsn_hw_timestamp_setup(ctypes.byref(system.ops), ctypes.byref(state), SOCKET_FD)
    )


def _release(hw_library: ctypes.CDLL, system: FakeSystem, state: HwState) -> int:
    return int(
        hw_library.tsn_hw_timestamp_release(
            ctypes.byref(system.ops), ctypes.byref(state), SOCKET_FD
        )
    )


def _get_call() -> tuple[object, ...]:
    return ("get", SOCKET_FD, INTERFACE.decode())


def _set_call(flags: int, tx_type: int, rx_filter: int) -> tuple[object, ...]:
    return ("ioctl", SOCKET_FD, SIOCSHWTSTAMP, INTERFACE.decode(), flags, tx_type, rx_filter)


def _enable_set_call() -> tuple[object, ...]:
    return _set_call(0, HWTSTAMP_TX_ON, PREVIOUS_POLICY[2])


def _restore_call(policy: tuple[int, int, int] = PREVIOUS_POLICY) -> tuple[object, ...]:
    return _set_call(*policy)


def _socket_off_call() -> tuple[object, ...]:
    return ("setsockopt", SOCKET_FD, SO_SOCKET_LEVEL, SO_TIMESTAMPING, 0, 4)


def _enable_calls() -> list[tuple[object, ...]]:
    return [
        _get_call(),
        _enable_set_call(),
        ("setsockopt", SOCKET_FD, SO_SOCKET_LEVEL, SO_TIMESTAMPING, TIMESTAMPING_FLAGS, 4),
        ("open", PHC_DEVICE.decode(), PHC_OPEN_FLAGS),
    ]


def _disable_calls() -> list[tuple[object, ...]]:
    return [("close", PHC_FD), _socket_off_call(), _restore_call()]


@requires_linux
def test_init_disabled_keeps_no_state(make_state: Callable[..., HwState]) -> None:
    """A disabled config keeps no PHC or run state."""
    state = make_state(enabled=False)

    assert state.enabled is False
    assert state.phc_fd == -1
    assert state.previous_interface_config_valid is False


@requires_linux
def test_init_enabled_sets_run_state(make_state: Callable[..., HwState]) -> None:
    """An enabled config starts with no run state set."""
    state = make_state()

    assert state.enabled is True
    assert state.phc_fd == -1
    assert state.previous_interface_config_valid is False
    assert state.interface_configuration_changed is False
    assert state.socket_configured is False


@requires_linux
def test_setup_disabled_makes_no_system_calls(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A disabled config performs zero system calls during setup and release."""
    state = make_state(enabled=False)

    assert _setup(hw_library, system, state) == ERROR_OK
    assert _release(hw_library, system, state) == ERROR_OK
    assert system.calls == []


@requires_linux
def test_setup_success_uses_documented_order(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """Setup enables the interface, then the socket, then opens the PHC."""
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_OK

    assert system.calls == _enable_calls()
    assert state.interface_configuration_changed is True
    assert state.previous_interface_config_valid is True
    assert state.previous_interface_config.tx_type == HWTSTAMP_TX_OFF
    assert state.previous_interface_config.rx_filter == HWTSTAMP_FILTER_PTP_V2_EVENT
    assert state.socket_configured is True
    assert state.phc_fd == PHC_FD
    assert system.policy == (0, HWTSTAMP_TX_ON, HWTSTAMP_FILTER_PTP_V2_EVENT)


@requires_linux
def test_setup_twice_is_rejected(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A second setup without release is rejected without system calls."""
    state = make_state()
    assert _setup(hw_library, system, state) == ERROR_OK
    system.calls.clear()

    assert _setup(hw_library, system, state) == ERROR_INVALID_STATE
    assert system.calls == []


@requires_linux
def test_setup_get_failure_leaves_interface_untouched(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A failed SIOCGHWTSTAMP read stops setup before any SIOCSHWTSTAMP call."""
    system.failures.add("get")
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_TIMESTAMP_CONFIG

    assert system.calls == [_get_call()]
    assert system.policy == PREVIOUS_POLICY
    assert state.previous_interface_config_valid is False
    assert state.interface_configuration_changed is False
    assert state.phc_fd == -1


@requires_linux
def test_setup_enable_failure_leaves_nothing_to_restore(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A rejected SIOCSHWTSTAMP is not counted as a change, so no restore is sent."""
    system.failures.add("set_enable")
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_TIMESTAMP_CONFIG

    assert system.calls == [_get_call(), _enable_set_call()]
    assert system.policy == PREVIOUS_POLICY
    assert state.interface_configuration_changed is False
    assert state.previous_interface_config_valid is False
    assert state.phc_fd == -1


@requires_linux
def test_setup_driver_tx_type_mismatch_restores_interface(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A driver that echoes TX_OFF is rolled back to the previous policy."""
    system.driver_tx_type = HWTSTAMP_TX_OFF
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_TIMESTAMP_CONFIG

    assert system.calls == [_get_call(), _enable_set_call(), _restore_call()]
    assert system.policy == PREVIOUS_POLICY
    assert state.interface_configuration_changed is False


@requires_linux
def test_setup_socket_failure_rolls_back_interface(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A socket timestamp failure restores the interface policy and returns the socket error."""
    system.failures.add("setsockopt_on")
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_TIMESTAMP_SOCKET

    # The failed socket step never set socket_configured, so only the interface is restored.
    assert system.calls == [_get_call(), _enable_set_call(), _enable_calls()[2], _restore_call()]
    assert state.interface_configuration_changed is False
    assert state.socket_configured is False
    assert system.policy == PREVIOUS_POLICY


@requires_linux
def test_setup_phc_failure_rolls_back_in_reverse_order(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A PHC open failure rolls back the socket, then the interface."""
    system.failures.add("open")
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_PHC

    assert system.calls == [
        *_enable_calls(),
        _socket_off_call(),
        _restore_call(),
    ]
    assert state.phc_fd == -1
    assert state.interface_configuration_changed is False
    assert state.socket_configured is False
    assert system.policy == PREVIOUS_POLICY


@requires_linux
def test_setup_rollback_returns_original_error_when_cleanup_fails(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """Secondary cleanup errors are discarded so the PHC error is reported."""
    system.failures.update({"open", "set_restore", "setsockopt_off"})
    state = make_state()

    assert _setup(hw_library, system, state) == ERROR_PHC

    assert state.interface_configuration_changed is False
    assert state.socket_configured is False


@requires_linux
def test_release_uses_documented_order_and_is_idempotent(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """Release closes the PHC, clears socket timestamping, then restores the interface policy."""
    state = make_state()
    assert _setup(hw_library, system, state) == ERROR_OK
    system.calls.clear()

    assert _release(hw_library, system, state) == ERROR_OK
    assert system.calls == _disable_calls()
    assert state.phc_fd == -1

    system.calls.clear()
    assert _release(hw_library, system, state) == ERROR_OK
    assert system.calls == []


@requires_linux
def test_release_continues_after_failures_and_returns_first_error(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """Every release step runs even when earlier steps fail."""
    state = make_state()
    assert _setup(hw_library, system, state) == ERROR_OK
    system.calls.clear()
    system.failures.update({"close", "setsockopt_off", "set_restore"})

    assert _release(hw_library, system, state) == ERROR_TIMESTAMP_CLEANUP

    assert system.calls == _disable_calls()
    assert state.phc_fd == -1
    assert state.socket_configured is False
    assert state.interface_configuration_changed is False


@requires_linux
@pytest.mark.parametrize(
    "policy",
    [
        (0, HWTSTAMP_TX_OFF, HWTSTAMP_FILTER_PTP_V2_EVENT),
        (0, HWTSTAMP_TX_ON, HWTSTAMP_FILTER_PTP_V2_EVENT),
        # Opaque flags value: it must round-trip unchanged.
        (1, HWTSTAMP_TX_OFF, HWTSTAMP_FILTER_NONE),
    ],
)
def test_release_restores_exact_previous_policy(
    hw_library: ctypes.CDLL,
    system: FakeSystem,
    make_state: Callable[..., HwState],
    policy: tuple[int, int, int],
) -> None:
    """Release writes back the flags, TX type, and RX filter read at setup."""
    system.policy = policy
    state = make_state()
    assert _setup(hw_library, system, state) == ERROR_OK
    system.calls.clear()

    assert _release(hw_library, system, state) == ERROR_OK

    assert system.calls == [("close", PHC_FD), _socket_off_call(), _restore_call(policy)]
    assert system.policy == policy
    assert state.interface_configuration_changed is False
    assert state.previous_interface_config_valid is False


@requires_linux
def test_release_restore_failure_is_not_retried(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """A failed restore still runs the other steps, clears the state, and is not repeated."""
    state = make_state()
    assert _setup(hw_library, system, state) == ERROR_OK
    system.calls.clear()
    system.failures.add("set_restore")

    assert _release(hw_library, system, state) == ERROR_TIMESTAMP_CLEANUP

    assert system.calls == _disable_calls()
    assert state.interface_configuration_changed is False
    assert state.previous_interface_config_valid is False

    system.calls.clear()
    assert _release(hw_library, system, state) == ERROR_OK
    assert system.calls == []


@requires_linux
def test_release_disabled_makes_no_system_calls(
    hw_library: ctypes.CDLL, system: FakeSystem, make_state: Callable[..., HwState]
) -> None:
    """Releasing a disabled state performs no system calls."""
    state = make_state(enabled=False)

    assert _release(hw_library, system, state) == ERROR_OK
    assert system.calls == []


@requires_linux
def test_release_rejects_null_arguments(hw_library: ctypes.CDLL, system: FakeSystem) -> None:
    """NULL state or ops pointers are rejected."""
    state = HwState()

    assert (
        hw_library.tsn_hw_timestamp_release(None, ctypes.byref(state), SOCKET_FD)
        == ERROR_INVALID_ARGUMENT
    )
    assert (
        hw_library.tsn_hw_timestamp_release(ctypes.byref(system.ops), None, SOCKET_FD)
        == ERROR_INVALID_ARGUMENT
    )
