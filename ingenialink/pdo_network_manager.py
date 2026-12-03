import threading
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Callable, Optional

import ingenialogger

from ingenialink.exceptions import ILError, ILPDOExchangeError, ILValueError
from ingenialink.utils.event import create_event

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ingenialink.pdo import PDOServo

logger = ingenialogger.get_logger(__name__)


class PDONetworkManager:
    """Manage all the PDO functionalities.

    Args:
        net: Network whose servos exchange process data.
    """

    class ProcessDataThread(threading.Thread):
        """Manage the PDO exchange.

        Args:
            net: The PDONetwork instance where the PDOs will be active.
            refresh_rate: Determines how often (seconds) the PDO values will be updated.
            watchdog_timeout: The PDO watchdog time. If not provided it will be set proportional
             to the refresh rate.
            notify_send_process_data: Callback to notify when process data is about to be sent.
            notify_receive_process_data: Callback to notify when process data is received.
            notify_exceptions: Callback to notify when an exception is raised.
            servos: Servos whose PDO watchdog is configured before the exchange starts.
            pdo_starter: Callable that starts the network PDOs before the first exchange.

        Raises:
            ValueError: If the provided refresh rate is unfeasible.
        """

        DEFAULT_PDO_REFRESH_TIME = 0.01
        MINIMUM_PDO_REFRESH_TIME = 0.001
        DEFAULT_WATCHDOG_TIMEOUT = 0.1
        PDO_WATCHDOG_INCREMENT_FACTOR = 2
        # The time.sleep precision is 13 ms for Windows OS
        # https://stackoverflow.com/questions/1133857/how-accurate-is-pythons-time-sleep
        WINDOWS_TIME_SLEEP_PRECISION = 0.013

        def __init__(
            self,
            net: "PDONetwork",
            refresh_rate: Optional[float],
            watchdog_timeout: Optional[float],
            notify_send_process_data: Callable[[], None],
            notify_receive_process_data: Callable[[], None],
            notify_exceptions: Callable[[ILError], None],
            servos: "Sequence[PDOServo]",
            pdo_starter: Callable[[], None],
        ) -> None:
            super().__init__()

            self._net = net
            if refresh_rate is None:
                refresh_rate = self.DEFAULT_PDO_REFRESH_TIME
            elif refresh_rate < self.MINIMUM_PDO_REFRESH_TIME:
                raise ValueError(
                    f"The minimum PDO refresh rate is {self.MINIMUM_PDO_REFRESH_TIME} seconds."
                )
            self._refresh_rate = refresh_rate
            self._watchdog_timeout = watchdog_timeout
            self._notify_send_process_data = notify_send_process_data
            self._notify_receive_process_data = notify_receive_process_data
            self._notify_exceptions = notify_exceptions
            self._servos = servos
            self._pdo_starter = pdo_starter
            self._pd_thread_stop_event = threading.Event()

        def run(self) -> None:
            """Start the PDO exchange."""
            try:
                self._net._prepare_pdo_thread()
            except Exception as e:
                self._notify_exceptions(
                    ILError(f"Could not prepare the PDO thread due to exception: {e}")
                )
                return
            try:
                self.__set_watchdog_timeout()
            except ILError as e:
                self._notify_exceptions(e)
                return
            except Exception as e:
                self._notify_exceptions(
                    ILError(f"Could not set the PDO watchdog due to exception: {e}")
                )
                return
            first_iteration = True
            iteration_duration: float = -1
            while not self._pd_thread_stop_event.is_set():
                time_start = time.perf_counter()
                self._notify_send_process_data()
                try:
                    if first_iteration:
                        self._net.pdo_manager._start_network_pdos(self._pdo_starter)
                        first_iteration = False
                    else:
                        self._net.send_receive_processdata(self._refresh_rate)
                except ILPDOExchangeError as il_error:
                    self._pd_thread_stop_event.set()
                    duration_error = (
                        (
                            f"Last iteration took {iteration_duration * 1000:0.1f} ms which is "
                            f"higher than the watchdog timeout "
                            f"({self._watchdog_timeout * 1000:0.1f} ms). Please optimize the"
                            f" callbacks and/or increase the refresh rate/watchdog timeout."
                        )
                        if (
                            self._watchdog_timeout is not None
                            and iteration_duration > self._watchdog_timeout
                        )
                        else ""
                    )
                    error_kind = f" ({il_error.error_kind})" if il_error.error_kind else ""
                    self._notify_exceptions(
                        ILError(f"PDO exchange error{error_kind}: {il_error} {duration_error}")
                    )
                    # stop_pdos() will be indirectly called through _pdo_thread_exception_handler
                except Exception as il_error:
                    self._pd_thread_stop_event.set()
                    if first_iteration:
                        self._notify_exceptions(
                            ILError(f"Could not start the PDOs due to exception: {il_error}")
                        )
                    else:
                        self._notify_exceptions(
                            ILError(f"Exception during PDO exchange: {il_error}")
                        )
                else:
                    self._notify_receive_process_data()
                    while (
                        remaining_loop_time := self._refresh_rate
                        - (time.perf_counter() - time_start)
                    ) > 0:
                        if remaining_loop_time > self.WINDOWS_TIME_SLEEP_PRECISION:
                            time.sleep(self.WINDOWS_TIME_SLEEP_PRECISION)
                        else:
                            self.high_precision_sleep(remaining_loop_time)
                    iteration_duration = time.perf_counter() - time_start

        def stop(self) -> None:
            """Stop the PDO exchange."""
            self._pd_thread_stop_event.set()
            # Only join if we're not trying to join the current thread
            # (e.g., when stopping from an exception handler running in this thread)
            if threading.current_thread() != self:
                self.join()
            self._net.stop_pdos()

        @staticmethod
        def high_precision_sleep(duration: float) -> None:
            """Replaces the time.sleep() method.

            This is done in order to obtain more precise sleeping times.
            """
            start_time = time.perf_counter()
            while duration - (time.perf_counter() - start_time) > 0:
                pass

        def __set_watchdog_timeout(self) -> None:
            if self._watchdog_timeout is None:
                self._watchdog_timeout = max(
                    self.DEFAULT_WATCHDOG_TIMEOUT,
                    self._refresh_rate * self.PDO_WATCHDOG_INCREMENT_FACTOR,
                )
                is_watchdog_timeout_manually_set = False
            else:
                is_watchdog_timeout_manually_set = True
            is_watchdog_supported = False
            for servo in self._servos:
                try:
                    servo.set_pdo_watchdog_time(self._watchdog_timeout)
                except NotImplementedError:
                    logger.warning("The PDO watchdog is not supported by a connected servo.")
                    continue
                except ILValueError as e:
                    max_pdo_watchdog_s = servo.get_max_pdo_watchdog_time()
                    if is_watchdog_timeout_manually_set:
                        error_msg = (
                            "The watchdog timeout is too high. "
                            f"The max watchdog timeout is {max_pdo_watchdog_s} s."
                        )
                    else:
                        max_sampling_time_s = (
                            max_pdo_watchdog_s / self.PDO_WATCHDOG_INCREMENT_FACTOR
                        )
                        error_msg = (
                            "The sampling time is too high. "
                            f"The max sampling time is {max_sampling_time_s} s."
                        )
                    raise ILError(error_msg) from e
                is_watchdog_supported = True
            if not is_watchdog_supported:
                self._watchdog_timeout = None

    def __init__(self, net: "PDONetwork") -> None:
        self._net = net
        self.logger = logger
        self._pdo_thread: Optional[PDONetworkManager.ProcessDataThread] = None
        self._is_starting_pdos = False
        self._pdo_send_observers: list[Callable[[], None]] = []
        self._pdo_receive_observers: list[Callable[[], None]] = []
        self._pdo_exceptions_observers, self._pdo_exception_publisher = create_event(ILError)

    @property
    def is_starting_pdos(self) -> bool:
        """Check whether the manager is performing its initial PDO setup."""
        return self._is_starting_pdos

    def _start_network_pdos(self, pdo_starter: Callable[[], None]) -> None:
        """Start network PDOs while marking the manager's initial setup window.

        Args:
            pdo_starter: Callable that starts the network PDOs.
        """
        self._is_starting_pdos = True
        try:
            pdo_starter()
        finally:
            self._is_starting_pdos = False

    def validate_pdo_config(self) -> bool:
        """Check the PDO configuration of every PDO servo supervised by the network.

        Returns:
            True if every PDO servo has a valid PDO configuration, or if there are none.
        """
        return all(servo.validate_pdo_config() for servo in self._net.pdo_servos)

    def start_pdos(
        self,
        refresh_rate: Optional[float] = None,
        watchdog_timeout: Optional[float] = None,
        *,
        servos: "Sequence[PDOServo]",
        pdo_starter: Callable[[], None],
    ) -> None:
        """Start the PDO exchange process.

        Args:
            refresh_rate: Determines how often (seconds) the PDO values will be updated.
            watchdog_timeout: The PDO watchdog time. If not provided it will be set proportional
             to the refresh rate.
            servos: Servos whose PDO watchdog is configured before the exchange starts.
            pdo_starter: Callable that starts the network PDOs before the first exchange.

        Raises:
            ILError: If the PDOs are already active.
        """
        if self._pdo_thread is not None:
            self.stop_pdos()
            raise ILError("PDOs are already active.")
        self._pdo_thread = self.ProcessDataThread(
            net=self._net,
            refresh_rate=refresh_rate,
            watchdog_timeout=watchdog_timeout,
            notify_send_process_data=self._notify_send_process_data,
            notify_receive_process_data=self._notify_receive_process_data,
            notify_exceptions=self._notify_exceptions,
            servos=servos,
            pdo_starter=pdo_starter,
        )
        self._pdo_thread.start()

    def stop_pdos(self) -> None:
        """Stop the PDO exchange process.

        Raises:
            ILError: If the PDOs are not active yet.

        """
        if self._pdo_thread is None:
            raise ILError("The PDO exchange has not started yet.")
        self._pdo_thread.stop()
        self._pdo_thread = None

    @property
    def is_active(self) -> bool:
        """Check if the PDO thread is active.

        Returns:
            True if the PDO thread is active. False otherwise.
        """
        if self._pdo_thread is None:
            return False
        return self._pdo_thread.is_alive()

    def subscribe_to_send_process_data(self, callback: Callable[[], None]) -> None:
        """Subscribe be notified when the RPDO values will be sent.

        Args:
            callback: Callback function.
        """
        if callback in self._pdo_send_observers:
            return
        self._pdo_send_observers.append(callback)

    def subscribe_to_receive_process_data(self, callback: Callable[[], None]) -> None:
        """Subscribe be notified when the TPDO values are received.

        Args:
            callback: Callback function.
        """
        if callback in self._pdo_receive_observers:
            return
        self._pdo_receive_observers.append(callback)

    def subscribe_to_exceptions(self, callback: Callable[[ILError], None]) -> None:
        """Subscribe be notified when there is an exception in the PDO process data thread.

        If a callback is subscribed, the PDO exchange process is paused when an exception is raised.
        It can be resumed using the `resume_pdos` method.

        Args:
            callback: Callback function.
        """
        self._pdo_exceptions_observers.subscribe(callback)

    def unsubscribe_to_send_process_data(self, callback: Callable[[], None]) -> None:
        """Unsubscribe from the send process data notifications.

        Args:
            callback: Subscribed callback function.
        """
        if callback not in self._pdo_send_observers:
            return
        self._pdo_send_observers.remove(callback)

    def unsubscribe_to_receive_process_data(self, callback: Callable[[], None]) -> None:
        """Unsubscribe from the receive process data notifications.

        Args:
            callback: Subscribed callback function.
        """
        if callback not in self._pdo_receive_observers:
            return
        self._pdo_receive_observers.remove(callback)

    def unsubscribe_to_exceptions(self, callback: Callable[[ILError], None]) -> None:
        """Unsubscribe from the exceptions in the process data notifications.

        Args:
            callback: Subscribed callback function.

        """
        self._pdo_exceptions_observers.unsubscribe(callback)

    def _notify_send_process_data(self) -> None:
        """Notify subscribers that the RPDO values will be sent."""
        for callback in self._pdo_send_observers:
            callback()

    def _notify_receive_process_data(self) -> None:
        """Notify subscribers that the TPDO values were received."""
        for callback in self._pdo_receive_observers:
            callback()

    def _notify_exceptions(self, exc: ILError) -> None:
        """Notify subscribers that there was an exception.

        Each subscriber is called in isolation: if one callback raises, the remaining
        callbacks are still notified.

        Args:
            exc: Exception that was raised in the PDO process data thread.
        """
        if not self.validate_pdo_config():
            exc = ILError(
                f"{exc} \nThe PDO exchange has been stopped due to an invalid PDO configuration. "
                "Please, check that the PDO maps are correctly configured."
            )
        self.logger.error(exc)
        self._pdo_exception_publisher.notify(exc)
        self._pdo_thread = None  # If there has been an error, remove the pdo thread reference


class PDONetwork(ABC):
    """Base class for networks whose servos exchange process data."""

    def __init__(self) -> None:
        super().__init__()
        self._pdo_manager = PDONetworkManager(self)
        self._exceptions_in_thread: int = 0
        self._pdo_manager.subscribe_to_exceptions(self._pdo_thread_exception_handler)
        self._pdo_thread_status_observers: list[Callable[[bool], None]] = []

    @property
    @abstractmethod
    def pdo_servos(self) -> "Sequence[PDOServo]":
        """Servos that can take part in the PDO exchange."""

    def _prepare_pdo_thread(self) -> None:
        """Prepare the network before the PDO thread configures the servos.

        The PDO thread calls it before writing the PDO watchdog. Networks that must
        wait for other traffic to finish override it; the default does nothing.
        """

    @abstractmethod
    def start_pdos(self) -> None:
        """Start the process-data exchange."""

    @abstractmethod
    def stop_pdos(self) -> None:
        """Stop the process-data exchange.

        It can be called even if start_pdos has not finished.
        """

    @abstractmethod
    def send_receive_processdata(self, timeout: float) -> None:
        """Send and receive process data.

        Args:
            timeout: Maximum time, in seconds, to wait for the exchange.
        """

    @property
    def pdo_manager(self) -> PDONetworkManager:
        """The PDO manager."""
        return self._pdo_manager

    def _is_pdo_exchange_in_progress(self) -> bool:
        """Whether the network must be kept free from other cyclic traffic.

        Returns:
            True while the PDO exchange is active.
        """
        return self.pdo_manager.is_active

    def subscribe_to_pdo_thread_status(self, callback: Callable[[bool], None]) -> None:
        """Subscribe be notified when the PDO process data thread status changes.

        Args:
            callback: Callback function.
        """
        if callback in self._pdo_thread_status_observers:
            return
        self._pdo_thread_status_observers.append(callback)

    def unsubscribe_from_pdo_thread_status(self, callback: Callable[[bool], None]) -> None:
        """Unsubscribe from PDO thread status changes.

        Args:
            callback: Callback function.
        """
        if callback in self._pdo_thread_status_observers:
            self._pdo_thread_status_observers.remove(callback)

    def activate_pdos(
        self,
        refresh_rate: Optional[float] = None,
        watchdog_timeout: Optional[float] = None,
    ) -> None:
        """Start PDOs and notify the status to the observers.

        Args:
            refresh_rate: Determines how often (seconds) the PDO values will be updated.
            watchdog_timeout: The PDO watchdog time. If not provided it will be set proportional
                to the refresh rate.
        """
        self._activate_pdos_with(
            refresh_rate,
            watchdog_timeout,
            servos=self.pdo_servos,
            pdo_starter=self.start_pdos,
        )

    def _activate_pdos_with(
        self,
        refresh_rate: Optional[float],
        watchdog_timeout: Optional[float],
        *,
        servos: "Sequence[PDOServo]",
        pdo_starter: Callable[[], None],
    ) -> None:
        """Start PDOs for the given servos and notify the status to the observers.

        Args:
            refresh_rate: Determines how often (seconds) the PDO values will be updated.
            watchdog_timeout: The PDO watchdog time. If not provided it will be set proportional
                to the refresh rate.
            servos: Servos taking part in the process-data exchange.
            pdo_starter: Callable that starts the network PDOs before the first exchange.
        """
        n_exceptions = self._exceptions_in_thread
        self.pdo_manager.start_pdos(
            refresh_rate=refresh_rate,
            watchdog_timeout=watchdog_timeout,
            servos=servos,
            pdo_starter=pdo_starter,
        )
        # Make sure that there were no exceptions while starting the PDOs to notify activation
        if self._exceptions_in_thread == n_exceptions:
            self._notify_pdo_thread_status(True)
        else:
            logger.error("There was an exception starting the PDOs, they have not been activated.")

    def deactivate_pdos(self) -> None:
        """Stop PDOs and notify the status to the observers."""
        n_exceptions = self._exceptions_in_thread
        self.pdo_manager.stop_pdos()
        # Make sure that there were no exceptions while stopping the PDOs to notify deactivation
        if self._exceptions_in_thread == n_exceptions:
            self._notify_pdo_thread_status(False)
        else:
            logger.error(
                "There was an exception stopping the PDOs, they have not been deactivated."
            )

    def _pdo_thread_exception_handler(self, exc: Exception) -> None:
        """Callback method for the PDO thread exceptions.

        If an exception occurs during the PDO exchange, the servos are set to PreOp state.

        Args:
            exc: The exception that occurred.
        """
        self._exceptions_in_thread += 1
        logger.error(f"An exception occurred during the PDO exchange: {exc}")
        # Deactivate the PDOs - PDOs will be deactivated for all servos in the network
        if self.pdo_manager.is_active:
            self.deactivate_pdos()
        self._notify_pdo_thread_status(False)

    def _notify_pdo_thread_status(self, status: bool) -> None:
        """Notify changes in PDO thread status.

        Args:
            status: New status of the PDO thread. True if the PDO thread is active, False otherwise.
        """
        for callback in self._pdo_thread_status_observers:
            callback(status)
