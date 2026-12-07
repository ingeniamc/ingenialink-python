import contextlib
import ftplib
import ipaddress
import os
import socket
import time
from abc import abstractmethod
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from ftplib import FTP
from functools import partial
from threading import Lock, Thread
from time import sleep
from typing import Any, Callable, Generic, Optional, Union

import ingenialogger
from multiping import multi_ping
from typing_extensions import TypeVar, override

from ingenialink.constants import DEFAULT_ETH_CONNECTION_TIMEOUT
from ingenialink.ethernet.interface import get_interface_ipv4_subnet
from ingenialink.ethernet.resources import BASIC_ETHERNET_V2_XDF
from ingenialink.ethernet.servo import EthernetServo, EthernetServoBase
from ingenialink.ethernet.tsn.ipv6_discovery import (
    discover_ipv6_devices,
)
from ingenialink.ethernet.tsn.process_data import (
    NativeTSNOptions,
    PDOBackend,
    ProcessDataBackend,
    ProcessDataExchangeResult,
    create_process_data_backend,
)
from ingenialink.ethernet.tsn.sdcp.connection import (
    DEFAULT_SDCP_TIMEOUT_S,
)
from ingenialink.ethernet.tsn.sdcp.identification import (
    identify_sdcp_node,
)
from ingenialink.ethernet.tsn.sdcp.node import SDCPNode
from ingenialink.ethernet.tsn.sdcp.servo import SDCPServo
from ingenialink.exceptions import ILError, ILFirmwareLoadError, ILPDOExchangeError, ILStateError
from ingenialink.network import (
    NetDevEvt,
    NetProt,
    NetState,
    Network,
    ServoT,
    ServoTarget,
    SlaveInfo,
)
from ingenialink.pdo_network_manager import PDONetwork, PDONetworkManager
from ingenialink.servo import Servo
from ingenialink.utils.timeout import Timeout
from ingenialink.utils.udp import UDP

logger = ingenialogger.get_logger(__name__)

FTP_SESSION_OK_CODE = "220"
FTP_LOGIN_OK_CODE = "230"
FTP_FILE_TRANSFER_OK_CODE = "226"
FTP_CLOSE_OK_CODE = "221"
FTP_CLOSE_TIMEOUT_S = 120

CMD_CHANGE_CPU = 0x67E4

MAX_NUM_UNSUCCESSFUL_PINGS = 3

MAX_NUMBER_OF_SCAN_TRIES = 2
MAX_NUMBER_OF_SCAN_INFO_TRIES = 2
SCAN_CONNECTION_TIMEOUT = 0.5

EthernetServoT = TypeVar("EthernetServoT", bound=EthernetServoBase, default=EthernetServoBase)


class NetStatusListener(Thread, Generic[ServoT]):
    """Network status listener thread to check if the drive is alive.

    Args:
        network: Network instance of the Ethernet communication.

    """

    def __init__(self, network: "Network[ServoT]", refresh_time: float = 0.25) -> None:
        super().__init__()
        self.__network = network
        self.__refresh_time = refresh_time
        self.__stop = False
        self._process_lock = Lock()

    def process(self) -> None:
        """Process network status for all servos.

        This method checks the status of all servos in the network and notifies
        subscribers of any state changes (connection/disconnection).
        """
        for servo in self.__network.servos:
            servo_state = self.__network.get_servo_state(servo)
            is_servo_alive = servo.is_alive(attemps=MAX_NUM_UNSUCCESSFUL_PINGS)
            if servo_state == NetState.CONNECTED and not is_servo_alive:
                try:
                    if isinstance(servo, EthernetServo):
                        servo.recreate_socket()
                finally:
                    self.__network._transition_servo_state(servo, NetDevEvt.REMOVED)
            if (
                servo_state == NetState.DISCONNECTED
                and is_servo_alive
                and self.__network.recover_from_disconnection(servo)
            ):
                self.__network._transition_servo_state(servo, NetDevEvt.ADDED)

    def run(self) -> None:
        """Check the network status.

        The status is not checked while the network exchanges process data, because
        the cyclic traffic and the status checks must not share the drive.
        """
        while not self.__stop:
            try:
                with self._process_lock:
                    network = self.__network
                    if not (
                        isinstance(network, PDONetwork) and network._is_pdo_exchange_in_progress()
                    ):
                        self.process()
            except Exception as e:
                logger.exception(f"Exception occurred while processing network status: {e}")
            time.sleep(self.__refresh_time)

    def wait_until_idle(self) -> None:
        """Block until the current status check, if any, has finished."""
        with self._process_lock:
            pass

    def stop(self) -> None:
        """Stop the listener."""
        self.__stop = True


class EthernetNetworkBase(Generic[EthernetServoT], Network[Servo]):
    """Base class  for all Ethernet communications."""

    def __init__(
        self,
    ) -> None:
        super().__init__()
        self.__listener_net_status: Optional[NetStatusListener[Servo]] = None

    @abstractmethod
    def _create_servo(
        self,
        *,
        target: str,
        dictionary: str,
        port: int,
        connection_timeout: float,
        servo_status_listener: bool,
        is_eoe: bool,
        disconnect_callback: Optional[Callable[[Servo], None]],
    ) -> EthernetServoT:
        """Create a servo for this Ethernet network implementation."""
        raise NotImplementedError

    def connect_to_slave(
        self,
        target: str,
        dictionary: str,
        port: int = 1061,
        connection_timeout: float = DEFAULT_ETH_CONNECTION_TIMEOUT,
        servo_status_listener: bool = False,
        net_status_listener: bool = False,
        is_eoe: bool = False,
        disconnect_callback: Optional[Callable[[Servo], None]] = None,
    ) -> EthernetServoT:
        """Connects to a slave through the given network settings.

        Args:
            target: IP of the target slave.
            dictionary: Path to the target dictionary file.
            port: Port to connect to the slave.
            connection_timeout: Time in seconds of the connection timeout.
            servo_status_listener: Toggle the listener of the servo for
                its status, errors, faults, etc.
            net_status_listener: Toggle the listener of the network
                status, connection and disconnection.
            is_eoe: True if communication is EoE. ``False`` by default.
            disconnect_callback: Callback function to be called when the servo is disconnected.
                If not specified, no callback will be called.

        Returns:
            EthernetServo: Instance of the servo connected.

        Raises:
            ILError: If the drive is not found.
        """
        servo = self._create_servo(
            target=target,
            dictionary=dictionary,
            port=port,
            connection_timeout=connection_timeout,
            servo_status_listener=servo_status_listener,
            is_eoe=is_eoe,
            disconnect_callback=disconnect_callback,
        )
        try:
            servo.get_state()
        except ILError as e:
            servo.stop_status_listener()
            raise ILError(f"Drive not found in IP {target}.") from e
        self.servos.append(servo)
        self._set_servo_state(target, NetState.CONNECTED)

        if net_status_listener:
            self.start_status_listener()
        return servo

    def disconnect_from_slave(self, servo: EthernetServoT) -> None:  # type: ignore [override]
        """Disconnects the slave from the network.

        Args:
            servo: Instance of the servo connected.

        Raises:
            ValueError: If the provided servo is not an Ethernet servo.

        """
        servo.stop_status_listener()
        with servo._lock:
            self._close_socket(servo.socket)
        self._set_servo_state(servo, NetState.DISCONNECTED)
        self.servos.remove(servo)
        if len(self.servos) == 0:
            self.stop_status_listener()
        # Notify that disconnect_from_slave has been called
        servo._disconnect_event_publisher.notify(servo)

    @staticmethod
    def _close_socket(sock: socket.socket) -> None:
        """Closes the established network socket."""
        sock.shutdown(socket.SHUT_RDWR)
        sock.close()

    def start_status_listener(self) -> None:
        """Start monitoring network events (CONNECTION/DISCONNECTION)."""
        if self.__listener_net_status is None:
            listener = NetStatusListener(self)
            listener.start()
            self.__listener_net_status = listener

    def stop_status_listener(self) -> None:
        """Stops the NetStatusListener from listening to the drive."""
        if self.__listener_net_status is not None:
            self.__listener_net_status.stop()
            self.__listener_net_status.join()
        self.__listener_net_status = None

    def _wait_for_status_listener_idle(self) -> None:
        """Wait until the status listener is not checking the servos."""
        if self.__listener_net_status is not None:
            self.__listener_net_status.wait_until_idle()

    def get_servo_state(self, servo_id: ServoTarget) -> NetState:
        """Get the state of a servo that's a part of network.

        The state indicates if the servo is connected or disconnected.

        Args:
            servo_id: The servo target or servo instance.

        Returns:
            The servo's state.

        Raises:
            ValueError: if the servo ID is not a string or a servo instance.
        """
        if not isinstance(servo_id, (str, Servo)):
            raise ValueError("The servo ID must be a string or an instance of Servo.")
        return super().get_servo_state(servo_id)

    @property
    def protocol(self) -> NetProt:
        """Obtain network protocol."""
        return NetProt.ETH


class EthernetNetwork(PDONetwork, EthernetNetworkBase[EthernetServo]):
    """Network for all Ethernet communications.

    Args:
        subnet: Optional subnet in CIDR notation used for IPv4 scanning.
        interface: Optional network interface used to derive the IPv4 subnet
            and perform IPv6 discovery.

    The interface is required for SDCP because link-local IPv6 subnets can
    exist on multiple network interfaces. The interface identifies the network
    link used for SDCP communication.

    SDCP servos exchange their process data best-effort, from the PDO thread of
    the network. The PDO exchange is started with :func:`activate_pdos`, which must
    be called through the PDO manager, so that the network status listener is
    kept off the drives while the exchange is active.
    """

    def __init__(
        self,
        subnet: Optional[str] = None,
        interface: Optional[str] = None,
    ) -> None:
        super().__init__()
        self.__subnet: Optional[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]]
        if subnet is not None:
            self.__subnet = ipaddress.ip_network(subnet, strict=False)
        else:
            self.__subnet = None
        self.__interface = interface
        self._sdcp_nodes: dict[str, SDCPNode] = {}
        self._pdo_backend: Optional[ProcessDataBackend[SDCPServo]] = None
        self._active_pdo_backend_type: Optional[PDOBackend] = None
        self._active_pdo_servos: list[SDCPServo] = []
        self._cyclic_mode_servos: list[SDCPServo] = []
        self._pdo_exchange_active = False

    @property
    def active_pdo_backend(self) -> Optional[PDOBackend]:
        """Backend of the active PDO exchange, or None if no exchange is active."""
        return self._active_pdo_backend_type

    @property
    @override
    def pdo_servos(self) -> list[SDCPServo]:
        """Servos of the active PDO exchange, or all connected SDCP servos when there is none."""
        if self._active_pdo_servos:
            return list(self._active_pdo_servos)
        return [servo for servo in self.servos if isinstance(servo, SDCPServo)]

    @override
    def _is_pdo_exchange_in_progress(self) -> bool:
        return super()._is_pdo_exchange_in_progress() or self._pdo_backend is not None

    def _resolve_pdo_selection(self, servos: Optional[Sequence[SDCPServo]]) -> list[SDCPServo]:
        """Validate the servos taking part in the PDO exchange.

        Args:
            servos: Servos to validate. If None, the connected SDCP servos that have
                both RPDO and TPDO maps are selected.

        Returns:
            The selected servos.

        Raises:
            ValueError: If a servo is duplicated, is not an SDCP servo, does not belong to
                this network, is not connected, or has no RPDO or TPDO maps.
        """
        if servos is None:
            return [
                servo
                for servo in self.servos
                if isinstance(servo, SDCPServo)
                and self.get_servo_state(servo) == NetState.CONNECTED
                and servo._rpdo_maps
                and servo._tpdo_maps
            ]
        selection = list(servos)
        if len({id(servo) for servo in selection}) != len(selection):
            raise ValueError("The PDO servo selection contains duplicated servos.")
        for servo in selection:
            if not isinstance(servo, SDCPServo):
                raise ValueError(
                    f"The PDO servo selection only accepts SDCP servos, got {servo!r}."
                )
            if servo not in self.servos:
                raise ValueError(f"The servo at {servo.target} does not belong to this network.")
            if self.get_servo_state(servo) != NetState.CONNECTED:
                raise ValueError(f"The servo at {servo.target} is not connected.")
            if not servo._rpdo_maps or not servo._tpdo_maps:
                raise ValueError(
                    f"The servo at {servo.target} has no RPDO or TPDO maps configured."
                )
        return selection

    @override
    def activate_pdos(
        self,
        refresh_rate: Optional[float] = None,
        watchdog_timeout: Optional[float] = None,
        *,
        servos: Optional[Sequence[SDCPServo]] = None,
        backend: PDOBackend = PDOBackend.BEST_EFFORT,
        native_options: Optional[NativeTSNOptions] = None,
    ) -> None:
        """Start the PDO exchange of SDCP servos and notify the status to the observers.

        Args:
            refresh_rate: Determines how often (seconds) the PDO values will be updated.
            watchdog_timeout: The PDO watchdog time. If not provided it will be set proportional
                to the refresh rate.
            servos: Connected SDCP servos with RPDO and TPDO maps taking part in the exchange.
                If omitted, all such servos are used.
            backend: Transport used to exchange the process data.
            native_options: Options of the native TSN backend. Only accepted with
                :attr:`PDOBackend.NATIVE_TSN`.

        Raises:
            ValueError: If the servo selection is invalid or the options do not match the backend.
            ILError: If the native TSN backend is not available on this platform.
        """
        selection = self._resolve_pdo_selection(servos)
        if not selection:
            logger.warning("There are no PDOs assigned to any connected SDCP servo.")
            return
        cycle_period_s = (
            refresh_rate
            if refresh_rate is not None
            else PDONetworkManager.ProcessDataThread.DEFAULT_PDO_REFRESH_TIME
        )
        # Validate the backend in the caller's thread so that a wrong configuration never starts
        # the PDO thread.
        self._create_process_data_backend(backend, cycle_period_s, native_options)
        self._activate_pdos_with(
            refresh_rate,
            watchdog_timeout,
            servos=selection,
            pdo_starter=partial(
                self.start_pdos,
                servos=selection,
                backend=backend,
                native_options=native_options,
                cycle_period_s=cycle_period_s,
            ),
        )

    def _create_process_data_backend(
        self,
        backend: PDOBackend,
        cycle_period_s: float,
        native_options: Optional[NativeTSNOptions],
    ) -> ProcessDataBackend[Any]:
        """Create a process data backend that is not open yet.

        Args:
            backend: Backend to create.
            cycle_period_s: Cycle period of the PDO exchange.
            native_options: Options of the native TSN backend.

        Returns:
            The backend.

        Raises:
            ValueError: If the options do not match the backend.
            ILError: If the native TSN backend is not available on this platform.
        """
        return create_process_data_backend(backend, cycle_period_s, native_options)

    @override
    def _prepare_pdo_thread(self) -> None:
        """Wait for any running status check before the PDO thread writes the watchdog."""
        self._wait_for_status_listener_idle()

    @override
    def start_pdos(
        self,
        timeout: float = 2.0,
        *,
        servos: Optional[Sequence[SDCPServo]] = None,
        backend: PDOBackend = PDOBackend.BEST_EFFORT,
        native_options: Optional[NativeTSNOptions] = None,
        cycle_period_s: Optional[float] = None,
    ) -> None:
        """Map the PDOs of the selected SDCP servos and start the cyclic exchange.

        The exchange only starts once every selected servo has returned valid feedback.
        If it fails, the resources are released and the original error is raised.

        This method is meant to be called through :func:`activate_pdos`, which keeps the
        network status listener off the drives while the exchange starts.

        Args:
            timeout: Time in seconds to wait for the first valid feedback of every servo.
            servos: Connected SDCP servos with RPDO and TPDO maps taking part in the exchange.
                If omitted, all such servos are used.
            backend: Transport used to exchange the process data.
            native_options: Options of the native TSN backend.
            cycle_period_s: Cycle period in seconds. If omitted, the default refresh time is used.

        Raises:
            ILError: If the exchange is already active or the backend is not available.
            ILPDOExchangeError: If the servos do not return valid feedback during startup.
            ILStateError: If a servo keeps a cyclic mode enabled from a previous session.
            ValueError: If the servo selection or the options are invalid.
        """
        if self._pdo_exchange_active:
            raise ILError("SDCP PDOs are already active.")
        selection = self._resolve_pdo_selection(servos)
        if not selection:
            logger.warning("There are no PDOs assigned to any selected connected SDCP servo.")
            return
        period_s = (
            cycle_period_s
            if cycle_period_s is not None
            else PDONetworkManager.ProcessDataThread.DEFAULT_PDO_REFRESH_TIME
        )
        self._wait_for_status_listener_idle()
        try:
            for servo in selection:
                servo.map_tpdos()
                servo.map_rpdos()
                servo.validate_rpdo_output_data()
            configs = {servo: servo._build_process_data_config() for servo in selection}
            initial_commands: dict[SDCPServo, bytes] = {}
            for servo in selection:
                servo.generate_pdo_outputs()
                initial_commands[servo] = servo._get_pdo_output()
            pdo_backend = self._create_process_data_backend(backend, period_s, native_options)
            pdo_backend.open(configs, initial_commands)
            self._pdo_backend = pdo_backend
            self._active_pdo_backend_type = backend
            self._active_pdo_servos = selection
            for servo in selection:
                if servo._enable_cyclic_mode_if_supported():
                    self._cyclic_mode_servos.append(servo)
            self._pdo_exchange_active = True
            self._wait_for_first_feedback(timeout, period_s)
        except Exception:
            try:
                self._release_pdo_resources()
            except Exception:
                logger.exception("Could not release the SDCP PDO resources after a startup error.")
            raise

    @override
    def stop_pdos(self) -> None:
        """Stop the cyclic exchange and release the resources of the selected servos.

        Raises:
            ILError: If the cyclic mode of a servo or the backend could not be released.
        """
        self._pdo_exchange_active = False
        self._release_pdo_resources()

    @override
    def send_receive_processdata(self, timeout: float) -> None:
        """Send one RPDO per servo and apply the TPDO feedback of the whole group.

        Args:
            timeout: Maximum time in seconds to wait for the feedback of every servo.

        Raises:
            ILPDOExchangeError: If a servo does not return valid feedback.
        """
        result = self._exchange_once(timeout)
        if result.failed:
            backend_name = (
                self._active_pdo_backend_type.value
                if self._active_pdo_backend_type is not None
                else "unknown"
            )
            raise ILPDOExchangeError(
                "No valid TPDO received from: "
                f"{', '.join(str(s.target) for s in result.failed)} "
                f"(backend: {backend_name})."
            )
        self._apply_feedback(result.feedback)

    def _exchange_once(self, timeout: float) -> ProcessDataExchangeResult[SDCPServo]:
        """Run one exchange cycle without applying the feedback.

        Args:
            timeout: Maximum time in seconds to wait for the feedback.

        Returns:
            The result of the backend. The caller decides when to apply the feedback.

        Raises:
            ILPDOExchangeError: If the exchange is not active or the backend fails.
        """
        if not self._pdo_exchange_active or self._pdo_backend is None:
            raise ILPDOExchangeError("The SDCP PDO exchange is not active.")
        servos = self._active_pdo_servos
        for servo in servos:
            servo.generate_pdo_outputs()
        return self._pdo_backend.exchange(
            {servo: servo._get_pdo_output() for servo in servos}, timeout
        )

    def _apply_feedback(self, feedback: Mapping[SDCPServo, bytes]) -> None:
        """Apply the TPDO feedback to the servos that have a new snapshot.

        Args:
            feedback: Feedback of the servos, keyed by servo.
        """
        for servo in self._active_pdo_servos:
            if servo in feedback:
                servo._set_pdo_input(feedback[servo])
                servo.process_pdo_inputs()

    def _wait_for_first_feedback(self, timeout: float, cycle_period_s: float) -> None:
        """Exchange until every selected servo returns valid feedback or the time is over.

        Args:
            timeout: Time in seconds to wait for the first valid feedback of every servo.
            cycle_period_s: Cycle period in seconds. Each attempt waits at most one cycle.

        Raises:
            ILPDOExchangeError: If the feedback of a servo is still missing at the deadline.
        """
        startup_timeout = Timeout(timeout)
        if self._pdo_backend is not None and self._pdo_backend.is_free_running:
            self._wait_for_free_running_first_feedback(startup_timeout, cycle_period_s)
            return
        failed: list[SDCPServo] = list(self._active_pdo_servos)
        while not startup_timeout.has_expired:
            result = self._exchange_once(min(startup_timeout.remaining_time_s, cycle_period_s))
            failed = list(result.failed)
            if not failed:
                self._apply_feedback(result.feedback)
                return
        raise ILPDOExchangeError(
            "No valid TPDO received before the startup timeout from: "
            f"{', '.join(str(servo.target) for servo in failed)}."
        )

    def _wait_for_free_running_first_feedback(
        self, startup_timeout: Timeout, cycle_period_s: float
    ) -> None:
        """Poll a free-running backend until every selected servo has delivered feedback.

        The backend never blocks, so the feedback of each servo is accumulated across polls.
        The feedback is applied and the startup ends only on a poll without failed servos.

        Args:
            startup_timeout: Deadline of the startup.
            cycle_period_s: Cycle period in seconds, used as the pause between polls.

        Raises:
            ILPDOExchangeError: If the feedback of a servo is still missing at the deadline, or
                the backend fails.
        """
        received: set[SDCPServo] = set()
        latest: dict[SDCPServo, bytes] = {}
        last_failed: tuple[SDCPServo, ...] = ()
        while not startup_timeout.has_expired:
            result = self._exchange_once(0)
            latest.update(result.feedback)
            received.update(result.feedback.keys())
            last_failed = result.failed
            if not result.failed:
                self._apply_feedback(latest)
                if received.issuperset(self._active_pdo_servos):
                    return
            sleep(min(cycle_period_s, startup_timeout.remaining_time_s))
        missing = [servo for servo in self._active_pdo_servos if servo not in received]
        if not missing:
            missing = list(last_failed)
        raise ILPDOExchangeError(
            "No valid TPDO received before the startup timeout from: "
            f"{', '.join(str(servo.target) for servo in missing)}."
        )

    def _release_pdo_resources(self) -> None:
        """Disable the cyclic mode, close the backend and clear the PDO state.

        Every step runs even if a previous one failed. The backend is cleared last, so that
        the status listener stays off the drives until the release has finished.

        Raises:
            ILError: If a cyclic mode or the backend could not be released.
        """
        self._pdo_exchange_active = False
        errors: list[Exception] = []
        for servo in reversed(self._cyclic_mode_servos):
            self._run_release_step(servo.disable_cyclic_mode, errors)
        self._cyclic_mode_servos = []
        if self._pdo_backend is not None:
            self._run_release_step(self._pdo_backend.close, errors)
        for servo in self._active_pdo_servos:
            servo._clear_pdo_buffers()
        self._active_pdo_servos = []
        self._active_pdo_backend_type = None
        self._pdo_backend = None
        if errors:
            raise ILError(f"Could not release the SDCP PDO resources: {errors[0]}") from errors[0]

    @staticmethod
    def _run_release_step(step: Callable[[], None], errors: list[Exception]) -> None:
        """Run one release step and store its error, so that the next steps still run.

        Args:
            step: Release step to run.
            errors: List where the error of the step is stored.
        """
        try:
            step()
        except Exception as error:
            errors.append(error)

    @staticmethod
    def load_firmware(
        fw_file: str, target: str = "192.168.2.22", ftp_user: str = "", ftp_pwd: str = ""
    ) -> None:
        """Loads a given firmware file to the target slave.

        .. warning ::
            It is needed to disconnect the drive(:func:`disconnect_from_slave`)
            after loading the firmware since the `Servo` object's data will
            become obsolete.

        Args:
            fw_file: Path to the firmware file to be loaded.
            target: IP of the target slave.
            ftp_user: FTP user to connect with.
            ftp_pwd: FTP password for the given user.

        Raises:
            FileNotFoundError: If the file is not found.
            ILFirmwareLoadError: If it is not possible to create the FTP session.
            ILFirmwareLoadError: If it is not possible to open the FTP session.
            ILFirmwareLoadError: If it is unable to login the FTP session.
            ILFirmwareLoadError: If it is unable to load the FW file through FTP.

        """
        if not os.path.isfile(fw_file):
            raise FileNotFoundError(f"Could not find {fw_file}.")

        # Start a FTP session. Drive must be in BOOT mode.
        logger.info("Starting FTP session...")
        with FTP() as ftp:
            try:
                ftp_output = ftp.connect(target)
            except ConnectionError as e:
                raise ILFirmwareLoadError("Unable to create the FTP session") from e
            logger.info(ftp_output)
            if FTP_SESSION_OK_CODE not in ftp_output:
                raise ILFirmwareLoadError("Unable to open the FTP session")
            # Login into FTP session.
            logger.info("Logging into FTP session...")
            try:
                ftp_output = ftp.login(ftp_user, ftp_pwd)
            except ftplib.error_perm as e:
                raise ILFirmwareLoadError("Unable to login the FTP session") from e
            logger.info(ftp_output)
            if FTP_LOGIN_OK_CODE not in ftp_output:
                raise ILFirmwareLoadError("Unable to login the FTP session")
            # Load file through FTP.
            logger.info("Uploading firmware file...")
            ftp.set_pasv(False)
            try:
                with open(fw_file, "rb") as file:
                    ftp_output = ftp.storbinary(f"STOR {os.path.basename(file.name)}", file)
            except ftplib.error_temp as e:
                raise ILFirmwareLoadError("Unable to load the FW file through FTP.") from e
            logger.info(ftp_output)
            if FTP_FILE_TRANSFER_OK_CODE not in ftp_output:
                raise ILFirmwareLoadError("Unable to load the FW file through FTP")
            if ftp.sock is not None:
                ftp.sock.settimeout(FTP_CLOSE_TIMEOUT_S)  # Avoid quit/close getting stuck
        logger.info("FTP session closed.")

    @staticmethod
    def load_firmware_moco(node: int, subnode: int, ip: str, port: int, moco_file: str) -> None:
        """Update MOCO firmware through UDP protocol.

        Args:
            node: Network node.
            subnode: Drive subnode.
            ip: Drive address IP.
            port: Drive port.
            moco_file: Path to the firmware file.

        Raises:
            ILFirmwareLoadError: The firmware load process fails
                with an error message.
        """
        upd = UDP(port, ip)

        if not moco_file or not os.path.isfile(moco_file):
            raise ILFirmwareLoadError("File not found")
        with open(moco_file) as moco_in:
            logger.info("Loading firmware...")
            try:
                for line in moco_in:
                    words = line.split()

                    # Get command and address
                    cmd = int(words[1] + words[0], 16)
                    data = b""
                    data_start_byte = 2
                    while data_start_byte in range(data_start_byte, len(words)):
                        # Load UDP data
                        data += bytes([int(words[data_start_byte], 16)])
                        data_start_byte += 1

                    # Send message
                    upd.raw_cmd(node, subnode, cmd, data)

                    if cmd == CMD_CHANGE_CPU:
                        sleep(1)

                logger.info("Bootload process succeeded")
            except ftplib.error_temp as e:
                logger.error(e)
                raise ILFirmwareLoadError("Firewall might be blocking the access.")
            except Exception as e:
                logger.error(e)
                raise ILFirmwareLoadError("Error during bootloader process.")

    def scan_slaves(self) -> list[str]:  # type: ignore [override]
        """Scan drives connected to the network.

        Returns:
            List containing the IPs of the detected drives.

        """
        detected_slaves = self.scan_slaves_info()
        return list(detected_slaves.keys())

    @override
    def scan_slaves_info(self) -> OrderedDict[str, SlaveInfo]:  # type: ignore [override]
        slave_info: OrderedDict[str, SlaveInfo] = OrderedDict()
        slaves = self._scan_slaves()
        for slave_id in slaves:
            # Retry because retrieving the drive information may occasionally time out.
            for _ in range(MAX_NUMBER_OF_SCAN_INFO_TRIES):
                try:
                    slave_info[slave_id] = self._get_servo_info_for_scan(slave_id)
                    break
                except ILError:
                    continue
        return slave_info

    def _scan_slaves(self) -> list[str]:
        """Ping all IPv4 addresses in the configured network.

        Returns:
            List containing the IP addresses that responded to the ping request.
        """
        subnet = self._get_ipv4_subnet()
        if subnet is None:
            return []
        hosts_ips = [str(ip) for ip in subnet]
        # The scanning process can fail sometimes. Retry
        # Check https://github.com/romana/multi-ping/issues/19
        detected_slaves: dict[str, int] = {}
        for _ in range(MAX_NUMBER_OF_SCAN_TRIES):
            with contextlib.suppress(OSError):
                ping_responses, _ = multi_ping(hosts_ips, timeout=1, ignore_lookup_errors=True)
                detected_slaves.update(ping_responses)
        return list(detected_slaves.keys())

    def _get_ipv4_subnet(self) -> Optional[ipaddress.IPv4Network]:
        """Return the IPv4 subnet used for slave scanning.

        The explicitly configured subnet takes precedence. If no subnet was
        provided, the subnet is derived from the configured interface.

        Returns:
            IPv4 subnet used for scanning, or ``None`` if neither a subnet nor
            an interface was configured.

        Raises:
            ValueError: If the configured subnet is not an IPv4 subnet.
            OSError: If the interface cannot be resolved or has no IPv4 address.
        """
        if self.__subnet is not None:
            if not isinstance(self.__subnet, ipaddress.IPv4Network):
                raise ValueError("An IPv4 subnet is required for IPv4 scanning")
            return self.__subnet

        interface = self.interface
        if interface is None:
            return None

        return get_interface_ipv4_subnet(interface)

    def _get_servo_info_for_scan(self, ip_address: str) -> SlaveInfo:
        """Get the product code and revision number of a drive.

        It's used for the scan_slaves_info method.

        Returns:
            product code and revision number.

        Raises:
            TypeError: if the product code type is not an integer.
            ILError: if a register read fails.
        """
        servo = self.connect_to_slave(
            ip_address, BASIC_ETHERNET_V2_XDF, connection_timeout=SCAN_CONNECTION_TIMEOUT
        )
        try:
            product_code = servo.read("DRV_ID_PRODUCT_CODE_COCO", subnode=0)
            if not isinstance(product_code, int):
                raise TypeError(f"Expected product code type to be int, got {type(product_code)}")
            revision_number = servo.read("DRV_ID_REVISION_NUMBER_COCO", subnode=0)
            if not isinstance(revision_number, int):
                raise TypeError(
                    f"Expected revision number type to be int, got {type(revision_number)}"
                )
            return SlaveInfo(product_code, revision_number)
        finally:
            self.disconnect_from_slave(servo)

    @override
    def recover_from_disconnection(self, servo: Optional[Servo] = None) -> bool:
        """Recover the communication with a servo after a disconnection.

        This method attempts to re-establish communication with a servo
        that has been previously disconnected. It checks if the servo
        is responding again.

        Args:
            servo: The servo to recover communication with.

        Returns:
            True if communication with the servo is recovered, False otherwise.

        Raises:
            ValueError: If the servo argument is None or not an Ethernet or SDCP Servo instance.
        """
        if servo is None or not isinstance(servo, (EthernetServo, SDCPServo)):
            raise ValueError("An Ethernet or SDCP Servo instance must be provided for recovery.")

        if servo.is_alive(attemps=MAX_NUM_UNSUCCESSFUL_PINGS):
            logger.info(f"Communication with servo at {servo.target} recovered.")
            return True

        logger.warning(f"Failed to recover communication with servo at {servo.target}.")
        return False

    def scan_sdcp_nodes(
        self,
        timeout: float = DEFAULT_SDCP_TIMEOUT_S,
    ) -> list[SDCPNode]:
        """Discover SDCP-compatible nodes through IPv6.

        IPv6 devices that do not respond to SDCP identification are ignored.
        Previously known nodes are updated instead of replaced.

        Args:
            timeout: Timeout in seconds for SDCP identification transactions.

        Returns:
            SDCP nodes identified during the current scan.

        Raises:
            ValueError: If no network interface was configured.
        """
        if self.interface is None:
            raise ValueError("A network interface is required to scan SDCP nodes")

        discovered_nodes: dict[str, SDCPNode] = {}
        for target in discover_ipv6_devices(self.interface):
            try:
                discovery = identify_sdcp_node(
                    target=target,
                    interface=self.interface,
                    timeout=timeout,
                )
            except ILError:
                continue

            node = self._sdcp_nodes.get(discovery.target)
            if node is None:
                node = SDCPNode(discovery)
                self._sdcp_nodes[discovery.target] = node
            else:
                node.update(discovery)

            discovered_nodes[discovery.target] = node

        return list(discovered_nodes.values())

    def connect_to_node(
        self,
        node: SDCPNode,
        dictionary: str,
        servo_status_listener: bool = False,
        net_status_listener: bool = False,
        disconnect_callback: Optional[Callable[[Servo], None]] = None,
        connection_timeout: float = DEFAULT_SDCP_TIMEOUT_S,
    ) -> SDCPServo:
        """Connect to an SDCP node managed by the network.

        Args:
            node: SDCP node to connect to.
            dictionary: Path to the target dictionary file.
            servo_status_listener: Whether to start the servo status listener.
            net_status_listener: Whether to start the network status listener.
            disconnect_callback: Callback invoked when the servo is disconnected.
            connection_timeout: Timeout in seconds for SDCP transactions.

        Returns:
            Connected SDCP servo.

        Raises:
            ValueError: If the node is not managed by this network.
        """
        self._validate_sdcp_node(node)

        servo = node.connect(
            dictionary_path=dictionary,
            servo_status_listener=servo_status_listener,
            disconnect_callback=disconnect_callback,
            connection_timeout=connection_timeout,
        )
        self.servos.append(servo)
        self._set_servo_state(servo, NetState.CONNECTED)

        if net_status_listener:
            self.start_status_listener()

        return servo

    def disconnect_from_node(self, node: SDCPNode) -> None:
        """Disconnect from an SDCP node managed by the network.

        Args:
            node: SDCP node to disconnect from.

        Raises:
            ValueError: If the node is not managed by the network or is not
                connected through it.
            ILStateError: If the servo takes part in an active PDO exchange.
        """
        self._validate_sdcp_node(node)

        servo = node.servo
        if servo is None or servo not in self.servos:
            raise ValueError("The SDCP node is not connected through this network")
        if servo in self._active_pdo_servos:
            raise ILStateError("Stop the PDO exchange before disconnecting the SDCP node.")

        servo.stop_status_listener()
        node.disconnect()
        self._set_servo_state(servo, NetState.DISCONNECTED)
        self.servos.remove(servo)

        if not self.servos:
            self.stop_status_listener()

    def _validate_sdcp_node(self, node: SDCPNode) -> None:
        """Validate that an SDCP node is managed by this network.

        Args:
            node: SDCP node to validate.

        Raises:
            ValueError: If the node is not managed by this network.
        """
        if self._sdcp_nodes.get(node.target) is not node:
            raise ValueError("The SDCP node is not managed by this network")

    @property
    def sdcp_nodes(self) -> list[SDCPNode]:
        """The list of SDCP nodes managed by the network.

        Returns:
            Copy of the list of SDCP nodes managed by the network.
        """
        return list(self._sdcp_nodes.values())

    def _create_servo(
        self,
        *,
        target: str,
        dictionary: str,
        port: int,
        connection_timeout: float,
        servo_status_listener: bool,
        is_eoe: bool,
        disconnect_callback: Optional[Callable[[Servo], None]],
    ) -> EthernetServo:
        return EthernetServo(
            target,
            dictionary,
            port,
            connection_timeout,
            servo_status_listener,
            is_eoe,
            disconnect_callback=disconnect_callback,
        )

    @property
    def interface(self) -> Optional[str]:
        """Obtain network interface."""
        return self.__interface
