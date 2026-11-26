from collections.abc import Sequence
from typing import Optional, Union

from ingenialink.dictionary import CanOpenObject, Interface
from ingenialink.pdo import PDO_MAP_TYPE, PDOMap, PDOServo
from ingenialink.register import Register
from tests.resources.ethercat import TEST_DICT_ETHERCAT


class RecordingPDOServo(PDOServo):
    """Minimal protocol-agnostic PDO servo that records every hook call."""

    interface = Interface.ECAT
    RPDO_ASSIGN_TOTAL_UID = "ETG_COMMS_RPDO_ASSIGN_TOTAL"
    RPDO_ASSIGN_FIRST_UID = "ETG_COMMS_RPDO_ASSIGN_1"
    TPDO_ASSIGN_TOTAL_UID = "ETG_COMMS_TPDO_ASSIGN_TOTAL"
    TPDO_ASSIGN_FIRST_UID = "ETG_COMMS_TPDO_ASSIGN_1"
    DEFAULT_RPDO_MAP = "ETG_COMMS_RPDO_MAP1"
    DEFAULT_TPDO_MAP = "ETG_COMMS_TPDO_MAP1"

    def __init__(self, dictionary_path: str = TEST_DICT_ETHERCAT) -> None:
        """Create the servo with empty call records and permissive flags."""
        self.calls: list[tuple[str, object]] = []
        self.writes: list[tuple[str, bytes]] = []
        self.mapping_allowed = True
        self.safe_pdo_configuration = True
        super().__init__(1, dictionary_path)

    def check_servo_is_in_preoperational_state(self) -> None:
        """Record the PREOP check and fail when mapping is disabled."""
        self.calls.append(("check_preop", None))
        if not self.mapping_allowed:
            raise RuntimeError("Mapping is not allowed in this state.")

    def check_safe_pdo_configuration(self) -> bool:
        """Record the safe PDO check.

        Returns:
            The configured safe PDO result.
        """
        self.calls.append(("check_safe", None))
        return self.safe_pdo_configuration

    def _write_pdo_assignment(
        self, pdo_maps: Sequence[PDOMap], total_uid: str, first_uid: str
    ) -> None:
        """Record the assignment write with its map count and UIDs."""
        self.calls.append(("write_assignment", (len(pdo_maps), total_uid, first_uid)))

    def _write_pdo_map(
        self, pdo_map: PDOMap, max_pdo_items_for_padding: Optional[int], padding: bool
    ) -> None:
        """Record the map write with its padding arguments."""
        self.calls.append(("write_map", (pdo_map, max_pdo_items_for_padding, padding)))

    def _read_pdo_map_from_slave(
        self,
        pdo_map_class: type[PDO_MAP_TYPE],
        map_obj: Union[str, CanOpenObject],
        subnode: int,
        buffer_size: Optional[int],
    ) -> PDO_MAP_TYPE:
        """Record the map read request and fail, since reads are not exercised."""
        self.calls.append(("read_map", (pdo_map_class, map_obj, subnode, buffer_size)))
        raise NotImplementedError("Reading PDO maps is not used by these helpers.")

    def _write_raw(self, reg: Register, data: bytes, **kwargs: object) -> None:  # ruff: ignore[unused-method-argument]
        """Record the raw register write."""
        self.writes.append((reg.identifier, data))

    def _read_raw(self, reg: Register, **kwargs: object) -> bytes:  # ruff: ignore[unused-method-argument]
        """Return a zeroed four-byte register value."""
        return b"\x00" * 4
