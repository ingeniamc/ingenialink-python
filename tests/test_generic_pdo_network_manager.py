import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Optional
from unittest.mock import MagicMock

import pytest

from ingenialink.enums.network import NetState
from ingenialink.exceptions import (
    ILError,
    ILPDOExchangeError,
    ILValueError,
    ILWrongWorkingCountError,
)
from ingenialink.network import Network, ServoTarget, SlaveInfo
from ingenialink.pdo import PDOServo
from ingenialink.pdo_network_manager import PDONetwork, PDONetworkManager
from ingenialink.servo import Servo


class FakePDONetwork(PDONetwork):
    """PDONetwork double that counts lifecycle calls and injects cycle failures."""

    def __init__(
        self,
        servos: Optional[list[PDOServo]] = None,
        fail_on_cycle: Optional[int] = None,
        error: Optional[Exception] = None,
        slow_cycle: Optional[int] = None,
    ) -> None:
        """Store the servos to supervise and the failures to inject."""
        self.started = 0
        self.cycles = 0
        self.stopped = 0
        self._servos = servos if servos is not None else []
        self._fail_on_cycle = fail_on_cycle
        self._error = error
        self._slow_cycle = slow_cycle
        super().__init__()

    @property
    def pdo_servos(self) -> list[PDOServo]:
        """Return the servos supervised by the PDO manager."""
        return self._servos

    def start_pdos(self) -> None:
        """Record that the PDO exchange was started."""
        self.started += 1

    def stop_pdos(self) -> None:
        """Record that the PDO exchange was stopped."""
        self.stopped += 1

    def send_receive_processdata(self, timeout: float) -> None:  # ruff: ignore[unused-method-argument]
        """Count one cycle and raise the configured error on the chosen cycle."""
        self.cycles += 1
        if self.cycles == self._slow_cycle:
            time.sleep(0.3)
        if self.cycles == self._fail_on_cycle and self._error is not None:
            raise self._error


class FakeNetwork(Network):
    """Network double that implements the abstract network API without any hardware."""

    def scan_slaves(self) -> list[int]:
        """Not used by these tests."""
        raise NotImplementedError

    def scan_slaves_info(self) -> OrderedDict[int, SlaveInfo]:
        """Not used by these tests."""
        raise NotImplementedError

    def connect_to_slave(self, *args: object, **kwargs: object) -> Servo:
        """Not used by these tests."""
        raise NotImplementedError

    def disconnect_from_slave(self, servo: Servo) -> None:
        """Not used by these tests."""
        raise NotImplementedError

    def recover_from_disconnection(self, servo: Optional[Servo] = None) -> bool:
        """Not used by these tests."""
        raise NotImplementedError

    def load_firmware(self, *args: object, **kwargs: object) -> None:
        """Not used by these tests."""
        raise NotImplementedError

    def start_status_listener(self, *args: object, **kwargs: object) -> None:
        """Not used by these tests."""
        raise NotImplementedError

    def stop_status_listener(self, *args: object, **kwargs: object) -> None:
        """Not used by these tests."""
        raise NotImplementedError

    def get_servo_state(self, servo_id: ServoTarget) -> NetState:
        """Not used by these tests."""
        raise NotImplementedError


class NetworkWithPDOSupport(FakeNetwork, FakePDONetwork):
    """Network whose PDO initialization is reached only through Network's cooperative super call."""


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Poll until the condition holds or fail after the timeout."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for the PDO thread.")
        time.sleep(0.005)


def _watchdog_unsupported_servo() -> MagicMock:
    """Return a servo double whose watchdog configuration is not supported."""
    servo = MagicMock()
    servo.set_pdo_watchdog_time.side_effect = NotImplementedError
    return servo


def test_activate_and_deactivate_notify_status():
    """Test that activating and deactivating PDOs notifies the thread status."""
    net = FakePDONetwork()
    statuses: list[bool] = []
    net.subscribe_to_pdo_thread_status(statuses.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: net.cycles >= 2)
    net.deactivate_pdos()

    assert statuses == [True, False]
    assert net.started == 1
    assert net.stopped == 1


def test_network_initializes_pdo_network_behind_it_in_mro():
    """Test that Network initializes PDONetwork through its cooperative super call."""
    net = NetworkWithPDOSupport()

    assert net.pdo_manager is not None


class KindedPDOExchangeError(ILPDOExchangeError):
    """PDO exchange error with a protocol-specific kind."""

    error_kind = "x"


@pytest.mark.parametrize(
    ("error", "expected_text"),
    [
        (ILPDOExchangeError("link lost"), "PDO exchange error: link lost"),
        (
            ILWrongWorkingCountError("wkc 0"),
            "PDO exchange error (wrong working count): wkc 0",
        ),
        (KindedPDOExchangeError("boom"), "PDO exchange error (x): boom"),
    ],
)
def test_pdo_exchange_error_stops_pdos_and_notifies(error, expected_text):
    """Test that a cycle error stops the PDOs and reports the matching message."""
    net = FakePDONetwork(fail_on_cycle=2, error=error)
    statuses: list[bool] = []
    errors: list[ILError] = []
    net.subscribe_to_pdo_thread_status(statuses.append)
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.05)
    _wait_for(lambda: statuses[-1:] == [False] and len(errors) == 1)

    assert statuses[0] is True
    assert [str(e) for e in errors] == [expected_text + " "]
    assert net.stopped == 1


def test_exchange_error_with_unsafe_servo_notifies_safe_configuration_error():
    """Test that an exchange error on a wrong safe PDO configuration reports both problems."""
    safe = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    unsafe = MagicMock(validate_pdo_config=MagicMock(return_value=False))
    net = FakePDONetwork(
        servos=[safe, unsafe], fail_on_cycle=2, error=ILPDOExchangeError("link lost")
    )
    statuses: list[bool] = []
    errors: list[ILError] = []
    net.subscribe_to_pdo_thread_status(statuses.append)
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: statuses[-1:] == [False] and len(errors) == 1)

    message = str(errors[0])
    assert "link lost" in message
    assert "invalid PDO configuration" in message
    assert net.cycles == 2
    assert net.stopped == 1


def test_unexpected_watchdog_error_is_notified_and_pdos_do_not_start():
    """Test that an unexpected watchdog error is reported and PDOs are not started."""
    servo = MagicMock()
    servo.set_pdo_watchdog_time.side_effect = RuntimeError("bad register")
    net = FakePDONetwork(servos=[servo])
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: len(errors) == 1)

    assert "Could not set the PDO watchdog" in str(errors[0])
    assert net.started == 0


def test_servos_without_watchdog_support_still_start():
    """Test that servos without watchdog support do not prevent PDOs from starting."""
    net = FakePDONetwork(servos=[_watchdog_unsupported_servo()])
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: net.cycles >= 2)
    net.deactivate_pdos()

    assert net.started == 1
    assert errors == []


@pytest.mark.parametrize("supervised", [True, False])
def test_slow_iteration_mentions_watchdog_only_when_supervised(supervised):
    """Test that the slow-iteration message mentions the watchdog only for supervised servos."""
    servo = MagicMock() if supervised else _watchdog_unsupported_servo()
    net = FakePDONetwork(
        servos=[servo], slow_cycle=2, fail_on_cycle=3, error=ILPDOExchangeError("late")
    )
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: len(errors) == 1)

    assert ("higher than the watchdog timeout" in str(errors[0])) is supervised


def test_validate_pdo_config_requires_every_servo_to_be_valid():
    """Test that the PDO config check passes only when every supervised servo is valid."""
    safe = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    unsafe = MagicMock(validate_pdo_config=MagicMock(return_value=False))

    assert FakePDONetwork(servos=[safe]).pdo_manager.validate_pdo_config() is True
    assert FakePDONetwork(servos=[safe, unsafe]).pdo_manager.validate_pdo_config() is False


def test_watchdog_and_safe_check_only_apply_to_pdo_servos():
    """Test that watchdog and safe checks ignore connected servos outside the PDO set."""
    supervised = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    excluded = MagicMock(validate_pdo_config=MagicMock(return_value=False))
    excluded.set_pdo_watchdog_time.side_effect = RuntimeError("must not be touched")
    net = FakePDONetwork(servos=[supervised])
    net.connected_servos = [supervised, excluded]
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: net.cycles >= 2)
    net.deactivate_pdos()

    assert errors == []
    assert net.started == 1
    supervised.set_pdo_watchdog_time.assert_called_once()
    excluded.set_pdo_watchdog_time.assert_not_called()
    assert net.pdo_manager.validate_pdo_config() is True


def test_watchdog_out_of_range_with_manual_timeout_reports_timeout_too_high():
    """Test that a manually configured watchdog out of range is reported as a timeout error."""
    servo = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    servo.set_pdo_watchdog_time.side_effect = ILValueError("out of range")
    servo.get_max_pdo_watchdog_time.return_value = 0.5
    net = FakePDONetwork(servos=[servo])
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001, watchdog_timeout=2.0)
    _wait_for(lambda: len(errors) == 1)

    assert str(errors[0]) == "The watchdog timeout is too high. The max watchdog timeout is 0.5 s."
    assert net.started == 0


def test_watchdog_out_of_range_with_derived_timeout_reports_sampling_time_too_high():
    """Test that a derived watchdog out of range is reported as a sampling time error."""
    factor = PDONetworkManager.ProcessDataThread.PDO_WATCHDOG_INCREMENT_FACTOR
    servo = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    servo.set_pdo_watchdog_time.side_effect = ILValueError("out of range")
    servo.get_max_pdo_watchdog_time.return_value = 0.5
    net = FakePDONetwork(servos=[servo])
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: len(errors) == 1)

    assert str(errors[0]) == (
        f"The sampling time is too high. The max sampling time is {0.5 / factor} s."
    )
    assert net.started == 0


def test_watchdog_failure_stops_pdos_once_without_starting_them():
    """Test that a watchdog failure before the first cycle stops the PDOs exactly once."""
    servo = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    servo.set_pdo_watchdog_time.side_effect = RuntimeError("bad register")
    net = FakePDONetwork(servos=[servo])

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: not net.pdo_manager.is_active)

    assert net.started == 0
    assert net.stopped == 1


class PreparedPDONetwork(FakePDONetwork):
    """PDONetwork double that records the preparation hook and can make it fail."""

    def __init__(
        self,
        servos: list[PDOServo],
        events: list[str],
        prepare_error: Optional[Exception] = None,
    ) -> None:
        """Store the shared events list and the failure to inject into the hook."""
        self.events = events
        self._prepare_error = prepare_error
        super().__init__(servos=servos)

    def _prepare_pdo_thread(self) -> None:
        """Record the preparation and raise the configured error."""
        self.events.append("prepare")
        if self._prepare_error is not None:
            raise self._prepare_error


def test_prepare_hook_runs_before_the_watchdog_is_written():
    """Test that the preparation hook runs before the PDO watchdog is configured."""
    events: list[str] = []
    servo = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    servo.set_pdo_watchdog_time.side_effect = lambda *_args: events.append("watchdog")
    net = PreparedPDONetwork(servos=[servo], events=events)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: net.cycles >= 2)
    net.deactivate_pdos()

    assert events[:2] == ["prepare", "watchdog"]
    assert net.started == 1


def test_prepare_failure_is_notified_and_skips_the_watchdog_and_the_pdos():
    """Test that a failing preparation is reported, and the watchdog and PDOs are skipped."""
    events: list[str] = []
    servo = MagicMock(validate_pdo_config=MagicMock(return_value=True))
    net = PreparedPDONetwork(servos=[servo], events=events, prepare_error=RuntimeError("busy"))
    errors: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(errors.append)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: len(errors) == 1 and net.stopped == 1)

    assert [str(error) for error in errors] == [
        "Could not prepare the PDO thread due to exception: busy"
    ]
    assert events == ["prepare"]
    servo.set_pdo_watchdog_time.assert_not_called()
    assert net.started == 0


def _raising_subscriber(_exc: ILError) -> None:
    """Exception subscriber that fails, to check that it does not affect the cleanup."""
    raise RuntimeError("subscriber bug")


@pytest.mark.parametrize("external_subscriber", [None, _raising_subscriber])
def test_exchange_error_stops_pdos_exactly_once(external_subscriber):
    """Test that a cycle error stops the PDOs once, with or without a failing subscriber."""
    net = FakePDONetwork(fail_on_cycle=2, error=ILPDOExchangeError("link lost"))
    if external_subscriber is not None:
        net.pdo_manager.subscribe_to_exceptions(external_subscriber)

    net.activate_pdos(refresh_rate=0.001)
    _wait_for(lambda: not net.pdo_manager.is_active)

    assert net.stopped == 1
