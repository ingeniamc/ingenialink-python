"""Tests for the observable native TSN backend lifecycle, buffers, and diagnostics."""

from __future__ import annotations

import platform
import sys
import threading
import time
from collections.abc import Callable, Iterator
from importlib import import_module
from typing import TYPE_CHECKING, cast

import pytest

from ingenialink.tsn.diagnostics import BackendDiagnostics

if TYPE_CHECKING:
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
STOP_OBSERVE_S = 0.05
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
    """Return the native backend type on supported platforms."""
    if not IS_LINUX_AARCH64:
        pytest.skip("The TSN native extension is available only on Linux AArch64.")

    native = import_module("ingenialink.tsn._native")
    return cast("type[_Backend]", native._Backend)


@pytest.fixture
def backend_factory(backend_class: type[_Backend]) -> Iterator[Callable[..., _Backend]]:
    """Create backends and stop workers left running after a test."""
    created: list[_Backend] = []

    def create(command_size: int, feedback_size: int, cycle_period_ns: int) -> _Backend:
        backend = backend_class(command_size, feedback_size, cycle_period_ns)
        created.append(backend)
        return backend

    yield create

    errors: list[Exception] = []
    for backend in created:
        try:
            backend.close()
        except Exception as error:
            errors.append(error)

    if errors:
        raise errors[0]


@pytest.fixture
def backend(
    backend_factory: Callable[..., _Backend],
) -> _Backend:
    """Create a stopped backend with the standard test configuration."""
    return backend_factory(
        COMMAND_SIZE,
        FEEDBACK_SIZE,
        CYCLE_PERIOD_NS,
    )


@pytest.fixture
def running_backend(backend: _Backend) -> _Backend:
    """Create a backend running with a zero-filled initial command."""
    backend.start(bytes(COMMAND_SIZE))
    return backend


def test_new_backend_is_stopped_with_initial_diagnostics(backend: _Backend) -> None:
    """Verify that a new backend is stopped with zeroed diagnostics."""
    assert backend.state == STATE_STOPPED
    assert backend.diagnostics == {
        "state": STATE_STOPPED,
        "cycle_period_ns": CYCLE_PERIOD_NS,
        "cycle_count": 0,
        "command_update_count": 0,
        "feedback_update_count": 0,
        "missed_cycle_count": 0,
        "last_error": ERROR_OK,
    }


def test_diagnostics_matches_typed_contract(backend: _Backend) -> None:
    """Keep the native diagnostics mapping synchronized with its TypedDict."""
    assert set(backend.diagnostics) == set(BackendDiagnostics.__annotations__)


@pytest.mark.parametrize(
    ("command_size", "feedback_size", "cycle_period_ns"),
    [
        (0, FEEDBACK_SIZE, CYCLE_PERIOD_NS),
        (COMMAND_SIZE, 0, CYCLE_PERIOD_NS),
        (COMMAND_SIZE, FEEDBACK_SIZE, 0),
    ],
)
def test_create_rejects_invalid_arguments(
    backend_class: type[_Backend],
    command_size: int,
    feedback_size: int,
    cycle_period_ns: int,
) -> None:
    """Verify that zero-valued creation arguments are rejected."""
    with pytest.raises(ValueError, match="invalid argument"):
        backend_class(command_size, feedback_size, cycle_period_ns)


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

    assert first.diagnostics["cycle_period_ns"] == 1_000_000
    assert second.diagnostics["cycle_period_ns"] == 3_000_000


def test_repeated_create_and_destroy(backend_class: type[_Backend]) -> None:
    """Verify that repeated creation and destruction keeps new backends stopped."""
    for _ in range(LIFECYCLE_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
        assert backend.state == STATE_STOPPED
        backend.close()


def _wait_for_cycle_count(backend: _Backend, minimum: int) -> None:
    """Wait until the backend reaches the requested cycle count."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while backend.diagnostics["cycle_count"] < minimum:
        if time.monotonic() >= deadline:
            pytest.fail(f"cycle_count did not reach {minimum}")
        time.sleep(POLL_INTERVAL_S)


def test_start_changes_state_to_running(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that starting a backend moves it to the running state."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    backend.start(bytes(COMMAND_SIZE))

    assert backend.state == STATE_RUNNING
    backend.stop()


def test_stop_changes_state_to_stopped(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that stopping a running backend moves it to the stopped state."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    backend.stop()

    assert backend.state == STATE_STOPPED


@pytest.mark.parametrize("command", [bytes(COMMAND_SIZE + 1), b""])
def test_start_rejects_incorrect_command_size(
    backend_factory: Callable[..., _Backend],
    command: bytes,
) -> None:
    """Verify that start rejects command payloads with an incorrect size."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(command)

    assert backend.state == STATE_STOPPED
    assert backend.diagnostics["command_update_count"] == 0


def test_second_start_preserves_running_state(backend_factory: Callable[..., _Backend]) -> None:
    """Keep the active worker running when a second start is rejected."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    before = backend.diagnostics

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.start(_uniform_payload(COMMAND_SIZE, 0xA5))

    after = backend.diagnostics
    assert backend.state == STATE_RUNNING
    assert after["state"] == STATE_RUNNING
    assert after["command_update_count"] == before["command_update_count"]
    _wait_for_cycle_count(backend, after["cycle_count"] + 1)
    backend.stop()


def test_stop_rejects_when_stopped(backend: _Backend) -> None:
    """Verify that stopping a stopped backend is rejected with an invalid state error."""
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.stop()

    assert backend.state == STATE_STOPPED


def test_repeated_start_stop(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that repeated start and stop cycles keep state and counters consistent."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    for _ in range(START_STOP_ITERATIONS):
        backend.start(bytes(COMMAND_SIZE))
        assert backend.state == STATE_RUNNING
        backend.stop()
        assert backend.state == STATE_STOPPED

    diagnostics = backend.diagnostics
    assert diagnostics["command_update_count"] == START_STOP_ITERATIONS
    assert diagnostics["last_error"] == ERROR_OK


def test_cycle_count_increases_while_running(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that the cycle count advances while the backend is running."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    _wait_for_cycle_count(backend, 2)
    backend.stop()


def test_cycle_count_stops_after_stop_returns(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that the cycle count does not advance after stop returns."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    _wait_for_cycle_count(backend, 1)
    backend.stop()
    cycles_at_stop = backend.diagnostics["cycle_count"]

    time.sleep(0.05)

    assert backend.diagnostics["cycle_count"] == cycles_at_stop


def test_command_update_count_increases_per_start(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that each start increments the command update count."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    for expected in (1, 2):
        backend.start(bytes(COMMAND_SIZE))
        assert backend.diagnostics["command_update_count"] == expected
        backend.stop()


def test_start_accepts_initial_command_before_worker_progress(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that the initial command is counted before the worker completes a cycle."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    backend.start(bytes(range(COMMAND_SIZE)))

    assert backend.diagnostics["command_update_count"] == 1
    _wait_for_cycle_count(backend, 1)
    backend.stop()


def test_stop_wakes_promptly_with_long_period(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that stop returns promptly even with a long cycle period."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    started = time.monotonic()
    backend.stop()
    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_dealloc_defensively_releases_running_backend(backend_class: type[_Backend]) -> None:
    """Verify that __dealloc__ stops a running worker promptly without raising."""
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    started = time.monotonic()
    del backend
    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_running_instances_are_independent(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that stopping one running instance leaves another instance running."""
    first = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    second = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    first.start(bytes(COMMAND_SIZE))
    second.start(bytes(COMMAND_SIZE))
    _wait_for_cycle_count(first, 2)
    _wait_for_cycle_count(second, 2)

    first.stop()
    second_cycles = second.diagnostics["cycle_count"]
    _wait_for_cycle_count(second, second_cycles + 1)

    assert first.state == STATE_STOPPED
    assert second.state == STATE_RUNNING
    second.stop()


def _uniform_payload(size: int, value: int) -> bytes:
    """Create a fixed-size payload filled with one byte value."""
    return bytes([value]) * size


def test_write_command_while_stopped_is_invalid_state(backend: _Backend) -> None:
    """Verify that writing a command to a stopped backend is rejected."""
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.write_command(bytes(COMMAND_SIZE))

    assert backend.diagnostics["command_update_count"] == 0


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


def test_read_feedback_returns_none_without_publication(backend: _Backend) -> None:
    """Verify that reading feedback before any publication returns no payload."""
    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 0


def _instance_value(index: int, round_index: int) -> int:
    """Return a deterministic byte value for one instance and stress round."""
    return (index * 61 + round_index) % 256


def test_failed_start_does_not_change_diagnostics(backend: _Backend) -> None:
    """Verify that a rejected start leaves diagnostics unchanged."""
    initial = backend.diagnostics

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(bytes(COMMAND_SIZE - 1))

    assert backend.diagnostics == initial


def test_failed_writes_do_not_increment_command_count(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that rejected command writes do not increment the command count."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.write_command(bytes(COMMAND_SIZE))
    assert backend.diagnostics["command_update_count"] == 0

    backend.start(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.write_command(bytes(COMMAND_SIZE + 1))

    assert backend.diagnostics["command_update_count"] == 1
    backend.stop()


def test_command_update_count_is_cumulative_across_restarts(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that the command update count accumulates across restarts."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    backend.write_command(_uniform_payload(COMMAND_SIZE, 1))
    backend.write_command(_uniform_payload(COMMAND_SIZE, 2))
    assert backend.diagnostics["command_update_count"] == 3
    backend.stop()

    backend.start(_uniform_payload(COMMAND_SIZE, 3))

    assert backend.diagnostics["command_update_count"] == 4
    backend.stop()


def test_synchronous_errors_do_not_change_last_error(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that synchronous errors do not change the last asynchronous error."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.stop()
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.write_command(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(bytes(COMMAND_SIZE + 1))

    backend.start(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.start(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.write_command(bytes(COMMAND_SIZE + 1))

    assert backend.diagnostics["last_error"] == ERROR_OK
    backend.stop()


def test_counters_stop_changing_after_stop(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that diagnostics stop changing once the backend is stopped."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    _wait_for_cycle_count(backend, 2)
    backend.write_command(_uniform_payload(COMMAND_SIZE, 1))
    backend.stop()
    stopped = backend.diagnostics

    time.sleep(STOP_OBSERVE_S)

    assert backend.state == STATE_STOPPED
    assert backend.diagnostics == stopped


def test_repeated_start_stop_with_buffer_activity(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Exercise repeated start, command write, and stop cycles on one backend."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    for iteration in range(START_STOP_ITERATIONS):
        cycles_before = backend.diagnostics["cycle_count"]
        backend.start(_uniform_payload(COMMAND_SIZE, iteration % 256))
        _wait_for_cycle_count(backend, cycles_before + 1)

        backend.write_command(_uniform_payload(COMMAND_SIZE, (iteration + 1) % 256))
        assert backend.read_feedback() is None

        backend.stop()
        assert backend.state == STATE_STOPPED

    diagnostics = backend.diagnostics
    assert diagnostics["command_update_count"] == 2 * START_STOP_ITERATIONS
    assert diagnostics["cycle_count"] >= START_STOP_ITERATIONS
    assert diagnostics["last_error"] == ERROR_OK
    assert backend.read_feedback() is None


def test_independent_instances_keep_own_counters_under_stress(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that many instances keep their own command update counts across rounds."""
    backends = [
        backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS) for _ in range(INSTANCE_COUNT)
    ]
    for index, backend in enumerate(backends):
        backend.start(_uniform_payload(COMMAND_SIZE, index))

    for round_index in range(INSTANCE_ROUNDS):
        for index, backend in enumerate(backends):
            value = _instance_value(index, round_index)
            backend.write_command(_uniform_payload(COMMAND_SIZE, value))

    for backend in backends:
        assert backend.diagnostics["command_update_count"] == 1 + INSTANCE_ROUNDS
        backend.stop()


def test_repeated_destruction_while_running(backend_class: type[_Backend]) -> None:
    """Verify that repeatedly closing running backends completes without errors."""
    for _ in range(RUNNING_DESTROY_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
        backend.start(bytes(COMMAND_SIZE))
        try:
            _wait_for_cycle_count(backend, 1)
        finally:
            backend.close()


def test_close_stops_running_backend_and_is_idempotent(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that close() stops a running worker and a second close() is a no-op."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    _wait_for_cycle_count(backend, 1)

    backend.close()
    backend.close()


def test_close_after_explicit_stop_is_idempotent(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that close() succeeds after stop() has joined the worker."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    backend.stop()

    backend.close()
    backend.close()


def test_state_access_after_close_is_rejected(backend_class: type[_Backend]) -> None:
    """Verify that querying a closed backend raises instead of touching freed memory."""
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.close()

    with pytest.raises(ValueError):
        _ = backend.state


def test_context_manager_stops_worker_on_exit(backend_class: type[_Backend]) -> None:
    """Verify that leaving a with-block stops the worker and releases the backend."""
    with backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS) as backend:
        backend.start(bytes(COMMAND_SIZE))
        _wait_for_cycle_count(backend, 1)

    with pytest.raises(ValueError):
        _ = backend.state


def test_context_manager_does_not_suppress_exceptions(backend_class: type[_Backend]) -> None:
    """Verify that an exception raised inside the with-block propagates after cleanup."""
    with pytest.raises(RuntimeError, match="application failure"):
        with backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS) as backend:
            backend.start(bytes(COMMAND_SIZE))
            raise RuntimeError("application failure")


def test_stop_from_two_python_threads_allows_one_success(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that two Python threads calling stop() produce one success and one rejection.

    This checks the Python-visible stop contract only. It does not claim coverage of
    concurrent native joins.
    """
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    _wait_for_cycle_count(backend, 1)

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    outcome_lock = threading.Lock()

    def stop_once() -> None:
        """Wait at the barrier, call stop(), and record the outcome."""
        try:
            barrier.wait(timeout=STOP_TIMEOUT_S)
            backend.stop()
            result = "ok"
        except threading.BrokenBarrierError:
            result = "barrier_timeout"
        except RuntimeError:
            result = "rejected"
        with outcome_lock:
            outcomes.append(result)

    threads = [threading.Thread(target=stop_once) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=STOP_TIMEOUT_S)

    assert all(not thread.is_alive() for thread in threads)
    backend.close()
    assert "barrier_timeout" not in outcomes
    assert sorted(outcomes) == ["ok", "rejected"]
