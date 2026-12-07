from collections.abc import Sequence
from typing import Optional

from ingenialink.dictionary import CanOpenObject, Interface
from ingenialink.pdo import PDO_MAP_TYPE, PDOMap, PDOServo
from ingenialink.register import Register
from tests.resources.ethercat import TEST_DICT_ETHERCAT


class RecordingPDOServo(PDOServo):
    """Minimal protocol-agnostic PDO servo that records every hook call."""

    interface = Interface.ECAT
    rpdo_assign_total_uid = "ETG_COMMS_RPDO_ASSIGN_TOTAL"
    rpdo_assign_first_uid = "ETG_COMMS_RPDO_ASSIGN_1"
    tpdo_assign_total_uid = "ETG_COMMS_TPDO_ASSIGN_TOTAL"
    tpdo_assign_first_uid = "ETG_COMMS_TPDO_ASSIGN_1"
    default_rpdo_map = "ETG_COMMS_RPDO_MAP1"
    default_tpdo_map = "ETG_COMMS_TPDO_MAP1"

    def __init__(self, dictionary_path: str = TEST_DICT_ETHERCAT) -> None:
        """Create the servo with empty call records and permissive flags."""
        self.calls: list[tuple[str, object]] = []
        self.writes: list[tuple[str, bytes]] = []
        self.mapping_allowed = True
        self.safe_pdo_configuration = True
        self.read_mappings: list[int] = []
        super().__init__(1, dictionary_path)

    def check_pdo_mapping_can_be_modified(self) -> None:
        """Record the PREOP check and fail when mapping is disabled."""
        self.calls.append(("check_mapping", None))
        if not self.mapping_allowed:
            raise RuntimeError("Mapping is not allowed in this state.")

    def validate_pdo_config(self) -> bool:
        """Record the PDO config validation.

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

    def _read_pdo_register_mappings(
        self,
        pdo_map_class: type[PDO_MAP_TYPE],
        map_obj: CanOpenObject,
        subnode: int,
        buffer_size: Optional[int],
    ) -> list[int]:
        """Record the mappings read request and return the configured register mappings.

        Returns:
            The register mappings configured on the servo.
        """
        self.calls.append(("read_mappings", (pdo_map_class, map_obj, subnode, buffer_size)))
        return self.read_mappings

    def _write_raw(self, reg: Register, data: bytes, **kwargs: object) -> None:  # ruff: ignore[unused-method-argument]
        """Record the raw register write."""
        self.writes.append((reg.identifier, data))

    def _read_raw(self, reg: Register, **kwargs: object) -> bytes:  # ruff: ignore[unused-method-argument]
        """Return a zeroed four-byte register value."""
        return b"\x00" * 4
