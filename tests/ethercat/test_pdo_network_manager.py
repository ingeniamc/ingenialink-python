import contextlib
import random
import time
from functools import partial
from typing import TYPE_CHECKING

with contextlib.suppress(ImportError):
    import pysoem
import pytest
from summit_testing_framework.setups.descriptors import EthercatMultiSlaveSetup

from ingenialink.ethercat.network import EthercatNetwork
from ingenialink.ethercat.slave_group import EthercatSlaveGroup
from ingenialink.exceptions import ILError, ILWrongWorkingCountError
from ingenialink.pdo import PDOMap, RPDOMap, RPDOMapItem, TPDOMap, TPDOMapItem
from ingenialink.pdo_network_manager import PDONetworkManager
from ingenialink.utils.timeout import Timeout
from tests.ethercat.mock import pysoem_mock_network

if TYPE_CHECKING:
    from ingenialink.ethercat.servo import EthercatServo


def test_start_network_pdos_forwards_slave_group(mocker) -> None:
    """Forward the selected group to initial network setup and the worker thread."""
    network = mocker.Mock()
    manager = PDONetworkManager(network)
    group = EthercatSlaveGroup([])

    manager._start_network_pdos(group)

    network.start_pdos.assert_called_once_with(group=group)
    assert not manager.is_starting_pdos

    process_thread = mocker.patch.object(manager, "ProcessDataThread")
    manager.start_pdos(group=group)

    assert process_thread.call_args.kwargs["group"] is group
    process_thread.return_value.start.assert_called_once_with()


def test_pdo_thread_sets_watchdog_only_for_group_members(mocker) -> None:
    """Configure PDO watchdogs only on servos selected for the exchange."""
    selected_servo = mocker.Mock()
    unselected_servo = mocker.Mock()
    network = mocker.Mock(servos=[selected_servo, unselected_servo])
    group = EthercatSlaveGroup([selected_servo])
    thread = PDONetworkManager.ProcessDataThread(
        net=network,
        refresh_rate=None,
        watchdog_timeout=None,
        notify_send_process_data=mocker.Mock(),
        notify_receive_process_data=mocker.Mock(),
        notify_exceptions=mocker.Mock(),
        group=group,
    )

    thread._ProcessDataThread__set_watchdog_timeout()

    selected_servo.set_pdo_watchdog_time.assert_called_once()
    unselected_servo.set_pdo_watchdog_time.assert_not_called()


@pytest.mark.ethercat
def test_pdos_min_refresh_rate(net: "EthercatNetwork"):
    refresh_rate = 0.0001
    with pytest.raises(ValueError):
        net.activate_pdos(refresh_rate=refresh_rate)


@pytest.mark.ethercat
@pytest.mark.usefixtures("servo")
def test_pdos_watchdog_exception_auto(net: "EthercatNetwork"):
    exceptions = []

    def exception_callback(exc):
        exceptions.append(exc)

    refresh_rate = 3.5
    net.pdo_manager.subscribe_to_exceptions(exception_callback)
    net.activate_pdos(refresh_rate=refresh_rate)
    time.sleep(1)
    net.pdo_manager.unsubscribe_to_exceptions(exception_callback)
    assert len(exceptions) > 0
    exception = exceptions[0]
    assert str(exception) == "The sampling time is too high. The max sampling time is 3.27675 s."


@pytest.mark.ethercat
@pytest.mark.usefixtures("servo")
def test_pdos_watchdog_exception_manual(net: "EthercatNetwork"):
    exceptions = []

    def exception_callback(exc):
        exceptions.append(exc)

    watchdog_timeout = 7
    net.pdo_manager.subscribe_to_exceptions(exception_callback)
    net.activate_pdos(watchdog_timeout=watchdog_timeout)
    time.sleep(1)
    net.pdo_manager.unsubscribe_to_exceptions(exception_callback)
    assert len(exceptions) > 0
    exception = exceptions[0]
    assert (
        str(exception) == "The watchdog timeout is too high. The max watchdog timeout is 6.5535 s."
    )


@pytest.mark.multislave
def test_start_pdos(
    net: "EthercatNetwork",
    servo: list["EthercatServo"],
    alias: list[str],
    setup_descriptor,
):
    if not isinstance(setup_descriptor, EthercatMultiSlaveSetup):
        raise ValueError("Invalid setup config for test")

    pdo_map_items = {}
    initial_operation_modes = {}
    rpdo_values = {}
    tpdo_values = {}
    rpdo_maps: dict[str, PDOMap] = {}
    tpdo_maps: dict[str, PDOMap] = {}
    for s, a in zip(servo, alias):
        rpdo_maps[a] = RPDOMap()
        tpdo_maps[a] = TPDOMap()
        initial_operation_mode = s.read("DRV_OP_CMD")
        operation_mode = PDOMap.create_item_from_register_uid(
            "DRV_OP_CMD", dictionary=s.dictionary, value=initial_operation_mode, axis=1
        )
        actual_position = PDOMap.create_item_from_register_uid(
            "CL_POS_FBK_VALUE", dictionary=s.dictionary, axis=1
        )
        rpdo_maps[a].add_item(operation_mode)
        tpdo_maps[a].add_item(actual_position)
        s.set_pdo_map_to_slave([rpdo_maps[a]], [tpdo_maps[a]])
        pdo_map_items[a] = (operation_mode, actual_position)
        # Choose a random operation mode: [voltage, current, velocity, position]
        random_op_mode = random.choice([
            op_mode for op_mode in [0x00, 0x02, 0x03, 0x04] if op_mode != initial_operation_mode
        ])
        initial_operation_modes[a] = initial_operation_mode
        rpdo_values[a] = random_op_mode

    def send_callback(alias_arg: str) -> None:
        rpdo_map_item, _ = pdo_map_items[alias_arg]
        rpdo_map_item.value = rpdo_values[alias_arg]

    def receive_callback(alias_arg: str) -> None:
        _, tpdo_map_item = pdo_map_items[alias_arg]
        tpdo_values[alias_arg] = tpdo_map_item.value

    for a in alias:
        rpdo_maps[a].subscribe_to_process_data_event(partial(send_callback, a))
        tpdo_maps[a].subscribe_to_process_data_event(partial(receive_callback, a))

    cycles: list[None] = []
    net.pdo_manager.subscribe_to_receive_process_data(partial(cycles.append, None))

    assert not net.pdo_manager.is_active
    refresh_rate = 0.5
    net.activate_pdos(refresh_rate=refresh_rate)
    assert net.pdo_manager.is_active
    # The first notification is sent on startup, before any process data is received.
    with Timeout(5) as timeout:
        while len(cycles) < 2 and not timeout.has_expired:
            time.sleep(0.01)
    assert len(cycles) >= 2
    net.deactivate_pdos()
    assert not net.pdo_manager.is_active
    for s, a in zip(servo, alias):
        # Check that RPDO are being sent
        assert rpdo_values[a] == s.read("DRV_OP_CMD")
        # Check that TPDO are being received
        assert pytest.approx(tpdo_values[a], abs=2) == s.read("CL_POS_FBK_VALUE")
        # Restore the initial operation mode
        s.write("DRV_OP_CMD", initial_operation_modes[a])
        s.reset_pdo_mapping()


@pytest.mark.ethercat
def test_stop_pdos_exception(net: "EthercatNetwork") -> None:
    with pytest.raises(ILError):
        net.deactivate_pdos()


@pytest.mark.ethercat
def test_subscribe_exceptions(net: "EthercatNetwork", mocker) -> None:
    """Test that if an exception is raised in the PDO thread, the exception subscribers
    are notified and `EthercatNetwork.stop_pdos()` is called."""
    error_msg = "Test error"
    received_exceptions: list[ILError] = []

    def start_pdos(*_, **_kwargs):
        raise ILWrongWorkingCountError(error_msg)

    stop_pdos_mock = mocker.patch("ingenialink.ethercat.network.EthercatNetwork.stop_pdos")
    mocker.patch(
        "ingenialink.ethercat.network.EthercatNetwork.start_pdos",
        new=start_pdos,
    )

    net.pdo_manager.subscribe_to_exceptions(received_exceptions.append)
    net.activate_pdos()

    with Timeout(1) as t:
        while (len(received_exceptions) == 0 or net.pdo_manager.is_active) and not t.has_expired:
            pass

    assert not net.pdo_manager.is_active
    assert len(received_exceptions) == 1
    assert str(received_exceptions[0]) == f"PDO exchange error (wrong working count): {error_msg} "
    stop_pdos_mock.assert_called_once()


@pytest.mark.ethercat
def test_subscribe_to_pdo_thread_status(net: "EthercatNetwork", mocker) -> None:
    status = None

    def status_callback(new_status):
        nonlocal status
        status = new_status

    mocker.patch.object(PDONetworkManager, "start_pdos")
    mocker.patch.object(PDONetworkManager, "stop_pdos")

    net.subscribe_to_pdo_thread_status(status_callback)

    assert status is None
    net.activate_pdos()
    assert status is True
    net.deactivate_pdos()
    assert status is False


@pytest.mark.ethercat
def test_subscribe_callbacks(net: "EthercatNetwork", servo: "EthercatServo", mocker) -> None:

    # Network callbacks - notifications for all PDO maps
    send_callback = mocker.Mock()
    receive_callback = mocker.Mock()
    # PDO map callbacks
    rpdo_callback = mocker.Mock()
    tpdo_callback = mocker.Mock()

    rpdo_map = RPDOMap()
    tpdo_map = TPDOMap()
    initial_operation_mode = servo.read("DRV_OP_CMD")
    operation_mode = PDOMap.create_item_from_register_uid(
        uid="DRV_OP_CMD", dictionary=servo.dictionary, value=initial_operation_mode
    )
    actual_position = PDOMap.create_item_from_register_uid(
        uid="CL_POS_FBK_VALUE", dictionary=servo.dictionary
    )
    rpdo_map.add_item(operation_mode)
    tpdo_map.add_item(actual_position)
    servo.set_pdo_map_to_slave(rpdo_maps=[rpdo_map], tpdo_maps=[tpdo_map])

    # Subscribe to PDO map process data events
    rpdo_map.subscribe_to_process_data_event(rpdo_callback)
    tpdo_map.subscribe_to_process_data_event(tpdo_callback)

    # Subscribe to all PDO map process data events - network subscription
    net.pdo_manager.subscribe_to_receive_process_data(receive_callback)
    net.pdo_manager.subscribe_to_send_process_data(send_callback)

    assert rpdo_callback.call_count == 0
    assert tpdo_callback.call_count == 0
    assert receive_callback.call_count == 0
    assert send_callback.call_count == 0

    assert not net.pdo_manager.is_active
    refresh_rate = 0.5
    net.activate_pdos(refresh_rate=refresh_rate)
    assert net.pdo_manager.is_active
    time.sleep(5 * refresh_rate)
    assert rpdo_callback.call_count > 0
    assert tpdo_callback.call_count > 0
    assert receive_callback.call_count > 0
    assert send_callback.call_count > 0

    # If unsubscribe from network, PDO map notifications are still sent
    net.pdo_manager.unsubscribe_to_send_process_data(send_callback)
    net.pdo_manager.unsubscribe_to_receive_process_data(receive_callback)
    n_send_callbacks = send_callback.call_count
    n_receive_callbacks = receive_callback.call_count
    n_rpdo_callbacks = rpdo_callback.call_count
    n_tpdo_callbacks = tpdo_callback.call_count
    # Sleep to allow more notifications to be sent
    time.sleep(5 * refresh_rate)
    # PDO map notifications have been sent
    assert rpdo_callback.call_count > n_rpdo_callbacks
    assert tpdo_callback.call_count > n_tpdo_callbacks
    # No new notifications have been received for send and receive callbacks
    assert receive_callback.call_count < rpdo_callback.call_count
    assert send_callback.call_count < tpdo_callback.call_count
    assert receive_callback.call_count == n_receive_callbacks
    assert send_callback.call_count == n_send_callbacks
    net.deactivate_pdos()


@pytest.mark.ethercat
def test_pdo_mapping_can_change_after_stop(net: "EthercatNetwork", servo: "EthercatServo") -> None:
    """Reach OP with mapping X, remap in PREOP, then reach OP with mapping Y."""
    if servo.dictionary.is_safe:
        pytest.skip("This test requires a drive with standard PDO mappings.")

    initial_operation_mode = servo.read("DRV_OP_CMD")
    initial_position = servo.read("CL_POS_FBK_VALUE")

    rpdo_map_x = RPDOMap()
    rpdo_map_x.add_item(
        PDOMap.create_item_from_register_uid(
            "DRV_OP_CMD", dictionary=servo.dictionary, value=initial_operation_mode
        )
    )
    tpdo_map_x = TPDOMap()
    tpdo_map_x.add_item(
        PDOMap.create_item_from_register_uid("CL_POS_FBK_VALUE", dictionary=servo.dictionary)
    )

    try:

        def wait_for_op_state() -> None:
            deadline = time.monotonic() + 3.0
            while servo.slave.state != pysoem.OP_STATE and time.monotonic() < deadline:
                time.sleep(0.01)
            assert servo.slave.state == pysoem.OP_STATE

        servo.set_pdo_map_to_slave([rpdo_map_x], [tpdo_map_x])
        net.activate_pdos()
        wait_for_op_state()
        mapping_x = (len(servo.slave.input), len(servo.slave.output))

        net.deactivate_pdos()
        assert servo.slave.state == pysoem.PREOP_STATE
        servo.reset_pdo_mapping()

        rpdo_map_y = RPDOMap()
        rpdo_map_y.add_item(
            PDOMap.create_item_from_register_uid(
                "DRV_OP_CMD", dictionary=servo.dictionary, value=initial_operation_mode
            )
        )
        rpdo_map_y.add_item(
            PDOMap.create_item_from_register_uid(
                "CL_POS_SET_POINT_VALUE", dictionary=servo.dictionary, value=initial_position
            )
        )
        tpdo_map_y = TPDOMap()
        tpdo_map_y.add_item(
            PDOMap.create_item_from_register_uid("CL_POS_FBK_VALUE", dictionary=servo.dictionary)
        )
        tpdo_map_y.add_item(
            PDOMap.create_item_from_register_uid("DRV_OP_VALUE", dictionary=servo.dictionary)
        )

        servo.set_pdo_map_to_slave([rpdo_map_y], [tpdo_map_y])
        net.activate_pdos()
        wait_for_op_state()
        mapping_y = (len(servo.slave.input), len(servo.slave.output))
        assert mapping_y != mapping_x
    finally:
        if net.pdo_manager.is_active:
            net.deactivate_pdos()
        if servo.slave_exists and servo.slave.state != pysoem.PREOP_STATE:
            net._change_nodes_state(servo, pysoem.PREOP_STATE)
        if servo.slave_exists and servo.slave.state == pysoem.PREOP_STATE:
            servo.reset_pdo_mapping()


@pytest.mark.ethercat
def test_check_safe_pdo_configuration_not_safe_drive(
    net: "EthercatNetwork", servo: "EthercatServo"
) -> None:
    """If drive is not safe, it is considered that the configuration is valid."""
    assert servo.dictionary.is_safe is False
    valid_safe_pdo_config: bool = net.pdo_manager.check_safe_pdo_configuration()
    assert valid_safe_pdo_config is True


@pytest.mark.fsoe
def test_check_safe_pdo_configuration_safe_drive(
    net: "EthercatNetwork", servo: "EthercatServo"
) -> None:
    # Nothing mapped yet
    assert servo.dictionary.is_safe is True
    valid_safe_pdo_config = net.pdo_manager.check_safe_pdo_configuration()
    assert valid_safe_pdo_config is False

    # Add a padding item to both RPDO and TPDO maps
    padding_rpdo_item = RPDOMapItem(size_bits=8)
    padding_rpdo_item.raw_data_bytes = int.to_bytes(0, 1, "little")
    padding_tpdo_item = TPDOMapItem(size_bits=8)
    padding_tpdo_item.raw_data_bytes = int.to_bytes(0, 1, "little")
    rpdo_map = RPDOMap.from_pdo_items(padding_rpdo_item)
    tpdo_map = TPDOMap.from_pdo_items(padding_tpdo_item)

    # Set safety indexes to PDO maps
    rpdo_map.map_register_index = 0x1700
    tpdo_map.map_register_index = 0x1B00

    # Map safe PDOs
    servo.set_pdo_map_to_slave(rpdo_maps=[rpdo_map], tpdo_maps=[tpdo_map])
    valid_safe_pdo_config = net.pdo_manager.check_safe_pdo_configuration()
    assert valid_safe_pdo_config is True


@pytest.mark.fsoe
def test_start_pdos_in_safe_drive_without_safe_pdos_mapped_triggers_error(
    net: "EthercatNetwork", servo: "EthercatServo"
) -> None:
    """If drive is safe, but safe PDOs are not mapped, an error is raised when starting PDOs."""
    assert servo.dictionary.is_safe is True
    valid_safe_pdo_config = net.pdo_manager.check_safe_pdo_configuration()
    assert valid_safe_pdo_config is False

    exceptions = []

    def exception_callback(exc):
        exceptions.append(exc)

    net.pdo_manager.subscribe_to_exceptions(exception_callback)

    assert len(exceptions) == 0
    refresh_rate: float = 0.5
    net.activate_pdos(refresh_rate=refresh_rate)
    time.sleep(2 * refresh_rate)
    assert len(exceptions) == 1

    assert (
        "The PDO exchange has been stopped due to a wrong PDO configuration in a safe drive. "
        "Please, check that the safe PDOs are correctly mapped."
    ) in str(exceptions[0])


@pytest.mark.pcap
@pytest.mark.usefixtures(pysoem_mock_network.__name__)
def test_invalid_safe_pdo_configuration_notifies_worker_subscribers(mocker) -> None:
    """Notify PDO subscribers when safe-PDO validation prevents exchange startup."""
    net = EthercatNetwork("dummy_ifname")
    net._EthercatNetwork__is_master_running = True
    mocker.patch.object(net.pdo_manager, "check_safe_pdo_configuration", return_value=False)
    exceptions: list[ILError] = []
    net.pdo_manager.subscribe_to_exceptions(exceptions.append)

    net.activate_pdos(refresh_rate=0.01)

    with Timeout(1) as timeout:
        while not exceptions and not timeout.has_expired:
            time.sleep(0.01)

    assert len(exceptions) == 1
    assert "Safe PDO configuration is incomplete." in str(exceptions[0])
    assert (
        "The PDO exchange has been stopped due to a wrong PDO configuration in a safe drive. "
        "Please, check that the safe PDOs are correctly mapped."
    ) in str(exceptions[0])
    assert not net.pdo_manager.is_active
    net.close_ecat_master()


@pytest.mark.pcap
def test_notify_exceptions_calls_all_subscribers_even_if_one_raises() -> None:
    """All exception subscribers are notified even if an earlier one raises."""
    net = EthercatNetwork("fake_interface")
    second_called: list[ILError] = []

    def raising_callback(_exc: ILError) -> None:
        raise RuntimeError

    net.pdo_manager.subscribe_to_exceptions(raising_callback)
    net.pdo_manager.subscribe_to_exceptions(second_called.append)

    error = ILError("test")
    net.pdo_manager._notify_exceptions(error)

    assert second_called == [error]
    net.close_ecat_master()
