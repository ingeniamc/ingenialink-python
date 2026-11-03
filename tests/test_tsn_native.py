from __future__ import annotations

import platform
import sys
import threading
import time
from collections.abc import Callable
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

STATE_STOPPED = 0
STATE_RUNNING = 1
ERROR_OK = 0


@pytest.fixture
def backend_class() -> type[_Backend]:
    if not IS_LINUX_AARCH64:
        pytest.skip("The TSN native extension is available only on Linux AArch64.")

    native = import_module("ingenialink.tsn._native")
    return cast("type[_Backend]", native._Backend)


def test_new_backend_is_stopped_with_initial_diagnostics(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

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


def test_set_cycle_period_updates_diagnostics(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    backend.set_cycle_period(5_000_000)

    assert backend.diagnostics["cycle_period_ns"] == 5_000_000


def test_set_cycle_period_rejects_zero(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(ValueError, match="invalid argument"):
        backend.set_cycle_period(0)

    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS


def test_set_cycle_period_rejects_negative(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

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
    with pytest.raises(OverflowError):
        backend_class(command_size, feedback_size, cycle_period_ns)


def test_multiple_instances_are_independent(backend_class: type[_Backend]) -> None:
    first = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, 1_000_000)
    second = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, 2_000_000)

    second.set_cycle_period(3_000_000)

    assert first.diagnostics["cycle_period_ns"] == 1_000_000
    assert second.diagnostics["cycle_period_ns"] == 3_000_000


def test_repeated_create_and_destroy(backend_class: type[_Backend]) -> None:
    for _ in range(LIFECYCLE_ITERATIONS):
        backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
        assert backend.state == STATE_STOPPED
        del backend


def _wait_for_cycle_count(backend: _Backend, minimum: int) -> None:
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while backend.diagnostics["cycle_count"] < minimum:
        if time.monotonic() >= deadline:
            pytest.fail("The cyclic worker did not execute")
        time.sleep(0.001)


def test_start_changes_state_to_running(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    backend.start(bytes(COMMAND_SIZE))

    assert backend.state == STATE_RUNNING
    backend.stop()


def test_stop_changes_state_to_stopped(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    backend.stop()

    assert backend.state == STATE_STOPPED


@pytest.mark.parametrize("command", [bytes(COMMAND_SIZE + 1), b""])
def test_start_rejects_incorrect_command_size(
    backend_class: type[_Backend],
    command: bytes,
) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.start(command)

    assert backend.state == STATE_STOPPED
    assert backend.diagnostics["command_update_count"] == 0


def test_start_rejects_second_start(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.start(bytes(COMMAND_SIZE))

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["command_update_count"] == 1
    backend.stop()


def test_stop_rejects_when_stopped(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.stop()

    assert backend.state == STATE_STOPPED


def test_repeated_start_stop(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    for _ in range(START_STOP_ITERATIONS):
        backend.start(bytes(COMMAND_SIZE))
        assert backend.state == STATE_RUNNING
        backend.stop()
        assert backend.state == STATE_STOPPED

    diagnostics = backend.diagnostics
    assert diagnostics["command_update_count"] == START_STOP_ITERATIONS
    assert diagnostics["last_error"] == ERROR_OK


def test_cycle_count_increases_while_running(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    _wait_for_cycle_count(backend, 2)
    backend.stop()


def test_cycle_count_stops_after_stop_returns(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    _wait_for_cycle_count(backend, 1)
    backend.stop()
    cycles_at_stop = backend.diagnostics["cycle_count"]

    time.sleep(0.05)

    assert backend.diagnostics["cycle_count"] == cycles_at_stop


def test_command_update_count_increases_per_start(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    for expected in (1, 2):
        backend.start(bytes(COMMAND_SIZE))
        assert backend.diagnostics["command_update_count"] == expected
        backend.stop()


def test_start_accepts_initial_command_before_worker_progress(
    backend_class: type[_Backend],
) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    backend.start(bytes(range(COMMAND_SIZE)))

    assert backend.diagnostics["command_update_count"] == 1
    _wait_for_cycle_count(backend, 1)
    backend.stop()


def test_cycle_period_changes_while_running(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    backend.set_cycle_period(CYCLE_PERIOD_NS)

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    _wait_for_cycle_count(backend, 2)
    backend.stop()


def test_zero_cycle_period_rejected_while_running(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(ValueError, match="invalid argument"):
        backend.set_cycle_period(0)

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    backend.stop()


def test_negative_cycle_period_rejected_while_running(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(OverflowError):
        backend.set_cycle_period(-1)

    assert backend.state == STATE_RUNNING
    assert backend.diagnostics["cycle_period_ns"] == CYCLE_PERIOD_NS
    backend.stop()


def test_stop_wakes_promptly_with_long_period(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    started = time.monotonic()
    backend.stop()
    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_deleting_running_backend_stops_worker(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, LONG_CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    started = time.monotonic()
    del backend
    elapsed = time.monotonic() - started

    assert elapsed < STOP_TIMEOUT_S


def test_running_instances_are_independent(backend_class: type[_Backend]) -> None:
    first = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    second = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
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
    return bytes([value]) * size


def _is_uniform(payload: bytes) -> bool:
    return len(set(payload)) == 1


def _start_worker_thread(target: Callable[[], None], errors: list[Exception]) -> threading.Thread:
    def run() -> None:
        try:
            target()
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _join_worker_threads(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(THREAD_JOIN_TIMEOUT_S)
        assert not thread.is_alive()


def test_write_command_while_stopped_is_invalid_state(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend.write_command(bytes(COMMAND_SIZE))

    assert backend.diagnostics["command_update_count"] == 0


def test_write_command_while_running_replaces_latest_command(
    backend_class: type[_Backend],
) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    command = bytes(range(COMMAND_SIZE))

    backend.write_command(command)

    assert backend._copy_command_for_test() == command
    assert backend.diagnostics["command_update_count"] == 2
    backend.stop()


@pytest.mark.parametrize("command", [bytes(COMMAND_SIZE + 1), b""])
def test_write_command_rejects_incorrect_size(
    backend_class: type[_Backend],
    command: bytes,
) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend.write_command(command)

    assert backend._copy_command_for_test() == bytes(COMMAND_SIZE)
    assert backend.diagnostics["command_update_count"] == 1
    backend.stop()


def test_repeated_command_writes_keep_latest_payload(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    for value in range(LIFECYCLE_ITERATIONS):
        backend.write_command(_uniform_payload(COMMAND_SIZE, value % 256))

    last_value = (LIFECYCLE_ITERATIONS - 1) % 256
    assert backend._copy_command_for_test() == _uniform_payload(COMMAND_SIZE, last_value)
    assert backend.diagnostics["command_update_count"] == 1 + LIFECYCLE_ITERATIONS
    assert backend.state == STATE_RUNNING
    backend.stop()


def test_command_payload_preserves_zero_and_full_bytes(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    payload = bytes([0, 255] * (COMMAND_SIZE // 2))

    backend.write_command(payload)

    assert backend._copy_command_for_test() == payload
    backend.stop()


def test_start_command_is_visible_in_snapshot(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    initial = bytes(range(COMMAND_SIZE))

    backend.start(initial)

    assert backend._copy_command_for_test() == initial
    backend.stop()


def test_copy_command_while_stopped_is_invalid_state(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend._copy_command_for_test()


def test_read_feedback_returns_none_without_publication(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 0


def test_published_feedback_is_read_once_while_running(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    payload = bytes(range(FEEDBACK_SIZE))

    backend._publish_feedback_for_test(payload)

    assert backend.read_feedback() == payload
    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 1
    backend.stop()


def test_read_feedback_is_valid_after_stop(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    payload = bytes([7]) * FEEDBACK_SIZE
    backend._publish_feedback_for_test(payload)

    backend.stop()

    assert backend.read_feedback() == payload
    assert backend.read_feedback() is None


def test_latest_unread_feedback_replaces_older_payload(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    latest = _uniform_payload(FEEDBACK_SIZE, 2)

    backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, 1))
    backend._publish_feedback_for_test(latest)

    assert backend.diagnostics["feedback_update_count"] == 2
    assert backend.read_feedback() == latest
    assert backend.read_feedback() is None
    backend.stop()


def test_feedback_preserves_zero_and_full_bytes(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    payload = bytes([0, 255] * (FEEDBACK_SIZE // 2))

    backend._publish_feedback_for_test(payload)

    assert backend.read_feedback() == payload
    backend.stop()


def test_publish_feedback_while_stopped_is_invalid_state(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)

    with pytest.raises(RuntimeError, match="invalid state"):
        backend._publish_feedback_for_test(bytes(FEEDBACK_SIZE))

    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 0


@pytest.mark.parametrize("feedback", [bytes(FEEDBACK_SIZE + 1), b""])
def test_publish_feedback_rejects_incorrect_size(
    backend_class: type[_Backend],
    feedback: bytes,
) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))

    with pytest.raises(RuntimeError, match="invalid buffer size"):
        backend._publish_feedback_for_test(feedback)

    assert backend.read_feedback() is None
    assert backend.diagnostics["feedback_update_count"] == 0
    backend.stop()


def test_running_instances_keep_command_and_feedback_separate(
    backend_class: type[_Backend],
) -> None:
    first = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    second = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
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


def test_concurrent_command_writes_are_never_torn(backend_class: type[_Backend]) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    errors: list[Exception] = []

    def writer() -> None:
        for value in range(STRESS_ITERATIONS):
            backend.write_command(_uniform_payload(COMMAND_SIZE, value % 256))

    def reader() -> None:
        for _ in range(STRESS_ITERATIONS):
            if not _is_uniform(backend._copy_command_for_test()):
                raise AssertionError("torn command snapshot")

    threads = [
        _start_worker_thread(writer, errors),
        _start_worker_thread(reader, errors),
    ]
    _join_worker_threads(threads)

    assert errors == []
    assert backend.diagnostics["command_update_count"] == 1 + STRESS_ITERATIONS
    backend.stop()


def test_concurrent_feedback_publish_and_read_are_never_torn(
    backend_class: type[_Backend],
) -> None:
    backend = backend_class(COMMAND_SIZE, FEEDBACK_SIZE, CYCLE_PERIOD_NS)
    backend.start(bytes(COMMAND_SIZE))
    errors: list[Exception] = []
    consumed: list[int] = []

    def publisher() -> None:
        for value in range(STRESS_ITERATIONS):
            backend._publish_feedback_for_test(_uniform_payload(FEEDBACK_SIZE, value % 256))

    def consumer() -> None:
        for _ in range(STRESS_ITERATIONS):
            payload = backend.read_feedback()
            if payload is None:
                continue
            if not _is_uniform(payload):
                raise AssertionError("torn feedback payload")
            consumed.append(len(payload))

    threads = [
        _start_worker_thread(publisher, errors),
        _start_worker_thread(consumer, errors),
    ]
    _join_worker_threads(threads)

    assert errors == []
    assert len(consumed) <= STRESS_ITERATIONS
    assert backend.diagnostics["feedback_update_count"] == STRESS_ITERATIONS
    backend.stop()
