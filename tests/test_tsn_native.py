"""Tests for the observable native TSN backend lifecycle, buffers, and diagnostics."""

from __future__ import annotations

import os
import platform
import socket
import sys
import threading
import time
from contextlib import ExitStack
from importlib import import_module
from typing import TYPE_CHECKING, cast

import pytest
from summit_testing_framework.pytest_selection.selectors import ProductSelector

from ingenialink.tsn.diagnostics import BackendDiagnostics

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ingenialink.tsn._native import _Backend


IS_LINUX_AARCH64 = sys.platform.startswith("linux") and platform.machine().lower() == "aarch64"

COMMAND_SIZE = 32
FEEDBACK_SIZE = 64
CYCLE_PERIOD_NS = 1_000_000
LIFECYCLE_ITERATIONS = 1000
START_STOP_ITERATIONS = 100
LONG_CYCLE_PERIOD_NS = 5_000_000_000
WAIT_TIMEOUT_S = 1.0
STOP_TIMEOUT_S = 1.0
POLL_INTERVAL_S = 0.001
RUNNING_DESTROY_ITERATIONS = 100
INSTANCE_COUNT = 4
INSTANCE_ROUNDS = 50
CONCURRENT_WRITE_DATAGRAMS = 200
SESSION_LEAK_ROUNDS = 20
REJECTED_BURST_COUNT = 5
TIMEOUT_WINDOW_CYCLES = 3
TX_OFFSET_NS = 300_000
TX_GUARD_NS = 300_000
# Loopback arrival is timestamped after recv(); integration tolerance, not a TX bound.
PHASE_TOLERANCE_NS = CYCLE_PERIOD_NS // 2
GRID_SAMPLE_COUNT = 5

STATE_STOPPED = 0
STATE_STARTING = 1
STATE_RUNNING = 2
STATE_STOPPING = 3
ERROR_OK = 0

LOCAL_ADDRESS = "::1"
REMOTE_ADDRESS = "::1"
REMOTE_PORT = 9


def _free_udp_port() -> int:
    """Return a loopback UDP port that is free at the time of the call.

    Returns:
        An unused IPv6 loopback UDP port number.
    """
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
        probe.bind((LOCAL_ADDRESS, 0))
        return int(probe.getsockname()[1])


def _endpoint(**overrides: object) -> dict[str, object]:
    """Build the UDP endpoint keyword arguments with a fresh local port.

    Returns:
        Keyword arguments for the native backend constructor.
    """
    settings: dict[str, object] = {
        "local_address": LOCAL_ADDRESS,
        "local_port": _free_udp_port(),
        "remote_address": REMOTE_ADDRESS,
        "remote_port": REMOTE_PORT,
        "interface_index": 0,
        "receive_timeout_ns": CYCLE_PERIOD_NS,
    }
    settings.update(overrides)
    return settings


@pytest.fixture
def backend_class() -> type[_Backend]:
    """Return the native backend type on supported platforms.

    Returns:
        The native ``_Backend`` class.
    """
    if not IS_LINUX_AARCH64:
        pytest.skip("The TSN native extension is available only on Linux AArch64.")

    native = import_module("ingenialink.tsn._native")
    return cast("type[_Backend]", native._Backend)


@pytest.fixture
def backend_factory(backend_class: type[_Backend]) -> Callable[..., _Backend]:
    """Create unentered backends; native resources exist only inside running().

    Returns:
        A factory that builds a new unentered backend on each call.
    """

    def create(
        command_size: int, feedback_size: int, cycle_period_ns: int, **overrides: object
    ) -> _Backend:
        return backend_class(command_size, feedback_size, cycle_period_ns, **_endpoint(**overrides))

    return create


@pytest.fixture
def backend(
    backend_factory: Callable[..., _Backend],
) -> _Backend:
    """Create a stopped backend with the standard test configuration.

    Returns:
        A stopped backend built with the standard test sizes and period.
    """
    return backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
    )


@pytest.fixture
def running_backend(backend: _Backend) -> Iterator[_Backend]:
    """Yield a backend inside a running context with a zero-filled initial command."""
    with backend.running(bytes(COMMAND_SIZE)) as active:
        yield active


def test_new_backend_rejects_active_methods(backend: _Backend) -> None:
    """Verify that a new backend exposes no native operation before entering the context."""
    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state
    with pytest.raises(RuntimeError, match="backend has no diagnostics"):
        _ = backend.diagnostics
    with pytest.raises(RuntimeError, match="backend is not running"):
        backend.write_command(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="backend is not running"):
        backend.read_feedback()


def test_running_context_exposes_initial_diagnostics(backend: _Backend) -> None:
    """Verify that the running context reports the configured period and initial command."""
    with backend.running(bytes(COMMAND_SIZE)):
        diagnostics = backend.diagnostics

    assert diagnostics["state"] == STATE_RUNNING
    assert diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    assert diagnostics["command_update_count"] == 1
    assert diagnostics["last_error"] == ERROR_OK


def test_diagnostics_matches_typed_contract(running_backend: _Backend) -> None:
    """Keep the native diagnostics mapping synchronized with its TypedDict."""
    assert set(running_backend.diagnostics) == set(BackendDiagnostics.__annotations__)


@pytest.mark.parametrize(
    ("command_size", "feedback_size", "cycle_period_ns"),
    [
        (0, FEEDBACK_SIZE, CYCLE_PERIOD_NS),
        (COMMAND_SIZE, 0, CYCLE_PERIOD_NS),
        (COMMAND_SIZE, FEEDBACK_SIZE, 0),
    ],
)
def test_running_rejects_invalid_creation_arguments(
    backend_class: type[_Backend],
    command_size: int,
    feedback_size: int,
    cycle_period_ns: int,
) -> None:
    """Verify that zero-valued creation arguments fail on context entry without a handle."""
    backend = backend_class(command_size, feedback_size, cycle_period_ns, **_endpoint())

    with pytest.raises(ValueError, match="invalid argument"), backend.running(bytes(command_size)):
        pass

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state


@pytest.mark.parametrize(
    ("command_size", "feedback_size", "cycle_period_ns"),
    [
        (-1, FEEDBACK_SIZE, CYCLE_PERIOD_NS),
        (COMMAND_SIZE, -1, CYCLE_PERIOD_NS),
        (COMMAND_SIZE, FEEDBACK_SIZE, -1),
    ],
)
def test_create_rejects_negative_arguments(
    backend_class: type[_Backend],
    command_size: int,
    feedback_size: int,
    cycle_period_ns: int,
) -> None:
    """Verify that negative creation arguments raise an overflow error."""
    with pytest.raises(OverflowError):
        backend_class(command_size, feedback_size, cycle_period_ns, **_endpoint())


@pytest.mark.parametrize(
    "overrides",
    [
        {"local_address": "not-an-address"},
        {"remote_address": "192.0.2.1"},
        {"remote_port": 0},
        {"receive_timeout_ns": 0},
        {"receive_timeout_ns": CYCLE_PERIOD_NS + 1},
        {"local_address": "fe80::1", "interface_index": 0},
    ],
)
def test_running_rejects_invalid_udp_configuration(
    backend_class: type[_Backend],
    overrides: dict[str, object],
) -> None:
    """Verify that invalid endpoint or timing settings fail on context entry without a handle."""
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, **_endpoint(**overrides))

    with (
        pytest.raises(ValueError, match="invalid UDP endpoint"),
        backend.running(bytes(COMMAND_SIZE)),
    ):
        pass

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state


def test_link_local_endpoint_with_interface_index_passes_validation(
    backend_class: type[_Backend],
) -> None:
    """Verify that a link-local address with an interface index is validated and then bound.

    The address is not assigned to this host, so the bind fails after validation.
    """
    backend = backend_class(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
        **_endpoint(local_address="fe80::1", interface_index=1),
    )

    with (
        pytest.raises(RuntimeError, match="socket bind failed"),
        backend.running(bytes(COMMAND_SIZE)),
    ):
        pass


def test_tx_offset_defaults_to_zero_and_is_accepted(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that omitting tx_offset_ns accepts the default zero configuration."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


def test_tx_offset_zero_is_accepted(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that an explicit zero TX offset is accepted."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, tx_offset_ns=0)

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


def test_tx_offset_leaving_guard_room_is_accepted(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Test that the largest offset leaving a positive send window is accepted."""
    backend = backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
        # Leaves exactly 1 ns of send window once the guard is subtracted.
        tx_offset_ns=CYCLE_PERIOD_NS - TX_GUARD_NS - 1,
    )

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


# First value is the exact guard boundary; second is the largest offset below the period.
@pytest.mark.parametrize(
    "tx_offset_ns",
    [CYCLE_PERIOD_NS - TX_GUARD_NS, CYCLE_PERIOD_NS - 1],
)
def test_tx_offset_without_guard_room_is_rejected_at_create(
    backend_factory: Callable[..., _Backend],
    tx_offset_ns: int,
) -> None:
    """Test that an offset with an empty send window is rejected when the backend is created."""
    backend = backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
        tx_offset_ns=tx_offset_ns,
    )

    with pytest.raises(ValueError), backend.running(bytes(COMMAND_SIZE)):
        pass


@pytest.mark.parametrize(
    "tx_offset_ns",
    [-1, CYCLE_PERIOD_NS, CYCLE_PERIOD_NS + 1, 1 << 64],
)
def test_tx_offset_outside_cycle_range_is_rejected(
    backend_factory: Callable[..., _Backend],
    tx_offset_ns: int,
) -> None:
    """Verify that TX offsets outside [0, cycle_period_ns) are rejected at construction."""
    with pytest.raises(ValueError, match="tx_offset_ns"):
        backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            tx_offset_ns=tx_offset_ns,
        )


def _platform_timestamping_available() -> bool:
    """Return True when the TSN platform interface, PHC, and root privileges are present.

    Returns:
        True when hardware TX timestamping can start on the TSN platform.
    """
    if not IS_LINUX_AARCH64:
        return False
    return (
        os.path.exists("/sys/class/net/eth1") and os.path.exists("/dev/ptp1") and os.geteuid() == 0
    )


def test_hw_timestamping_is_disabled_by_default(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that a backend built without the flag starts without hardware timestamping."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


def test_hw_timestamping_flag_is_accepted(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that the bool flag is the only argument needed to request hardware timestamping."""
    backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, hw_tx_timestamping=True)


@pytest.mark.parametrize("removed_argument", ["timestamp_interface", "phc_device"])
def test_platform_arguments_are_not_accepted(
    backend_factory: Callable[..., _Backend],
    removed_argument: str,
) -> None:
    """Verify that the constructor no longer exposes the platform interface arguments."""
    with pytest.raises(TypeError):
        backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            **{removed_argument: "eth1"},
        )


def test_hw_timestamping_explicitly_disabled_runs_repeated_sessions(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that hw_tx_timestamping=False runs repeated sessions without platform setup."""
    backend = backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
        hw_tx_timestamping=False,
    )

    for _ in range(2):
        with backend.running(bytes(COMMAND_SIZE)):
            assert backend.state == STATE_RUNNING


@pytest.mark.skipif(
    _platform_timestamping_available(),
    reason="The TSN platform is available, so startup does not fail.",
)
def test_hw_timestamping_fails_cleanly_without_platform(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a failed startup leaves no handle, descriptors, or threads behind."""
    backend = backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
        hw_tx_timestamping=True,
    )
    descriptors_before = len(os.listdir("/proc/self/fd"))
    threads_before = threading.active_count()
    for _ in range(2):
        # A retry must fail with the same error, not report an active native handle.
        with (
            pytest.raises(RuntimeError, match="hardware timestamp configuration failed"),
            backend.running(bytes(COMMAND_SIZE)),
        ):
            pass
        with pytest.raises(RuntimeError, match="backend is not running"):
            _ = backend.state

    assert len(os.listdir("/proc/self/fd")) <= descriptors_before
    assert threading.active_count() <= threads_before


def test_running_binds_local_endpoint(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that the local UDP endpoint is bound while the backend runs."""
    port = _free_udp_port()
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, local_port=port)

    with (
        backend.running(bytes(COMMAND_SIZE)),
        pytest.raises(OSError),
        socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as other,
    ):
        other.bind((LOCAL_ADDRESS, port))


def test_busy_local_port_fails_and_retries_after_release(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a busy port fails cleanly and a retry succeeds once the port is released."""
    port = _free_udp_port()
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, local_port=port)

    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as occupant:
        occupant.bind((LOCAL_ADDRESS, port))
        with (
            pytest.raises(RuntimeError, match="socket bind failed"),
            backend.running(bytes(COMMAND_SIZE)),
        ):
            pass

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


def test_socket_is_released_on_context_exit(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that leaving the running context releases the bound UDP port."""
    port = _free_udp_port()
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, local_port=port)

    with backend.running(bytes(COMMAND_SIZE)):
        pass

    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as other:
        other.bind((LOCAL_ADDRESS, port))


def test_instances_on_distinct_ports_run_concurrently(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that two backends with distinct local ports run at the same time."""
    first = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    second = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with first.running(bytes(COMMAND_SIZE)), second.running(bytes(COMMAND_SIZE)):
        assert first.state == STATE_RUNNING
        assert second.state == STATE_RUNNING


def test_multiple_instances_are_independent(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that instances created with different periods keep their own configured periods."""
    first = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, 1_000_000)
    second = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, 3_000_000)

    with first.running(bytes(COMMAND_SIZE)), second.running(bytes(COMMAND_SIZE)):
        assert first.diagnostics["cycle_period_ns"] == 1_000_000
        assert second.diagnostics["cycle_period_ns"] == 3_000_000


def test_repeated_backend_creation_and_running_context(backend_class: type[_Backend]) -> None:
    """Verify that repeated context entry and exit leaves each new backend released."""
    for _ in range(LIFECYCLE_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, **_endpoint())
        with backend.running(bytes(COMMAND_SIZE)):
            assert backend.state == STATE_RUNNING
        with pytest.raises(RuntimeError, match="backend is not running"):
            _ = backend.state


def _wait_for_cycle_count(backend: _Backend, minimum: int) -> None:
    """Wait until the backend reaches the requested cycle count."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while backend.diagnostics["cycle_count"] < minimum:
        if time.monotonic() >= deadline:
            pytest.fail(f"cycle_count did not reach {minimum}")
        time.sleep(POLL_INTERVAL_S)


def test_tx_timestamp_diagnostics_are_empty_when_disabled(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that TX timestamp diagnostics stay at zero when hardware TX timestamping is off."""
    backend = backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
        hw_tx_timestamping=False,
    )

    with backend.running(bytes(COMMAND_SIZE)):
        _wait_for_cycle_count(backend, 2)
        diagnostics = backend.diagnostics

    assert diagnostics["tx_timestamp_count"] == 0
    assert diagnostics["tx_timestamp_missing_count"] == 0
    assert diagnostics["tx_error_available"] is False
    assert diagnostics["tx_error_min_ns"] == 0
    assert diagnostics["tx_error_mean_ns"] == 0
    assert diagnostics["tx_error_max_ns"] == 0


def test_diagnostics_remain_available_after_context_exit(backend: _Backend) -> None:
    """Verify that the final snapshot is readable after the running context has exited."""
    with backend.running(bytes(COMMAND_SIZE)):
        _wait_for_cycle_count(backend, 2)

    diagnostics = backend.diagnostics

    assert diagnostics["state"] == STATE_STOPPED
    assert diagnostics["cycle_count"] >= 2


def test_last_diagnostics_are_replaced_by_the_next_session(backend: _Backend) -> None:
    """Verify that a new session starts with fresh counters and replaces the final snapshot."""
    with backend.running(bytes(COMMAND_SIZE)):
        backend.write_command(bytes(COMMAND_SIZE))
        backend.write_command(bytes(COMMAND_SIZE))

    assert backend.diagnostics["command_update_count"] == 3

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.diagnostics["state"] == STATE_RUNNING
        assert backend.diagnostics["command_update_count"] == 1

    assert backend.diagnostics["state"] == STATE_STOPPED
    assert backend.diagnostics["command_update_count"] == 1


def test_running_context_enters_and_exits_running_state(backend: _Backend) -> None:
    """Verify that the context runs the worker inside the block and releases it on exit."""
    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state


@pytest.mark.parametrize("command", [bytes(COMMAND_SIZE + 1), b""])
def test_running_rejects_incorrect_command_size(
    backend: _Backend,
    command: bytes,
) -> None:
    """Verify that entering the context rejects initial commands with an incorrect size."""
    with pytest.raises(RuntimeError, match="invalid buffer size"), backend.running(command):
        pass

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state


def test_backend_can_run_after_failed_context_entry(backend: _Backend) -> None:
    """Verify that a recoverable entry failure does not poison later sessions."""
    with pytest.raises(RuntimeError, match="invalid buffer size"), backend.running(b""):
        pass

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


def test_nested_running_context_is_rejected(running_backend: _Backend) -> None:
    """Keep the active worker running when a nested context is rejected."""
    before = running_backend.diagnostics

    session = running_backend.running(_uniform_payload(COMMAND_SIZE, 0xA5))
    with pytest.raises(RuntimeError, match="active native handle"), session:
        pass

    after = running_backend.diagnostics
    assert running_backend.state == STATE_RUNNING
    assert after["command_update_count"] == before["command_update_count"]
    _wait_for_cycle_count(running_backend, after["cycle_count"] + 1)


def test_repeated_running_sessions(backend: _Backend) -> None:
    """Verify that repeated sessions on one configuration run and release the worker each time."""
    for _ in range(START_STOP_ITERATIONS):
        with backend.running(bytes(COMMAND_SIZE)):
            assert backend.state == STATE_RUNNING
            assert backend.diagnostics["command_update_count"] == 1
            assert backend.diagnostics["last_error"] == ERROR_OK

        with pytest.raises(RuntimeError, match="backend is not running"):
            _ = backend.state


def test_cycle_count_increases_while_running(backend: _Backend) -> None:
    """Verify that the cycle count advances while the context is active."""
    with backend.running(bytes(COMMAND_SIZE)):
        _wait_for_cycle_count(backend, 2)


def test_running_context_accepts_initial_command_before_worker_progress(backend: _Backend) -> None:
    """Verify that the initial command is counted before the worker completes a cycle."""
    with backend.running(bytes(range(COMMAND_SIZE))):
        assert backend.diagnostics["command_update_count"] == 1
        _wait_for_cycle_count(backend, 1)


def test_exit_wakes_promptly_with_long_period(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that leaving the context returns promptly even with a long cycle period."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)

    with backend.running(bytes(COMMAND_SIZE)):
        started = time.monotonic()

    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_dropping_unentered_backend_is_non_blocking(backend_class: type[_Backend]) -> None:
    """Verify that dropping a backend that was never entered performs no native cleanup."""
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS, **_endpoint())

    started = time.monotonic()
    del backend
    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_running_instances_are_independent(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that leaving one running context leaves another instance running."""
    first = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    second = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with second.running(bytes(COMMAND_SIZE)):
        with first.running(bytes(COMMAND_SIZE)):
            _wait_for_cycle_count(first, 2)
            _wait_for_cycle_count(second, 2)

        with pytest.raises(RuntimeError, match="backend is not running"):
            _ = first.state

        second_cycles = second.diagnostics["cycle_count"]
        _wait_for_cycle_count(second, second_cycles + 1)
        assert second.state == STATE_RUNNING


def _uniform_payload(size: int, value: int) -> bytes:
    """Create a fixed-size payload filled with one byte value.

    Returns:
        The payload bytes of the requested size.
    """
    return bytes([value]) * size


def test_write_command_while_running_increments_update_count(
    running_backend: _Backend,
) -> None:
    """Verify that a valid command written while running is accepted and counted."""
    running_backend.write_command(bytes(range(COMMAND_SIZE)))

    assert running_backend.diagnostics["command_update_count"] == 2


@pytest.mark.parametrize("command", [bytes(COMMAND_SIZE + 1), b""])
def test_write_command_rejects_incorrect_size(
    running_backend: _Backend,
    command: bytes,
) -> None:
    """Verify that a command with an incorrect size is rejected without counting it."""
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        running_backend.write_command(command)

    assert running_backend.diagnostics["command_update_count"] == 1


def test_repeated_command_writes_count_each_update(
    running_backend: _Backend,
) -> None:
    """Verify that repeated command writes are each counted and keep the backend running."""
    for value in range(LIFECYCLE_ITERATIONS):
        running_backend.write_command(_uniform_payload(COMMAND_SIZE, value % 256))

    assert running_backend.diagnostics["command_update_count"] == 1 + LIFECYCLE_ITERATIONS
    assert running_backend.state == STATE_RUNNING


def test_read_feedback_returns_none_without_publication(running_backend: _Backend) -> None:
    """Verify that reading feedback before any publication returns no payload."""
    assert running_backend.read_feedback() is None
    assert running_backend.diagnostics["feedback_update_count"] == 0


def _instance_value(index: int, round_index: int) -> int:
    """Return a deterministic byte value for one instance and stress round.

    Returns:
        The byte value for the given instance and round.
    """
    return (index * 61 + round_index) % 256


def test_command_update_count_is_per_running_context(backend: _Backend) -> None:
    """Verify that each running context starts with a fresh command update count."""
    with backend.running(bytes(COMMAND_SIZE)):
        backend.write_command(_uniform_payload(COMMAND_SIZE, 1))
        backend.write_command(_uniform_payload(COMMAND_SIZE, 2))
        assert backend.diagnostics["command_update_count"] == 3

    with backend.running(_uniform_payload(COMMAND_SIZE, 3)):
        assert backend.diagnostics["command_update_count"] == 1


def test_synchronous_errors_do_not_change_last_error(running_backend: _Backend) -> None:
    """Verify that synchronous errors do not change the last asynchronous error."""
    session = running_backend.running(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="active native handle"), session:
        pass
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        running_backend.write_command(bytes(COMMAND_SIZE + 1))

    assert running_backend.diagnostics["last_error"] == ERROR_OK


def test_repeated_sessions_with_buffer_activity(backend: _Backend) -> None:
    """Exercise repeated context sessions with command writes and feedback reads."""
    for iteration in range(START_STOP_ITERATIONS):
        with backend.running(_uniform_payload(COMMAND_SIZE, iteration % 256)):
            _wait_for_cycle_count(backend, 1)

            backend.write_command(_uniform_payload(COMMAND_SIZE, (iteration + 1) % 256))
            assert backend.read_feedback() is None

            diagnostics = backend.diagnostics
            assert diagnostics["command_update_count"] == 2
            assert diagnostics["last_error"] == ERROR_OK


def test_independent_instances_keep_own_counters_under_stress(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that many running instances keep their own command update counts across rounds."""
    with ExitStack() as stack:
        backends = [
            stack.enter_context(
                backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS).running(
                    _uniform_payload(COMMAND_SIZE, index)
                )
            )
            for index in range(INSTANCE_COUNT)
        ]

        for round_index in range(INSTANCE_ROUNDS):
            for index, backend in enumerate(backends):
                value = _instance_value(index, round_index)
                backend.write_command(_uniform_payload(COMMAND_SIZE, value))

        for backend in backends:
            assert backend.diagnostics["command_update_count"] == 1 + INSTANCE_ROUNDS


def test_repeated_running_sessions_with_cycle_activity(backend_class: type[_Backend]) -> None:
    """Verify that repeatedly leaving running contexts completes without errors."""
    for _ in range(RUNNING_DESTROY_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS, **_endpoint())
        with backend.running(bytes(COMMAND_SIZE)):
            _wait_for_cycle_count(backend, 1)


def test_running_context_cleans_up_after_body_exception(backend: _Backend) -> None:
    """Verify that body exceptions propagate after cleanup and allow reuse."""
    session = backend.running(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="application failure"), session:
        raise RuntimeError("application failure")

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state

    with backend.running(bytes(COMMAND_SIZE)):
        assert backend.state == STATE_RUNNING


def _open_receiver() -> socket.socket:
    """Open an IPv6 loopback UDP receiver on an ephemeral port.

    Returns:
        A bound receiver socket with a short receive timeout.
    """
    return _open_peer()


def _drain(receiver: socket.socket) -> list[bytes]:
    """Collect every datagram already queued on the receiver.

    Returns:
        The datagram payloads in arrival order.
    """
    receiver.settimeout(POLL_INTERVAL_S * 50)
    datagrams: list[bytes] = []
    try:
        while True:
            datagrams.append(receiver.recv(COMMAND_SIZE * 2))
    except TimeoutError:
        return datagrams
    finally:
        receiver.settimeout(WAIT_TIMEOUT_S)


def _receive_matching(receiver: socket.socket, expected: bytes, attempts: int) -> bool:
    """Read datagrams until one equals the expected payload or attempts run out.

    Returns:
        True when a matching datagram arrives within the attempt budget.
    """
    try:
        return any(receiver.recv(COMMAND_SIZE * 2) == expected for _ in range(attempts))
    except TimeoutError:
        return False


def test_first_cycle_sends_initial_command(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that the first datagram carries the initial command, sent at the first deadline."""
    receiver = _open_receiver()
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
        )
        initial = bytes(range(COMMAND_SIZE))
        with backend.running(initial):
            first = receiver.recv(COMMAND_SIZE * 2)

    assert first == initial


def _tai_now_ns() -> int:
    """Read CLOCK_TAI, the clock domain used by the worker deadlines.

    Returns:
        The current CLOCK_TAI time in nanoseconds.
    """
    return time.clock_gettime_ns(time.CLOCK_TAI)


def _phase_after_grid_tick(timestamp_ns: int) -> int:
    """Return the distance from the most recent TX grid tick, in nanoseconds.

    Returns:
        The phase in [0, CYCLE_PERIOD_NS) measured from TX_OFFSET_NS.
    """
    return (timestamp_ns - TX_OFFSET_NS) % CYCLE_PERIOD_NS


@pytest.mark.flaky_for(
    selector=ProductSelector(),
    reason=(
        "Phase is measured after recv() returns, so Python scheduling latency on ARM64 CI "
        "can exceed PHASE_TOLERANCE_NS."
    ),
)
def test_first_datagram_is_observed_near_the_offset_grid(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that the first loopback datagram is observed near the configured TAI phase."""
    receiver = _open_receiver()
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
            tx_offset_ns=TX_OFFSET_NS,
        )
        initial = bytes(range(COMMAND_SIZE))
        with backend.running(initial):
            first = receiver.recv(COMMAND_SIZE * 2)
            arrival_ns = _tai_now_ns()

    assert first == initial
    assert _phase_after_grid_tick(arrival_ns) < PHASE_TOLERANCE_NS


@pytest.mark.flaky_for(
    selector=ProductSelector(),
    reason=(
        "Phase is measured after recv() returns, so Python scheduling latency on ARM64 CI "
        "can exceed PHASE_TOLERANCE_NS."
    ),
)
def test_periodic_datagrams_are_observed_near_the_offset_grid(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that loopback datagrams are repeatedly observed near the configured TAI phase."""
    receiver = _open_receiver()
    arrivals: list[int] = []
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
            tx_offset_ns=TX_OFFSET_NS,
        )
        with backend.running(bytes(COMMAND_SIZE)):
            for _ in range(GRID_SAMPLE_COUNT):
                receiver.recv(COMMAND_SIZE * 2)
                arrivals.append(_tai_now_ns())

    phases = sorted(_phase_after_grid_tick(arrival) for arrival in arrivals)
    median_phase = phases[len(phases) // 2]

    assert median_phase < PHASE_TOLERANCE_NS, phases


def test_running_sends_one_datagram_per_cycle(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that every executed cycle produces exactly one datagram of the command size."""
    receiver = _open_receiver()
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
        )
        with backend.running(bytes(COMMAND_SIZE)):
            _wait_for_cycle_count(backend, 5)
            sent_before_exit = backend.diagnostics["transmitted_payload_count"]
            assert backend.diagnostics["socket_error_count"] == 0
            assert backend.diagnostics["last_error"] == ERROR_OK

        datagrams = _drain(receiver)

    assert len(datagrams) >= sent_before_exit >= 5
    assert all(len(datagram) == COMMAND_SIZE for datagram in datagrams)


def test_write_command_reaches_later_datagrams(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a written binary payload is sent on a later cycle, byte for byte."""
    receiver = _open_receiver()
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
        )
        updated = bytes([0x00, 0xFF] * (COMMAND_SIZE // 2))
        with backend.running(bytes(COMMAND_SIZE)):
            receiver.recv(COMMAND_SIZE * 2)
            backend.write_command(updated)
            found = _receive_matching(receiver, updated, attempts=COMMAND_SIZE * 4)

    assert found


def test_multiple_instances_send_to_their_own_receivers(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that concurrent instances send only their own payloads to their endpoints."""
    first_receiver = _open_receiver()
    second_receiver = _open_receiver()
    with first_receiver, second_receiver:
        first = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=first_receiver.getsockname()[1],
        )
        second = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=second_receiver.getsockname()[1],
        )
        first_payload = _uniform_payload(COMMAND_SIZE, 0x11)
        second_payload = _uniform_payload(COMMAND_SIZE, 0x22)
        with first.running(first_payload), second.running(second_payload):
            _wait_for_cycle_count(first, 3)
            _wait_for_cycle_count(second, 3)

        first_datagrams = _drain(first_receiver)
        second_datagrams = _drain(second_receiver)

    assert first_datagrams
    assert second_datagrams
    assert set(first_datagrams) == {first_payload}
    assert set(second_datagrams) == {second_payload}


def test_second_session_sends_its_own_initial_command(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a restarted backend sends the new session's initial command first."""
    receiver = _open_receiver()
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
        )
        with backend.running(_uniform_payload(COMMAND_SIZE, 0x01)):
            _wait_for_cycle_count(backend, 2)

        _drain(receiver)

        second_initial = _uniform_payload(COMMAND_SIZE, 0x02)
        with backend.running(second_initial):
            first = receiver.recv(COMMAND_SIZE * 2)

    assert first == second_initial


def test_exit_without_consuming_datagrams_is_clean(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that unread datagrams do not block or fail the worker on exit."""
    receiver = _open_receiver()
    with receiver:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=receiver.getsockname()[1],
        )
        with backend.running(bytes(COMMAND_SIZE)):
            _wait_for_cycle_count(backend, 20)
            assert backend.diagnostics["last_error"] == ERROR_OK

    with pytest.raises(RuntimeError, match="backend is not running"):
        _ = backend.state


def _open_peer(port: int = 0) -> socket.socket:
    """Open an IPv6 loopback UDP peer that plays the remote drive.

    Returns:
        A bound peer socket with the standard test receive timeout.
    """
    peer = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    peer.bind((REMOTE_ADDRESS, port))
    peer.settimeout(WAIT_TIMEOUT_S)
    return peer


def _wait_until(predicate: Callable[[], bool], timeout_s: float = WAIT_TIMEOUT_S) -> bool:
    """Poll a predicate until it holds or the timeout expires.

    Returns:
        True when the predicate holds before the timeout.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(POLL_INTERVAL_S)
    return predicate()


def _wait_for_feedback(backend: _Backend, timeout_s: float = WAIT_TIMEOUT_S) -> bytes | None:
    """Consume feedback as soon as it is published.

    Returns:
        The published feedback payload, or None if none arrived in time.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        feedback = backend.read_feedback()
        if feedback is not None:
            return feedback
        time.sleep(POLL_INTERVAL_S)
    return None


def test_valid_feedback_is_published_to_read_feedback(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a valid reply from the configured remote endpoint is published."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        payload = _uniform_payload(FEEDBACK_SIZE, 0x5A)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(payload, source)
            feedback = _wait_for_feedback(backend)

    assert feedback == payload


def test_read_feedback_consumes_published_payload(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a published payload is returned once and then reports unavailable."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        payload = _uniform_payload(FEEDBACK_SIZE, 0x3C)
        with backend.running(bytes(COMMAND_SIZE)):
            assert backend.read_feedback() is None
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(payload, source)
            first = _wait_for_feedback(backend)
            second = backend.read_feedback()

    assert first == payload
    assert second is None


def test_binary_feedback_payload_is_exact(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a short binary payload arrives with exact length and content."""
    feedback_size = 5
    payload = b"\x00\xff\x01\x00\x7f"
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            feedback_size,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(payload, source)
            feedback = _wait_for_feedback(backend)

    assert feedback == payload


def test_silent_peer_counts_feedback_timeouts(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that missing replies keep the worker running and increment the timeout counter."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        with backend.running(bytes(COMMAND_SIZE)):
            peer.recvfrom(COMMAND_SIZE * 2)
            assert _wait_until(lambda: backend.diagnostics["feedback_timeout_count"] >= 3)
            assert backend.read_feedback() is None
            assert backend.state == STATE_RUNNING
            diagnostics = backend.diagnostics

    assert diagnostics["last_error"] == ERROR_OK
    assert diagnostics["feedback_update_count"] == 0
    assert diagnostics["rejected_feedback_count"] == 0


def test_feedback_sent_immediately_is_published(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a reply sent right after the command is published exactly once."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        payload = _uniform_payload(FEEDBACK_SIZE, 0x77)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(payload, source)
            feedback = _wait_for_feedback(backend)
            updates = backend.diagnostics["feedback_update_count"]
            rejected = backend.diagnostics["rejected_feedback_count"]

    assert feedback == payload
    assert updates == 1
    assert rejected == 0


def test_late_feedback_is_processed_in_a_later_cycle(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a late reply is accepted in a later cycle without stopping the worker."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        payload = _uniform_payload(FEEDBACK_SIZE, 0x99)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            assert _wait_until(lambda: backend.diagnostics["feedback_timeout_count"] >= 2)
            peer.sendto(payload, source)
            feedback = _wait_for_feedback(backend)
            assert backend.state == STATE_RUNNING
            last_error = backend.diagnostics["last_error"]

    assert feedback == payload
    assert last_error == ERROR_OK


def test_wrong_size_feedback_is_rejected_without_partial_publication(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that short and long datagrams are dropped and only a full payload is published."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        payload = _uniform_payload(FEEDBACK_SIZE, 0x44)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(bytes(FEEDBACK_SIZE - 1), source)
            peer.sendto(bytes(FEEDBACK_SIZE + 1), source)
            assert _wait_until(lambda: backend.diagnostics["rejected_feedback_count"] >= 2)
            assert backend.read_feedback() is None
            assert backend.diagnostics["feedback_update_count"] == 0

            peer.sendto(payload, source)
            feedback = _wait_for_feedback(backend)

    assert feedback == payload


def test_unexpected_endpoint_is_discarded_and_last_feedback_kept(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a datagram from another local port is dropped and valid feedback is kept."""
    local_port = _free_udp_port()
    peer = _open_peer()
    intruder = _open_peer()
    with peer, intruder:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            local_port=local_port,
            remote_port=peer.getsockname()[1],
        )
        valid = _uniform_payload(FEEDBACK_SIZE, 0x10)
        spoofed = _uniform_payload(FEEDBACK_SIZE, 0x20)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(valid, source)
            assert _wait_until(lambda: backend.diagnostics["feedback_update_count"] >= 1)

            intruder.sendto(spoofed, (LOCAL_ADDRESS, local_port))
            assert _wait_until(lambda: backend.diagnostics["rejected_feedback_count"] >= 1)
            feedback = backend.read_feedback()
            assert backend.state == STATE_RUNNING

    assert feedback == valid


def test_at_most_one_feedback_is_published_per_cycle(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a burst of valid replies publishes at most one update per cycle."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        burst = [_uniform_payload(FEEDBACK_SIZE, value) for value in (0x01, 0x02, 0x03)]
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            before = backend.diagnostics
            for payload in burst:
                peer.sendto(payload, source)
            _wait_for_cycle_count(backend, before["cycle_count"] + 10)
            after = backend.diagnostics
            feedback = backend.read_feedback()
            assert backend.read_feedback() is None

    cycles = after["cycle_count"] - before["cycle_count"]
    updates = after["feedback_update_count"] - before["feedback_update_count"]
    assert feedback in burst
    assert 1 <= updates <= cycles


def test_receive_window_is_bounded_by_the_cycle_tick(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a full-period receive budget keeps cycling without feedback."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
            receive_timeout_ns=CYCLE_PERIOD_NS,
        )
        with backend.running(bytes(COMMAND_SIZE)):
            peer.recvfrom(COMMAND_SIZE * 2)
            before = backend.diagnostics
            assert _wait_until(
                lambda: backend.diagnostics["cycle_count"] >= before["cycle_count"] + 5
            )
            after = backend.diagnostics
            state = backend.state

    assert state == STATE_RUNNING
    assert after["last_error"] == ERROR_OK
    assert after["feedback_timeout_count"] > before["feedback_timeout_count"]
    assert after["feedback_update_count"] == 0


def test_exit_during_feedback_wait_is_bounded(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that leaving running() without any reply finishes within the stop timeout."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        with backend.running(bytes(COMMAND_SIZE)):
            peer.recvfrom(COMMAND_SIZE * 2)
            started = time.monotonic()
        elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_second_session_receives_feedback_on_recreated_socket(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a restarted session recreates the socket and receives new feedback."""
    local_port = _free_udp_port()
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            local_port=local_port,
            remote_port=peer.getsockname()[1],
        )
        first_payload = _uniform_payload(FEEDBACK_SIZE, 0xA1)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(first_payload, source)
            first = _wait_for_feedback(backend)

        with pytest.raises(RuntimeError, match="backend is not running"):
            backend.read_feedback()

        second_payload = _uniform_payload(FEEDBACK_SIZE, 0xA2)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(second_payload, source)
            second = _wait_for_feedback(backend)

    assert first == first_payload
    assert second == second_payload


def test_two_instances_receive_only_their_own_feedback(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that each backend publishes only feedback from its configured endpoint."""
    first_local = _free_udp_port()
    second_local = _free_udp_port()
    first_peer = _open_peer()
    second_peer = _open_peer()
    with first_peer, second_peer:
        first = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            local_port=first_local,
            remote_port=first_peer.getsockname()[1],
        )
        second = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            local_port=second_local,
            remote_port=second_peer.getsockname()[1],
        )
        first_payload = _uniform_payload(FEEDBACK_SIZE, 0xB1)
        second_payload = _uniform_payload(FEEDBACK_SIZE, 0xB2)
        cross_payload = _uniform_payload(FEEDBACK_SIZE, 0xB3)
        with first.running(bytes(COMMAND_SIZE)), second.running(bytes(COMMAND_SIZE)):
            _, first_source = first_peer.recvfrom(COMMAND_SIZE * 2)
            _, second_source = second_peer.recvfrom(COMMAND_SIZE * 2)
            first_peer.sendto(first_payload, first_source)
            second_peer.sendto(second_payload, second_source)
            first_feedback = _wait_for_feedback(first)
            second_feedback = _wait_for_feedback(second)

            first_peer.sendto(cross_payload, (LOCAL_ADDRESS, second_local))
            assert _wait_until(lambda: second.diagnostics["rejected_feedback_count"] >= 1)
            assert second.read_feedback() is None

    assert first_feedback == first_payload
    assert second_feedback == second_payload


def test_counters_restart_per_running_context(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that each running context starts with fresh counters and last_error."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        first_payload = _uniform_payload(FEEDBACK_SIZE, 0xC1)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(first_payload, source)
            assert _wait_for_feedback(backend) == first_payload
            first = backend.diagnostics

        second_payload = _uniform_payload(FEEDBACK_SIZE, 0xC2)
        with backend.running(bytes(COMMAND_SIZE)):
            fresh = backend.diagnostics
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(second_payload, source)
            assert _wait_for_feedback(backend) == second_payload
            second = backend.diagnostics

    assert first["feedback_update_count"] == 1
    assert fresh["feedback_update_count"] == 0
    assert fresh["command_update_count"] == 1
    assert second["feedback_update_count"] == 1
    assert second["last_error"] == ERROR_OK


def test_latest_unread_feedback_wins(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that an unread payload is replaced by a newer valid feedback."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        older = _uniform_payload(FEEDBACK_SIZE, 0x51)
        newer = _uniform_payload(FEEDBACK_SIZE, 0x52)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(older, source)
            peer.sendto(newer, source)
            assert _wait_until(lambda: backend.diagnostics["feedback_update_count"] >= 2)
            feedback = backend.read_feedback()

    assert feedback == newer


def test_timeouts_keep_unread_feedback(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that feedback survives later receive timeouts until it is read."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        payload = _uniform_payload(FEEDBACK_SIZE, 0x61)
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            peer.sendto(payload, source)
            assert _wait_until(lambda: backend.diagnostics["feedback_update_count"] >= 1)
            timeouts_before = backend.diagnostics["feedback_timeout_count"]
            assert _wait_until(
                lambda: (
                    backend.diagnostics["feedback_timeout_count"]
                    >= timeouts_before + TIMEOUT_WINDOW_CYCLES
                )
            )
            feedback = backend.read_feedback()

    assert feedback == payload


def test_rejections_share_one_receive_budget(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that rejected datagrams do not add timeouts beyond the cycle budget."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        with backend.running(bytes(COMMAND_SIZE)):
            _, source = peer.recvfrom(COMMAND_SIZE * 2)
            before = backend.diagnostics
            for _ in range(REJECTED_BURST_COUNT):
                peer.sendto(bytes(FEEDBACK_SIZE - 1), source)
            assert _wait_until(
                lambda: (
                    backend.diagnostics["rejected_feedback_count"]
                    >= before["rejected_feedback_count"] + REJECTED_BURST_COUNT
                )
            )
            after = backend.diagnostics
            assert backend.read_feedback() is None

    cycle_delta = after["cycle_count"] - before["cycle_count"]
    timeout_delta = after["feedback_timeout_count"] - before["feedback_timeout_count"]
    assert after["feedback_update_count"] == 0
    assert timeout_delta <= cycle_delta + 1


def test_concurrent_command_writes_never_produce_partial_payloads(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that every transmitted command is one complete uniform pattern."""
    peer = _open_peer()
    stop = threading.Event()
    writer_errors: list[Exception] = []
    patterns = (bytes(COMMAND_SIZE), bytes([0xFF]) * COMMAND_SIZE)

    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )

        def writer() -> None:
            index = 0
            try:
                while not stop.is_set():
                    backend.write_command(patterns[index % 2])
                    index += 1
            except Exception as error:
                writer_errors.append(error)

        with backend.running(bytes(COMMAND_SIZE)):
            thread = threading.Thread(target=writer)
            thread.start()
            try:
                received = [
                    peer.recvfrom(COMMAND_SIZE * 2)[0] for _ in range(CONCURRENT_WRITE_DATAGRAMS)
                ]
            finally:
                stop.set()
                thread.join(timeout=STOP_TIMEOUT_S)

    assert not thread.is_alive()
    assert writer_errors == []
    assert all(datagram in patterns for datagram in received)


def _task_snapshot() -> dict[int, str]:
    """Return the current process threads indexed by task ID."""
    tasks: dict[int, str] = {}

    with os.scandir("/proc/self/task") as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue

            task_id = int(entry.name)
            try:
                with open(f"/proc/self/task/{task_id}/comm", encoding="utf-8") as stream:
                    tasks[task_id] = stream.read().strip()
            except FileNotFoundError:
                # The thread ended between scandir() and open().
                continue

    return tasks


def _wait_for_task_count_at_most(
    expected_count: int,
    timeout_s: float = 1.0,
) -> dict[int, str]:
    """Wait briefly for transient process threads to finish.

    Returns:
        The last task snapshot, taken when the count reached the limit or the timeout expired.
    """
    deadline = time.monotonic() + timeout_s
    snapshot = _task_snapshot()

    while len(snapshot) > expected_count and time.monotonic() < deadline:
        time.sleep(0.01)
        snapshot = _task_snapshot()

    return snapshot


def test_repeated_sessions_do_not_grow_descriptors_or_threads(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that repeated sessions release descriptors and worker threads."""
    peer = _open_peer()
    with peer:
        backend = backend_factory(
            COMMAND_SIZE,
            FEEDBACK_SIZE,
            CYCLE_PERIOD_NS,
            remote_port=peer.getsockname()[1],
        )
        for _ in range(2):
            with backend.running(bytes(COMMAND_SIZE)):
                pass

        descriptors_before = len(os.listdir("/proc/self/fd"))
        tasks_before = _task_snapshot()

        for _ in range(SESSION_LEAK_ROUNDS):
            with backend.running(bytes(COMMAND_SIZE)):
                pass

        descriptors_after = len(os.listdir("/proc/self/fd"))
        tasks_after = _wait_for_task_count_at_most(len(tasks_before))

    new_tasks = {
        task_id: name for task_id, name in tasks_after.items() if task_id not in tasks_before
    }

    assert descriptors_after <= descriptors_before
    assert len(tasks_after) <= len(tasks_before), {
        "before": tasks_before,
        "after": tasks_after,
        "new": new_tasks,
    }
