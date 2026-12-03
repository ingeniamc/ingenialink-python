"""Servo access over the SDCP protocol."""

from collections.abc import Sequence
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Optional, Union, cast

from typing_extensions import override

from ingenialink.constants import SDCP_MAX_WRITE_SIZE
from ingenialink.dictionary import Interface
from ingenialink.ethernet.register import SDCPRegister
from ingenialink.ethernet.tsn.process_data import ProcessDataChannelConfig
from ingenialink.ethernet.tsn.servo import TSNServoBase
from ingenialink.exceptions import ILError, ILIOError, ILPDOExchangeError, ILStateError
from ingenialink.pdo import PDO_MAP_TYPE, PDOMap, PDOServo
from ingenialink.servo import Servo

from .connection import DEFAULT_SDCP_PORT, SDCPConnection, resolve_ipv6_scope_id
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


@dataclass(frozen=True)
class SDCPProcessDataPorts:
    """UDP ports of the cyclic process data channel of an SDCP servo.

    Args:
        remote: UDP port of the drive.
        local: UDP port the host binds to. ``0`` selects an ephemeral port.
    """

    remote: int
    local: int = 0


class SDCPServoBase(TSNServoBase):
    """SDCP servo connection and register access, without PDO support.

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
        self._interface = interface
        self._connection = self._create_connection(target, interface, connection_timeout)
        self._transaction_id = self._INITIAL_TRANSACTION_ID
        self._request_lock = Lock()
        self._disconnected = False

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


class SDCPServo(SDCPServoBase, PDOServo):
    """SDCP Servo instance with PDO support.

    The constructor takes the same arguments as :class:`SDCPServoBase`.
    """

    # Provisional PDO objects: the CoE ones are assumed until the firmware defines them
    rpdo_assign_total_uid = "ETG_COMMS_RPDO_ASSIGN_TOTAL"
    rpdo_assign_first_uid = "ETG_COMMS_RPDO_ASSIGN_1"
    tpdo_assign_total_uid = "ETG_COMMS_TPDO_ASSIGN_TOTAL"
    tpdo_assign_first_uid = "ETG_COMMS_TPDO_ASSIGN_1"
    default_rpdo_map = "ETG_COMMS_RPDO_MAP1"
    default_tpdo_map = "ETG_COMMS_TPDO_MAP1"

    # Provisional registers: None until the firmware defines them
    _CYCLIC_MODE_UID: ClassVar[Optional[str]] = None
    _CYCLIC_MODE_ENABLED_VALUE: ClassVar[int] = 1
    _CYCLIC_MODE_DISABLED_VALUE: ClassVar[int] = 0
    _PDO_WATCHDOG_UID: ClassVar[Optional[str]] = None
    _SUB_BYTE_PDO_ITEMS_SUPPORTED: ClassVar[bool] = False

    # Provisional process data port: None until the firmware defines it
    _PROCESS_DATA_REMOTE_PORT: ClassVar[Optional[int]] = None
    _PROCESS_DATA_LOCAL_PORT: ClassVar[int] = 0

    def __init__(
        self,
        target: str,
        interface: str,
        dictionary_path: str,
        connection_timeout: float = SDCPServoBase._CONNECTION_TIMEOUT_S,
        servo_status_listener: bool = False,
        disconnect_callback: Optional[Callable[[Servo], None]] = None,
    ) -> None:
        super().__init__(
            target,
            interface,
            dictionary_path,
            connection_timeout,
            servo_status_listener,
            disconnect_callback,
        )
        self._process_data_ports_override: Optional[SDCPProcessDataPorts] = None
        self._pdo_output: bytes = b""
        self._pdo_input: Optional[bytes] = None

    @property
    def process_data_ports(self) -> SDCPProcessDataPorts:
        """UDP ports of the cyclic process data channel.

        Returns the ports set with the setter or, if none were set, the defaults defined by the
        class.

        Returns:
            The process data ports.

        Raises:
            NotImplementedError: If no ports were set and the remote port is not defined.
        """
        if self._process_data_ports_override is not None:
            return self._process_data_ports_override
        if self._PROCESS_DATA_REMOTE_PORT is None:
            raise NotImplementedError("The SDCP process data port is not defined yet.")
        return SDCPProcessDataPorts(self._PROCESS_DATA_REMOTE_PORT, self._PROCESS_DATA_LOCAL_PORT)

    @process_data_ports.setter
    def process_data_ports(self, ports: SDCPProcessDataPorts) -> None:
        """Set the UDP ports of the cyclic process data channel.

        Args:
            ports: The process data ports.

        Raises:
            ValueError: If a port is outside the 0-65535 range, or the remote port is 0.
        """
        if not 1 <= ports.remote <= 65_535:
            raise ValueError(f"remote port must be between 1 and 65535, got {ports.remote}")
        if not 0 <= ports.local <= 65_535:
            raise ValueError(f"local port must be between 0 and 65535, got {ports.local}")
        self._process_data_ports_override = ports

    def _build_process_data_config(self) -> ProcessDataChannelConfig:
        """Build the configuration of the cyclic process data channel.

        Returns:
            Configuration of the process data channel.

        Raises:
            ILError: If the target is not an IPv6 address string.
        """
        ports = self.process_data_ports
        address = self.target
        if not isinstance(address, str):
            raise ILError(f"SDCP servos need an IPv6 address target, got {address!r}")
        return ProcessDataChannelConfig(
            remote_address=address,
            remote_port=ports.remote,
            interface_index=resolve_ipv6_scope_id(address, self._interface),
            command_size=self.rpdo_data_length_bytes,
            feedback_size=self.tpdo_data_length_bytes,
            local_port=ports.local,
        )

    def _enable_cyclic_mode_if_supported(self) -> bool:
        """Enable the cyclic mode when the drive defines the register for it.

        Returns:
            True if the cyclic mode was enabled, False if the register is not defined.
        """
        if self._CYCLIC_MODE_UID is None:
            return False
        self.enable_cyclic_mode()
        return True

    @override
    def generate_pdo_outputs(self) -> None:
        self._pdo_output = self._process_rpdo()

    def _get_pdo_output(self) -> bytes:
        """Return the last generated RPDO data to send to the drive."""
        return self._pdo_output

    def _set_pdo_input(self, data: bytes) -> None:
        """Store the TPDO data received from the drive until it is processed."""
        self._pdo_input = data

    def _clear_pdo_buffers(self) -> None:
        """Discard the RPDO and TPDO data buffers."""
        self._pdo_output = b""
        self._pdo_input = None

    @override
    def process_pdo_inputs(self) -> None:
        input_data = self._pdo_input
        if input_data is None or len(input_data) != self.tpdo_data_length_bytes:
            received = None if input_data is None else len(input_data)
            raise ILPDOExchangeError(
                f"Expected {self.tpdo_data_length_bytes} bytes of TPDO data, received {received}."
            )
        try:
            self._process_tpdo(input_data)
        finally:
            self._pdo_input = None

    @property
    def is_cyclic_mode_enabled(self) -> bool:
        """Whether the drive has the cyclic mode enabled.

        Returns:
            True if the cyclic mode is enabled, False otherwise.

        Raises:
            NotImplementedError: If the cyclic mode register is not defined.
        """
        value = self.read(self._get_cyclic_mode_uid(), subnode=0)
        return value == self._CYCLIC_MODE_ENABLED_VALUE

    def enable_cyclic_mode(self) -> None:
        """Enable the cyclic mode, which blocks PDO mapping changes until it is disabled.

        Raises:
            NotImplementedError: If the cyclic mode register is not defined.
        """
        self.write(self._get_cyclic_mode_uid(), self._CYCLIC_MODE_ENABLED_VALUE, subnode=0)

    def disable_cyclic_mode(self) -> None:
        """Disable the cyclic mode, which allows PDO mapping changes again.

        Raises:
            NotImplementedError: If the cyclic mode register is not defined.
        """
        self.write(self._get_cyclic_mode_uid(), self._CYCLIC_MODE_DISABLED_VALUE, subnode=0)

    def _get_cyclic_mode_uid(self) -> str:
        """Return the UID of the cyclic mode register.

        Returns:
            UID of the cyclic mode register.

        Raises:
            NotImplementedError: If the cyclic mode register is not defined.
        """
        if self._CYCLIC_MODE_UID is None:
            raise NotImplementedError("The SDCP register of the cyclic mode is not defined yet.")
        return self._CYCLIC_MODE_UID

    def _get_pdo_watchdog_uid(self) -> str:
        """Return the UID of the PDO watchdog register.

        Returns:
            UID of the PDO watchdog register.

        Raises:
            NotImplementedError: If the PDO watchdog register is not defined.
        """
        if self._PDO_WATCHDOG_UID is None:
            raise NotImplementedError("The SDCP register of the PDO watchdog is not defined yet.")
        return self._PDO_WATCHDOG_UID

    @override
    def check_pdo_mapping_can_be_modified(self) -> None:
        # Without a cyclic mode register, the drive cannot block PDO mapping changes.
        if self._CYCLIC_MODE_UID is None:
            return
        if self.is_cyclic_mode_enabled:
            raise ILStateError(
                "The PDO mapping can not be modified while the cyclic mode is enabled."
            )

    @override
    def validate_pdo_config(self) -> bool:
        # SDCP has no safe PDO maps yet, so a safe dictionary cannot be confirmed as configured.
        # Returning False (not raising) keeps the PDO exception handler from being interrupted.
        return not self.dictionary.is_safe

    @override
    def set_pdo_watchdog_time(self, timeout: float) -> None:
        self.write(
            self._get_pdo_watchdog_uid(),
            round(timeout * self.SECONDS_TO_MS_CONVERSION_FACTOR),
            subnode=0,
        )

    @override
    def get_pdo_watchdog_time(self) -> float:
        value = self.read(self._get_pdo_watchdog_uid(), subnode=0)
        if not isinstance(value, (int, float)):
            raise ILError(f"Unexpected PDO watchdog value: {value!r}")
        return value / self.SECONDS_TO_MS_CONVERSION_FACTOR

    @override
    def _write_pdo_assignment(
        self, pdo_maps: Sequence[PDOMap], total_uid: str, first_uid: str
    ) -> None:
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
        map_indexes = [self._get_map_register_index(pdo_map) for pdo_map in pdo_maps]
        for pdo_map in pdo_maps:
            if pdo_map.is_editable and pdo_map.is_dirty:
                _, entry_registers = self._get_pdo_map_entries(pdo_map)
                self._check_pdo_map_fits(pdo_map, entry_registers)

        for pdo_map in pdo_maps:
            if pdo_map.is_editable and pdo_map.is_dirty:
                pdo_map.write_to_slave()
        self.write(total_uid, 0, subnode=0)
        for map_index, assign_entry in zip(map_indexes, assign_entries):
            self.write(assign_entry, map_index)
        if pdo_maps:
            self.write(total_uid, len(pdo_maps), subnode=0)

    @override
    def _write_pdo_map(
        self, pdo_map: PDOMap, max_pdo_items_for_padding: Optional[int], padding: bool
    ) -> None:
        self._check_pdo_items_size([pdo_map])
        count_register, entry_registers = self._get_pdo_map_entries(pdo_map)
        self._check_pdo_map_fits(pdo_map, entry_registers)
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
        # SDCP reads each entry on its own, so buffer_size does not apply.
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

    def _get_map_register_index(self, pdo_map: PDOMap) -> int:
        """Get the register index of a PDO map.

        Args:
            pdo_map: PDO map to get the index of.

        Returns:
            The map_register_index of the PDO map.

        Raises:
            ValueError: If the map_register_index is not set.
        """
        if pdo_map.map_register_index is None:
            raise ValueError("The map_register_index of the PDOMap must be set.")
        return pdo_map.map_register_index

    def _get_pdo_map_entries(
        self, pdo_map: PDOMap
    ) -> tuple["CanopenRegister", list["CanopenRegister"]]:
        """Get the count register and the entry registers of a PDO map.

        Args:
            pdo_map: PDO map to resolve.

        Returns:
            The count register and the entry registers, in order.

        Raises:
            ValueError: If the map_register_index is not set.
        """
        map_register_index = self._get_map_register_index(pdo_map)
        map_object = pdo_map.map_object
        if map_object is None:
            map_object = self.dictionary.get_object_by_index(map_register_index)
        return self._split_map_object(map_object)

    def _check_pdo_map_fits(
        self, pdo_map: PDOMap, entry_registers: list["CanopenRegister"]
    ) -> None:
        """Check that the items of a PDO map fit in its entry registers.

        Args:
            pdo_map: PDO map to check.
            entry_registers: Entry registers of the PDO map object.

        Raises:
            ILError: If the map has more items than entries.
        """
        if len(pdo_map.items) > len(entry_registers):
            raise ILError(
                f"PDO map 0x{pdo_map.map_register_index:04X} has {len(entry_registers)} entries, "
                f"but {len(pdo_map.items)} items were given."
            )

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
