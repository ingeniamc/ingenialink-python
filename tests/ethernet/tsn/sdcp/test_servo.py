"""Tests for SDCP servo register access over UDP/IPv6."""

from unittest.mock import MagicMock, patch

import pytest

from ingenialink import RegAccess, RegDtype
from ingenialink.canopen.register import CanopenRegister
from ingenialink.ethernet.tsn.sdcp.enums import SDCPDeviceMode, SDCPProfileFlags
from ingenialink.ethernet.tsn.sdcp.messages import (
    SDCPDeserializer,
    SDCPIdentificationResponse,
    SDCPReadRequest,
    SDCPReadResponse,
    SDCPReadResponseError,
    SDCPWriteRequest,
    SDCPWriteResponse,
    SDCPWriteResponseError,
)
from ingenialink.ethernet.tsn.sdcp.servo import SDCPServo
from ingenialink.ethernet.tsn.servo import TSNServoBase
from ingenialink.exceptions import ILIOError

TARGET = "fe80::1"
INTERFACE = "test-interface"
DICTIONARY_PATH = "test_dictionary.xdf"


@pytest.fixture
def connection_mock() -> MagicMock:
    """Return a mocked SDCP connection."""
    return MagicMock()


@pytest.fixture
def servo(connection_mock: MagicMock) -> SDCPServo:
    """Create an SDCP servo without loading a dictionary or opening a socket.

    Returns:
        SDCP servo with a mocked SDCP connection.
    """
    with (
        patch(
            "ingenialink.ethernet.tsn.sdcp.servo.Servo.__init__",
            return_value=None,
        ),
        patch(
            "ingenialink.ethernet.tsn.sdcp.servo.SDCPConnection",
            return_value=connection_mock,
        ),
    ):
        return SDCPServo(
            target=TARGET,
            interface=INTERFACE,
            dictionary_path=DICTIONARY_PATH,
        )


@pytest.fixture
def register() -> CanopenRegister:
    """Return a mocked unsigned 16-bit CANopen register."""
    register_mock = MagicMock(spec=CanopenRegister)
    register_mock.idx = 0x1000
    register_mock.subidx = 0x00
    register_mock.dtype = RegDtype.U16
    register_mock.access = RegAccess.RW
    register_mock.identifier = "TEST_REGISTER"
    return register_mock


def _identification_response() -> SDCPIdentificationResponse:
    """Return an Identify response for mismatched-operation tests."""
    return SDCPIdentificationResponse(
        transaction_id=0x0000,
        protocol_version=1,
        profile_flags=SDCPProfileFlags(0),
        device_mode=SDCPDeviceMode.APPLICATION,
        serial_number=0x12345678,
        product_code=0x90ABCDEF,
        revision_number=0x00010002,
    )


def test_read_decodes_big_endian_value(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
) -> None:
    """Build a Read request and decode its value as big-endian."""
    connection_mock.request.return_value = SDCPReadResponse(
        transaction_id=0x0000,
        value=b"\x12\x34",
    )

    with (
        patch.object(servo, "_get_reg", return_value=register),
        patch.object(servo, "_notify_register_update") as notify_mock,
    ):
        value = servo.read(register)

    assert value == 0x1234
    connection_mock.request.assert_called_once_with(
        SDCPReadRequest(
            transaction_id=0x0000,
            index=register.idx,
            subindex=register.subidx,
        )
    )
    notify_mock.assert_called_once_with(register, 0x1234)


def test_sdcp_servo_uses_tsn_base_class() -> None:
    """Use the shared TSN servo base for SDCP register access."""
    assert issubclass(SDCPServo, TSNServoBase)


def test_write_encodes_big_endian_value(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
) -> None:
    """Encode a value as big-endian and send it in a Write request."""
    connection_mock.request.return_value = SDCPWriteResponse(
        transaction_id=0x0000,
    )

    with (
        patch.object(servo, "_get_reg", return_value=register),
        patch.object(servo, "_notify_register_update") as notify_mock,
    ):
        servo.write(register, 0x1234)

    connection_mock.request.assert_called_once_with(
        SDCPWriteRequest(
            transaction_id=0x0000,
            index=register.idx,
            subindex=register.subidx,
            value=b"\x12\x34",
        )
    )
    notify_mock.assert_called_once_with(register, 0x1234)


def test_write_preserves_explicit_bytes(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
) -> None:
    """Send explicitly supplied raw bytes without changing their order."""
    connection_mock.request.return_value = SDCPWriteResponse(
        transaction_id=0x0000,
    )
    raw_value = b"\x34\x12"

    with (
        patch.object(servo, "_get_reg", return_value=register),
        patch.object(servo, "_notify_register_update") as notify_mock,
    ):
        servo.write(register, raw_value)

    connection_mock.request.assert_called_once_with(
        SDCPWriteRequest(
            transaction_id=0x0000,
            index=register.idx,
            subindex=register.subidx,
            value=raw_value,
        )
    )
    notify_mock.assert_called_once_with(register, raw_value)


def test_disturbance_data_is_written_in_chunks_of_the_register_size(
    servo: SDCPServo,
    connection_mock: MagicMock,
) -> None:
    """Send disturbance data in DIST_DATA_VALUE-sized chunks instead of byte by byte."""
    connection_mock.request.return_value = SDCPWriteResponse(
        transaction_id=0x0000,
    )
    samples_register = MagicMock(spec=CanopenRegister)
    samples_register.idx = 0x2000
    samples_register.subidx = 0x00
    samples_register.dtype = RegDtype.U32
    samples_register.access = RegAccess.RW
    samples_register.identifier = "DIST_CFG_SAMPLES"
    data_register = MagicMock(spec=CanopenRegister)
    data_register.idx = 0x2001
    data_register.subidx = 0x00
    data_register.dtype = RegDtype.BYTE_ARRAY_512
    data_register.access = RegAccess.WO
    data_register.identifier = "DIST_DATA_VALUE"
    registers = {"DIST_CFG_SAMPLES": samples_register, "DIST_DATA_VALUE": data_register}
    samples = list(range(-137, 138))

    with (
        patch.object(
            servo,
            "_get_reg",
            side_effect=lambda reg, _subnode: registers[reg],
        ),
        patch.object(servo, "_is_disturbance_implemented", return_value=True),
        patch.object(servo, "_notify_register_update"),
    ):
        servo.disturbance_write_data(0, RegDtype.S32, samples)

    requests = [call.args[0] for call in connection_mock.request.call_args_list]
    assert requests[0].value == len(samples).to_bytes(4, "big")
    data_requests = requests[1:]
    assert [len(request.value) for request in data_requests] == [512, 512, 76]
    assert all(request.index == data_register.idx for request in data_requests)
    payload = b"".join(request.value for request in data_requests)
    assert payload == b"".join(sample.to_bytes(4, "big", signed=True) for sample in samples)


def test_read_error_response_raises_il_io_error(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
) -> None:
    """Convert an SDCP Read error response to ILIOError."""
    connection_mock.request.return_value = SDCPReadResponseError(
        transaction_id=0x0000,
        error_code=0x0001,
    )

    with pytest.raises(
        ILIOError,
        match="SDCP read failed with error code 0x0001",
    ):
        servo._read_raw(register)


def test_write_error_response_raises_il_io_error(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
) -> None:
    """Convert an SDCP Write error response to ILIOError."""
    connection_mock.request.return_value = SDCPWriteResponseError(
        transaction_id=0x0000,
        error_code=0x0002,
    )

    with pytest.raises(
        ILIOError,
        match="SDCP write failed with error code 0x0002",
    ):
        servo._write_raw(register, b"\x12\x34")


@pytest.mark.parametrize(
    "response_frame",
    [
        pytest.param(bytes(_identification_response()), id="identification-response"),
        pytest.param(bytes(SDCPWriteResponse(0x0000)), id="write-response"),
        pytest.param(bytes(SDCPWriteResponseError(0x0000, 0x0001)), id="write-error-response"),
        pytest.param(bytes(SDCPReadRequest(0x0000, 0x1000, 0x00)), id="request-without-reply"),
    ],
)
def test_read_rejects_unexpected_response_type(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
    response_frame: bytes,
) -> None:
    """Reject mismatched opcodes, errors, and request-form Read frames."""
    connection_mock.request.return_value = SDCPDeserializer.deserialize(response_frame)

    with pytest.raises(
        ILIOError,
        match="Unexpected SDCP read response",
    ):
        servo._read_raw(register)


@pytest.mark.parametrize(
    "response_frame",
    [
        pytest.param(bytes(_identification_response()), id="identification-response"),
        pytest.param(bytes(SDCPReadResponse(0x0000, b"\x12\x34")), id="read-response"),
        pytest.param(bytes(SDCPReadResponseError(0x0000, 0x0001)), id="read-error-response"),
        pytest.param(
            bytes(SDCPWriteRequest(0x0000, 0x1000, 0x00, b"\x12\x34")),
            id="request-without-reply",
        ),
    ],
)
def test_write_rejects_unexpected_response_type(
    servo: SDCPServo,
    register: CanopenRegister,
    connection_mock: MagicMock,
    response_frame: bytes,
) -> None:
    """Reject mismatched opcodes, errors, and request-form Write frames."""
    connection_mock.request.return_value = SDCPDeserializer.deserialize(response_frame)

    with pytest.raises(
        ILIOError,
        match="Unexpected SDCP write response",
    ):
        servo._write_raw(register, b"\x12\x34")


def test_transaction_id_increments(servo: SDCPServo) -> None:
    """Allocate transaction IDs sequentially from zero."""
    assert servo._next_transaction_id() == 0x0000
    assert servo._next_transaction_id() == 0x0001
    assert servo._next_transaction_id() == 0x0002


def test_transaction_id_wraps(servo: SDCPServo) -> None:
    """Wrap transaction IDs after the maximum 16-bit value."""
    servo._transaction_id = servo._MAX_TRANSACTION_ID

    assert servo._next_transaction_id() == 0xFFFF
    assert servo._next_transaction_id() == 0x0000
