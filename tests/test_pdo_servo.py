import re

import pytest

from ingenialink.exceptions import ILError
from ingenialink.pdo import PDOServo, RPDOMap, TPDOMap
from tests.pdo_helpers import RecordingPDOServo


@pytest.fixture()
def servo() -> RecordingPDOServo:
    """Provide a fresh recording PDO servo.

    Returns:
        A new RecordingPDOServo instance.
    """
    return RecordingPDOServo()


def test_map_pdos_maps_tpdos_before_rpdos(servo):
    """Check that TPDO assignment is written before RPDO assignment."""
    servo.map_pdos(slave_index=0)

    assert servo.calls == [
        ("check_mapping", None),
        ("check_mapping", None),
        ("write_assignment", (0, servo.tpdo_assign_total_uid, servo.tpdo_assign_first_uid)),
        ("check_mapping", None),
        ("write_assignment", (0, servo.rpdo_assign_total_uid, servo.rpdo_assign_first_uid)),
    ]


def test_map_pdos_does_not_touch_slave_when_mapping_is_not_allowed(servo):
    """Check that a failed PREOP check prevents any slave write."""
    servo.mapping_allowed = False

    with pytest.raises(RuntimeError):
        servo.map_pdos(slave_index=0)

    assert servo.writes == []
    assert all(name != "write_assignment" for name, _ in servo.calls)


@pytest.mark.parametrize(
    ("read_method", "map_class", "map_uid"),
    [
        ("read_rpdo_map_from_slave", RPDOMap, RecordingPDOServo.default_rpdo_map),
        ("read_tpdo_map_from_slave", TPDOMap, RecordingPDOServo.default_tpdo_map),
    ],
)
def test_read_pdo_map_from_slave_resolves_uid_before_protocol_hook(
    servo, read_method, map_class, map_uid
):
    """Check that RPDO and TPDO reads pass the resolved map object and a None buffer size."""
    getattr(servo, read_method)(map_uid, subnode=0)

    [(name, (received_class, received_obj, subnode, buffer_size))] = servo.calls
    assert name == "read_mappings"
    assert received_class is map_class
    assert received_obj.idx == servo.dictionary.get_object(map_uid, 0).idx
    assert (subnode, buffer_size) == (0, None)


def test_read_pdo_map_from_slave_builds_map_from_hook_mappings(servo):
    """Check that the map read from the slave holds the items decoded from the hook mappings."""
    item = RPDOMap.create_item_from_register_uid(
        "CL_POS_SET_POINT_VALUE", servo.dictionary, value=0
    )
    servo.read_mappings = [item.register_mapping]

    pdo_map = servo.read_rpdo_map_from_slave(RecordingPDOServo.default_rpdo_map, subnode=0)

    assert [read_item.register.identifier for read_item in pdo_map.items] == [
        "CL_POS_SET_POINT_VALUE"
    ]
    assert not pdo_map.is_dirty


def test_read_pdo_map_from_slave_does_not_look_up_resolved_object_again(servo, monkeypatch):
    """Check that a map object that is already resolved is passed to the hook without a lookup."""
    map_obj = servo.dictionary.get_object(RecordingPDOServo.default_rpdo_map, 0)

    def fail_lookup(*_args):
        raise AssertionError("Resolved map objects must not be looked up again.")

    monkeypatch.setattr(servo.dictionary, "get_object", fail_lookup)

    servo.read_rpdo_map_from_slave(map_obj, subnode=0)

    assert servo.calls[0][1][1] is map_obj


class SubByteServo(RecordingPDOServo):
    """Recording servo that accepts PDO items shorter than a byte."""

    _SUB_BYTE_PDO_ITEMS_SUPPORTED = True


class ByteAlignedServo(RecordingPDOServo):
    """Recording servo that rejects PDO items shorter than a byte."""

    _SUB_BYTE_PDO_ITEMS_SUPPORTED = False
    _SUB_BYTE_PDO_ITEMS_ERROR = "Sub-byte PDO items are not supported here."


def _pdo_map_with_item_size(servo: RecordingPDOServo, size_bits: int):
    item = RPDOMap.create_item_from_register_uid(
        "CL_POS_SET_POINT_VALUE", servo.dictionary, value=0
    )
    item.size_bits = size_bits
    pdo_map = RPDOMap()
    pdo_map.add_item(item)
    return pdo_map, item


@pytest.mark.parametrize(
    ("servo_class", "size_bits"),
    [(ByteAlignedServo, 1), (ByteAlignedServo, 4)],
)
def test_check_pdo_items_size_rejects_sub_byte_items_when_unsupported(servo_class, size_bits):
    """Check that sub-byte items are rejected with the identifier, size and error message."""
    servo = servo_class()
    pdo_map, item = _pdo_map_with_item_size(servo, size_bits)

    message = re.escape(
        f"PDO item {item.register.identifier} is {size_bits} bits long. "
        f"{servo._SUB_BYTE_PDO_ITEMS_ERROR}"
    )
    with pytest.raises(ILError, match=message):
        servo._check_pdo_items_size([pdo_map])


@pytest.mark.parametrize(
    ("servo_class", "size_bits"),
    [(ByteAlignedServo, 8), (ByteAlignedServo, 32), (SubByteServo, 1), (SubByteServo, 4)],
)
def test_check_pdo_items_size_accepts_items_allowed_by_servo(servo_class, size_bits):
    """Check that byte-aligned items are always accepted, and sub-byte items only when supported."""
    servo = servo_class()
    pdo_map, _ = _pdo_map_with_item_size(servo, size_bits)

    servo._check_pdo_items_size([pdo_map])


def test_pdo_watchdog_is_not_implemented_by_generic_servo(servo):
    """Check that the generic PDO servo does not support the PDO watchdog."""
    with pytest.raises(NotImplementedError):
        servo.set_pdo_watchdog_time(0.01)


def test_instantiation_fails_without_required_pdo_uid():
    """Check that a PDO servo without the required PDO UIDs cannot be instantiated."""

    class NoUIDPDOServo(PDOServo):
        """PDO servo that declares no PDO UIDs."""

    with pytest.raises(TypeError, match="default_rpdo_map"):
        NoUIDPDOServo(1, "unused.xcf")


def test_instantiation_fails_without_protocol_hooks():
    """Check that a PDO servo without the protocol hooks cannot be instantiated."""

    class IncompletePDOServo(PDOServo):
        """PDO servo that declares the UIDs but no protocol hooks."""

        rpdo_assign_total_uid = "ETG_COMMS_RPDO_ASSIGN_TOTAL"
        rpdo_assign_first_uid = "ETG_COMMS_RPDO_ASSIGN_1"
        tpdo_assign_total_uid = "ETG_COMMS_TPDO_ASSIGN_TOTAL"
        tpdo_assign_first_uid = "ETG_COMMS_TPDO_ASSIGN_1"
        default_rpdo_map = "ETG_COMMS_RPDO_MAP1"
        default_tpdo_map = "ETG_COMMS_TPDO_MAP1"

    with pytest.raises(TypeError, match="abstract"):
        IncompletePDOServo(1, "unused.xcf")
