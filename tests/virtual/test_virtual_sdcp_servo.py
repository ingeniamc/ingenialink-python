"""Tests for the client-side virtual SDCP servo."""

from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest

from ingenialink.ethernet.tsn.sdcp.connection import SDCPConnection
from ingenialink.virtual.sdcp.servo import VIRTUAL_SDCP_INTERFACE, VirtualSDCPServo
from tests.resources.ethernet import TEST_DICT_SDCP_PDO

DICTIONARY_PATH = "test_dictionary.xdf"
TARGET = "::1"
PORT = 22_335
TIMEOUT_S = 2.0


def test_virtual_servo_creates_loopback_connection() -> None:
    """Create an SDCP connection using the loopback interface placeholder."""
    connection_mock = MagicMock(spec=SDCPConnection)

    with (
        patch(
            "ingenialink.virtual.sdcp.servo.SDCPConnection",
            return_value=connection_mock,
        ) as connection_class_mock,
        patch(
            "ingenialink.ethernet.tsn.sdcp.servo.Servo.__init__",
            return_value=None,
        ),
    ):
        servo = VirtualSDCPServo(
            target=TARGET,
            dictionary_path=DICTIONARY_PATH,
            connection_timeout=TIMEOUT_S,
            port=PORT,
        )

    assert servo._connection is connection_mock
    connection_class_mock.assert_called_once_with(
        TARGET,
        VIRTUAL_SDCP_INTERFACE,
        TIMEOUT_S,
        PORT,
    )

    servo._disconnect_event_publisher = MagicMock()
    servo.disconnect()

    connection_mock.close.assert_called_once_with()


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda servo: servo.set_pdo_map_to_slave([], []), id="set-map-to-slave"),
        pytest.param(lambda servo: servo.map_pdos(1), id="map-pdos"),
        pytest.param(lambda servo: servo.map_rpdos(), id="map-rpdos"),
        pytest.param(lambda servo: servo.reset_pdo_mapping(), id="reset-pdo-mapping"),
        pytest.param(lambda servo: servo.remove_rpdo_map(), id="remove-rpdo-map"),
        pytest.param(lambda servo: servo.remove_tpdo_map(), id="remove-tpdo-map"),
        pytest.param(
            lambda servo: servo.read_tpdo_map_from_slave("ETG_COMMS_TPDO_MAP1"),
            id="read-tpdo-map",
        ),
        pytest.param(lambda servo: servo.enable_cyclic_mode(), id="enable-cyclic-mode"),
        pytest.param(lambda servo: servo.disable_cyclic_mode(), id="disable-cyclic-mode"),
        pytest.param(lambda servo: servo.set_pdo_watchdog_time(0.1), id="set-watchdog"),
        pytest.param(lambda servo: servo.get_pdo_watchdog_time(), id="get-watchdog"),
    ],
)
def test_virtual_servo_rejects_pdo_operations(
    operation: Callable[[VirtualSDCPServo], object],
) -> None:
    """The virtual SDCP servo rejects every PDO operation without sending any request."""
    connection_mock = MagicMock(spec=SDCPConnection)

    with patch(
        "ingenialink.virtual.sdcp.servo.SDCPConnection",
        return_value=connection_mock,
    ):
        servo = VirtualSDCPServo(
            target=TARGET,
            dictionary_path=TEST_DICT_SDCP_PDO,
            connection_timeout=TIMEOUT_S,
            port=PORT,
        )

    with pytest.raises(NotImplementedError, match="virtual SDCP servo does not support PDOs"):
        operation(servo)

    connection_mock.request.assert_not_called()
