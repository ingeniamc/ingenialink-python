"""Tests for the PDO mapping of SDCP servos."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Union, cast
from unittest.mock import call, patch

import pytest

from ingenialink.ethernet.tsn.process_data import ProcessDataChannelConfig
from ingenialink.ethernet.tsn.sdcp import servo as sdcp_servo_module
from ingenialink.ethernet.tsn.sdcp.messages import (
    SDCPReadRequest,
    SDCPReadResponse,
    SDCPWriteRequest,
    SDCPWriteResponse,
)
from ingenialink.ethernet.tsn.sdcp.servo import SDCPProcessDataPorts, SDCPServo
from ingenialink.exceptions import (
    ILError,
    ILPDOExchangeError,
    ILRegisterNotFoundError,
    ILStateError,
)
from ingenialink.pdo import RPDOMap, RPDOMapItem, TPDOMap
from tests.resources.ethernet import TEST_DICT_SDCP_PDO, TEST_DICT_SDCP_v3

if TYPE_CHECKING:
    from ingenialink.canopen.register import CanopenRegister

TARGET = "fe80::1"
INTERFACE = "test-interface"

RPDO_MAP_1 = 0x1600
RPDO_MAP_2 = 0x1601
TPDO_MAP_1 = 0x1A00
RPDO_ASSIGN = 0x1C12
TPDO_ASSIGN = 0x1C13


class RecordingSDCPConnection:
    """SDCP connection double that stores the register values and records every access."""

    def __init__(self) -> None:
        """Start with no register values and no accesses."""
        self.values: dict[tuple[int, int], bytes] = {}
        self.accesses: list[tuple[int, int, Union[bytes, None]]] = []

    def request(
        self, request: Union[SDCPReadRequest, SDCPWriteRequest]
    ) -> Union[SDCPReadResponse, SDCPWriteResponse]:
        """Answer an SDCP request and record it.

        Args:
            request: Read or write request.

        Returns:
            The response to the request.
        """
        key = (request.index, request.subindex)
        if isinstance(request, SDCPWriteRequest):
            self.accesses.append((request.index, request.subindex, request.value))
            self.values[key] = request.value
            return SDCPWriteResponse(request.transaction_id)
        self.accesses.append((request.index, request.subindex, None))
        return SDCPReadResponse(request.transaction_id, self.values.get(key, b"\x00\x00\x00\x00"))

    def close(self) -> None:
        """Close the connection, which has nothing to release."""


class ProvisionalSDCPServo(SDCPServo):
    """SDCP servo with provisional cyclic mode, PDO watchdog and process data port."""

    _CYCLIC_MODE_UID = "TEST_CYCLIC_MODE"
    _PDO_WATCHDOG_UID = "TEST_PDO_WATCHDOG"
    _PROCESS_DATA_REMOTE_PORT = 5000


class SubByteItemsSDCPServo(SDCPServo):
    """SDCP servo that accepts PDO items shorter than a byte."""

    _SUB_BYTE_PDO_ITEMS_SUPPORTED = True


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> RecordingSDCPConnection:
    """Replace the SDCP connection with a recording double.

    Returns:
        The recording connection used by the servos of the test.
    """
    recording_connection = RecordingSDCPConnection()
    monkeypatch.setattr(sdcp_servo_module, "SDCPConnection", lambda *_args: recording_connection)
    return recording_connection


def _create_servo(
    servo_cls: type[SDCPServo], dictionary_path: str = TEST_DICT_SDCP_PDO
) -> SDCPServo:
    """Create a servo with the given dictionary.

    Returns:
        The servo instance.
    """
    return servo_cls(target=TARGET, interface=INTERFACE, dictionary_path=dictionary_path)


def _rpdo_map(servo: SDCPServo, *uids: str) -> RPDOMap:
    """Create an RPDO map with one item per UID.

    Returns:
        The RPDO map.
    """
    pdo_map = RPDOMap()
    for uid in uids:
        pdo_map.add_item(RPDOMap.create_item_from_register_uid(uid, servo.dictionary, 1, 0))
    return pdo_map


def _tpdo_map(servo: SDCPServo, *uids: str) -> TPDOMap:
    """Create a TPDO map with one item per UID.

    Returns:
        The TPDO map.
    """
    pdo_map = TPDOMap()
    for uid in uids:
        pdo_map.add_item(TPDOMap.create_item_from_register_uid(uid, servo.dictionary, 1))
    return pdo_map


def _entry(index: int, subindex: int, length_bits: int) -> bytes:
    """Encode a PDO map entry as CiA 301 does, in big endian.

    Returns:
        The 4 bytes of the entry.
    """
    return ((index << 16) | (subindex << 8) | length_bits).to_bytes(4, "big")


RPDO_ENTRY_DRV_STATE_CONTROL = _entry(0x2010, 0, 16)
RPDO_ENTRY_CL_POS_SET_POINT = _entry(0x2020, 0, 32)
TPDO_ENTRY_DRV_STATE_STATUS = _entry(0x2011, 0, 16)
TPDO_ENTRY_CL_POS_FBK = _entry(0x2030, 0, 32)


def test_pdo_item_values_are_little_endian(connection: RecordingSDCPConnection) -> None:
    """PDO item values are stored in little endian, unlike SDCP register values."""
    servo = _create_servo(SDCPServo)
    pdo_map = RPDOMap()
    pdo_map.add_item(
        RPDOMap.create_item_from_register_uid(
            "CL_POS_SET_POINT_VALUE", servo.dictionary, 1, 0x01020304
        )
    )
    assert pdo_map.get_item_bytes() == b"\x04\x03\x02\x01"

    pdo_map.set_item_bytes(b"\x08\x07\x06\x05")
    assert pdo_map.items[0].value == 0x05060708
    assert connection.accesses == []


def test_set_pdo_map_to_slave_resolves_default_maps(connection: RecordingSDCPConnection) -> None:
    """Maps without an index are resolved to the default ETG maps without any access."""
    servo = _create_servo(SDCPServo)
    rpdo = _rpdo_map(servo, "CL_POS_SET_POINT_VALUE")
    tpdo = _tpdo_map(servo, "CL_POS_FBK_VALUE")

    servo.set_pdo_map_to_slave([rpdo], [tpdo])

    assert rpdo.map_register_index == RPDO_MAP_1
    assert tpdo.map_register_index == TPDO_MAP_1
    assert connection.accesses == []


def test_map_pdos_writes_tpdo_then_rpdo(connection: RecordingSDCPConnection) -> None:
    """Mapping writes each map's entries first, then assigns it, TPDO before RPDO."""
    servo = _create_servo(SDCPServo)
    rpdo = _rpdo_map(servo, "DRV_STATE_CONTROL", "CL_POS_SET_POINT_VALUE")
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS", "CL_POS_FBK_VALUE")
    servo.set_pdo_map_to_slave([rpdo], [tpdo])

    servo.map_pdos(1)

    assert connection.accesses == [
        (TPDO_MAP_1, 0, b"\x00"),
        (TPDO_MAP_1, 1, TPDO_ENTRY_DRV_STATE_STATUS),
        (TPDO_MAP_1, 2, TPDO_ENTRY_CL_POS_FBK),
        (TPDO_MAP_1, 0, b"\x02"),
        (TPDO_ASSIGN, 0, b"\x00"),
        (TPDO_ASSIGN, 1, TPDO_MAP_1.to_bytes(2, "big")),
        (TPDO_ASSIGN, 0, b"\x01"),
        (RPDO_MAP_1, 0, b"\x00"),
        (RPDO_MAP_1, 1, RPDO_ENTRY_DRV_STATE_CONTROL),
        (RPDO_MAP_1, 2, RPDO_ENTRY_CL_POS_SET_POINT),
        (RPDO_MAP_1, 0, b"\x02"),
        (RPDO_ASSIGN, 0, b"\x00"),
        (RPDO_ASSIGN, 1, RPDO_MAP_1.to_bytes(2, "big")),
        (RPDO_ASSIGN, 0, b"\x01"),
    ]
    assert not rpdo.is_dirty
    assert not tpdo.is_dirty


def test_map_rpdos_assigns_two_maps_in_order(connection: RecordingSDCPConnection) -> None:
    """Two RPDO maps are written and assigned in order, with the total set to two."""
    servo = _create_servo(SDCPServo)
    first = _rpdo_map(servo, "DRV_STATE_CONTROL")
    second = _rpdo_map(servo, "CL_VEL_SET_POINT_VALUE")
    first.map_register_index = RPDO_MAP_1
    second.map_register_index = RPDO_MAP_2
    servo.set_pdo_map_to_slave([first, second], [])

    servo.map_rpdos()

    assert connection.accesses[-1] == (RPDO_ASSIGN, 0, b"\x02")
    assert (RPDO_ASSIGN, 1, RPDO_MAP_1.to_bytes(2, "big")) in connection.accesses
    assert (RPDO_ASSIGN, 2, RPDO_MAP_2.to_bytes(2, "big")) in connection.accesses


def test_read_tpdo_map_reads_only_used_entries(connection: RecordingSDCPConnection) -> None:
    """Reading a map reads the count and the used entries, and the map is not dirty."""
    servo = _create_servo(SDCPServo)
    connection.values[(TPDO_MAP_1, 0)] = b"\x02"
    connection.values[(TPDO_MAP_1, 1)] = TPDO_ENTRY_DRV_STATE_STATUS
    connection.values[(TPDO_MAP_1, 2)] = TPDO_ENTRY_CL_POS_FBK

    read_map = servo.read_tpdo_map_from_slave("ETG_COMMS_TPDO_MAP1")

    assert connection.accesses == [
        (TPDO_MAP_1, 0, None),
        (TPDO_MAP_1, 1, None),
        (TPDO_MAP_1, 2, None),
    ]
    assert len(read_map.items) == 2
    assert not read_map.is_dirty

    servo.set_pdo_map_to_slave([], [read_map])
    connection.accesses.clear()
    servo.map_tpdos()
    assert connection.accesses == [
        (TPDO_ASSIGN, 0, b"\x00"),
        (TPDO_ASSIGN, 1, TPDO_MAP_1.to_bytes(2, "big")),
        (TPDO_ASSIGN, 0, b"\x01"),
    ]


@pytest.mark.usefixtures("connection")
def test_read_map_rejects_invalid_item_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A map reporting more items than entries is rejected."""
    servo = _create_servo(SDCPServo)
    monkeypatch.setattr(servo, "read", lambda *_args, **_kwargs: 16)

    with pytest.raises(ILError, match="Invalid number of items"):
        servo.read_tpdo_map_from_slave("ETG_COMMS_TPDO_MAP1")


@pytest.mark.parametrize(
    ("padding", "max_items", "written_entries"),
    [
        pytest.param(False, None, 2, id="no-padding"),
        pytest.param(False, 4, 4, id="pad-to-4"),
        pytest.param(True, None, 15, id="pad-to-all-entries"),
    ],
)
def test_write_map_padding(
    connection: RecordingSDCPConnection,
    padding: bool,
    max_items: Union[int, None],
    written_entries: int,
) -> None:
    """Padding writes the unused entries as zeros, and the count only covers the used items."""
    servo = _create_servo(SDCPServo)
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS", "CL_POS_FBK_VALUE")
    servo.set_pdo_map_to_slave([], [tpdo])

    tpdo.write_to_slave(max_items, padding)

    entry_writes = [access for access in connection.accesses if access[0] == TPDO_MAP_1][1:-1]
    assert len(entry_writes) == written_entries
    assert connection.accesses[-1] == (TPDO_MAP_1, 0, b"\x02")


@pytest.mark.parametrize(
    ("uids", "operation", "expected_error"),
    [
        pytest.param(
            ["DRV_STATE_STATUS"] * 16,
            lambda tpdo: tpdo.write_to_slave(),
            "PDO map 0x1A00 has 15 entries, but 16 items were given",
            id="too-many-items",
        ),
        pytest.param(
            ["DRV_STATE_STATUS"] * 2,
            lambda tpdo: tpdo.write_to_slave(16),
            "Cannot pad the PDO map to 16 items: only 15 entries are available",
            id="padding-beyond-entries",
        ),
    ],
)
def test_invalid_map_writes_no_access(
    connection: RecordingSDCPConnection,
    uids: list[str],
    operation: Callable[[TPDOMap], None],
    expected_error: str,
) -> None:
    """Maps that do not fit in the entries of the map object are rejected before any access."""
    servo = _create_servo(SDCPServo)
    tpdo = _tpdo_map(servo, *uids)
    servo.set_pdo_map_to_slave([], [tpdo])

    with pytest.raises(ILError, match=expected_error):
        operation(tpdo)

    assert connection.accesses == []


def test_map_rpdos_rejects_invalid_map_before_any_access(
    connection: RecordingSDCPConnection,
) -> None:
    """An invalid map behind a valid one stops the assignment before any access."""
    servo = _create_servo(SDCPServo)
    valid = _rpdo_map(servo, "DRV_STATE_CONTROL")
    invalid = _rpdo_map(servo, *["DRV_STATE_CONTROL"] * 16)
    valid.map_register_index = RPDO_MAP_1
    invalid.map_register_index = RPDO_MAP_2
    servo.set_pdo_map_to_slave([valid, invalid], [])

    with pytest.raises(ILError, match="has 15 entries, but 16 items were given"):
        servo.map_rpdos()

    assert connection.accesses == []


def test_sub_byte_items_are_rejected_before_any_access(
    connection: RecordingSDCPConnection,
) -> None:
    """SDCP rejects PDO items shorter than a byte, since their bit order is not defined."""
    servo = _create_servo(SDCPServo)
    rpdo = RPDOMap()
    register = cast("CanopenRegister", servo.dictionary.get_register("DRV_STATE_CONTROL", 1))
    rpdo.add_item(rpdo.create_item(register, 4))
    servo.set_pdo_map_to_slave([rpdo], [])

    with pytest.raises(ILError, match="is 4 bits long"):
        servo.map_rpdos()

    assert connection.accesses == []


def test_sub_byte_map_write_is_rejected_before_any_access(
    connection: RecordingSDCPConnection,
) -> None:
    """Writing a map with a sub-byte item is rejected before any register access."""
    servo = _create_servo(SDCPServo)
    rpdo = RPDOMap()
    register = cast("CanopenRegister", servo.dictionary.get_register("DRV_STATE_CONTROL", 1))
    rpdo.add_item(rpdo.create_item(register, 4))
    rpdo.map_register_index = RPDO_MAP_1
    servo.set_pdo_map_to_slave([rpdo], [])

    with pytest.raises(ILError, match="is 4 bits long"):
        rpdo.write_to_slave()

    assert connection.accesses == []


def test_sub_byte_items_are_accepted_when_the_servo_supports_them(
    connection: RecordingSDCPConnection,
) -> None:
    """Servos that define the bit order of sub-byte items can map them."""
    servo = _create_servo(SubByteItemsSDCPServo)
    rpdo = RPDOMap()
    register = cast("CanopenRegister", servo.dictionary.get_register("DRV_STATE_CONTROL", 1))
    rpdo.add_item(rpdo.create_item(register, 4))
    servo.set_pdo_map_to_slave([rpdo], [])

    servo.map_rpdos()

    assert connection.accesses[-1] == (RPDO_ASSIGN, 0, b"\x01")


def test_cyclic_mode_blocks_pdo_mapping_changes(connection: RecordingSDCPConnection) -> None:
    """While the drive reports the cyclic mode enabled, the PDO maps can not be changed."""
    servo = _create_servo(ProvisionalSDCPServo)
    rpdo = _rpdo_map(servo, "DRV_STATE_CONTROL")
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS")
    servo.set_pdo_map_to_slave([rpdo], [tpdo])

    with patch.object(servo, "read", return_value=1) as read:
        with pytest.raises(ILStateError):
            servo.map_pdos(1)
        with pytest.raises(ILStateError):
            rpdo.add_item(
                RPDOMap.create_item_from_register_uid(
                    "CL_POS_SET_POINT_VALUE", servo.dictionary, 1, 0
                )
            )
        read.assert_called_with("TEST_CYCLIC_MODE", subnode=0)
    assert connection.accesses == []

    with patch.object(servo, "read", return_value=0):
        servo.map_pdos(1)
    assert connection.accesses[-1] == (RPDO_ASSIGN, 0, b"\x01")


def test_cyclic_mode_is_enabled_and_disabled_through_its_register(
    connection: RecordingSDCPConnection,
) -> None:
    """Enabling and disabling the cyclic mode writes its register."""
    servo = _create_servo(ProvisionalSDCPServo)

    with patch.object(servo, "write") as write:
        servo.enable_cyclic_mode()
        servo.disable_cyclic_mode()

    assert write.call_args_list == [
        call("TEST_CYCLIC_MODE", 1, subnode=0),
        call("TEST_CYCLIC_MODE", 0, subnode=0),
    ]
    assert connection.accesses == []


def test_pdo_mapping_without_cyclic_mode_register_reads_nothing(
    connection: RecordingSDCPConnection,
) -> None:
    """Without a cyclic mode register, PDO mapping changes do not read the cyclic mode."""
    servo = _create_servo(SDCPServo)
    rpdo = _rpdo_map(servo, "DRV_STATE_CONTROL")
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS")
    servo.set_pdo_map_to_slave([rpdo], [tpdo])

    with patch.object(servo, "read") as read:
        servo.map_pdos(1)
    read.assert_not_called()
    assert connection.accesses[-1] == (RPDO_ASSIGN, 0, b"\x01")


@pytest.mark.parametrize(
    ("operation", "error"),
    [
        pytest.param(
            lambda servo: servo.read_rpdo_map_from_slave("ETG_COMMS_RPDO_MAP1"),
            KeyError,
            id="read-rpdo-map",
        ),
        pytest.param(
            lambda servo: servo.read_tpdo_map_from_slave("ETG_COMMS_TPDO_MAP1"),
            KeyError,
            id="read-tpdo-map",
        ),
        pytest.param(lambda servo: servo.map_pdos(1), KeyError, id="map-pdos"),
        pytest.param(
            lambda servo: servo.reset_pdo_mapping(),
            ILRegisterNotFoundError,
            id="reset-pdo-mapping",
        ),
    ],
)
def test_firmware_without_pdo_objects_rejects_pdo_operations(
    connection: RecordingSDCPConnection,
    operation: Callable[[SDCPServo], object],
    error: type[Exception],
) -> None:
    """A dictionary without the PDO objects makes the PDO operations fail before any access."""
    servo = _create_servo(SDCPServo, TEST_DICT_SDCP_v3)

    with pytest.raises(error):
        operation(servo)

    assert connection.accesses == []


@pytest.mark.parametrize(
    ("operation", "match"),
    [
        pytest.param(
            lambda servo: servo.is_cyclic_mode_enabled,
            "cyclic mode is not defined",
            id="is-cyclic-mode-enabled",
        ),
        pytest.param(
            lambda servo: servo.enable_cyclic_mode(),
            "cyclic mode is not defined",
            id="enable-cyclic-mode",
        ),
        pytest.param(
            lambda servo: servo.set_pdo_watchdog_time(0.1),
            "PDO watchdog is not defined",
            id="set-watchdog",
        ),
        pytest.param(
            lambda servo: servo.get_pdo_watchdog_time(),
            "PDO watchdog is not defined",
            id="get-watchdog",
        ),
    ],
)
def test_undefined_provisional_registers_reject_operations(
    connection: RecordingSDCPConnection,
    operation: Callable[[SDCPServo], object],
    match: str,
) -> None:
    """Without the provisional registers, the cyclic mode and the watchdog are not available."""
    servo = _create_servo(SDCPServo)

    with pytest.raises(NotImplementedError, match=match):
        operation(servo)

    assert connection.accesses == []


def test_pdo_watchdog_time_is_converted_to_milliseconds(
    connection: RecordingSDCPConnection,
) -> None:
    """The PDO watchdog is written and read in milliseconds, and exposed in seconds."""
    servo = _create_servo(ProvisionalSDCPServo)

    with patch.object(servo, "write") as write:
        servo.set_pdo_watchdog_time(0.1)
        write.assert_called_once_with("TEST_PDO_WATCHDOG", 100, subnode=0)

    with patch.object(servo, "read", return_value=250) as read:
        assert servo.get_pdo_watchdog_time() == pytest.approx(0.25)
        read.assert_called_once_with("TEST_PDO_WATCHDOG", subnode=0)
    assert connection.accesses == []


def test_generate_pdo_outputs_serializes_the_rpdo_items(
    connection: RecordingSDCPConnection,
) -> None:
    """The RPDO output is the little endian concatenation of the RPDO items."""
    servo = _create_servo(SDCPServo)
    rpdo = RPDOMap()
    rpdo.add_item(
        RPDOMap.create_item_from_register_uid("DRV_STATE_CONTROL", servo.dictionary, 1, 0x0102)
    )
    rpdo.add_item(
        RPDOMap.create_item_from_register_uid(
            "CL_POS_SET_POINT_VALUE", servo.dictionary, 1, 0x01020304
        )
    )
    servo.set_pdo_map_to_slave([rpdo], [])

    servo.generate_pdo_outputs()

    assert servo._get_pdo_output() == b"\x02\x01" + b"\x04\x03\x02\x01"
    assert connection.accesses == []


def test_process_pdo_inputs_updates_every_item(connection: RecordingSDCPConnection) -> None:
    """Feedback of the exact size updates every TPDO item and clears the input buffer."""
    servo = _create_servo(SDCPServo)
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS", "CL_POS_FBK_VALUE")
    servo.set_pdo_map_to_slave([], [tpdo])

    servo._set_pdo_input(b"\x34\x12" + b"\x08\x07\x06\x05")
    servo.process_pdo_inputs()

    assert [item.value for item in tpdo.items] == [0x1234, 0x05060708]
    assert servo._pdo_input is None
    assert connection.accesses == []


@pytest.mark.parametrize(
    "feedback",
    [
        pytest.param(None, id="no-feedback"),
        pytest.param(b"\x00" * 5, id="too-short"),
        pytest.param(b"\x00" * 7, id="too-long"),
    ],
)
def test_process_pdo_inputs_rejects_wrong_feedback_size(
    connection: RecordingSDCPConnection, feedback: Union[bytes, None]
) -> None:
    """Feedback whose size is not the TPDO size is rejected and no item value changes."""
    servo = _create_servo(SDCPServo)
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS", "CL_POS_FBK_VALUE")
    servo.set_pdo_map_to_slave([], [tpdo])
    tpdo.set_item_bytes(b"\x11\x11\x22\x22\x22\x22")
    servo._pdo_input = feedback

    with pytest.raises(ILPDOExchangeError, match="Expected 6 bytes of TPDO data"):
        servo.process_pdo_inputs()

    assert tpdo.get_item_bytes() == b"\x11\x11\x22\x22\x22\x22"
    assert connection.accesses == []


@pytest.mark.usefixtures("connection")
def test_process_data_ports_default_to_the_class_values() -> None:
    """Without a value set, the ports are the ones defined by the class."""
    servo = _create_servo(ProvisionalSDCPServo)

    assert servo.process_data_ports == SDCPProcessDataPorts(remote=5000, local=0)


@pytest.mark.usefixtures("connection")
def test_process_data_ports_are_undefined_without_remote_port() -> None:
    """A servo whose class does not define the remote port has no process data ports."""
    servo = _create_servo(SDCPServo)

    with pytest.raises(NotImplementedError, match="process data port is not defined"):
        _ = servo.process_data_ports


@pytest.mark.usefixtures("connection")
def test_process_data_ports_setter_takes_priority_over_the_class_values() -> None:
    """Ports set with the setter are returned instead of the class defaults."""
    servo = _create_servo(ProvisionalSDCPServo)

    servo.process_data_ports = SDCPProcessDataPorts(remote=7000, local=7001)

    assert servo.process_data_ports == SDCPProcessDataPorts(remote=7000, local=7001)


@pytest.mark.usefixtures("connection")
@pytest.mark.parametrize(
    ("ports", "match"),
    [
        pytest.param(
            SDCPProcessDataPorts(0, 0), "remote port must be between 1 and 65535", id="remote-zero"
        ),
        pytest.param(
            SDCPProcessDataPorts(65_536, 0),
            "remote port must be between 1 and 65535",
            id="remote-too-high",
        ),
        pytest.param(
            SDCPProcessDataPorts(5000, -1),
            "local port must be between 0 and 65535",
            id="local-negative",
        ),
        pytest.param(
            SDCPProcessDataPorts(5000, 65_536),
            "local port must be between 0 and 65535",
            id="local-too-high",
        ),
    ],
)
def test_process_data_ports_setter_rejects_out_of_range_ports(
    ports: SDCPProcessDataPorts, match: str
) -> None:
    """Ports outside their range are rejected and the previous ports stay in use."""
    servo = _create_servo(ProvisionalSDCPServo)

    with pytest.raises(ValueError, match=match):
        servo.process_data_ports = ports

    assert servo.process_data_ports == SDCPProcessDataPorts(remote=5000, local=0)


def test_build_process_data_config_uses_target_scope_and_map_sizes(
    connection: RecordingSDCPConnection,
) -> None:
    """The channel config uses the target, the interface scope and the size of the PDO maps."""
    servo = _create_servo(ProvisionalSDCPServo)
    rpdo = _rpdo_map(servo, "DRV_STATE_CONTROL", "CL_POS_SET_POINT_VALUE")
    tpdo = _tpdo_map(servo, "DRV_STATE_STATUS", "CL_POS_FBK_VALUE")
    servo.set_pdo_map_to_slave([rpdo], [tpdo])

    with patch.object(sdcp_servo_module, "resolve_ipv6_scope_id", return_value=7) as resolve:
        config = servo._build_process_data_config()

    resolve.assert_called_once_with(TARGET, INTERFACE)
    assert config == ProcessDataChannelConfig(
        remote_address=TARGET,
        remote_port=5000,
        interface_index=7,
        command_size=6,
        feedback_size=6,
        local_port=0,
    )
    assert connection.accesses == []


@pytest.mark.parametrize(
    ("servo_cls", "expected_result", "expects_write"),
    [
        pytest.param(SDCPServo, False, False, id="register-not-defined"),
        pytest.param(ProvisionalSDCPServo, True, True, id="register-defined"),
    ],
)
def test_enable_cyclic_mode_if_supported(
    connection: RecordingSDCPConnection,
    servo_cls: type[SDCPServo],
    expected_result: bool,
    expects_write: bool,
) -> None:
    """The cyclic mode is only enabled when the drive defines its register."""
    servo = _create_servo(servo_cls)

    with patch.object(servo, "write") as write:
        assert servo._enable_cyclic_mode_if_supported() is expected_result

    if expects_write:
        write.assert_called_once_with("TEST_CYCLIC_MODE", 1, subnode=0)
    else:
        write.assert_not_called()
    assert connection.accesses == []


def test_validate_rpdo_output_data_accepts_complete_maps(
    connection: RecordingSDCPConnection,
) -> None:
    """RPDO maps whose items all hold data pass the validation without accesses."""
    servo = _create_servo(SDCPServo)
    servo.set_pdo_map_to_slave([_rpdo_map(servo, "DRV_STATE_CONTROL")], [])

    servo.validate_rpdo_output_data()

    assert connection.accesses == []


def test_validate_rpdo_output_data_rejects_items_without_data(
    connection: RecordingSDCPConnection,
) -> None:
    """An RPDO item without a value makes the output data invalid before any exchange."""
    servo = _create_servo(SDCPServo)
    rpdo = RPDOMap()
    register = cast("CanopenRegister", servo.dictionary.get_register("DRV_STATE_CONTROL", 1))
    rpdo.add_item(RPDOMapItem(register))
    servo.set_pdo_map_to_slave([rpdo], [])

    with pytest.raises(ILError, match="does not have data stored"):
        servo.validate_rpdo_output_data()

    assert connection.accesses == []
