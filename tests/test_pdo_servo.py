import pytest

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
        ("write_assignment", (0, servo.TPDO_ASSIGN_TOTAL_UID, servo.TPDO_ASSIGN_FIRST_UID)),
        ("check_mapping", None),
        ("write_assignment", (0, servo.RPDO_ASSIGN_TOTAL_UID, servo.RPDO_ASSIGN_FIRST_UID)),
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
        ("read_rpdo_map_from_slave", RPDOMap, RecordingPDOServo.DEFAULT_RPDO_MAP),
        ("read_tpdo_map_from_slave", TPDOMap, RecordingPDOServo.DEFAULT_TPDO_MAP),
    ],
)
def test_read_pdo_map_from_slave_delegates_to_protocol_hook(servo, read_method, map_class, map_uid):
    """Check that RPDO and TPDO reads reach the protocol hook with a None buffer size."""
    with pytest.raises(NotImplementedError):
        getattr(servo, read_method)(map_uid, subnode=2)

    assert servo.calls == [("read_map", (map_class, map_uid, 2, None))]


def test_pdo_watchdog_is_not_implemented_by_generic_servo(servo):
    """Check that the generic PDO servo does not support the PDO watchdog."""
    with pytest.raises(NotImplementedError):
        servo.set_pdo_watchdog_time(0.01)


def test_instantiation_fails_without_required_pdo_uid(monkeypatch):
    """Check that a missing required PDO UID is rejected at instantiation."""
    monkeypatch.delattr(RecordingPDOServo, "DEFAULT_RPDO_MAP")

    with pytest.raises(TypeError, match="DEFAULT_RPDO_MAP"):
        RecordingPDOServo()


def test_instantiation_fails_without_protocol_hooks():
    """Check that a PDO servo without the protocol hooks cannot be instantiated."""

    class IncompletePDOServo(PDOServo):
        """PDO servo that declares the UIDs but no protocol hooks."""

        RPDO_ASSIGN_TOTAL_UID = "ETG_COMMS_RPDO_ASSIGN_TOTAL"
        RPDO_ASSIGN_FIRST_UID = "ETG_COMMS_RPDO_ASSIGN_1"
        TPDO_ASSIGN_TOTAL_UID = "ETG_COMMS_TPDO_ASSIGN_TOTAL"
        TPDO_ASSIGN_FIRST_UID = "ETG_COMMS_TPDO_ASSIGN_1"
        DEFAULT_RPDO_MAP = "ETG_COMMS_RPDO_MAP1"
        DEFAULT_TPDO_MAP = "ETG_COMMS_TPDO_MAP1"

    with pytest.raises(TypeError, match="abstract"):
        IncompletePDOServo(1, "unused.xcf")
