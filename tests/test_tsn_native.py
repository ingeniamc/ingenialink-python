"""Tests for the observable native TSN backend lifecycle, buffers, and diagnostics."""

from __future__ import annotations

import platform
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

    def create(command_size: int, feedback_size: int, cycle_period_ns: int) -> _Backend:
        return backend_class(command_size, feedback_size, cycle_period_ns)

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
    backend = backend_class(command_size, feedback_size, cycle_period_ns)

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
        backend_class(command_size, feedback_size, cycle_period_ns)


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
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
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
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)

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
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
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
