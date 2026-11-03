from __future__ import annotations

import platform
import sys
import time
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
LONG_CYCLE_PERIOD_NS = 5_000_000_000
WAIT_TIMEOUT_S = 1.0
STOP_TIMEOUT_S = 1.0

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
