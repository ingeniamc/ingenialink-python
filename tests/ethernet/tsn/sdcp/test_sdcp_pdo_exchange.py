"""Tests for the SDCP process data exchange driven by the Ethernet network."""

import logging
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from typing import Union
from unittest.mock import MagicMock, Mock

import pytest
from pytest_mock import MockerFixture

from ingenialink.enums.node import NodeMode
from ingenialink.ethernet.network import EthernetNetwork, NetStatusListener
from ingenialink.ethernet.servo import EthernetServo
from ingenialink.ethernet.tsn.process_data import (
    PDOBackend,
    ProcessDataBackend,
    ProcessDataChannelConfig,
    ProcessDataExchangeResult,
)
from ingenialink.ethernet.tsn.sdcp import servo as sdcp_servo_module
from ingenialink.ethernet.tsn.sdcp.discovery import SDCPNodeDiscovery
from ingenialink.ethernet.tsn.sdcp.enums import SDCPProfileFlags
from ingenialink.ethernet.tsn.sdcp.servo import SDCPProcessDataPorts, SDCPServo
from ingenialink.exceptions import ILError, ILPDOExchangeError, ILStateError
from ingenialink.network import NetState
from ingenialink.pdo import RPDOMap, TPDOMap
from tests.ethernet.tsn.sdcp.test_sdcp_pdo import (
    INTERFACE,
    RPDO_MAP_1,
    TARGET,
    TPDO_MAP_1,
    RecordingSDCPConnection,
)
from tests.ethernet.tsn.test_process_data import DriveResponder
from tests.resources.ethernet import TEST_DICT_SDCP_PDO

SECOND_TARGET = "fe80::2"
LOOPBACK = "::1"
TIMEOUT_S = 5.0

ScriptedAnswer = Union[bool, BaseException, ProcessDataExchangeResult[SDCPServo]]


class ScriptedBackend(ProcessDataBackend[SDCPServo]):
    """Process data backend double that answers each exchange from a script."""

    def __init__(
        self,
        events: list[str],
        *,
        default_answer: Union[bool, ProcessDataExchangeResult[SDCPServo]] = True,
        script: Sequence[ScriptedAnswer] = (),
        open_error: Union[ILPDOExchangeError, None] = None,
        close_error: Union[ILError, None] = None,
        close_delay: float = 0.0,
        free_running: bool = False,
    ) -> None:
        """Store the behaviour of the backend.

        Args:
            events: Shared list where the calls to the backend are recorded.
            default_answer: Answer used once the script is empty. True means that every
                drive answered, False means that every drive failed, and a result is
                returned as is.
            script: Answers of the first exchanges, in order.
            open_error: Error raised by open.
            close_error: Error raised by close, after the delay.
            close_delay: Time in seconds that close takes.
            free_running: Value reported by :attr:`is_free_running`.
        """
        self.events = events
        self.default_answer = default_answer
        self.script = list(script)
        self.open_error = open_error
        self.close_error = close_error
        self.close_delay = close_delay
        self._free_running = free_running
        self.configs: dict[SDCPServo, ProcessDataChannelConfig] = {}
        self.exchange_timeouts: list[float] = []

    @property
    def is_free_running(self) -> bool:
        """Whether the double reports itself as a free-running backend."""
        return self._free_running

    @property
    def exchange_count(self) -> int:
        """Number of exchanges requested so far."""
        return len(self.exchange_timeouts)

    def queue(self, answer: ScriptedAnswer) -> None:
        """Add an answer for the next exchange."""
        self.script.append(answer)

    def open(
        self,
        configs: Mapping[SDCPServo, ProcessDataChannelConfig],
        initial_commands: Mapping[SDCPServo, bytes],
    ) -> None:
        """Record the opening and store the channel configurations."""
        del initial_commands
        self.events.append("open")
        if self.open_error is not None:
            raise self.open_error
        self.configs = dict(configs)

    def exchange(
        self, commands: Mapping[SDCPServo, bytes], timeout: float
    ) -> ProcessDataExchangeResult[SDCPServo]:
        """Record the exchange and answer it from the script.

        Returns:
            The scripted result, or the failure for the commands when there is no answer.
        """
        self.events.append("exchange")
        self.exchange_timeouts.append(timeout)
        answer = self.script.pop(0) if self.script else self.default_answer
        if isinstance(answer, ProcessDataExchangeResult):
            return answer
        if isinstance(answer, BaseException):
            raise answer
        if answer:
            feedback = {servo: bytes(self.configs[servo].feedback_size) for servo in commands}
            return ProcessDataExchangeResult(feedback=feedback, failed=())
        return ProcessDataExchangeResult(feedback={}, failed=tuple(commands))

    def close(self) -> None:
        """Record the closing and wait for the configured delay."""
        self.events.append("close")
        time.sleep(self.close_delay)
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture(autouse=True)
def recording_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the servos off the wire: SDCP connections become recording doubles.

    The provisional cyclic mode and PDO watchdog registers are not in the test dictionary,
    so their accesses are skipped here. The §8.3 tests cover those accesses.
    """
    monkeypatch.setattr(
        sdcp_servo_module, "SDCPConnection", lambda *_args: RecordingSDCPConnection()
    )
    monkeypatch.setattr(
        sdcp_servo_module,
        "resolve_ipv6_scope_id",
        lambda address, _interface: 7 if address.startswith("fe80") else 0,
    )
    monkeypatch.setattr(SDCPServo, "is_cyclic_mode_enabled", property(lambda _servo: False))
    monkeypatch.setattr(SDCPServo, "enable_cyclic_mode", lambda _servo: None)
    monkeypatch.setattr(SDCPServo, "disable_cyclic_mode", lambda _servo: None)
    monkeypatch.setattr(SDCPServo, "set_pdo_watchdog_time", lambda _servo, _timeout: None)


@pytest.fixture
def network() -> Iterator[EthernetNetwork]:
    """Return an Ethernet network that is stopped after the test.

    Yields:
        The Ethernet network under test.
    """
    ethernet_network = EthernetNetwork(interface=INTERFACE)
    yield ethernet_network
    with suppress(ILError):
        ethernet_network.deactivate_pdos()
    with suppress(ILError):
        ethernet_network.stop_pdos()
    ethernet_network.stop_status_listener()


@pytest.fixture
def discovery() -> SDCPNodeDiscovery:
    """Return the discovery information of an SDCP node."""
    return SDCPNodeDiscovery(
        target=TARGET,
        interface=INTERFACE,
        protocol_version=1,
        serial_number=0x12345678,
        product_code=0x90ABCDEF,
        revision_number=0x00010002,
        mode=NodeMode.APPLICATION,
        profile_flags=SDCPProfileFlags.SECURITY,
    )


@pytest.fixture
def loopback_drive() -> Iterator[socket.socket]:
    """Return a UDP socket that plays the drive on the IPv6 loopback. Skipped without IPv6.

    Yields:
        The UDP socket standing in for the drive.
    """
    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    try:
        sock.bind((LOOPBACK, 0))
    except OSError as error:
        sock.close()
        pytest.skip(f"IPv6 loopback is not available: {error}")
    yield sock
    sock.close()


def _wait_until(condition: Callable[[], bool], timeout: float = TIMEOUT_S) -> None:
    """Poll the condition until it holds or the timeout expires."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail("Timed out waiting for the condition.")
        time.sleep(0.01)


def _configure_pdo_maps(servo: SDCPServo) -> SDCPServo:
    """Give the servo one RPDO and one TPDO map, both with a single item.

    Returns:
        The same servo, with its maps set.
    """
    rpdo = RPDOMap()
    rpdo.add_item(
        RPDOMap.create_item_from_register_uid("DRV_STATE_CONTROL", servo.dictionary, 1, 0)
    )
    rpdo.map_register_index = RPDO_MAP_1
    tpdo = TPDOMap()
    tpdo.add_item(TPDOMap.create_item_from_register_uid("DRV_STATE_STATUS", servo.dictionary, 1))
    tpdo.map_register_index = TPDO_MAP_1
    servo.set_pdo_map_to_slave([rpdo], [tpdo])
    return servo


def _make_servo(target: str = TARGET) -> SDCPServo:
    """Create a servo with PDO maps and no network membership.

    Returns:
        The servo with its PDO maps configured.
    """
    servo = SDCPServo(target=target, interface=INTERFACE, dictionary_path=TEST_DICT_SDCP_PDO)
    return _configure_pdo_maps(servo)


def _connect(network: EthernetNetwork, servo: SDCPServo, state: NetState = NetState.CONNECTED):
    """Add the servo to the network with the given state and return it.

    Returns:
        The servo that was added.
    """
    network.servos.append(servo)
    network._set_servo_state(servo, state)
    return servo


def _record_lifecycle(
    mocker: MockerFixture,
    servo: SDCPServo,
    events: list[str],
    disable_error: Union[ILError, None] = None,
) -> None:
    """Record the PDO lifecycle calls of the servo in the shared events list."""
    labels = {
        "map_tpdos": "map_tpdos",
        "map_rpdos": "map_rpdos",
        "enable_cyclic_mode": "cyclic_enabled",
        "disable_cyclic_mode": "cyclic_disabled",
    }
    for method, label in labels.items():
        original = getattr(servo, method)

        def wrapper(
            *args: object,
            _label: str = label,
            _original: Callable[..., object] = original,
            **kwargs: object,
        ) -> object:
            events.append(_label)
            if _label == "cyclic_disabled" and disable_error is not None:
                raise disable_error
            return _original(*args, **kwargs)

        mocker.patch.object(servo, method, side_effect=wrapper)


def _stop_then_return(listener: NetStatusListener, value: bool) -> bool:
    """Stop the listener loop after its first check and return the given value.

    Returns:
        The given value.
    """
    listener.stop()
    return value


def _duplicated(network: EthernetNetwork) -> list[SDCPServo]:
    servo = _connect(network, _make_servo())
    return [servo, servo]


def _foreign(_network: EthernetNetwork) -> list[SDCPServo]:
    return [_make_servo()]


def _disconnected(network: EthernetNetwork) -> list[SDCPServo]:
    return [_connect(network, _make_servo(), NetState.DISCONNECTED)]


def _without_maps(network: EthernetNetwork) -> list[SDCPServo]:
    servo = SDCPServo(target=TARGET, interface=INTERFACE, dictionary_path=TEST_DICT_SDCP_PDO)
    return [_connect(network, servo)]


def _not_sdcp(network: EthernetNetwork) -> list[SDCPServo]:
    servo = MagicMock(spec=EthernetServo)
    servo.target = TARGET
    servo._net_state_publisher = Mock()
    return [_connect(network, servo)]


def test_activate_pdos_uses_the_best_effort_backend_by_default(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """Activation opens the best-effort backend and keeps exchanging process data."""
    backend = ScriptedBackend([])
    factory = mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    _connect(network, _make_servo())

    network.activate_pdos(refresh_rate=0.01)
    try:
        _wait_until(lambda: backend.exchange_count >= 3)
        assert factory.call_args.args[0] == PDOBackend.BEST_EFFORT
        assert network.active_pdo_backend == PDOBackend.BEST_EFFORT
    finally:
        network.deactivate_pdos()


def test_activate_pdos_rejects_the_native_backend_without_extension(
    network: EthernetNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the native extension, activation fails cleanly."""
    monkeypatch.setattr(
        "ingenialink.ethernet.tsn.process_data._NATIVE_IMPORT_ERROR",
        ImportError("native extension missing"),
    )
    _connect(network, _make_servo())

    with pytest.raises(ILError):
        network.activate_pdos(backend=PDOBackend.NATIVE_TSN)

    assert not network.pdo_manager.is_active


def test_start_pdos_maps_opens_and_enables_cyclic_mode_before_the_first_exchange(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """The PDOs are mapped and the channels opened before the cyclic mode is enabled."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    mocker.patch.object(
        network, "_create_process_data_backend", return_value=ScriptedBackend(events)
    )

    network.start_pdos(timeout=1.0, cycle_period_s=0.01)
    try:
        assert [event for event in events if event != "exchange"] == [
            "map_tpdos",
            "map_rpdos",
            "open",
            "cyclic_enabled",
        ]
        assert events[events.index("cyclic_enabled") + 1] == "exchange"
    finally:
        network.stop_pdos()


def test_start_pdos_rolls_back_when_no_feedback_arrives_before_the_timeout(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """Without feedback before the timeout, the cyclic mode and the backend are released."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    backend = ScriptedBackend(events, default_answer=False)
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    with pytest.raises(
        ILPDOExchangeError,
        match=re.escape("No valid TPDO received before the startup timeout from: fe80::1"),
    ):
        network.start_pdos(timeout=0.05, cycle_period_s=0.01)

    assert events[-2:] == ["cyclic_disabled", "close"]
    assert network.active_pdo_backend is None


def test_start_pdos_retries_exchanges_until_feedback_arrives(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """Missing feedback is retried with waits no longer than the cycle period."""
    _connect(network, _make_servo())
    backend = ScriptedBackend([], script=[False, False, True])
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    network.start_pdos(timeout=1.0, cycle_period_s=0.01)
    try:
        assert backend.exchange_count == 3
        assert all(timeout <= 0.01 for timeout in backend.exchange_timeouts)
    finally:
        network.stop_pdos()


def test_best_effort_startup_applies_the_first_feedback(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """The first complete best-effort feedback is applied once, and the startup ends with it."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    set_input = mocker.patch.object(servo, "_set_pdo_input")
    process_inputs = mocker.patch.object(servo, "process_pdo_inputs")
    payload = _feedback_payload(servo, 1)
    backend = ScriptedBackend(
        events, script=[ProcessDataExchangeResult(feedback={servo: payload}, failed=())]
    )
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    network.start_pdos(backend=PDOBackend.BEST_EFFORT, timeout=1.0, cycle_period_s=0.01)
    try:
        assert backend.exchange_count == 1
        assert backend.exchange_timeouts == [0.01]
        set_input.assert_called_once_with(payload)
        process_inputs.assert_called_once_with()
    finally:
        network.stop_pdos()

    assert events[-1] == "close"


@pytest.mark.parametrize("message", ["send failed", "backend not open"])
def test_start_pdos_rolls_back_and_reraises_the_backend_error(
    network: EthernetNetwork, mocker: MockerFixture, message: str
) -> None:
    """A backend error on the first exchange is not retried and releases the resources."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    error = ILPDOExchangeError(message)
    backend = ScriptedBackend(events, script=[error])
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    with pytest.raises(ILPDOExchangeError) as raised:
        network.start_pdos(timeout=1.0, cycle_period_s=0.01)

    assert raised.value is error
    assert backend.exchange_count == 1
    assert events[-2:] == ["cyclic_disabled", "close"]


def test_start_pdos_does_not_enable_cyclic_mode_when_the_backend_cannot_open(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """An opening failure leaves the servos untouched."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    backend = ScriptedBackend(events, open_error=ILPDOExchangeError("cannot open"))
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    with pytest.raises(ILPDOExchangeError, match="cannot open"):
        network.start_pdos(timeout=1.0, cycle_period_s=0.01)

    assert events == ["map_tpdos", "map_rpdos", "open"]


def test_start_pdos_releases_only_the_servos_whose_cyclic_mode_was_enabled(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """When a later servo fails to enable its cyclic mode, only the earlier ones are disabled."""
    events: list[str] = []
    first = _connect(network, _make_servo())
    second = _connect(network, _make_servo(SECOND_TARGET))
    _record_lifecycle(mocker, first, events)
    mocker.patch.object(second, "enable_cyclic_mode", side_effect=ILError("enable boom"))
    disable_second = mocker.patch.object(second, "disable_cyclic_mode")
    mocker.patch.object(
        network, "_create_process_data_backend", return_value=ScriptedBackend(events)
    )

    with pytest.raises(ILError, match="enable boom"):
        network.start_pdos(timeout=1.0, cycle_period_s=0.01)

    assert events[-3:] == ["cyclic_enabled", "cyclic_disabled", "close"]
    disable_second.assert_not_called()
    assert network.active_pdo_backend is None


def test_start_pdos_logs_when_the_backend_cannot_be_closed_after_a_startup_error(
    network: EthernetNetwork, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing release during rollback is logged and the startup error is kept."""
    backend = ScriptedBackend([], default_answer=False, close_error=ILError("close boom"))
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    _connect(network, _make_servo())

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(
            ILPDOExchangeError, match="No valid TPDO received before the startup timeout"
        ),
    ):
        network.start_pdos(timeout=0.05, cycle_period_s=0.01)

    assert "Could not release the SDCP PDO resources after a startup error" in caplog.text


def _feedback_payload(servo: SDCPServo, marker: int) -> bytes:
    """Build a TPDO payload with the servo's feedback size, starting with the marker byte.

    Returns:
        The payload, of the same length as the feedback that the servo expects.
    """
    return bytes([marker]) + bytes(servo._build_process_data_config().feedback_size - 1)


def test_native_startup_accumulates_feedback_across_polls(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """Feedback of earlier polls is kept, and applied once a poll without failures arrives."""
    first = _connect(network, _make_servo(TARGET))
    second = _connect(network, _make_servo(SECOND_TARGET))
    first_inputs = mocker.patch.object(first, "process_pdo_inputs")
    second_inputs = mocker.patch.object(second, "process_pdo_inputs")
    first_set = mocker.patch.object(first, "_set_pdo_input")
    second_set = mocker.patch.object(second, "_set_pdo_input")
    first_payload = _feedback_payload(first, 1)
    second_payload = _feedback_payload(second, 2)
    backend = ScriptedBackend(
        [],
        free_running=True,
        script=[
            ProcessDataExchangeResult(feedback={first: first_payload}, failed=(second,)),
            ProcessDataExchangeResult(feedback={second: second_payload}, failed=(first,)),
            ProcessDataExchangeResult(feedback={}, failed=()),
        ],
    )
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    network.start_pdos(backend=PDOBackend.NATIVE_TSN, timeout=1.0, cycle_period_s=0.01)
    try:
        assert backend.exchange_count == 3
        first_set.assert_called_once_with(first_payload)
        second_set.assert_called_once_with(second_payload)
        first_inputs.assert_called_once_with()
        second_inputs.assert_called_once_with()
    finally:
        network.stop_pdos()


def test_native_startup_does_not_finish_after_an_empty_successful_poll(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """An empty poll without failures means no new snapshot yet, not the end of the startup."""
    servo = _connect(network, _make_servo())
    inputs = mocker.patch.object(servo, "process_pdo_inputs")
    set_input = mocker.patch.object(servo, "_set_pdo_input")
    payload = _feedback_payload(servo, 1)
    backend = ScriptedBackend(
        [],
        free_running=True,
        script=[
            ProcessDataExchangeResult(feedback={}, failed=()),
            ProcessDataExchangeResult(feedback={servo: payload}, failed=()),
        ],
    )
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    pause = mocker.patch("ingenialink.ethernet.network.sleep")

    network.start_pdos(backend=PDOBackend.NATIVE_TSN, timeout=1.0, cycle_period_s=0.01)
    try:
        assert backend.exchange_timeouts == [0, 0]
        assert pause.call_count == 1
        set_input.assert_called_once_with(payload)
        inputs.assert_called_once_with()
    finally:
        network.stop_pdos()


def test_native_startup_polls_without_blocking_and_pauses_one_cycle_between_polls(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """The native workers are polled with no wait, and the startup pauses between the polls."""
    _connect(network, _make_servo())
    backend = ScriptedBackend([], free_running=True, script=[False, False], default_answer=True)
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    pause = mocker.patch("ingenialink.ethernet.network.sleep")

    network.start_pdos(backend=PDOBackend.NATIVE_TSN, timeout=1.0, cycle_period_s=0.01)
    try:
        assert backend.exchange_timeouts == [0, 0, 0]
        assert pause.call_count == 2
        assert all(call.args[0] <= 0.01 for call in pause.call_args_list)
    finally:
        network.stop_pdos()


def test_native_startup_aborts_on_the_first_backend_error(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """A backend error during the native polling stops the startup and releases the resources."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    error = ILPDOExchangeError("send failed")
    backend = ScriptedBackend(events, free_running=True, script=[False, error])
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    with pytest.raises(ILPDOExchangeError) as raised:
        network.start_pdos(backend=PDOBackend.NATIVE_TSN, timeout=1.0, cycle_period_s=0.01)

    assert raised.value is error
    assert backend.exchange_count == 2
    assert events[-2:] == ["cyclic_disabled", "close"]


def test_native_startup_timeout_lists_only_the_servos_still_missing(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """The timeout names only the servos that never answered, not the ones that did."""
    first = _connect(network, _make_servo(TARGET))
    second = _connect(network, _make_servo(SECOND_TARGET))
    backend = ScriptedBackend(
        [],
        free_running=True,
        script=[ProcessDataExchangeResult(feedback={first: b"\x01"}, failed=(second,))],
        default_answer=ProcessDataExchangeResult(feedback={}, failed=(second,)),
    )
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    with pytest.raises(
        ILPDOExchangeError,
        match=re.escape("No valid TPDO received before the startup timeout from: fe80::2."),
    ):
        network.start_pdos(backend=PDOBackend.NATIVE_TSN, timeout=0.05, cycle_period_s=0.01)

    assert network.active_pdo_backend is None


def test_free_running_backend_is_polled_without_blocking_whatever_its_pdo_type(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """A free-running backend selects the polling startup, even when it is not NATIVE_TSN."""
    first = _connect(network, _make_servo(TARGET))
    second = _connect(network, _make_servo(SECOND_TARGET))
    first_set = mocker.patch.object(first, "_set_pdo_input")
    second_set = mocker.patch.object(second, "_set_pdo_input")
    mocker.patch.object(first, "process_pdo_inputs")
    mocker.patch.object(second, "process_pdo_inputs")
    first_payload = _feedback_payload(first, 1)
    second_payload = _feedback_payload(second, 2)
    backend = ScriptedBackend(
        [],
        free_running=True,
        script=[
            ProcessDataExchangeResult(feedback={first: first_payload}, failed=(second,)),
            ProcessDataExchangeResult(feedback={second: second_payload}, failed=()),
        ],
    )
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    mocker.patch("ingenialink.ethernet.network.sleep")

    network.start_pdos(backend=PDOBackend.BEST_EFFORT, timeout=1.0, cycle_period_s=0.01)
    try:
        assert backend.exchange_timeouts == [0, 0]
        first_set.assert_called_once_with(first_payload)
        second_set.assert_called_once_with(second_payload)
    finally:
        network.stop_pdos()


def test_send_receive_processdata_reports_servos_without_valid_feedback(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """A failed exchange raises and applies none of the feedback."""
    servo = _connect(network, _make_servo())
    backend = ScriptedBackend([])
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    network.start_pdos(timeout=1.0, cycle_period_s=0.01)
    try:
        process_inputs = mocker.patch.object(servo, "process_pdo_inputs")
        backend.queue(False)

        with pytest.raises(
            ILPDOExchangeError,
            match=re.escape("No valid TPDO received from: fe80::1 (backend: best_effort)."),
        ):
            network.send_receive_processdata(timeout=0.01)

        process_inputs.assert_not_called()
    finally:
        network.stop_pdos()


def test_send_receive_processdata_applies_the_feedback_of_the_servos_that_answered(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """Partial feedback is applied to the servos that answered and not to the others."""
    answering = _connect(network, _make_servo(TARGET))
    silent = _connect(network, _make_servo(SECOND_TARGET))
    backend = ScriptedBackend([])
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)
    network.start_pdos(timeout=1.0, cycle_period_s=0.01)
    try:
        answering_inputs = mocker.patch.object(answering, "process_pdo_inputs")
        silent_inputs = mocker.patch.object(silent, "process_pdo_inputs")
        feedback_size = backend.configs[answering].feedback_size
        backend.queue(
            ProcessDataExchangeResult(feedback={answering: bytes(feedback_size)}, failed=())
        )

        network.send_receive_processdata(timeout=0.01)

        answering_inputs.assert_called_once_with()
        silent_inputs.assert_not_called()
    finally:
        network.stop_pdos()


def test_stop_pdos_is_a_noop_before_start_and_idempotent_after_it(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """Stopping releases the resources once, whether or not the exchange was started."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    mocker.patch.object(
        network, "_create_process_data_backend", return_value=ScriptedBackend(events)
    )

    network.stop_pdos()
    assert events == []

    network.start_pdos(timeout=1.0, cycle_period_s=0.01)
    network.stop_pdos()
    network.stop_pdos()

    assert events.count("cyclic_disabled") == 1
    assert events.count("close") == 1


def test_stop_pdos_reports_a_cyclic_mode_failure_and_still_closes_the_backend(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """A failure disabling the cyclic mode is reported after the backend is closed."""
    events: list[str] = []
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events, disable_error=ILError("cyclic boom"))
    mocker.patch.object(
        network, "_create_process_data_backend", return_value=ScriptedBackend(events)
    )
    network.start_pdos(timeout=1.0, cycle_period_s=0.01)

    with pytest.raises(ILError, match="Could not release the SDCP PDO resources"):
        network.stop_pdos()

    assert "close" in events


@pytest.mark.parametrize(
    ("build", "match"),
    [
        pytest.param(_duplicated, "duplicated servos", id="duplicated"),
        pytest.param(_foreign, "does not belong to this network", id="foreign"),
        pytest.param(_disconnected, "is not connected", id="disconnected"),
        pytest.param(_without_maps, "has no RPDO or TPDO maps configured", id="without-maps"),
        pytest.param(_not_sdcp, "only accepts SDCP servos", id="not-sdcp"),
    ],
)
def test_start_pdos_rejects_invalid_servo_selections(
    network: EthernetNetwork,
    mocker: MockerFixture,
    build: Callable[[EthernetNetwork], list[SDCPServo]],
    match: str,
) -> None:
    """Invalid selections are rejected before any backend is created."""
    factory = mocker.patch.object(network, "_create_process_data_backend")

    with pytest.raises(ValueError, match=match):
        network.start_pdos(servos=build(network), timeout=0.1, cycle_period_s=0.01)

    factory.assert_not_called()


def test_disconnect_from_node_is_refused_while_its_pdos_are_active(
    network: EthernetNetwork, discovery: SDCPNodeDiscovery, mocker: MockerFixture
) -> None:
    """A node cannot be disconnected while its servo exchanges process data."""
    mocker.patch("ingenialink.ethernet.network.discover_ipv6_devices", return_value=[TARGET])
    mocker.patch("ingenialink.ethernet.network.identify_sdcp_node", return_value=discovery)
    mocker.patch(
        "ingenialink.ethernet.tsn.sdcp.node.SDCPServo",
        side_effect=lambda **kwargs: SDCPServo(**kwargs),
    )
    node = network.scan_sdcp_nodes()[0]
    servo = _configure_pdo_maps(network.connect_to_node(node, dictionary=TEST_DICT_SDCP_PDO))
    mocker.patch.object(network, "_create_process_data_backend", return_value=ScriptedBackend([]))
    network.start_pdos(servos=[servo], timeout=1.0, cycle_period_s=0.01)

    with pytest.raises(ILStateError, match="Stop the PDO exchange before disconnecting"):
        network.disconnect_from_node(node)

    network.stop_pdos()
    network.disconnect_from_node(node)
    assert servo not in network.servos


@pytest.mark.parametrize(
    ("exchanging", "expected_calls"),
    [pytest.param(True, 0, id="exchanging"), pytest.param(False, 1, id="idle")],
)
def test_status_listener_skips_processing_while_pdos_are_exchanging(
    network: EthernetNetwork, mocker: MockerFixture, exchanging: bool, expected_calls: int
) -> None:
    """The status listener only checks the servos when no PDO exchange is running."""
    listener = NetStatusListener(network, refresh_time=0.001)
    process = mocker.patch.object(listener, "process")
    mocker.patch.object(
        network,
        "_is_pdo_exchange_in_progress",
        side_effect=lambda: _stop_then_return(listener, exchanging),
    )

    listener.run()

    assert process.call_count == expected_calls


def test_status_listener_processes_networks_without_pdos(mocker: MockerFixture) -> None:
    """A network that is not a PDO network is checked on every iteration."""
    listener = NetStatusListener(mocker.Mock(), refresh_time=0.001)
    process = mocker.patch.object(listener, "process", side_effect=listener.stop)

    listener.run()

    process.assert_called_once_with()


def test_status_listener_stays_paused_from_the_activation_until_the_deactivation(
    network: EthernetNetwork, mocker: MockerFixture
) -> None:
    """A status check that is running when the exchange starts does not overlap with it."""
    events: list[str] = []
    listener_started = threading.Event()
    release_listener = threading.Event()
    preparing = threading.Event()

    def process(_listener: NetStatusListener) -> None:
        events.append("listener_process")
        if not listener_started.is_set():
            listener_started.set()
            release_listener.wait(TIMEOUT_S)
            events.append("listener_done")

    original_prepare = network._prepare_pdo_thread

    def prepare() -> None:
        preparing.set()
        original_prepare()

    mocker.patch.object(NetStatusListener, "process", autospec=True, side_effect=process)
    mocker.patch.object(network, "_prepare_pdo_thread", side_effect=prepare)
    servo = _connect(network, _make_servo())
    _record_lifecycle(mocker, servo, events)
    mocker.patch.object(
        servo,
        "set_pdo_watchdog_time",
        side_effect=lambda *_args, **_kwargs: events.append("watchdog"),
    )
    backend = ScriptedBackend(events, close_delay=1.0)
    mocker.patch.object(network, "_create_process_data_backend", return_value=backend)

    network.start_status_listener()
    try:
        assert listener_started.wait(TIMEOUT_S)
        network.activate_pdos(refresh_rate=0.01)
        assert preparing.wait(TIMEOUT_S)
        time.sleep(0.2)
        assert "watchdog" not in events
        assert "map_tpdos" not in events

        release_listener.set()
        _wait_until(lambda: backend.exchange_count >= 3)
        processed = events.count("listener_process")
        time.sleep(0.6)
        assert events.count("listener_process") == processed

        network.deactivate_pdos()
        _wait_until(lambda: "listener_process" in events[events.index("close") :])
    finally:
        release_listener.set()
        network.stop_status_listener()

    open_index = events.index("open")
    close_index = events.index("close")
    assert "listener_process" not in events[open_index:close_index]
    assert events.index("listener_done") < events.index("watchdog")


def test_activate_pdos_without_pdo_servos_logs_a_warning_and_stays_inactive(
    network: EthernetNetwork, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Connected servos that are not SDCP servos do not start a PDO exchange."""
    factory = mocker.patch.object(network, "_create_process_data_backend")
    _not_sdcp(network)

    with caplog.at_level(logging.WARNING):
        network.activate_pdos(refresh_rate=0.01)

    assert "There are no PDOs assigned to any connected SDCP servo." in caplog.text
    assert not network.pdo_manager.is_active
    factory.assert_not_called()


def _attach_loopback_drive(network: EthernetNetwork, drive: socket.socket) -> SDCPServo:
    """Connect a servo whose process data ports point to the loopback drive.

    Returns:
        The connected servo.
    """
    servo = _connect(network, _make_servo(LOOPBACK))
    servo.process_data_ports = SDCPProcessDataPorts(remote=drive.getsockname()[1], local=0)
    return servo


def test_pdo_exchange_over_loopback_udp_opens_and_closes_the_channels(
    network: EthernetNetwork, mocker: MockerFixture, loopback_drive: socket.socket
) -> None:
    """The best-effort backend exchanges real UDP datagrams and closes its channels."""
    servo = _attach_loopback_drive(network, loopback_drive)
    responder = DriveResponder(
        loopback_drive, bytes(servo._build_process_data_config().feedback_size)
    )
    responder.start()
    statuses: list[bool] = []
    network.subscribe_to_pdo_thread_status(statuses.append)
    factory = mocker.spy(network, "_create_process_data_backend")
    try:
        network.activate_pdos(refresh_rate=0.05)
        _wait_until(lambda: len(responder.commands) >= 5)
        channels = list(factory.spy_return._channels.values())
        network.deactivate_pdos()
    finally:
        responder.stop()

    assert statuses == [True, False]
    assert channels
    assert all(channel._socket is None for channel in channels)


def test_pdo_exchange_stops_and_reports_when_the_drive_stops_answering(
    network: EthernetNetwork, loopback_drive: socket.socket, caplog: pytest.LogCaptureFixture
) -> None:
    """Losing the drive ends the exchange and notifies the observers."""
    servo = _attach_loopback_drive(network, loopback_drive)
    responder = DriveResponder(
        loopback_drive, bytes(servo._build_process_data_config().feedback_size)
    )
    responder.start()
    statuses: list[bool] = []
    network.subscribe_to_pdo_thread_status(statuses.append)
    try:
        with caplog.at_level(logging.ERROR):
            network.activate_pdos(refresh_rate=0.05)
            _wait_until(lambda: len(responder.commands) >= 5)
            responder.stop()
            _wait_until(lambda: False in statuses)

        assert statuses[0] is True
        assert statuses[-1] is False
        assert "An exception occurred during the PDO exchange" in caplog.text
    finally:
        responder.stop()
