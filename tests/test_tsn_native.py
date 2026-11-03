"""Tests for the native TSN backend lifecycle, buffers, and diagnostics."""

from __future__ import annotations

import platform
import sys
import threading
import time
from collections.abc import Callable, Iterator
from importlib import import_module
from typing import TYPE_CHECKING, cast

import pytest

if TYPE_CHECKING:
    from ingenialink.tsn._native import _Backend


IS_LINUX_AARCH64 = sys.platform.startswith("linux") and platform.machine().lower() == "aarch64"

COMMAND_SIZE = 32
FEEDBACK_SIZE = 64
CYCLE_PERIOD_NS = 1_000_000
LIFECYCLE_ITERATIONS = 1000
START_STOP_ITERATIONS = 100
STRESS_ITERATIONS = 2000
LONG_CYCLE_PERIOD_NS = 5_000_000_000
WAIT_TIMEOUT_S = 1.0
STOP_TIMEOUT_S = 1.0
THREAD_JOIN_TIMEOUT_S = 10.0
POLL_INTERVAL_S = 0.001
STOP_OBSERVE_S = 0.05
RUNNING_DESTROY_ITERATIONS = 100
PERIOD_CHANGE_ITERATIONS = 100
INSTANCE_COUNT = 4
INSTANCE_ROUNDS = 50
ALTERNATE_CYCLE_PERIOD_NS = 2_000_000

STATE_STOPPED = 0
STATE_RUNNING = 1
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

    for backend in created:
        _stop_if_running(backend)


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
def running_backend(backend: _Backend) -> Iterator[_Backend]:
    """Create a backend running with a zero-filled initial command."""
    backend.start(bytes(COMMAND_SIZE))

    try:
        yield backend
    finally:
        _stop_if_running(backend)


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


def test_set_cycle_period_updates_diagnostics(backend: _Backend) -> None:
    """Verify that changing the cycle period updates diagnostics on a stopped backend."""
    backend.set_cycle_period(5_000_000)

    assert backend.diagnostics["cycle_period_ns"] == 5_000_000


def test_set_cycle_period_rejects_zero(backend: _Backend) -> None:
    """Verify that a zero cycle period is rejected and the previous period is kept."""
    with pytest.raises(ValueError, match="invalid argument"):
        backend.set_cycle_period(0)

    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS


def test_set_cycle_period_rejects_negative(backend: _Backend) -> None:
    """Verify that a negative cycle period is rejected and the previous period is kept."""
    with pytest.raises(OverflowError):
        backend.set_cycle_period(-1)

    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS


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


def test_multiple_instances_are_independent(backend_class: type[_Backend]) -> None:
    """Verify that a cycle period change on one instance does not affect another."""
    first = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, 1_000_000)
    second = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, 2_000_000)

    second.set_cycle_period(3_000_000)

    assert first.diagnostics["cycle_period_ns"] == 1_000_000
    assert second.diagnostics["cycle_period_ns"] == 3_000_000


def test_repeated_create_and_destroy(backend_class: type[_Backend]) -> None:
    """Verify that repeated creation and destruction keeps new backends stopped."""
    for _ in range(LIFECYCLE_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
        assert backend.state == STATE_STOPPED
        del backend


def _wait_for_cycle_count(backend: _Backend, minimum: int) -> None:
    """Wait until the backend reaches the requested cycle count."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while backend.diagnostics["cycle_count"] < minimum:
        if time.monotonic() >= deadline:
            pytest.fail(f"cycle_count did not reach {minimum}")
        time.sleep(POLL_INTERVAL_S)


def _stop_if_running(backend: _Backend) -> None:
    """Stop a backend only when its native worker is running."""
    if backend.state == STATE_RUNNING:
        backend.stop()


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
    backend_class: type[_Backend],
    command: bytes,
) -> None:
    """Verify that start rejects command payloads with an incorrect size."""
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(command)

    assert backend.state == STATE_STOPPED
    assert backend.diagnostics["command_update_count"] == 0


def test_start_rejects_second_start(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that a second start is rejected while the backend is running."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.start(bytes(COMMAND_SIZE))

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["command_update_count"] == 1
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


def test_cycle_period_changes_while_running(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that the cycle period can change while the backend is running."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    backend.set_cycle_period(CYCLE_PERIOD_NS)

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    _wait_for_cycle_count(backend, 2)
    backend.stop()


def test_zero_cycle_period_rejected_while_running(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a zero cycle period is rejected while running and the period is kept."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(ValueError, match="invalid argument"):
        backend.set_cycle_period(0)

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    backend.stop()


def test_negative_cycle_period_rejected_while_running(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a negative cycle period is rejected while running and the period is kept."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(OverflowError):
        backend.set_cycle_period(-1)

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    backend.stop()


def test_stop_wakes_promptly_with_long_period(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that stop returns promptly even with a long cycle period."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    started = time.monotonic()
    backend.stop()
    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_deleting_running_backend_stops_worker(backend_class: type[_Backend]) -> None:
    """Verify that deleting a running backend stops its worker promptly."""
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


def _is_uniform(payload: bytes) -> bool:
    """Return whether every byte in the payload has the same value."""
    return len(set(payload)) == 1


def _start_worker_thread(target: Callable[[], None], errors: list[Exception]) -> threading.Thread:
    """Start a Python thread and collect exceptions raised by its target."""

    def run() -> None:
        try:
            target()
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _run_worker_threads(targets: list[Callable[[], None]]) -> None:
    """Run thread targets and fail on exceptions, hangs, or incomplete joins."""
    errors: list[Exception] = []
    threads = [_start_worker_thread(target, errors) for target in targets]
    for thread in threads:
        thread.join(THREAD_JOIN_TIMEOUT_S)
    if any(thread.is_alive() for thread in threads):
        pytest.fail("worker thread did not finish within the join timeout")
    if errors:
        raise errors[0]


def test_write_command_while_stopped_is_invalid_state(backend: _Backend) -> None:
    """Verify that writing a command to a stopped backend is rejected."""
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.write_command(bytes(COMMAND_SIZE))

    assert backend.diagnostics["command_update_count"] == 0


def test_write_command_while_running_replaces_latest_command(
    running_backend: _Backend,
) -> None:
    """Verify that a command written while running becomes the latest command."""
    command = bytes(range(COMMAND_SIZE))

    running_backend.write_command(command)

    assert running_backend._copy_command_for_test() == command
    assert running_backend.diagnostics["command_update_count"] == 2


@pytest.mark.parametrize("command", [bytes(COMMAND_SIZE + 1), b""])
def test_write_command_rejects_incorrect_size(
    running_backend: _Backend,
    command: bytes,
) -> None:
    """Verify that a command with an incorrect size is rejected and the previous command is kept."""
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        running_backend.write_command(command)

    assert running_backend._copy_command_for_test() == bytes(COMMAND_SIZE)
    assert running_backend.diagnostics["command_update_count"] == 1


def test_repeated_command_writes_keep_latest_payload(
    running_backend: _Backend,
) -> None:
    """Verify that repeated command writes keep the latest payload visible."""
    for value in range(LIFECYCLE_ITERATIONS):
        running_backend.write_command(_uniform_payload(COMMAND_SIZE, value % 256))

    last_value = (LIFECYCLE_ITERATIONS - 1) % 256
    assert running_backend._copy_command_for_test() == _uniform_payload(COMMAND_SIZE, last_value)
    assert running_backend.diagnostics["command_update_count"] == 1 + LIFECYCLE_ITERATIONS
    assert running_backend.state == STATE_RUNNING


def test_command_payload_preserves_zero_and_full_bytes(
    running_backend: _Backend,
) -> None:
    """Verify that command payloads preserve zero and full byte values."""
    payload = bytes([0, 255] * (COMMAND_SIZE // 2))

    running_backend.write_command(payload)

    assert running_backend._copy_command_for_test() == payload


def test_start_command_is_visible_in_snapshot(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that the initial command is visible in the command snapshot."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    initial = bytes(range(COMMAND_SIZE))

    backend.start(initial)

    assert backend._copy_command_for_test() == initial
    backend.stop()


def test_copy_command_while_stopped_is_invalid_state(backend: _Backend) -> None:
    """Verify that copying the command from a stopped backend is rejected."""
    with pytest.raises(RuntimeError, match="invalid state"):
        backend._copy_command_for_test()


def test_read_feedback_returns_none_without_publication(backend: _Backend) -> None:
    """Verify that reading feedback before any publication returns no payload."""
    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 0


def test_published_feedback_is_read_once_while_running(
    running_backend: _Backend,
) -> None:
    """Verify that published feedback is returned exactly once while running."""
    payload = bytes(range(FEEDBACK_SIZE))

    running_backend._publish_feedback_for_test(payload)

    assert running_backend.read_feedback() == payload
    assert running_backend.read_feedback() is None
    assert running_backend.diagnostics["feedback_update_count"] == 1


def test_read_feedback_is_valid_after_stop(backend_factory: Callable[..., _Backend]) -> None:
    """Verify that unread feedback remains readable after stop."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    payload = bytes([7]) * FEEDBACK_SIZE
    backend._publish_feedback_for_test(payload)

    backend.stop()

    assert backend.read_feedback() == payload
    assert backend.read_feedback() is None


def test_latest_unread_feedback_replaces_older_payload(
    running_backend: _Backend,
) -> None:
    """Verify that the latest unread feedback replaces an older unread payload."""
    latest = _uniform_payload(FEEDBACK_SIZE, 2)

    running_backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, 1))
    running_backend._publish_feedback_for_test(latest)

    assert running_backend.diagnostics["feedback_update_count"] == 2
    assert running_backend.read_feedback() == latest
    assert running_backend.read_feedback() is None


def test_feedback_preserves_zero_and_full_bytes(running_backend: _Backend) -> None:
    """Verify that feedback payloads preserve zero and full byte values."""
    payload = bytes([0, 255] * (FEEDBACK_SIZE // 2))

    running_backend._publish_feedback_for_test(payload)

    assert running_backend.read_feedback() == payload


def test_publish_feedback_while_stopped_is_invalid_state(backend: _Backend) -> None:
    """Verify that publishing feedback to a stopped backend is rejected."""
    with pytest.raises(RuntimeError, match="invalid state"):
        backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE))

    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 0


@pytest.mark.parametrize("feedback", [bytes(FEEDBACK_SIZE + 1), b""])
def test_publish_feedback_rejects_incorrect_size(
    running_backend: _Backend,
    feedback: bytes,
) -> None:
    """Verify that feedback with an incorrect size is rejected without counting it."""
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        running_backend._publish_feedback_for_test(feedback)

    assert running_backend.read_feedback() is None
    assert running_backend.diagnostics["feedback_update_count"] == 0


def test_running_instances_keep_command_and_feedback_separate(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that command and feedback buffers stay separate across instances."""
    first = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    second = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    first.start(bytes(COMMAND_SIZE))
    second.start(bytes(COMMAND_SIZE))

    first.write_command(_uniform_payload(COMMAND_SIZE, 1))
    second.write_command(_uniform_payload(COMMAND_SIZE, 2))
    first._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, 3))
    second._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, 4))

    assert first._copy_command_for_test() == _uniform_payload(COMMAND_SIZE, 1)
    assert second._copy_command_for_test() == _uniform_payload(COMMAND_SIZE, 2)
    assert first.read_feedback() == _uniform_payload(FEEDBACK_SIZE, 3)
    assert second.read_feedback() == _uniform_payload(FEEDBACK_SIZE, 4)
    first.stop()
    second.stop()


def test_threaded_command_writes_remain_consistent(
    running_backend: _Backend,
) -> None:
    """Verify that command snapshots stay consistent during concurrent Python-thread writes."""

    def writer() -> None:
        for value in range(STRESS_ITERATIONS):
            running_backend.write_command(_uniform_payload(COMMAND_SIZE, value % 256))

    def reader() -> None:
        for _ in range(STRESS_ITERATIONS):
            if not _is_uniform(running_backend._copy_command_for_test()):
                raise AssertionError("torn command snapshot")

    _run_worker_threads([writer, reader])

    assert running_backend.diagnostics["command_update_count"] == 1 + STRESS_ITERATIONS


def test_threaded_feedback_exchange_remains_consistent(
    running_backend: _Backend,
) -> None:
    """Verify feedback consistency across repeated Python-thread access."""

    def publisher() -> None:
        for value in range(STRESS_ITERATIONS):
            running_backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, value % 256))

    def consumer() -> None:
        for _ in range(STRESS_ITERATIONS):
            payload = running_backend.read_feedback()
            if payload is None:
                continue
            if not _is_uniform(payload):
                raise AssertionError("torn feedback payload")

    _run_worker_threads([publisher, consumer])

    assert running_backend.diagnostics["feedback_update_count"] == STRESS_ITERATIONS


def _instance_value(index: int, round_index: int) -> int:
    """Return a deterministic byte value for one instance and stress round."""
    return (index * 61 + round_index) % 256


def test_failed_start_does_not_change_diagnostics(backend: _Backend) -> None:
    """Verify that a rejected start leaves diagnostics unchanged."""
    initial = backend.diagnostics

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(bytes(COMMAND_SIZE - 1))

    assert backend.diagnostics == initial


def test_repeated_start_does_not_increment_command_count(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that a rejected second start does not increment the command count."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    commands_after_start = backend.diagnostics["command_update_count"]

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.start(bytes(COMMAND_SIZE))

    assert backend.diagnostics["command_update_count"] == commands_after_start
    backend.stop()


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


def test_failed_feedback_publication_does_not_increment_count(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that rejected feedback publications do not increment the feedback count."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE))
    assert backend.diagnostics["feedback_update_count"] == 0

    backend.start(bytes(COMMAND_SIZE))
    backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE + 1))

    assert backend.diagnostics["feedback_update_count"] == 1
    backend.stop()


def test_feedback_replacement_increments_every_publication(
    running_backend: _Backend,
) -> None:
    """Verify that every feedback publication increments the feedback count."""
    for value in (1, 2, 3):
        running_backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, value))

    assert running_backend.diagnostics["feedback_update_count"] == 3
    assert running_backend.read_feedback() == _uniform_payload(FEEDBACK_SIZE, 3)
    assert running_backend.read_feedback() is None


def test_feedback_reads_do_not_change_publication_count(
    running_backend: _Backend,
) -> None:
    """Verify that reading feedback does not change the publication count."""
    running_backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE))

    assert running_backend.read_feedback() == bytes(FEEDBACK_SIZE)
    assert running_backend.diagnostics["feedback_update_count"] == 1
    assert running_backend.read_feedback() is None
    assert running_backend.diagnostics["feedback_update_count"] == 1


def test_synchronous_errors_do_not_change_last_error(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that synchronous errors do not change the last asynchronous error."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(ValueError, match="invalid argument"):
        backend.set_cycle_period(0)
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.stop()
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.write_command(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid state"):
        backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(bytes(COMMAND_SIZE + 1))

    backend.start(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid state"):
        backend.start(bytes(COMMAND_SIZE))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.write_command(bytes(COMMAND_SIZE + 1))
    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE + 1))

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
    backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, 1))
    backend.stop()
    stopped = backend.diagnostics

    time.sleep(STOP_OBSERVE_S)

    assert backend.state == STATE_STOPPED
    assert backend.diagnostics == stopped


def test_repeated_start_stop_with_buffer_activity(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Exercise repeated lifecycle transitions while exchanging payloads."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    for iteration in range(START_STOP_ITERATIONS):
        cycles_before = backend.diagnostics["cycle_count"]
        backend.start(_uniform_payload(COMMAND_SIZE, iteration % 256))
        _wait_for_cycle_count(backend, cycles_before + 1)

        command = _uniform_payload(COMMAND_SIZE, (iteration + 1) % 256)
        backend.write_command(command)
        assert backend._copy_command_for_test() == command

        payload = _uniform_payload(FEEDBACK_SIZE, iteration % 256)
        backend._publish_feedback_for_test(payload)
        assert backend.read_feedback() == payload
        assert backend.read_feedback() is None

        backend.stop()
        assert backend.state == STATE_STOPPED

    diagnostics = backend.diagnostics
    assert diagnostics["command_update_count"] == 2 * START_STOP_ITERATIONS
    assert diagnostics["feedback_update_count"] == START_STOP_ITERATIONS
    assert diagnostics["cycle_count"] >= START_STOP_ITERATIONS
    assert diagnostics["last_error"] == ERROR_OK
    assert backend.read_feedback() is None


def test_independent_instances_keep_own_values_under_stress(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that many instances keep their own command and feedback values across rounds."""
    backends = [
        backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS) for _ in range(INSTANCE_COUNT)
    ]
    for index, backend in enumerate(backends):
        backend.start(_uniform_payload(COMMAND_SIZE, index))

    for round_index in range(INSTANCE_ROUNDS):
        for index, backend in enumerate(backends):
            value = _instance_value(index, round_index)
            backend.write_command(_uniform_payload(COMMAND_SIZE, value))
            backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, value))

        for index, backend in enumerate(backends):
            value = _instance_value(index, round_index)
            assert backend._copy_command_for_test() == _uniform_payload(COMMAND_SIZE, value)
            assert backend.read_feedback() == _uniform_payload(FEEDBACK_SIZE, value)

    for backend in backends:
        assert backend.diagnostics["command_update_count"] == 1 + INSTANCE_ROUNDS
        assert backend.diagnostics["feedback_update_count"] == INSTANCE_ROUNDS
        backend.stop()


def test_repeated_destruction_while_running(backend_class: type[_Backend]) -> None:
    """Verify that repeatedly destroying running backends completes without errors."""
    for _ in range(RUNNING_DESTROY_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
        backend.start(bytes(COMMAND_SIZE))
        try:
            _wait_for_cycle_count(backend, 1)
        finally:
            del backend


def test_period_changes_while_running_stay_consistent(
    backend_factory: Callable[..., _Backend],
) -> None:
    """Verify that repeated period changes while running keep diagnostics consistent."""
    backend = backend_factory(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    cycles_before = backend.diagnostics["cycle_count"]
    periods = (CYCLE_PERIOD_NS, ALTERNATE_CYCLE_PERIOD_NS)

    for iteration in range(PERIOD_CHANGE_ITERATIONS):
        backend.set_cycle_period(periods[iteration % len(periods)])

    expected_period = periods[(PERIOD_CHANGE_ITERATIONS - 1) % len(periods)]
    diagnostics = backend.diagnostics
    assert backend.state == STATE_RUNNING
    assert diagnostics["cycle_period_ns"] == expected_period
    assert diagnostics["last_error"] == ERROR_OK
    _wait_for_cycle_count(backend, cycles_before + 1)

    started = time.monotonic()
    backend.stop()
    assert time.monotonic() - started < STOP_TIMEOUT_S
