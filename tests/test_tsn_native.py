"""Tests for the observable native TSN backend lifecycle, buffers, and diagnostics."""

from __future__ import annotations

import platform
import socket
import sys
import time
from contextlib import ExitStack
from importlib import import_module
from typing import TYPE_CHECKING, cast

import pytest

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
    with pytest.raises(RuntimeError, match="backend is not running"):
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
    receiver = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    receiver.bind((REMOTE_ADDRESS, 0))
    receiver.settimeout(WAIT_TIMEOUT_S)
    return receiver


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
    for _ in range(attempts):
        if receiver.recv(COMMAND_SIZE * 2) == expected:
            return True
    return False


def test_first_cycle_sends_initial_command(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that the first datagram carries the initial command with the exact length."""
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
    """Verify that concurrently running instances send only their own payloads to their own endpoints."""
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
