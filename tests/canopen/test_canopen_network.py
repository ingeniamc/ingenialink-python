import platform
from threading import Event, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from can.interfaces.pcan.pcan import PcanCanOperationError
from summit_testing_framework.setups import (
    MultiRackServiceConfigSpecifier,
    RackServiceConfigSpecifier,
)

from ingenialink.canopen.network import (
    CanBaudrate,
    CanDevice,
    CanopenNetwork,
    NetStatusListener,
)
from ingenialink.exceptions import ILError
from ingenialink.network import NetState
from tests.net_status_helpers import NetStatusRecorder

if TYPE_CHECKING:
    from pytest import FixtureRequest
    from summit_testing_framework.servo.connection import ConnectionWrapper
    from summit_testing_framework.setups.descriptors import DriveCanOpenSetup
    from summit_testing_framework.setups.environment_control import (
        DriveEnvironmentController as Environment,
    )

    from ingenialink.canopen.servo import CanopenServo

test_bus = "virtual"
test_baudrate = 1000000
test_channel = 0


def _raise_pcan_bus_off(*_args, **_kwargs) -> None:
    raise PcanCanOperationError("Bus error: the CAN controller is in bus-off state.")


def _configure_mocked_connection(net, connection, slaves=None):
    """Attach a mocked connection to a network instance for unit-style tests.

    Returns:
        The same network instance with connection and optional slave scan behavior patched.
    """

    def setup_connection() -> None:
        net._connection = connection

    net._setup_connection = setup_connection
    net._teardown_connection = lambda: None
    if slaves is not None:
        net.scan_slaves = lambda: slaves
    return net


@pytest.fixture
def virtual_network():
    net = CanopenNetwork(
        device=CanDevice(test_bus), channel=test_channel, baudrate=CanBaudrate(test_baudrate)
    )
    return net


def test_getters_canopen(virtual_network):
    assert virtual_network.device == test_bus
    assert virtual_network.channel == test_channel
    assert virtual_network.baudrate == test_baudrate
    assert virtual_network.network is None


@pytest.mark.canopen
def test_connect_to_slave(servo: "CanopenServo", net: "CanopenNetwork") -> None:
    assert len(net.servos) == 1
    fw_version = servo.read("DRV_ID_SOFTWARE_VERSION")
    assert fw_version is not None and fw_version != ""


@pytest.mark.canopen
def test_connect_to_slave_target_not_in_nodes(
    net: "CanopenNetwork", setup_descriptor: "DriveCanOpenSetup"
) -> None:
    with pytest.raises(ILError):
        net.connect_to_slave(target=1234, dictionary=setup_descriptor.dictionary)


def test_connect_to_slave_none_nodes(virtual_network):
    net = virtual_network
    with pytest.raises(ILError):
        net.connect_to_slave(target=1, dictionary="")


@pytest.mark.canopen
def test_scan_slaves(net: "CanopenNetwork") -> None:
    slaves = net.scan_slaves()
    assert len(slaves) > 0


@pytest.mark.parametrize("can_device", [CanDevice.PCAN, CanDevice.KVASER, CanDevice.IXXAT])
def test_scan_slaves_missing_drivers(can_device):
    net = CanopenNetwork(
        device=can_device,
        channel=0,
        baudrate=CanBaudrate.Baudrate_1M,
    )
    with pytest.raises(ILError) as exc_info:
        net.scan_slaves()
    assert (
        str(exc_info.value) == f"The {can_device.value.upper()} transceiver is not detected. "
        f"Make sure that it's connected and"
        " its drivers are installed."
    )


@pytest.mark.canopen
def test_scan_slaves_info(
    setup_specifier,
    setup_descriptor: "DriveCanOpenSetup",
    servo_with_reconnect: "ConnectionWrapper",
    request: "FixtureRequest",
) -> None:
    servo_with_reconnect.disconnect()
    net = servo_with_reconnect.get_net()

    slaves_info = net.scan_slaves_info()

    assert len(slaves_info) > 0
    assert setup_descriptor.node_id in slaves_info

    if isinstance(setup_specifier, (RackServiceConfigSpecifier, MultiRackServiceConfigSpecifier)):
        drive = request.getfixturevalue("get_drive_configuration_from_rack_service")
        assert slaves_info[setup_descriptor.node_id].product_code == drive.product_code


@pytest.mark.canopen
def test_disconnect_from_slave(
    setup_descriptor: "DriveCanOpenSetup", servo_with_reconnect: "ConnectionWrapper"
) -> None:
    servo_with_reconnect.disconnect()
    net = servo_with_reconnect.get_net()

    disconnected_servos = []

    def dummy_callback(servo):
        disconnected_servos.append(servo.target)

    servo = net.connect_to_slave(
        target=setup_descriptor.node_id,
        dictionary=setup_descriptor.dictionary,
        disconnect_callback=dummy_callback,
    )

    assert len(disconnected_servos) == 0
    assert len(net.servos) == 1
    net.disconnect_from_slave(servo)
    assert len(net.servos) == 0
    assert len(disconnected_servos) == 1
    assert disconnected_servos[0] == setup_descriptor.node_id


def test_setup_and_teardown_connection(virtual_network) -> None:
    if platform.system() != "Windows":
        pytest.skip("Only for window machines")
    assert virtual_network._connection is None
    virtual_network._setup_connection()
    assert virtual_network._connection is not None
    virtual_network._teardown_connection()
    assert virtual_network._connection is None


@pytest.mark.skip
def test_load_firmware(
    servo: "CanopenServo", net: "CanopenNetwork", setup_descriptor: "DriveCanOpenSetup"
) -> None:
    assert len(net.servos) == 1
    fw_version = servo.read("DRV_ID_SOFTWARE_VERSION")

    net.load_firmware(setup_descriptor.node_id, setup_descriptor.fw_data.fw_file)
    new_fw_version = servo.read("DRV_ID_SOFTWARE_VERSION")

    assert new_fw_version != fw_version
    net.disconnect_from_slave(servo)


@pytest.mark.canopen
def test_recover_from_disconnection(net: "CanopenNetwork", servo: "CanopenServo", caplog) -> None:
    """Test that recover_from_disconnection properly resets the CANopen network.

    This test uses a real CANopen drive and verifies that the recover_from_disconnection
    method successfully calls _reset_connection() to re-establish communication.
    """
    assert servo is not None
    assert len(net.servos) == 1
    assert net._connection is not None

    # Read the firmware version to ensure communication is working
    fw_version = servo.read("DRV_ID_SOFTWARE_VERSION")
    assert fw_version is not None and fw_version != ""

    # Call recover_from_disconnection and verify it succeeds
    with caplog.at_level("INFO"):
        result = net.recover_from_disconnection()
        assert result is True, "recover_from_disconnection should successfully reset connection"
        assert "CANopen communication recovered." in caplog.text, (
            "Should log recovery success message"
        )

    # Verify connection is still established after recovery
    assert net._connection is not None
    assert len(net.servos) == 1

    # Verify we can still communicate with the servo after recovery
    new_fw_version = servo.read("DRV_ID_SOFTWARE_VERSION")
    assert new_fw_version == fw_version, "Firmware version should remain the same after recovery"


def test_reset_connection_recreates_transport_and_preserves_node_dictionary(
    virtual_network,
) -> None:
    """Test that resetting the connection recreates the transport and
    preserves the node dictionary."""
    call_order = []
    old_node = SimpleNamespace(
        object_dictionary=object(),
        nmt=SimpleNamespace(
            stop_node_guarding=Mock(side_effect=lambda: call_order.append("stop_guarding"))
        ),
    )
    old_bus = SimpleNamespace(
        flush_tx_buffer=Mock(side_effect=lambda: call_order.append("flush_tx_buffer"))
    )
    new_node = SimpleNamespace(nmt=SimpleNamespace(start_node_guarding=Mock()))
    old_connection = SimpleNamespace(
        nodes={20: old_node},
        bus=old_bus,
        disconnect=Mock(side_effect=lambda: call_order.append("disconnect")),
    )
    new_connection = SimpleNamespace(add_node=Mock(return_value=new_node))
    servo = SimpleNamespace(target=20, node=old_node)
    virtual_network.servos.append(servo)
    virtual_network._connection = old_connection
    virtual_network._setup_connection = lambda: setattr(
        virtual_network, "_connection", new_connection
    )

    virtual_network._reset_connection()

    assert call_order == ["stop_guarding", "flush_tx_buffer", "disconnect"]
    old_node.nmt.stop_node_guarding.assert_called_once_with()
    old_bus.flush_tx_buffer.assert_called_once_with()
    old_connection.disconnect.assert_called_once_with()
    new_connection.add_node.assert_called_once_with(
        20, object_dictionary=old_node.object_dictionary
    )
    new_node.nmt.start_node_guarding.assert_called_once_with(virtual_network.NODE_GUARDING_PERIOD_S)
    assert servo.node is new_node


def test_reset_connection_continues_when_bus_flush_is_unsupported(virtual_network) -> None:
    """Test that resetting the connection continues even if the bus flush is unsupported."""
    old_node = SimpleNamespace(
        object_dictionary=object(),
        nmt=SimpleNamespace(stop_node_guarding=Mock()),
    )
    old_connection = SimpleNamespace(
        nodes={20: old_node},
        bus=SimpleNamespace(flush_tx_buffer=Mock(side_effect=NotImplementedError)),
        disconnect=Mock(),
    )
    new_connection = SimpleNamespace(
        add_node=Mock(return_value=SimpleNamespace(nmt=SimpleNamespace(start_node_guarding=Mock())))
    )
    virtual_network.servos.append(SimpleNamespace(target=20, node=old_node))
    virtual_network._connection = old_connection
    virtual_network._setup_connection = lambda: setattr(
        virtual_network, "_connection", new_connection
    )

    virtual_network._reset_connection()

    old_connection.disconnect.assert_called_once_with()


def test_recover_from_disconnection_does_not_reenter(virtual_network) -> None:
    """Test that recover_from_disconnection does not reenter if the
    recovery lock is already held."""
    recovery_lock = virtual_network._CanopenNetwork__recovery_lock
    assert recovery_lock.acquire(blocking=False)
    try:
        assert virtual_network.recover_from_disconnection() is False
    finally:
        recovery_lock.release()


def test_recover_from_disconnection_does_not_restart_listener_when_reset_fails(
    virtual_network,
) -> None:
    """Do not restart the listener when connection reset fails."""
    virtual_network._connection = SimpleNamespace()
    virtual_network.is_listener_started = lambda: True
    virtual_network.stop_status_listener = Mock()
    virtual_network._reset_connection = Mock(side_effect=RuntimeError("reset failed"))
    virtual_network.start_status_listener = Mock()

    assert virtual_network.recover_from_disconnection() is False

    virtual_network.stop_status_listener.assert_not_called()
    virtual_network.start_status_listener.assert_not_called()


def test_recover_from_disconnection_does_not_restart_listener_when_servo_stays_down(
    virtual_network, monkeypatch
) -> None:
    """Do not restart the listener when a recovered servo remains disconnected."""
    virtual_network._connection = SimpleNamespace()
    virtual_network.servos.append(SimpleNamespace(is_alive=lambda: False))
    virtual_network.MAX_NUMBER_SERVO_ALIVE_ATTEMPTS = 1
    virtual_network.is_listener_started = lambda: True
    virtual_network.stop_status_listener = Mock()
    virtual_network._reset_connection = Mock()
    virtual_network.start_status_listener = Mock()
    monkeypatch.setattr("ingenialink.canopen.network.sleep", lambda _seconds: None)

    assert virtual_network.recover_from_disconnection() is False

    virtual_network.stop_status_listener.assert_not_called()
    virtual_network.start_status_listener.assert_not_called()


def test_net_status_listener_releases_connection_lock_before_recovery(
    virtual_network, monkeypatch
) -> None:
    """Recovery must run after status polling releases the connection lock."""
    node = SimpleNamespace(nmt=SimpleNamespace(timestamp=1.0))
    virtual_network._connection = SimpleNamespace(nodes={20: node})
    virtual_network.servos.append(SimpleNamespace(target=20, _net_state=NetState.DISCONNECTED))
    listener = NetStatusListener(virtual_network)
    monkeypatch.setattr("ingenialink.canopen.network.sleep", lambda _seconds: None)

    timestamps = listener.process({})
    lock_acquired = Event()

    def recover() -> bool:
        def acquire_connection_lock() -> None:
            with virtual_network._connection_lock:
                lock_acquired.set()

        worker = Thread(target=acquire_connection_lock)
        worker.start()
        try:
            assert lock_acquired.wait(timeout=1.0)
        finally:
            worker.join(timeout=1.0)
        return False

    virtual_network.recover_from_disconnection = recover

    assert listener.process(timestamps) == {}


def test_net_status_listener_discards_timestamps_after_connection_replacement(
    virtual_network, monkeypatch
) -> None:
    """A new transport must start heartbeat tracking with a fresh timestamp map."""
    old_node = SimpleNamespace(nmt=SimpleNamespace(timestamp=1.0))
    new_node = SimpleNamespace(nmt=SimpleNamespace(timestamp=1.0))
    virtual_network._connection = SimpleNamespace(nodes={20: old_node})
    virtual_network.servos.append(SimpleNamespace(target=20, _net_state=NetState.CONNECTED))
    virtual_network._notify_status = Mock()
    listener = NetStatusListener(virtual_network)
    monkeypatch.setattr("ingenialink.canopen.network.sleep", lambda _seconds: None)

    timestamps = listener.process({})
    with virtual_network._connection_lock:
        virtual_network._connection = SimpleNamespace(nodes={20: new_node})

    assert listener.process(timestamps) == {20: 1.0}
    virtual_network._notify_status.assert_not_called()


def test_scan_slaves_info_handles_bus_off_with_empty_slave_info(virtual_network) -> None:
    """scan_slaves_info should not raise on PCAN bus-off and should reset the bus."""
    # Arrange: one discovered slave whose SDO upload always fails with bus-off.
    reset_bus = Mock()

    bus = SimpleNamespace(reset=reset_bus)
    sdo = SimpleNamespace(upload=_raise_pcan_bus_off)
    node = SimpleNamespace(sdo=sdo)
    connection = SimpleNamespace(bus=bus, add_node=lambda _node_id: node)
    net = _configure_mocked_connection(virtual_network, connection, slaves=[1])

    # Act
    slaves_info = net.scan_slaves_info()

    # Assert: the failure is handled, slave entry is present, and bus reset is attempted.
    assert 1 in slaves_info
    assert slaves_info[1].product_code is None
    assert slaves_info[1].revision_number is None
    reset_bus.assert_called_once_with()


def test_scan_slaves_handles_pcan_bus_off(virtual_network) -> None:
    """scan_slaves should recover from scanner bus-off by resetting the bus."""
    # Arrange: scanner.search raises bus-off on an otherwise valid connection.
    net = virtual_network
    reset_bus = Mock()

    net.get_available_devices = lambda: [(net.device, net.channel)]  # type: ignore[method-assign]
    net._connection = SimpleNamespace(
        scanner=SimpleNamespace(reset=lambda: None, search=_raise_pcan_bus_off, nodes=[]),
        bus=SimpleNamespace(reset=reset_bus),
    )

    # Act
    nodes = net.scan_slaves()

    # Assert: scan returns empty result and bus reset is called once.
    assert nodes == []
    reset_bus.assert_called_once_with()


def test_connect_to_slave_handles_pcan_bus_off_as_ilerror(virtual_network) -> None:
    """connect_to_slave should translate low-level PCAN errors into ILError."""
    # Arrange: adding the node fails with a PCAN bus-off runtime error.
    connection = SimpleNamespace(add_node=_raise_pcan_bus_off)
    net = _configure_mocked_connection(virtual_network, connection, slaves=[1])

    # Act / Assert: API exposes a controlled library error.
    with pytest.raises(ILError) as exc_info:
        net.connect_to_slave(target=1, dictionary="dummy.xdf")

    assert str(exc_info.value) == (
        "Failed connecting to node 1. Please check the connection settings and verify the "
        "transceiver is properly connected."
    )


def test_teardown_connection_handles_pcan_bus_off(virtual_network) -> None:
    """_teardown_connection should swallow PCAN bus-off and always clear the connection."""
    # Arrange: disconnect itself fails with bus-off.
    net = virtual_network
    net._connection = SimpleNamespace(disconnect=_raise_pcan_bus_off)

    # Act
    net._teardown_connection()

    # Assert: teardown remains safe and always clears the connection object.
    assert net._connection is None


@pytest.mark.canopen
@pytest.mark.skip("INGK-1285 PCAN controller gets stuck in bus-off state on power cycle")
def test_net_status_listener_detects_power_cycle(
    net: "CanopenNetwork", servo: "CanopenServo", environment: "Environment"
) -> None:
    """Test that NetStatusListener detects disconnection and reconnection on a real power cycle.

    Detection is heartbeat-based (NMT timestamp, see the CANopen ``NetStatusListener``), which
    polls each node with a 1.5 s cadence, so expect longer latencies than EtherCAT/Ethernet.
    The detection latencies are logged at INFO to profile the library's real reconnection timing.
    """
    node_id = servo.target
    with NetStatusRecorder(net, servo, "canopen") as recorder:
        environment.power_cycle(reconnect_drives=False)

        assert recorder.wait_removed(timeout=30.0), (
            "NetStatusListener did not detect the drive disconnection within 30 s"
        )
        assert net.get_servo_state(node_id) == NetState.DISCONNECTED

        assert recorder.wait_added(timeout=60.0), (
            "NetStatusListener did not detect the drive reconnection within 60 s"
        )
        assert net.get_servo_state(node_id) == NetState.CONNECTED
