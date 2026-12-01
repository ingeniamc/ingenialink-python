"""Servo access over the SDCP protocol."""

from collections.abc import Sequence
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Optional, Union, cast

from typing_extensions import override

from ingenialink.constants import SDCP_MAX_WRITE_SIZE
from ingenialink.dictionary import Interface
from ingenialink.ethernet.register import SDCPRegister
from ingenialink.ethernet.tsn.servo import TSNServoBase
from ingenialink.exceptions import ILError, ILIOError, ILStateError
from ingenialink.pdo import PDO_MAP_TYPE, PDOMap, PDOServo, RPDOMap, TPDOMap
from ingenialink.servo import Servo

from .connection import DEFAULT_SDCP_PORT, SDCPConnection
from .messages import (
    SDCPReadRequest,
    SDCPReadResponse,
    SDCPReadResponseError,
    SDCPWriteRequest,
    SDCPWriteResponse,
    SDCPWriteResponseError,
)

if TYPE_CHECKING:
    from ingenialink.canopen.register import CanopenRegister
    from ingenialink.dictionary import CanOpenObject


class SDCPServo(PDOServo, TSNServoBase):
    """SDCP Servo instance.

    PDO mapping support is experimental: the firmware does not implement PDOs yet. Maps are
    written and read entry by entry, following CiA 301. The PDO object UIDs and the cyclic mode
    and watchdog registers are provisional until the firmware defines them. There is no cyclic
    PDO exchange over SDCP yet.

    Args:
        target: IPv6 address of the SDCP device.
        interface: Network interface in the same format as
            :func:`ingenialink.ethernet.tsn.ipv6_discovery.discover_ipv6_devices`.
        dictionary_path: Path to the dictionary.
        connection_timeout: Timeout in seconds for SDCP requests and responses.
        servo_status_listener: Toggle the listener of the servo for
            its status, errors, faults, etc.
        disconnect_callback: Callback function to be called when the servo is disconnected.

    """

    interface = Interface.SDCP
    MAX_WRITE_SIZE = SDCP_MAX_WRITE_SIZE
    """Maximum bytes of disturbance data sent in each SDCP Write request."""

    _CONNECTION_TIMEOUT_S = 1.0
    _INITIAL_TRANSACTION_ID = 0x0000
    _MAX_TRANSACTION_ID = 0xFFFF

    # Provisional PDO objects: the CoE ones are assumed until the firmware defines them
    RPDO_ASSIGN_TOTAL_UID = "ETG_COMMS_RPDO_ASSIGN_TOTAL"
    RPDO_ASSIGN_FIRST_UID = "ETG_COMMS_RPDO_ASSIGN_1"
    TPDO_ASSIGN_TOTAL_UID = "ETG_COMMS_TPDO_ASSIGN_TOTAL"
    TPDO_ASSIGN_FIRST_UID = "ETG_COMMS_TPDO_ASSIGN_1"
    DEFAULT_RPDO_MAP = "ETG_COMMS_RPDO_MAP1"
    DEFAULT_TPDO_MAP = "ETG_COMMS_TPDO_MAP1"

    # Provisional registers: None until the firmware defines them
    _CYCLIC_MODE_UID: ClassVar[Optional[str]] = None
    _CYCLIC_MODE_ENABLED_VALUE: ClassVar[int] = 1
    _CYCLIC_MODE_DISABLED_VALUE: ClassVar[int] = 0
    _PDO_WATCHDOG_UID: ClassVar[Optional[str]] = None
    _SECONDS_TO_MS_CONVERSION_FACTOR: ClassVar[int] = 1000
    _SUB_BYTE_PDO_ITEMS_SUPPORTED: ClassVar[bool] = False

    _missing_pdo_uids: Optional[tuple[str, ...]] = None

    def __init__(
        self,
        target: str,
        interface: str,
        dictionary_path: str,
        connection_timeout: float = _CONNECTION_TIMEOUT_S,
        servo_status_listener: bool = False,
        disconnect_callback: Optional[Callable[[Servo], None]] = None,
    ) -> None:
        super().__init__(
            target, dictionary_path, servo_status_listener, disconnect_callback=disconnect_callback
        )
        self._connection = self._create_connection(target, interface, connection_timeout)
        self._transaction_id = self._INITIAL_TRANSACTION_ID
        self._request_lock = Lock()
        self._disconnected = False
        self._is_cyclic_mode_enabled = False

    def _create_connection(
        self,
        target: str,
        interface: str,
        connection_timeout: float,
    ) -> SDCPConnection:
        """Create the fixed-port connection used by physical SDCP servos.

        Returns:
            Connection to the physical SDCP servo.
        """
        return SDCPConnection(target, interface, connection_timeout, DEFAULT_SDCP_PORT)

    def disconnect(self) -> None:
        """Close the SDCP connection and publish the disconnection event."""
        if self._disconnected:
            return
        self._connection.close()
        self._disconnected = True
        self._disconnect_event_publisher.notify(self)

    def _write_raw(self, reg: SDCPRegister, data: bytes, **_kwargs: Any) -> None:  # type: ignore[override]
        """Write raw register bytes through SDCP.

        Args:
            reg: Register to write.
            data: Raw register bytes to write.

        Raises:
            ILIOError: If the SDCP write fails or the response is unexpected.

        """
        with self._request_lock:
            request = SDCPWriteRequest(self._next_transaction_id(), reg.idx, reg.subidx, data)
            response = self._connection.request(request)
            if isinstance(response, SDCPWriteResponseError):
                raise ILIOError(f"SDCP write failed with error code 0x{response.error_code:04X}")
            if not isinstance(response, SDCPWriteResponse):
                raise ILIOError(f"Unexpected SDCP write response: {response}")

    def _read_raw(self, reg: SDCPRegister, **_kwargs: Any) -> bytes:  # type: ignore[override]
        """Read raw register bytes through SDCP.

        Args:
            reg: Register to read.

        Returns:
            Raw register bytes.

        Raises:
            ILIOError: If the SDCP read fails or the response is unexpected.

        """
        with self._request_lock:
            request = SDCPReadRequest(self._next_transaction_id(), reg.idx, reg.subidx)
            response = self._connection.request(request)
            if isinstance(response, SDCPReadResponseError):
                raise ILIOError(f"SDCP read failed with error code 0x{response.error_code:04X}")
            if not isinstance(response, SDCPReadResponse):
                raise ILIOError(f"Unexpected SDCP read response: {response}")
            return response.value

    def _next_transaction_id(self) -> int:
        """Return the next transaction ID for SDCP requests."""
        transaction_id = self._transaction_id
        self._transaction_id = (transaction_id + 1) & self._MAX_TRANSACTION_ID
        return transaction_id

    @property
    def is_cyclic_mode_enabled(self) -> bool:
        """Whether this client has enabled the cyclic mode and not disabled it since.

        Returns:
            True if the cyclic mode is enabled, False otherwise.
        """
        return self._is_cyclic_mode_enabled

    def enable_cyclic_mode(self) -> None:
        """Enable the cyclic mode, which blocks PDO mapping changes until it is disabled.

        Raises:
            NotImplementedError: If the PDO support or the cyclic mode register is not defined.
        """
        self.write(self._get_cyclic_mode_uid(), self._CYCLIC_MODE_ENABLED_VALUE, subnode=0)
        self._is_cyclic_mode_enabled = True

    def disable_cyclic_mode(self) -> None:
        """Disable the cyclic mode, which allows PDO mapping changes again.

        Raises:
            NotImplementedError: If the PDO support or the cyclic mode register is not defined.
        """
        self.write(self._get_cyclic_mode_uid(), self._CYCLIC_MODE_DISABLED_VALUE, subnode=0)
        self._is_cyclic_mode_enabled = False

    def _get_cyclic_mode_uid(self) -> str:
        """Return the UID of the cyclic mode register.

        Returns:
            UID of the cyclic mode register.

        Raises:
            NotImplementedError: If the PDO support or the cyclic mode register is not defined.
        """
        self._check_pdo_support()
        if self._CYCLIC_MODE_UID is None:
            raise NotImplementedError("The SDCP register of the cyclic mode is not defined yet.")
        return self._CYCLIC_MODE_UID

    def _get_pdo_watchdog_uid(self) -> str:
        """Return the UID of the PDO watchdog register.

        Returns:
            UID of the PDO watchdog register.

        Raises:
            NotImplementedError: If the PDO support or the PDO watchdog register is not defined.
        """
        self._check_pdo_support()
        if self._PDO_WATCHDOG_UID is None:
            raise NotImplementedError("The SDCP register of the PDO watchdog is not defined yet.")
        return self._PDO_WATCHDOG_UID

    def _check_pdo_support(self) -> None:
        """Check that the dictionary defines the PDO objects of the servo.

        Raises:
            NotImplementedError: If any of the required PDO objects is missing.
        """
        if self._missing_pdo_uids is None:
            self._missing_pdo_uids = self._find_missing_pdo_uids()
        if self._missing_pdo_uids:
            raise NotImplementedError(
                f"The dictionary of the drive does not have the PDO objects "
                f"{', '.join(self._missing_pdo_uids)}: its firmware does not support PDOs yet."
            )

    def _find_missing_pdo_uids(self) -> tuple[str, ...]:
        """Return the required PDO UIDs that the dictionary does not define.

        Returns:
            UIDs of the required PDO objects missing from the dictionary.
        """
        communication_objects = self.dictionary.items.get(0, {})
        available_uids = set(communication_objects) | {
            register.identifier
            for pdo_object in communication_objects.values()
            for register in pdo_object.registers
        }
        return tuple(
            getattr(self, uid)
            for uid in self._REQUIRED_PDO_UIDS
            if getattr(self, uid) not in available_uids
        )

    @override
    def check_servo_is_in_preoperational_state(self) -> None:
        self._check_pdo_support()
        if self._is_cyclic_mode_enabled:
            raise ILStateError(
                "The PDO mapping can not be modified while the cyclic mode is enabled."
            )

    @override
    def check_safe_pdo_configuration(self) -> bool:
        return True

    @override
    def set_pdo_map_to_slave(self, rpdo_maps: list[RPDOMap], tpdo_maps: list[TPDOMap]) -> None:
        self._check_pdo_support()
        super().set_pdo_map_to_slave(rpdo_maps, tpdo_maps)

    @override
    def set_pdo_watchdog_time(self, timeout: float) -> None:
        self.write(
            self._get_pdo_watchdog_uid(),
            round(timeout * self._SECONDS_TO_MS_CONVERSION_FACTOR),
            subnode=0,
        )

    @override
    def get_pdo_watchdog_time(self) -> float:
        value = self.read(self._get_pdo_watchdog_uid(), subnode=0)
        if not isinstance(value, (int, float)):
            raise ILError(f"Unexpected PDO watchdog value: {value!r}")
        return value / self._SECONDS_TO_MS_CONVERSION_FACTOR

    @override
    def _write_pdo_assignment(
        self, pdo_maps: Sequence[PDOMap], total_uid: str, first_uid: str
    ) -> None:
        self._check_pdo_support()
        self._check_pdo_items_size(pdo_maps)
        first_entry = cast("CanopenRegister", self.dictionary.get_register(first_uid, axis=0))
        assign_entries = [
            register
            for register in self.dictionary.get_object_by_index(first_entry.idx).registers
            if register.subidx >= first_entry.subidx
        ]
        if len(pdo_maps) > len(assign_entries):
            raise ILError(
                f"Cannot assign {len(pdo_maps)} PDO maps: only {len(assign_entries)} "
                "assign entries are available."
            )
        map_indexes: list[int] = []
        for pdo_map in pdo_maps:
            if pdo_map.map_register_index is None:
                raise ValueError("To assign the PDOMap, the map_register_index must be set.")
            map_indexes.append(pdo_map.map_register_index)
            if pdo_map.is_editable and pdo_map.is_dirty:
                self._get_pdo_map_entries(pdo_map)

        self.write(total_uid, 0, subnode=0)
        for pdo_map, map_index, assign_entry in zip(pdo_maps, map_indexes, assign_entries):
            if pdo_map.is_editable and pdo_map.is_dirty:
                pdo_map.write_to_slave()
            self.write(assign_entry, map_index)
        if pdo_maps:
            self.write(total_uid, len(pdo_maps), subnode=0)

    @override
    def _write_pdo_map(
        self, pdo_map: PDOMap, max_pdo_items_for_padding: Optional[int], padding: bool
    ) -> None:
        self._check_pdo_items_size([pdo_map])
        count_register, entry_registers = self._get_pdo_map_entries(pdo_map)
        if padding:
            max_pdo_items_for_padding = len(entry_registers)
        if max_pdo_items_for_padding is not None and max_pdo_items_for_padding > len(
            entry_registers
        ):
            raise ILError(
                f"Cannot pad the PDO map to {max_pdo_items_for_padding} items: "
                f"only {len(entry_registers)} entries are available."
            )
        mappings = [item.register_mapping for item in pdo_map.items]
        unused_items = max(0, (max_pdo_items_for_padding or 0) - len(mappings))
        self.write(count_register, 0)
        for entry, mapping in zip(entry_registers, mappings + [0] * unused_items):
            self.write(entry, mapping)
        if mappings:
            self.write(count_register, len(mappings))

    @override
    def _read_pdo_map_from_slave(
        self,
        pdo_map_class: type[PDO_MAP_TYPE],
        map_obj: Union[str, "CanOpenObject"],
        subnode: int,
        buffer_size: Optional[int],
    ) -> PDO_MAP_TYPE:
        self._check_pdo_support()
        if isinstance(map_obj, str):
            map_obj = self.dictionary.get_object(map_obj, subnode)
        count_register, entry_registers = self._split_map_object(map_obj)
        n_items = self.read(count_register)
        if not isinstance(n_items, int) or not 0 <= n_items <= len(entry_registers):
            raise ILError(f"Invalid number of items in PDO map 0x{map_obj.idx:04X}: {n_items!r}")
        mappings: list[int] = []
        for entry in entry_registers[:n_items]:
            mapping = self.read(entry)
            if not isinstance(mapping, int):
                raise ILError(f"Invalid entry in PDO map 0x{map_obj.idx:04X}: {mapping!r}")
            mappings.append(mapping)
        return pdo_map_class.from_register_mappings(
            mappings, map_obj, self.dictionary, is_dirty=False
        )

    def _split_map_object(
        self, map_object: "CanOpenObject"
    ) -> tuple["CanopenRegister", list["CanopenRegister"]]:
        """Split a PDO map object into its count register and its entry registers.

        Args:
            map_object: CanOpen object of the PDO map.

        Returns:
            The count register and the entry registers, in order.

        Raises:
            ILError: If the map object has no entries.
        """
        count_register, *entry_registers = map_object.registers
        if not entry_registers:
            raise ILError(f"PDO map 0x{map_object.idx:04X} has no entries.")
        return count_register, entry_registers

    def _get_pdo_map_entries(
        self, pdo_map: PDOMap
    ) -> tuple["CanopenRegister", list["CanopenRegister"]]:
        """Get the count register and the entry registers of a PDO map, checking that its items fit.

        Args:
            pdo_map: PDO map to write.

        Returns:
            The count register and the entry registers of the map object, in order.

        Raises:
            ValueError: If the map_register_index is not set.
            ILError: If the map has more items than entries.
        """
        if pdo_map.map_register_index is None:
            raise ValueError(
                "To write the PDOMap to the slave, the map_register_index must be set."
            )
        map_object = pdo_map.map_object
        if map_object is None:
            map_object = self.dictionary.get_object_by_index(pdo_map.map_register_index)
        count_register, entry_registers = self._split_map_object(map_object)
        if len(pdo_map.items) > len(entry_registers):
            raise ILError(
                f"PDO map 0x{map_object.idx:04X} has {len(entry_registers)} entries, "
                f"but {len(pdo_map.items)} items were given."
            )
        return count_register, entry_registers

    def _check_pdo_items_size(self, pdo_maps: Sequence[PDOMap]) -> None:
        """Check that the items of the PDO maps are byte-sized, unless sub-byte items are supported.

        Args:
            pdo_maps: PDO maps to check.

        Raises:
            ILError: If an item is not byte-sized and sub-byte items are not supported.
        """
        if self._SUB_BYTE_PDO_ITEMS_SUPPORTED:
            return
        for pdo_map in pdo_maps:
            for item in pdo_map.items:
                if item.size_bits % 8:
                    raise ILError(
                        f"PDO item {item.register.identifier} is {item.size_bits} bits long. "
                        "The bit order of sub-byte PDO items is not defined for SDCP yet."
                    )
