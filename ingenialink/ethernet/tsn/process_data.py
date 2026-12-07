"""Process data transport and backends for cyclic PDO exchange over UDP/IPv6."""

import ipaddress
import selectors
import socket
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Generic, Optional, TypeVar

import ingenialogger
from typing_extensions import override

from ingenialink.exceptions import ILError, ILPDOExchangeError
from ingenialink.pdo import PDOServo

if TYPE_CHECKING:
    from ingenialink.tsn.diagnostics import BackendDiagnostics

try:
    from ingenialink.tsn import _native

    _NATIVE_IMPORT_ERROR: "ImportError | None" = None
except ImportError as error:
    _NATIVE_IMPORT_ERROR = error

logger = ingenialogger.get_logger(__name__)

ProcessDataServoT = TypeVar("ProcessDataServoT", bound=PDOServo)

MAX_DATAGRAM_SIZE = 65_535


@dataclass(frozen=True)
class ProcessDataChannelConfig:
    """Endpoint configuration of a process data channel.

    Args:
        remote_address: IPv6 address of the drive.
        remote_port: UDP port of the drive.
        interface_index: Index of the network interface used to reach the drive.
        command_size: Size in bytes of the commands (RPDO data) sent to the drive.
        feedback_size: Size in bytes of the feedback (TPDO data) received from the drive.
        local_address: IPv6 address the host socket is bound to.
        local_port: UDP port the host socket is bound to. ``0`` selects an ephemeral port.

    Raises:
        ValueError: If any address, port or size is invalid.
    """

    remote_address: str
    remote_port: int
    interface_index: int
    command_size: int
    feedback_size: int
    local_address: str = "::"
    local_port: int = 0

    def __post_init__(self) -> None:
        """Validate the endpoint and the sizes.

        Raises:
            ValueError: If an address, port or size is invalid.
        """
        for field_name, address in (
            ("remote_address", self.remote_address),
            ("local_address", self.local_address),
        ):
            try:
                parsed_address = ipaddress.IPv6Address(address)
            except ValueError as error:
                raise ValueError(
                    f"{field_name} is not a valid IPv6 address: {address!r}"
                ) from error
            if parsed_address.is_link_local and self.interface_index == 0:
                raise ValueError(f"{field_name} is link-local and needs a non-zero interface_index")

        if not 1 <= self.remote_port <= 65_535:
            raise ValueError(f"remote_port must be between 1 and 65535, got {self.remote_port}")
        if not 0 <= self.local_port <= 65_535:
            raise ValueError(f"local_port must be between 0 and 65535, got {self.local_port}")
        for field_name, size in (
            ("command_size", self.command_size),
            ("feedback_size", self.feedback_size),
        ):
            if size <= 0:
                raise ValueError(f"{field_name} must be positive, got {size}")


class PDOBackend(Enum):
    """Transport used to exchange the cyclic process data with the drives."""

    BEST_EFFORT = "best_effort"
    NATIVE_TSN = "native_tsn"


@dataclass(frozen=True)
class NativeTSNOptions:
    """Tuning options for the native TSN PDO backend.

    Args:
        cycle_period_s: Cycle period in seconds. ``None`` uses the refresh rate of the manager.
        receive_timeout_s: Time in seconds to wait for feedback. ``None`` uses the cycle period.
        tx_offset_s: Offset in seconds from the start of the cycle to the transmission.
        hw_tx_timestamping: Whether to use hardware transmit timestamping.

    Raises:
        ValueError: If a time option is not positive, or ``tx_offset_s`` is negative.
    """

    cycle_period_s: Optional[float] = None
    receive_timeout_s: Optional[float] = None
    tx_offset_s: float = 0.0
    hw_tx_timestamping: bool = False

    def __post_init__(self) -> None:
        """Validate the time options.

        Raises:
            ValueError: If a time option is not positive or ``tx_offset_s`` is negative.
        """
        for field_name, value in (
            ("cycle_period_s", self.cycle_period_s),
            ("receive_timeout_s", self.receive_timeout_s),
        ):
            if value is not None and value <= 0:
                raise ValueError(f"{field_name} must be positive, got {value}")
        if self.tx_offset_s < 0:
            raise ValueError(f"tx_offset_s must not be negative, got {self.tx_offset_s}")


@dataclass(frozen=True)
class ProcessDataExchangeResult(Generic[ProcessDataServoT]):
    """Outcome of one process data exchange cycle.

    ``failed`` contains the servos whose feedback failure is fatal according to the
    backend policy (D6). A servo that is neither in ``feedback`` nor in ``failed`` is only
    valid in an asynchronous backend such as the native one, and means that no new
    feedback snapshot was available in this call. Therefore ``failed == ()`` does not
    imply that every servo is in ``feedback``.

    Attributes:
        feedback: New and valid feedback obtained in this exchange.
        failed: Servos whose feedback failure is fatal.
    """

    feedback: Mapping[ProcessDataServoT, bytes]
    failed: tuple[ProcessDataServoT, ...]


class ProcessDataBackend(ABC, Generic[ProcessDataServoT]):
    """Transport that exchanges the process data of several servos."""

    @abstractmethod
    def open(
        self,
        configs: Mapping[ProcessDataServoT, ProcessDataChannelConfig],
        initial_commands: Mapping[ProcessDataServoT, bytes],
    ) -> None:
        """Open the transport for every servo.

        Args:
            configs: Endpoint configuration of every servo.
            initial_commands: Commands to use before the first exchange.

        Raises:
            ILPDOExchangeError: If the transport cannot be opened. Anything opened is released.
        """

    @abstractmethod
    def exchange(
        self, commands: Mapping[ProcessDataServoT, bytes], timeout: float
    ) -> ProcessDataExchangeResult[ProcessDataServoT]:
        """Submit the latest commands and collect the available feedback.

        Blocking backends may run and wait for a process data cycle within this call.
        Free-running backends update the latest command available to their workers and
        return the feedback already received, without waiting for another cycle.

        Args:
            commands: Latest RPDO data of every drive.
            timeout: Maximum time in seconds to wait for the feedback. Free-running
                backends may ignore it, see :attr:`is_free_running`.

        Returns:
            The feedback available and the servos that failed.

        Raises:
            ILPDOExchangeError: If the transport or the worker fails.
        """

    @abstractmethod
    def close(self) -> None:
        """Release the transport. It is idempotent.

        Raises:
            ILPDOExchangeError: If a resource could not be released. Everything is released anyway.
        """

    @property
    @abstractmethod
    def is_free_running(self) -> bool:
        """Whether the backend runs its own cycle, so :meth:`exchange` never waits for it.

        The network uses it to decide how to wait for the first feedback after opening.
        """


class UDPProcessDataChannel:
    """UDP/IPv6 socket of a single drive used for process data.

    Args:
        config: Endpoint configuration of the drive.
    """

    def __init__(self, config: ProcessDataChannelConfig) -> None:
        self._config = config
        self._socket: Optional[socket.socket] = None

    @property
    def endpoint(self) -> str:
        """Remote endpoint of the drive, for messages."""
        return f"[{self._config.remote_address}]:{self._config.remote_port}"

    @property
    def socket(self) -> socket.socket:
        """Socket of the channel.

        Raises:
            ILPDOExchangeError: If the channel is not open.
        """
        if self._socket is None:
            raise ILPDOExchangeError(f"The process data channel to {self.endpoint} is not open")
        return self._socket

    def open(self) -> None:
        """Create the non-blocking socket and bind it to the local endpoint.

        Raises:
            ILPDOExchangeError: If the socket cannot be opened. The socket is closed.
        """
        config = self._config
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            sock.setblocking(False)
            local_scope = 0 if config.local_address == "::" else config.interface_index
            sock.bind((config.local_address, config.local_port, 0, local_scope))
            sock.connect((config.remote_address, config.remote_port, 0, config.interface_index))
        except OSError as error:
            if sock is not None:
                sock.close()
            raise ILPDOExchangeError(
                f"Could not open the process data channel to {self.endpoint}: {error}"
            ) from error
        self._socket = sock

    def send(self, command: bytes) -> None:
        """Send one command to the drive.

        Args:
            command: RPDO data. Its size must match ``command_size``.

        Raises:
            ValueError: If the command size is not the configured one.
            ILPDOExchangeError: If the datagram cannot be sent completely.
        """
        if len(command) != self._config.command_size:
            raise ValueError(
                f"Expected a command of {self._config.command_size} bytes, got {len(command)}"
            )
        try:
            sent = self.socket.send(command)
        except OSError as error:
            raise ILPDOExchangeError(
                f"Could not send process data to {self.endpoint}: {error}"
            ) from error
        if sent != len(command):
            raise ILPDOExchangeError(
                f"Partial process data send to {self.endpoint}: {sent} of {len(command)} bytes"
            )

    def receive_feedback(self) -> Optional[bytes]:
        """Read one feedback datagram without blocking.

        Returns:
            The feedback, or ``None`` if nothing is pending or the size is not the expected one.

        Raises:
            ILPDOExchangeError: If the socket reports an error, such as an ICMP port unreachable.
        """
        try:
            payload = self.socket.recv(MAX_DATAGRAM_SIZE)
        except BlockingIOError:
            return None
        except OSError as error:
            raise ILPDOExchangeError(
                f"Could not receive process data from {self.endpoint}: {error}"
            ) from error
        if len(payload) != self._config.feedback_size:
            logger.debug(
                f"Discarded a {len(payload)} bytes datagram from {self.endpoint}; "
                f"expected {self._config.feedback_size} bytes"
            )
            return None
        return payload

    def discard_pending(self) -> int:
        """Drop every datagram waiting in the receive queue without blocking.

        Returns:
            Number of discarded datagrams.

        Raises:
            ILPDOExchangeError: If the socket reports an error.
        """
        discarded = 0
        while True:
            try:
                self.socket.recv(MAX_DATAGRAM_SIZE)
            except BlockingIOError:
                return discarded
            except OSError as error:
                raise ILPDOExchangeError(
                    f"Could not receive process data from {self.endpoint}: {error}"
                ) from error
            discarded += 1

    def close(self) -> None:
        """Close the socket. It is idempotent.

        Raises:
            ILPDOExchangeError: If the socket cannot be closed.
        """
        if self._socket is None:
            return
        sock, self._socket = self._socket, None
        try:
            sock.close()
        except OSError as error:
            raise ILPDOExchangeError(
                f"Could not close the process data channel to {self.endpoint}: {error}"
            ) from error


class BestEffortProcessDataBackend(ProcessDataBackend[ProcessDataServoT]):
    """Exchange process data with one UDP channel per drive, without a real-time guarantee.

    Each exchange sends to every drive and waits for their feedback with a single deadline.
    The feedback is only returned when every drive answered, so a group is always applied
    atomically.
    """

    def __init__(self) -> None:
        self._channels: dict[ProcessDataServoT, UDPProcessDataChannel] = {}
        self._is_open = False

    @property
    @override
    def is_free_running(self) -> bool:
        """Best-effort exchange sends and waits for one cycle on each call."""
        return False

    def open(
        self,
        configs: Mapping[ProcessDataServoT, ProcessDataChannelConfig],
        initial_commands: Mapping[ProcessDataServoT, bytes],
    ) -> None:
        """Open one channel per drive.

        The initial commands are not used: the first commands are sent by the first exchange.

        Args:
            configs: Endpoint configuration of every drive.
            initial_commands: Not used by this backend.

        Raises:
            ILPDOExchangeError: If the backend is already open or a channel cannot be opened.
                Channels already opened are released.
        """
        del initial_commands
        if self._is_open:
            raise ILPDOExchangeError("The best-effort process data backend is already open")
        try:
            for key, config in configs.items():
                channel = UDPProcessDataChannel(config)
                channel.open()
                self._channels[key] = channel
        except ILPDOExchangeError as error:
            self._close_channels()
            raise ILPDOExchangeError(
                f"Could not open the best-effort process data backend: {error}"
            ) from error
        self._is_open = True

    def exchange(
        self, commands: Mapping[ProcessDataServoT, bytes], timeout: float
    ) -> ProcessDataExchangeResult[ProcessDataServoT]:
        """Send one best-effort RPDO cycle and wait for all TPDO responses.

        Args:
            commands: RPDO data of every drive that was opened.
            timeout: Time in seconds shared by all the drives to answer.

        Returns:
            The complete feedback with no failures, or no feedback with the failed servos.

        Raises:
            ILPDOExchangeError: If the backend is not open or the transport fails.
        """
        if not self._is_open:
            raise ILPDOExchangeError("The best-effort process data backend is not open")
        deadline = time.monotonic() + timeout
        for key, channel in self._channels.items():
            self._prepare_for_cycle(channel)
            channel.send(commands[key])

        feedback: dict[ProcessDataServoT, bytes] = {}
        pending = set(self._channels)
        with selectors.DefaultSelector() as selector:
            for key, channel in self._channels.items():
                selector.register(channel.socket, selectors.EVENT_READ, data=key)
            while pending and (remaining := deadline - time.monotonic()) > 0:
                for event, _ in selector.select(remaining):
                    key = event.data
                    if key not in pending:
                        continue
                    payload = self._channels[key].receive_feedback()
                    if payload is None:
                        continue
                    feedback[key] = payload
                    pending.discard(key)
                    selector.unregister(event.fileobj)

        if pending:
            return ProcessDataExchangeResult(feedback={}, failed=tuple(pending))
        return ProcessDataExchangeResult(feedback=feedback, failed=())

    def close(self) -> None:
        """Close every channel in reverse order. It is idempotent."""
        self._is_open = False
        error = self._close_channels()
        if error is not None:
            raise error

    def _prepare_for_cycle(self, channel: UDPProcessDataChannel) -> None:
        # Feedback is answered once per RPDO, so stale datagrams are dropped before sending.
        # This is the only place that implements the freshness rule.
        channel.discard_pending()

    def _close_channels(self) -> Optional[ILPDOExchangeError]:
        first_error: Optional[ILPDOExchangeError] = None
        for key in reversed(list(self._channels)):
            channel = self._channels.pop(key)
            try:
                channel.close()
            except ILPDOExchangeError as error:
                if first_error is None:
                    first_error = error
        return first_error


# Guard time that the native worker reserves before each transmission, see TX_GUARD_NS in
# ingenialink/tsn/tsn_backend.c. The transmission offset must leave room for it in the cycle.
_TX_GUARD_NS = 300_000
_NATIVE_ERRORS = (ValueError, RuntimeError, MemoryError)


@dataclass
class _NativeChannel:
    backend: "_native._Backend"
    context: "_native._BackendRunningContext"
    last_diagnostics: "Optional[BackendDiagnostics]" = None


class NativeTSNProcessDataBackend(ProcessDataBackend[ProcessDataServoT]):
    """Exchange process data with one native TSN worker per drive.

    Each worker runs its own real-time cycle. ``exchange`` only publishes the current RPDO
    and collects the feedback that is already available, so it never blocks.
    """

    def __init__(
        self,
        cycle_period_s: float,
        receive_timeout_s: float,
        tx_offset_s: float,
        hw_tx_timestamping: bool,
    ) -> None:
        self._cycle_period_ns = round(cycle_period_s * 1e9)
        self._receive_timeout_ns = round(receive_timeout_s * 1e9)
        self._tx_offset_ns = round(tx_offset_s * 1e9)
        self._hw_tx_timestamping = hw_tx_timestamping
        self._channels: dict[ProcessDataServoT, _NativeChannel] = {}

    @property
    @override
    def is_free_running(self) -> bool:
        """The native workers run their own cycle and never block in :meth:`exchange`."""
        return True

    def open(
        self,
        configs: Mapping[ProcessDataServoT, ProcessDataChannelConfig],
        initial_commands: Mapping[ProcessDataServoT, bytes],
    ) -> None:
        """Start one native worker per drive, all or nothing.

        Args:
            configs: Endpoint configuration of every drive.
            initial_commands: RPDO data that each worker sends from the moment it starts. Its
                servos must match the servos of ``configs``.

        Raises:
            ILPDOExchangeError: If the backend is already open, the servos do not match, or a
                native worker cannot start. Workers already started are stopped. Errors that
                are not native are propagated as they are, after stopping the workers.
        """
        if self._channels:
            raise ILPDOExchangeError("The native TSN process data backend is already open")
        if configs.keys() != initial_commands.keys():
            raise ILPDOExchangeError(
                "The initial commands do not match the configured drives of the native TSN "
                "process data backend"
            )
        channels: dict[ProcessDataServoT, _NativeChannel] = {}
        try:
            for key, config in configs.items():
                backend = self._create_backend(config)
                context = backend.running(initial_commands[key])
                context.__enter__()
                # Registered before the diagnostics are read, so a failed read is rolled back.
                channel = _NativeChannel(backend=backend, context=context)
                channels[key] = channel
                channel.last_diagnostics = backend.diagnostics
        except BaseException as error:
            rollback_error = self._stop_channels(channels)
            if rollback_error is not None:
                logger.error(
                    "Could not stop the native TSN workers after a failed start: %s",
                    rollback_error,
                )
            if isinstance(error, _NATIVE_ERRORS):
                raise ILPDOExchangeError(
                    f"Could not open the native TSN process data backend: {error}"
                ) from error
            raise
        self._channels = channels

    def exchange(
        self, commands: Mapping[ProcessDataServoT, bytes], timeout: float
    ) -> ProcessDataExchangeResult[ProcessDataServoT]:
        """Synchronize commands and feedback with the free-running native workers.

        This method does not perform or wait for a network cycle. Each worker already
        exchanges process data in the background. The call updates the latest command
        available to each worker, reads the latest unread feedback snapshot, and checks
        the worker diagnostics for fatal failures. A missing feedback entry without failed
        servos is not an error: it means no new snapshot was received since the last read.

        Args:
            commands: RPDO data of every drive that was opened.
            timeout: Not used. This call never waits, so the timeout does not apply.

        Returns:
            The new feedback snapshots, and the servos whose feedback timed out in the workers.

        Raises:
            ILPDOExchangeError: If the backend is not open, the servos of ``commands`` do not
                match the opened drives, a worker stopped or the transport fails.
        """
        del timeout
        if not self._channels:
            raise ILPDOExchangeError("The native TSN process data backend is not open")
        if commands.keys() != self._channels.keys():
            raise ILPDOExchangeError(
                "The commands do not match the opened drives of the native TSN process data backend"
            )
        feedback: dict[ProcessDataServoT, bytes] = {}
        failed: list[ProcessDataServoT] = []
        for key, channel in self._channels.items():
            try:
                diagnostics = channel.backend.diagnostics
                previous = channel.last_diagnostics
                channel.last_diagnostics = diagnostics
                if diagnostics["state"] != _native.STATE_RUNNING:
                    raise ILPDOExchangeError(
                        f"The native TSN worker for {key} is not running "
                        f"(last_error={diagnostics['last_error']}, "
                        f"socket_error_count={diagnostics['socket_error_count']})."
                    )
                channel.backend.write_command(commands[key])
                payload = channel.backend.read_feedback()
            except _NATIVE_ERRORS as error:
                raise ILPDOExchangeError(
                    f"The native TSN process data exchange with {key} failed: {error}"
                ) from error
            if payload is not None:
                feedback[key] = payload
            previous_timeouts = previous["feedback_timeout_count"] if previous is not None else 0
            previous_missed = previous["missed_cycle_count"] if previous is not None else 0
            if diagnostics["feedback_timeout_count"] > previous_timeouts:
                failed.append(key)
            if diagnostics["missed_cycle_count"] > previous_missed:
                logger.warning(
                    "The native TSN worker for %s missed %d cycle(s).",
                    key,
                    diagnostics["missed_cycle_count"] - previous_missed,
                )
        return ProcessDataExchangeResult(feedback=feedback, failed=tuple(failed))

    def close(self) -> None:
        """Stop every worker in reverse order. It is idempotent.

        Every worker is stopped even if another one fails. The first failure is reported.

        Raises:
            ILPDOExchangeError: If a worker cannot be stopped.
        """
        channels_to_close = self._channels
        self._channels = {}
        error = self._stop_channels(channels_to_close)
        if error is not None:
            raise error

    def _stop_channels(
        self, channels: Mapping[ProcessDataServoT, _NativeChannel]
    ) -> Optional[ILPDOExchangeError]:
        """Stop the workers in reverse order. Every worker is attempted.

        A worker that cannot be stopped is abandoned on purpose: the native handle is never
        freed while its thread may still be alive.

        Args:
            channels: Channels to stop.

        Returns:
            The first failure, or ``None`` if every worker stopped.
        """
        first_error: Optional[ILPDOExchangeError] = None
        for key in reversed(list(channels)):
            channel = channels[key]
            try:
                channel.context.__exit__(None, None, None)
            except Exception as error:
                last = channel.last_diagnostics
                logger.error(
                    "The native TSN worker for %s could not be stopped "
                    "(last_error=%s, socket_error_count=%s).",
                    key,
                    last["last_error"] if last is not None else "unknown",
                    last["socket_error_count"] if last is not None else "unknown",
                )
                if first_error is None:
                    first_error = ILPDOExchangeError(
                        f"Could not stop the native TSN worker for {key}: {error}"
                    )
                    first_error.__cause__ = error
                continue
            try:
                final = channel.backend.diagnostics
            except Exception:
                logger.debug("No final diagnostics of the native TSN worker for %s.", key)
                continue
            logger.debug(
                "Native TSN worker for %s stopped with %d TX timestamps missing out of %d.",
                key,
                final["tx_timestamp_missing_count"],
                final["tx_timestamp_count"],
            )
        return first_error

    def _create_backend(self, config: ProcessDataChannelConfig) -> "_native._Backend":
        return _native._Backend(
            command_size=config.command_size,
            feedback_size=config.feedback_size,
            cycle_period_ns=self._cycle_period_ns,
            local_address=config.local_address,
            local_port=config.local_port,
            remote_address=config.remote_address,
            remote_port=config.remote_port,
            interface_index=config.interface_index,
            receive_timeout_ns=self._receive_timeout_ns,
            tx_offset_ns=self._tx_offset_ns,
            hw_tx_timestamping=self._hw_tx_timestamping,
        )


def is_native_tsn_backend_available() -> bool:
    """Return whether the native TSN PDO backend can be used on this platform.

    This only checks that the native extension can be imported. The interface, the
    privileges and the PTP setup are verified when the backend starts.

    Returns:
        ``True`` if the native extension is available.
    """
    return _NATIVE_IMPORT_ERROR is None


def create_process_data_backend(
    backend: PDOBackend,
    cycle_period_s: float,
    options: Optional[NativeTSNOptions],
) -> ProcessDataBackend[Any]:
    """Create the process data backend selected by the caller.

    Args:
        backend: Backend to create.
        cycle_period_s: Cycle period of the manager, used by the native backend when the
            options do not define one.
        options: Native TSN options. Only accepted with :attr:`PDOBackend.NATIVE_TSN`.

    Returns:
        A new backend that is not open yet.

    Raises:
        ValueError: If the options do not match the selected backend or are inconsistent.
        ILError: If the native TSN backend is not available on this platform.
    """
    if backend is PDOBackend.BEST_EFFORT:
        if options is not None:
            raise ValueError("NativeTSNOptions can only be used with PDOBackend.NATIVE_TSN")
        return BestEffortProcessDataBackend()

    native_options = options if options is not None else NativeTSNOptions()
    cycle = (
        native_options.cycle_period_s
        if native_options.cycle_period_s is not None
        else cycle_period_s
    )
    receive_timeout = (
        native_options.receive_timeout_s if native_options.receive_timeout_s is not None else cycle
    )
    if receive_timeout > cycle:
        raise ValueError("receive_timeout_s must not be greater than cycle_period_s")
    if round(native_options.tx_offset_s * 1e9) + _TX_GUARD_NS >= round(cycle * 1e9):
        raise ValueError(
            f"tx_offset_s ({native_options.tx_offset_s}) plus the guard time of "
            f"{_TX_GUARD_NS * 1e-9} s must be shorter than the cycle period ({cycle} s)"
        )
    if not is_native_tsn_backend_available():
        raise ILError(
            "The native TSN PDO backend is not available on this platform."
        ) from _NATIVE_IMPORT_ERROR
    return NativeTSNProcessDataBackend(
        cycle_period_s=cycle,
        receive_timeout_s=receive_timeout,
        tx_offset_s=native_options.tx_offset_s,
        hw_tx_timestamping=native_options.hw_tx_timestamping,
    )
