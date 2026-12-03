import select
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from ingenialink.ethernet.tsn.process_data import (
    BestEffortProcessDataBackend,
    NativeTSNOptions,
    PDOBackend,
    ProcessDataChannelConfig,
    UDPProcessDataChannel,
    create_process_data_backend,
)
from ingenialink.exceptions import ILError, ILPDOExchangeError

LOOPBACK = "::1"
COMMAND_SIZE = 4
FEEDBACK_SIZE = 3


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
def backend() -> Iterator[BestEffortProcessDataBackend[str]]:
    """Best-effort backend that is closed after the test.

    Yields:
        A backend instance to use in the test.
    """
    instance: BestEffortProcessDataBackend[str] = BestEffortProcessDataBackend()
    yield instance
    instance.close()


def test_exchange_returns_feedback_of_every_drive(make_drive, start_responder, backend):
    """Test that the feedback of all the drives is returned together and commands are delivered."""
    drive_a, drive_b = make_drive(), make_drive()
    responder_a = start_responder(drive_a, b"aaa")
    start_responder(drive_b, b"bbb")
    backend.open({"a": _config(drive_a), "b": _config(drive_b)}, {})

    result = backend.exchange({"a": b"1111", "b": b"2222"}, timeout=2.0)

    assert result.feedback == {"a": b"aaa", "b": b"bbb"}
    assert result.failed == ()
    assert responder_a.commands == [b"1111"]


def test_silent_drive_fails_the_whole_group_without_feedback(make_drive, start_responder, backend):
    """Test that one silent drive leaves the group without feedback and reports it as failed."""
    drive_a, drive_b = make_drive(), make_drive()
    start_responder(drive_a, b"aaa")
    backend.open({"a": _config(drive_a), "b": _config(drive_b)}, {})

    result = backend.exchange({"a": b"1111", "b": b"2222"}, timeout=0.1)

    assert result.feedback == {}
    assert result.failed == ("b",)


def test_silent_drives_share_one_deadline(make_drive, backend):
    """Test that the wait for several silent drives is bounded by a single timeout."""
    backend.open({"a": _config(make_drive()), "b": _config(make_drive())}, {})
    timeout = 0.3

    started = time.monotonic()
    result = backend.exchange({"a": b"1111", "b": b"2222"}, timeout=timeout)
    elapsed = time.monotonic() - started

    assert set(result.failed) == {"a", "b"}
    assert elapsed < 1.5 * timeout


def test_stale_datagrams_are_not_returned_as_feedback(make_drive, start_responder, backend):
    """Test that feedback queued before the cycle is discarded and only the fresh one is used."""
    drive = make_drive()
    local_port = _free_port()
    backend.open({"a": _config(drive, local_port=local_port)}, {})
    drive.sendto(b"old", (LOOPBACK, local_port))
    time.sleep(0.05)
    start_responder(drive, b"new")

    result = backend.exchange({"a": b"1111"}, timeout=2.0)

    assert result.feedback == {"a": b"new"}


def test_failed_open_releases_channels_already_opened(make_drive, backend):
    """Test that a drive that cannot be opened leaves no channel open and fails the backend."""
    good_port = _free_port()
    good = _config(make_drive(), local_port=good_port)
    bad = _config(make_drive(), local_address="2001:db8::1")

    with pytest.raises(ILPDOExchangeError):
        backend.open({"good": good, "bad": bad}, {})

    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
        probe.bind(("::", good_port, 0, 0))
    with pytest.raises(ILPDOExchangeError):
        backend.exchange({"good": b"1111"}, timeout=0.01)


def test_factory_creates_best_effort_backend_by_default():
    """Test that the best-effort backend is created when no options are given."""
    backend = create_process_data_backend(PDOBackend.BEST_EFFORT, 0.01, None)

    assert isinstance(backend, BestEffortProcessDataBackend)


def test_factory_rejects_native_backend_on_this_platform():
    """Test that requesting the native backend fails with a clear error and no fallback."""
    with pytest.raises(ILError) as error:
        create_process_data_backend(PDOBackend.NATIVE_TSN, 0.01, None)

    assert str(error.value) == "The native TSN PDO backend is not available on this platform."


def test_factory_rejects_native_options_with_best_effort():
    """Test that native options cannot be combined with the best-effort backend."""
    with pytest.raises(ValueError):
        create_process_data_backend(PDOBackend.BEST_EFFORT, 0.01, NativeTSNOptions())


def test_factory_rejects_receive_timeout_longer_than_cycle():
    """Test that inconsistent native options are rejected before the backend is requested."""
    options = NativeTSNOptions(cycle_period_s=0.01, receive_timeout_s=0.02)

    with pytest.raises(ValueError):
        create_process_data_backend(PDOBackend.NATIVE_TSN, 0.01, options)
