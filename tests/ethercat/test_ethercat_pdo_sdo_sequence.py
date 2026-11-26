"""Characterization tests for the SDO sequence used by EtherCAT PDO mapping.

These tests pin the exact SDO writes and reads performed by the PDO mapping logic, so that any
refactor of the PDO code path must keep the EtherCAT behaviour unchanged.
"""

import inspect
from unittest.mock import MagicMock

import pytest

import tests.resources.ethercat
from ingenialink.ethercat.register import EthercatRegister
from ingenialink.ethercat.servo import EthercatServo
from ingenialink.ethercat.state import SlaveState
from ingenialink.exceptions import ILEcatStateError
from ingenialink.pdo import RPDOMap, TPDOMap
from ingenialink.utils._utils import dtype_length_bits
from ingenialink.virtual.ethercat.servo import VirtualEthercatServo

pytestmark = pytest.mark.pcap

SUBNODE = 1
TPDO_REGISTERS = ["CL_POS_FBK_VALUE", "CL_VEL_FBK_VALUE"]
RPDO_REGISTERS = ["CL_POS_SET_POINT_VALUE", "CL_VEL_SET_POINT_VALUE"]
RPDO_MAP_INDEX = 0x1600
TPDO_MAP_INDEX = 0x1A00
RPDO_MAP2_INDEX = 0x1601
TPDO_MAP2_INDEX = 0x1A01
RPDO_ASSIGN_TOTAL = 0x1C12
TPDO_ASSIGN_TOTAL = 0x1C13


def _pdo_entry(register) -> bytes:
    """Encode one PDO mapping entry as the drive expects it (4 bytes, little endian).

    Args:
        register: Register to encode.

    Returns:
        The 4-byte little endian mapping entry.
    """
    value = (register.idx << 16) | (register.subidx << 8) | dtype_length_bits[register.dtype]
    return value.to_bytes(4, "little")


def _pdo_value(registers) -> bytes:
    """Encode a PDO map object as its entry count followed by the entries.

    Args:
        registers: Registers to encode.

    Returns:
        The encoded PDO map value.
    """
    return bytes([len(registers), 0]) + b"".join(_pdo_entry(reg) for reg in registers)


@pytest.fixture()
def slave():
    """Slave double that records every SDO write and reports PREOP as the current state.

    Returns:
        The slave double.
    """
    slave = MagicMock()
    slave.state_check.return_value = SlaveState.PREOP_STATE.value
    slave.writes = []
    slave.sdo_write.side_effect = lambda idx, subidx, data, ca, **_kwargs: slave.writes.append((
        idx,
        subidx,
        data,
        ca,
    ))
    return slave


@pytest.fixture()
def servo(slave) -> EthercatServo:
    """Provide an EthercatServo wired to the recording slave double.

    Returns:
        The EtherCAT servo under test.
    """
    return EthercatServo(slave, 1, tests.resources.ethercat.TEST_DICT_ETHERCAT)


@pytest.fixture()
def registers(servo):
    """Provide the RPDO and TPDO register lists used by the tests.

    Returns:
        A tuple with the RPDO registers and the TPDO registers.
    """
    regs = servo.dictionary.registers(SUBNODE)
    return [regs[name] for name in RPDO_REGISTERS], [regs[name] for name in TPDO_REGISTERS]


@pytest.fixture()
def configured_servo(servo, registers, slave):
    """Provide a servo with one RPDO and one TPDO map assigned and the write log cleared.

    Returns:
        The configured EtherCAT servo.
    """
    rpdo_regs, tpdo_regs = registers
    rpdo_map = RPDOMap()
    rpdo_map.add_registers(rpdo_regs)
    tpdo_map = TPDOMap()
    tpdo_map.add_registers(tpdo_regs)
    servo.set_pdo_map_to_slave([rpdo_map], [tpdo_map])
    slave.writes.clear()
    return servo


class TestMapPdos:
    def test_first_map_writes_full_sequence(self, configured_servo, registers, slave) -> None:
        """Test that the first mapping writes the TPDO map before the RPDO map."""
        rpdo_regs, tpdo_regs = registers

        configured_servo.map_pdos(1)

        assert slave.writes == [
            (TPDO_ASSIGN_TOTAL, 0, b"\x01", False),
            (TPDO_MAP_INDEX, 0, _pdo_value(tpdo_regs), True),
            (TPDO_ASSIGN_TOTAL, 1, TPDO_MAP_INDEX.to_bytes(2, "little"), True),
            (RPDO_ASSIGN_TOTAL, 0, b"\x01", False),
            (RPDO_MAP_INDEX, 0, _pdo_value(rpdo_regs), True),
            (RPDO_ASSIGN_TOTAL, 1, RPDO_MAP_INDEX.to_bytes(2, "little"), True),
        ]

    def test_explicit_map_register_index_is_used_instead_of_default(
        self, servo, registers, slave
    ) -> None:
        """Test that a preset map_register_index is used instead of the default map."""
        rpdo_regs, tpdo_regs = registers
        rpdo_map = RPDOMap()
        rpdo_map.map_register_index = RPDO_MAP2_INDEX
        rpdo_map.add_registers(rpdo_regs)
        tpdo_map = TPDOMap()
        tpdo_map.map_register_index = TPDO_MAP2_INDEX
        tpdo_map.add_registers(tpdo_regs)
        servo.set_pdo_map_to_slave([rpdo_map], [tpdo_map])
        slave.writes.clear()

        servo.map_pdos(1)

        assert rpdo_map.map_object is servo.dictionary.get_object_by_index(RPDO_MAP2_INDEX)
        assert tpdo_map.map_object is servo.dictionary.get_object_by_index(TPDO_MAP2_INDEX)
        assert slave.writes == [
            (TPDO_ASSIGN_TOTAL, 0, b"\x01", False),
            (TPDO_MAP2_INDEX, 0, _pdo_value(tpdo_regs), True),
            (TPDO_ASSIGN_TOTAL, 1, TPDO_MAP2_INDEX.to_bytes(2, "little"), True),
            (RPDO_ASSIGN_TOTAL, 0, b"\x01", False),
            (RPDO_MAP2_INDEX, 0, _pdo_value(rpdo_regs), True),
            (RPDO_ASSIGN_TOTAL, 1, RPDO_MAP2_INDEX.to_bytes(2, "little"), True),
        ]

    def test_second_map_only_writes_assignments(self, configured_servo, slave) -> None:
        """Test that remapping only rewrites the assignment objects."""
        configured_servo.map_pdos(1)
        slave.writes.clear()

        configured_servo.map_pdos(1)

        assert [(idx, subidx) for idx, subidx, _, _ in slave.writes] == [
            (TPDO_ASSIGN_TOTAL, 0),
            (TPDO_ASSIGN_TOTAL, 1),
            (RPDO_ASSIGN_TOTAL, 0),
            (RPDO_ASSIGN_TOTAL, 1),
        ]

    def test_map_outside_preop_raises_and_writes_nothing(self, configured_servo, slave) -> None:
        """Test that mapping outside PREOP raises and performs no SDO writes."""
        slave.state_check.return_value = SlaveState.OP_STATE.value

        with pytest.raises(ILEcatStateError):
            configured_servo.map_pdos(1)

        assert slave.writes == []


class TestResetPdoMapping:
    def test_reset_writes_rpdo_count_before_tpdo_count(self, configured_servo, slave) -> None:
        """Test that resetting the mapping clears the RPDO count before the TPDO count."""
        configured_servo.reset_pdo_mapping()

        assert slave.writes == [
            (RPDO_ASSIGN_TOTAL, 0, b"\x00", False),
            (TPDO_ASSIGN_TOTAL, 0, b"\x00", False),
        ]


class TestSetPdoMapToSlave:
    def test_does_not_write_and_hooks_config_func(self, configured_servo, slave) -> None:
        """Test that setting the maps performs no writes and hooks the config function."""
        assert slave.writes == []
        assert slave.config_func == configured_servo.map_pdos

    def test_already_assigned_maps_are_ignored(self, configured_servo) -> None:
        """Test that maps already assigned to the servo are not added twice."""
        rpdo_map = next(iter(configured_servo.rpdo_maps))
        tpdo_map = next(iter(configured_servo.tpdo_maps))

        configured_servo.set_pdo_map_to_slave([rpdo_map], [tpdo_map])

        assert len(list(configured_servo.rpdo_maps)) == 1
        assert len(list(configured_servo.tpdo_maps)) == 1


class TestWriteToSlave:
    def test_padding_fills_up_to_map_object_size(self, servo, registers, slave) -> None:
        """Test that padding fills the written map up to the map object size."""
        rpdo_regs, _ = registers
        rpdo_map = RPDOMap()
        rpdo_map.add_registers(rpdo_regs[:1])
        rpdo_map.map_object = servo.dictionary.get_object_by_index(RPDO_MAP_INDEX)
        rpdo_map.slave = servo

        rpdo_map.write_to_slave(padding=True)

        expected_entries = len(rpdo_map.map_object.registers) - 1
        written_idx, written_subidx, written_value, written_ca = slave.writes[0]
        assert (written_idx, written_subidx, written_ca) == (RPDO_MAP_INDEX, 0, True)
        assert len(written_value) == 2 + expected_entries * 4
        assert written_value[:2] == bytes([1, 0])
        assert written_value[2:6] == _pdo_entry(rpdo_regs[0])
        assert written_value[6:] == b"\x00" * (expected_entries * 4 - 4)


class TestReadPdoMapFromSlave:
    def test_read_rpdo_map_by_uid(self, servo, registers, slave) -> None:
        """Test that an RPDO map read by UID decodes its registers from the SDO read."""
        rpdo_regs, _ = registers
        slave.sdo_read.return_value = _pdo_value(rpdo_regs)

        rpdo_map = servo.read_rpdo_map_from_slave("ETG_COMMS_RPDO_MAP1", subnode=0)

        assert [reg.identifier for reg in rpdo_map.registers] == RPDO_REGISTERS
        assert rpdo_map.is_dirty is False
        assert slave.sdo_read.call_args.args[:2] == (RPDO_MAP_INDEX, 0)

    def test_read_tpdo_map_by_object(self, servo, registers, slave) -> None:
        """Test that a TPDO map read from a map object decodes its registers."""
        _, tpdo_regs = registers
        slave.sdo_read.return_value = _pdo_value(tpdo_regs)
        map_obj = servo.dictionary.get_object_by_index(TPDO_MAP_INDEX)

        tpdo_map = servo.read_tpdo_map_from_slave(map_obj, subnode=0)

        assert [reg.identifier for reg in tpdo_map.registers] == TPDO_REGISTERS
        assert tpdo_map.is_dirty is False

    def test_read_map_with_padding_entry(self, servo, registers, slave) -> None:
        """Test that a padding entry in the read map is kept as a padding item."""
        _, tpdo_regs = registers
        slave.sdo_read.return_value = (
            bytes([len(tpdo_regs) + 1, 0])
            + b"".join(_pdo_entry(reg) for reg in tpdo_regs)
            + b"\x00\x00\x00\x00"
        )

        tpdo_map = servo.read_tpdo_map_from_slave("ETG_COMMS_TPDO_MAP1", subnode=0)

        assert [reg.identifier for reg in tpdo_map.registers] == TPDO_REGISTERS
        assert len(tpdo_map.items) == 3
        assert tpdo_map.items[-1].is_padding

    def test_read_map_with_unknown_entry_keeps_it_as_unknown_register(self, servo, slave) -> None:
        """Test that an entry missing from the dictionary is read as an UNKNOWN_REGISTER."""
        unknown_entry = ((0x7FFF << 16) | (0x01 << 8) | 16).to_bytes(4, "little")
        slave.sdo_read.return_value = bytes([1, 0]) + unknown_entry

        tpdo_map = servo.read_tpdo_map_from_slave("ETG_COMMS_TPDO_MAP1", subnode=0)

        item = tpdo_map.items[0]
        assert isinstance(item.register, EthercatRegister)
        assert item.register.identifier == "UNKNOWN_REGISTER"
        assert (item.register.idx, item.register.subidx) == (0x7FFF, 0x01)
        assert item.size_bits == 16
        assert tpdo_map.to_pdo_value() == slave.sdo_read.return_value


class TestProtocolHooks:
    def test_ethercat_servos_implement_all_pdo_hooks(self) -> None:
        """Test that the EtherCAT servo classes are concrete, so every PDO hook is implemented."""
        assert inspect.isabstract(EthercatServo) is False
        assert inspect.isabstract(VirtualEthercatServo) is False

    def test_safe_pdo_check_passes_without_safe_dictionary(self, servo) -> None:
        """Test that the safe PDO check passes when the dictionary has no safe configuration."""
        assert servo.dictionary.is_safe is False
        assert servo.check_safe_pdo_configuration() is True
