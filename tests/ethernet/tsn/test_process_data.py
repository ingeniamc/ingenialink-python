import select
import socket
import threading
import time
from collections.abc import Callable, Iterator
from functools import partial
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import Mock

import pytest

from ingenialink.ethernet.tsn import process_data
from ingenialink.ethernet.tsn.process_data import (
    BestEffortProcessDataBackend,
    NativeTSNOptions,
    NativeTSNProcessDataBackend,
    PDOBackend,
    ProcessDataChannelConfig,
    UDPProcessDataChannel,
    create_process_data_backend,
)
from ingenialink.exceptions import ILError, ILPDOExchangeError
from ingenialink.pdo import PDOServo

LOOPBACK = "::1"
COMMAND_SIZE = 4
FEEDBACK_SIZE = 3
SERVO_A = Mock(spec=PDOServo, name="servo_a")
SERVO_B = Mock(spec=PDOServo, name="servo_b")
SERVO_C = Mock(spec=PDOServo, name="servo_c")
GOOD_SERVO = Mock(spec=PDOServo, name="good_servo")
BAD_SERVO = Mock(spec=PDOServo, name="bad_servo")


class DriveResponder(threading.Thread):
    """Drive double that answers every command with a fixed feedback payload."""

    def __init__(self, sock: socket.socket, feedback: bytes) -> None:
        """Store the socket to serve and the feedback to answer with."""
        super().__init__(daemon=True)
        self._sock = sock
        self._feedback = feedback
        self._stop_event = threading.Event()
        self.commands: list[bytes] = []

    def run(self) -> None:
        """Answer each received command until stopped.

        On Windows, a reply to a channel that was already closed surfaces as
        ``ConnectionResetError`` on the next ``recvfrom``; that is not a drive failure.
        """
        while not self._stop_event.is_set():
            if not select.select([self._sock], [], [], 0.05)[0]:
                continue
            try:
                command, peer = self._sock.recvfrom(65_535)
            except ConnectionResetError:
                continue
            self.commands.append(command)
            try:
                self._sock.sendto(self._feedback, peer)
            except ConnectionResetError:
                continue

    def stop(self) -> None:
        """Stop answering and wait for the thread to finish."""
        self._stop_event.set()
        self.join()


@pytest.fixture
def make_drive() -> Iterator[Callable[[], socket.socket]]:
    """Create loopback UDP sockets that play the drives. Skipped when IPv6 is unavailable.

    Yields:
        A factory that creates one drive socket per call.
    """
    created: list[socket.socket] = []

    def make() -> socket.socket:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            sock.bind((LOOPBACK, 0))
        except OSError as error:
            sock.close()
            pytest.skip(f"IPv6 loopback is not available: {error}")
        created.append(sock)
        return sock

    yield make
    for sock in created:
        sock.close()


@pytest.fixture
def start_responder() -> Iterator[Callable[[socket.socket, bytes], DriveResponder]]:
    """Start drive responders and stop them after the test.

    Yields:
        A function that starts a responder for a drive socket.
    """
    started: list[DriveResponder] = []

    def start(sock: socket.socket, feedback: bytes) -> DriveResponder:
        responder = DriveResponder(sock, feedback)
        responder.start()
        started.append(responder)
        return responder

    yield start
    for responder in started:
        responder.stop()


def _config(drive: socket.socket, **overrides: Any) -> ProcessDataChannelConfig:
    values: dict[str, Any] = {
        "remote_address": LOOPBACK,
        "remote_port": drive.getsockname()[1],
        "interface_index": 0,
        "command_size": COMMAND_SIZE,
        "feedback_size": FEEDBACK_SIZE,
        **overrides,
    }
    return ProcessDataChannelConfig(**values)


def _wait_readable(sock: socket.socket, timeout: float = 2.0) -> None:
    readable, _, _ = select.select([sock], [], [], timeout)
    assert readable, "No datagram arrived"


def _free_port() -> int:
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
        probe.bind((LOOPBACK, 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def connected_pair(
    make_drive: Callable[[], socket.socket],
) -> Iterator[tuple[socket.socket, UDPProcessDataChannel]]:
    """Open a channel towards a loopback drive and yield the drive socket with it.

    Yields:
        The drive socket and the opened channel.
    """
    drive = make_drive()
    opened = UDPProcessDataChannel(_config(drive))
    opened.open()
    yield drive, opened
    opened.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"remote_address": "not-an-address"},
        {"remote_address": "fe80::1"},
        {"remote_port": 0},
        {"command_size": 0},
    ],
)
def test_channel_config_rejects_invalid_endpoint(overrides):
    """Test that an invalid address, a link-local address without scope, or a size is rejected."""
    values = {
        "remote_address": LOOPBACK,
        "remote_port": 9,
        "interface_index": 0,
        "command_size": COMMAND_SIZE,
        "feedback_size": FEEDBACK_SIZE,
        **overrides,
    }
    with pytest.raises(ValueError):
        ProcessDataChannelConfig(**values)


@pytest.mark.parametrize("overrides", [{"cycle_period_s": 0.0}, {"tx_offset_s": -0.001}])
def test_native_options_reject_invalid_timing(overrides):
    """Test that non-positive periods and negative offsets are rejected."""
    with pytest.raises(ValueError):
        NativeTSNOptions(**overrides)


def test_send_writes_one_datagram_of_the_configured_size(connected_pair):
    """Test that a command of the configured size is sent as one datagram."""
    drive, channel = connected_pair

    channel.send(b"\x01\x02\x03\x04")

    _wait_readable(drive)
    payload, _ = drive.recvfrom(64)
    assert payload == b"\x01\x02\x03\x04"
    with pytest.raises(ValueError):
        channel.send(b"\x01")


def test_receive_returns_payload_of_the_expected_size(connected_pair):
    """Test that a feedback of the expected size is returned, and nothing is pending otherwise."""
    drive, channel = connected_pair
    assert channel.receive_feedback() is None
    drive.sendto(b"abc", (LOOPBACK, channel.socket.getsockname()[1]))
    _wait_readable(channel.socket)
    assert channel.receive_feedback() == b"abc"


@pytest.mark.parametrize("payload", [b"ab", b"abcd"])
def test_receive_discards_feedback_of_wrong_size(connected_pair, payload):
    """Test that a feedback with an unexpected size is dropped."""
    drive, channel = connected_pair
    drive.sendto(payload, (LOOPBACK, channel.socket.getsockname()[1]))
    _wait_readable(channel.socket)
    assert channel.receive_feedback() is None


def test_discard_pending_drops_every_queued_datagram(connected_pair):
    """Test that discard_pending empties the receive queue."""
    drive, channel = connected_pair
    port = channel.socket.getsockname()[1]
    for _ in range(3):
        drive.sendto(b"abc", (LOOPBACK, port))
    _wait_readable(channel.socket)
    assert channel.discard_pending() == 3
    assert channel.receive_feedback() is None


def test_closed_channel_rejects_use_and_close_is_idempotent(make_drive):
    """Test that a closed channel cannot send and that closing it again is harmless."""
    channel = UDPProcessDataChannel(_config(make_drive()))
    channel.open()
    channel.close()
    channel.close()
    with pytest.raises(ILPDOExchangeError):
        channel.send(b"\x00" * COMMAND_SIZE)


def test_failed_bind_leaves_channel_closed(make_drive):
    """Test that a channel whose local address cannot be bound stays closed."""
    channel = UDPProcessDataChannel(_config(make_drive(), local_address="2001:db8::1"))
    with pytest.raises(ILPDOExchangeError):
        channel.open()
    with pytest.raises(ILPDOExchangeError):
        channel.receive_feedback()


@pytest.fixture
def backend() -> Iterator[BestEffortProcessDataBackend[PDOServo]]:
    """Best-effort backend that is closed after the test.

    Yields:
        A backend instance to use in the test.
    """
    instance: BestEffortProcessDataBackend[PDOServo] = BestEffortProcessDataBackend()
    yield instance
    instance.close()


def test_exchange_returns_feedback_of_every_drive(make_drive, start_responder, backend):
    """Test that the feedback of all the drives is returned together and commands are delivered."""
    drive_a, drive_b = make_drive(), make_drive()
    responder_a = start_responder(drive_a, b"aaa")
    start_responder(drive_b, b"bbb")
    backend.open({SERVO_A: _config(drive_a), SERVO_B: _config(drive_b)}, {})

    result = backend.exchange({SERVO_A: b"1111", SERVO_B: b"2222"}, timeout=2.0)

    assert result.feedback == {SERVO_A: b"aaa", SERVO_B: b"bbb"}
    assert result.failed == ()
    assert responder_a.commands == [b"1111"]


def test_silent_drive_fails_the_whole_group_without_feedback(make_drive, start_responder, backend):
    """Test that one silent drive leaves the group without feedback and reports it as failed."""
    drive_a, drive_b = make_drive(), make_drive()
    start_responder(drive_a, b"aaa")
    backend.open({SERVO_A: _config(drive_a), SERVO_B: _config(drive_b)}, {})

    result = backend.exchange({SERVO_A: b"1111", SERVO_B: b"2222"}, timeout=0.1)

    assert result.feedback == {}
    assert result.failed == (SERVO_B,)


def test_silent_drives_share_one_deadline(make_drive, backend):
    """Test that the wait for several silent drives is bounded by a single timeout."""
    backend.open({SERVO_A: _config(make_drive()), SERVO_B: _config(make_drive())}, {})
    timeout = 0.3

    started = time.monotonic()
    result = backend.exchange({SERVO_A: b"1111", SERVO_B: b"2222"}, timeout=timeout)
    elapsed = time.monotonic() - started

    assert set(result.failed) == {SERVO_A, SERVO_B}
    assert elapsed < 1.5 * timeout


def test_stale_datagrams_are_not_returned_as_feedback(make_drive, start_responder, backend):
    """Test that feedback queued before the cycle is discarded and only the fresh one is used."""
    drive = make_drive()
    local_port = _free_port()
    backend.open({SERVO_A: _config(drive, local_port=local_port)}, {})
    drive.sendto(b"old", (LOOPBACK, local_port))
    time.sleep(0.05)
    start_responder(drive, b"new")

    result = backend.exchange({SERVO_A: b"1111"}, timeout=2.0)

    assert result.feedback == {SERVO_A: b"new"}


def test_failed_open_releases_channels_already_opened(make_drive, backend):
    """Test that a drive that cannot be opened leaves no channel open and fails the backend."""
    good_port = _free_port()
    good = _config(make_drive(), local_port=good_port)
    bad = _config(make_drive(), local_address="2001:db8::1")

    with pytest.raises(ILPDOExchangeError):
        backend.open({GOOD_SERVO: good, BAD_SERVO: bad}, {})

    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
        probe.bind(("::", good_port, 0, 0))
    with pytest.raises(ILPDOExchangeError):
        backend.exchange({GOOD_SERVO: b"1111"}, timeout=0.01)


def test_factory_creates_best_effort_backend_by_default():
    """Test that the best-effort backend is created when no options are given."""
    backend = create_process_data_backend(PDOBackend.BEST_EFFORT, 0.01, None)

    assert isinstance(backend, BestEffortProcessDataBackend)


def test_best_effort_backend_is_not_free_running():
    """Test that the best-effort backend declares that exchange waits for its cycle."""
    assert BestEffortProcessDataBackend().is_free_running is False


def test_factory_rejects_native_backend_when_the_extension_is_missing(monkeypatch):
    """Test that requesting the native backend without the extension fails with no fallback."""
    missing = ImportError("No module named 'ingenialink.tsn._native'")
    monkeypatch.setattr(process_data, "_NATIVE_IMPORT_ERROR", missing)

    with pytest.raises(ILError) as error:
        create_process_data_backend(PDOBackend.NATIVE_TSN, 0.01, None)

    assert str(error.value) == "The native TSN PDO backend is not available on this platform."
    assert error.value.__cause__ is missing


def test_factory_rejects_native_options_with_best_effort():
    """Test that native options cannot be combined with the best-effort backend."""
    with pytest.raises(ValueError):
        create_process_data_backend(PDOBackend.BEST_EFFORT, 0.01, NativeTSNOptions())


def test_factory_rejects_receive_timeout_longer_than_cycle():
    """Test that inconsistent native options are rejected before the backend is requested."""
    options = NativeTSNOptions(cycle_period_s=0.01, receive_timeout_s=0.02)

    with pytest.raises(ValueError):
        create_process_data_backend(PDOBackend.NATIVE_TSN, 0.01, options)


class _FakeNativeWorld:
    """Records the calls made to the fake native extension."""

    def __init__(self) -> None:
        self.backends: list[_FakeNativeBackend] = []
        self.events: list[tuple[str, int]] = []
        self.failing_start_ports: set[int] = set()
        self.failing_start_errors: dict[int, BaseException] = {}
        self.failing_exit_ports: set[int] = set()
        self.failing_diagnostics_ports: set[int] = set()


class _FakeNativeBackend:
    def __init__(self, world: _FakeNativeWorld, **kwargs: Any) -> None:
        self.world = world
        self.kwargs = kwargs
        self.port: int = kwargs["remote_port"]
        self.initial_command: Optional[bytes] = None
        self.commands: list[bytes] = []
        self.feedback: list[bytes] = []
        self.diagnostic_values: dict[str, Any] = {
            "state": FAKE_STATE_RUNNING,
            "last_error": 0,
            "socket_error_count": 0,
            "feedback_timeout_count": 0,
            "missed_cycle_count": 0,
            "tx_timestamp_count": 0,
            "tx_timestamp_missing_count": 0,
        }
        world.backends.append(self)

    @property
    def diagnostics(self) -> dict[str, Any]:
        if self.port in self.world.failing_diagnostics_ports:
            raise RuntimeError("cannot read the diagnostics")
        return dict(self.diagnostic_values)

    def running(self, initial_command: bytes) -> "_FakeRunningContext":
        self.initial_command = initial_command
        return _FakeRunningContext(self)

    def write_command(self, command: bytes) -> None:
        self.commands.append(command)

    def read_feedback(self) -> Optional[bytes]:
        return self.feedback.pop(0) if self.feedback else None


class _FakeRunningContext:
    def __init__(self, backend: _FakeNativeBackend) -> None:
        self.backend = backend

    def __enter__(self) -> "_FakeNativeBackend":
        world = self.backend.world
        if self.backend.port in world.failing_start_ports:
            raise RuntimeError("cannot start the worker")
        if self.backend.port in world.failing_start_errors:
            raise world.failing_start_errors[self.backend.port]
        world.events.append(("start", self.backend.port))
        return self.backend

    def __exit__(self, *exc_info: object) -> None:
        world = self.backend.world
        world.events.append(("stop", self.backend.port))
        if self.backend.port in world.failing_exit_ports:
            raise RuntimeError("cannot stop the worker")


FAKE_STATE_RUNNING = 2


@pytest.fixture
def native(monkeypatch) -> _FakeNativeWorld:
    world = _FakeNativeWorld()
    fake_module = SimpleNamespace(
        STATE_RUNNING=FAKE_STATE_RUNNING,
        _Backend=partial(_FakeNativeBackend, world),
    )
    monkeypatch.setattr(process_data, "_native", fake_module, raising=False)
    monkeypatch.setattr(process_data, "_NATIVE_IMPORT_ERROR", None)
    return world


def _native_config(remote_port: int) -> ProcessDataChannelConfig:
    return ProcessDataChannelConfig(
        remote_address=LOOPBACK,
        remote_port=remote_port,
        interface_index=0,
        command_size=COMMAND_SIZE,
        feedback_size=FEEDBACK_SIZE,
    )


def _native_backend() -> NativeTSNProcessDataBackend[PDOServo]:
    backend = create_process_data_backend(PDOBackend.NATIVE_TSN, 0.01, None)
    assert isinstance(backend, NativeTSNProcessDataBackend)
    return backend


@pytest.mark.usefixtures("native")
def test_factory_creates_native_backend_when_available():
    """Test that the native backend is created when the extension is available."""
    assert isinstance(_native_backend(), NativeTSNProcessDataBackend)


@pytest.mark.usefixtures("native")
def test_native_backend_is_free_running():
    """Test that the native backend declares that its workers run their own cycle."""
    assert _native_backend().is_free_running is True


def test_factory_rejects_tx_offset_that_leaves_no_room_for_the_guard():
    """Test that a transmission offset that leaves no room for the guard time is rejected.

    The check runs before the availability check, so it does not need the extension.
    """
    options = NativeTSNOptions(cycle_period_s=0.001, tx_offset_s=0.0007)

    with pytest.raises(ValueError):
        create_process_data_backend(PDOBackend.NATIVE_TSN, 0.01, options)


def test_native_workers_receive_the_cycle_timing_and_initial_command(native):
    """Test that each worker gets its timing in nanoseconds and its initial RPDO data."""
    options = NativeTSNOptions(cycle_period_s=0.01, tx_offset_s=0.002, hw_tx_timestamping=True)
    backend = create_process_data_backend(PDOBackend.NATIVE_TSN, 0.02, options)

    backend.open({SERVO_A: _native_config(1001)}, {SERVO_A: b"1111"})

    worker = native.backends[0]
    assert worker.kwargs["cycle_period_ns"] == 10_000_000
    assert worker.kwargs["receive_timeout_ns"] == 10_000_000
    assert worker.kwargs["tx_offset_ns"] == 2_000_000
    assert worker.kwargs["hw_tx_timestamping"] is True
    assert worker.initial_command == b"1111"
    backend.close()


def test_native_open_stops_the_workers_already_started_when_one_fails(native):
    """Test that a failed start leaves no worker running and reports the failure."""
    native.failing_start_ports.add(1002)
    backend = _native_backend()

    with pytest.raises(ILPDOExchangeError):
        backend.open(
            {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)},
            {SERVO_A: b"1", SERVO_B: b"2"},
        )

    assert native.events == [("start", 1001), ("stop", 1001)]
    with pytest.raises(ILPDOExchangeError):
        backend.exchange({SERVO_A: b"1111"}, timeout=0.0)


def test_native_exchange_returns_new_feedback_and_reports_feedback_timeouts(native):
    """Test that exchange returns only available feedback and flags the timed-out drive."""
    backend = _native_backend()
    backend.open(
        {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)},
        {SERVO_A: b"1", SERVO_B: b"2"},
    )
    worker_a, worker_b = native.backends
    worker_a.feedback.append(b"aaa")
    worker_b.diagnostic_values["feedback_timeout_count"] = 1

    result = backend.exchange({SERVO_A: b"3333", SERVO_B: b"4444"}, timeout=0.0)

    assert result.feedback == {SERVO_A: b"aaa"}
    assert result.failed == (SERVO_B,)
    assert worker_a.commands == [b"3333"]
    assert worker_b.commands == [b"4444"]
    backend.close()


@pytest.mark.parametrize("timeout", [0.0, 1.0])
def test_native_exchange_without_new_feedback_is_not_an_error(native, timeout):
    """Test that a call without new feedback returns an empty result whatever the timeout."""
    backend = _native_backend()
    backend.open({SERVO_A: _native_config(1001)}, {SERVO_A: b"1"})
    worker = native.backends[0]

    result = backend.exchange({SERVO_A: b"2222"}, timeout=timeout)

    assert result.feedback == {}
    assert result.failed == ()
    assert worker.commands == [b"2222"]
    backend.close()


def test_native_exchange_fails_when_a_worker_stops(native):
    """Test that a worker that left the running state fails the exchange with its error."""
    backend = _native_backend()
    backend.open({SERVO_A: _native_config(1001)}, {SERVO_A: b"1"})
    worker = native.backends[0]
    worker.diagnostic_values["state"] = 0
    worker.diagnostic_values["last_error"] = 17

    with pytest.raises(ILPDOExchangeError, match=r"last_error=17"):
        backend.exchange({SERVO_A: b"1111"}, timeout=0.0)
    backend.close()


@pytest.mark.parametrize(
    "commands",
    [{SERVO_A: b"1111"}, {SERVO_A: b"1111", SERVO_B: b"2222", SERVO_C: b"3333"}],
    ids=["missing-drive", "extra-drive"],
)
def test_native_exchange_rejects_commands_that_do_not_match_the_drives(native, commands):
    """Test that commands for other drives are rejected before any worker is written to."""
    backend = _native_backend()
    backend.open(
        {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)},
        {SERVO_A: b"1", SERVO_B: b"2"},
    )

    with pytest.raises(ILPDOExchangeError, match="do not match"):
        backend.exchange(commands, timeout=0.0)

    assert [worker.commands for worker in native.backends] == [[], []]
    backend.close()


def test_native_close_stops_workers_in_reverse_order_even_if_one_fails(native):
    """Test that a failing stop does not prevent the other workers from stopping."""
    native.failing_exit_ports.add(1002)
    backend = _native_backend()
    backend.open(
        {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)},
        {SERVO_A: b"1", SERVO_B: b"2"},
    )

    with pytest.raises(ILPDOExchangeError, match="servo_b"):
        backend.close()

    assert native.events[2:] == [("stop", 1002), ("stop", 1001)]
    backend.close()
    assert native.events[2:] == [("stop", 1002), ("stop", 1001)]


def test_native_open_rejects_initial_commands_that_do_not_match_the_drives(native):
    """Test that mismatched initial commands are rejected before any worker starts."""
    backend = _native_backend()

    with pytest.raises(ILPDOExchangeError, match="do not match"):
        backend.open(
            {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)}, {SERVO_A: b"1"}
        )

    assert native.backends == []
    assert native.events == []


def test_native_open_stops_started_workers_on_a_non_native_error(native):
    """Test that an interrupt during startup still stops the workers already started."""
    native.failing_start_errors[1002] = KeyboardInterrupt()
    backend = _native_backend()

    with pytest.raises(KeyboardInterrupt):
        backend.open(
            {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)},
            {SERVO_A: b"1", SERVO_B: b"2"},
        )

    assert native.events == [("start", 1001), ("stop", 1001)]


def test_native_open_keeps_the_start_error_when_the_rollback_also_fails(native):
    """Test that a failed rollback does not hide the error that started it."""
    start_error = RuntimeError("cannot start the worker")
    native.failing_start_errors[1002] = start_error
    native.failing_exit_ports.add(1001)
    backend = _native_backend()

    with pytest.raises(ILPDOExchangeError) as raised:
        backend.open(
            {SERVO_A: _native_config(1001), SERVO_B: _native_config(1002)},
            {SERVO_A: b"1", SERVO_B: b"2"},
        )

    assert raised.value.__cause__ is start_error
    assert native.events == [("start", 1001), ("stop", 1001)]


def test_native_open_stops_a_worker_whose_first_diagnostics_read_fails(native):
    """Test that a worker started before its diagnostics fail is still stopped on rollback."""
    native.failing_diagnostics_ports.add(1001)
    native.failing_exit_ports.add(1001)
    backend = _native_backend()

    with pytest.raises(ILPDOExchangeError, match="cannot read the diagnostics"):
        backend.open({SERVO_A: _native_config(1001)}, {SERVO_A: b"1"})

    assert native.events == [("start", 1001), ("stop", 1001)]
