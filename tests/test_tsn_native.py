from __future__ import annotations

import platform
import sys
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

STATE_STOPPED = 0
ERROR_OK = 0

pytestmark = pytest.mark.skipif(
    not IS_LINUX_AARCH64,
    reason="The TSN native extension is available only on Linux AArch64.",
)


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
