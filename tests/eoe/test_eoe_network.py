import socket

import pytest

from ingenialink.eoe.network import EoECommand, EoENetwork
from ingenialink.ethernet.network import NetProt
from ingenialink.ethernet.servo import EthernetServo


@pytest.mark.eoe
@pytest.mark.selection_coverage_exception(
    issue="https://novantamotion.atlassian.net/browse/INGK-1343"
)
def test_eoe_connection(servo, net):
    eoe_service_ip = "127.0.0.1"
    eoe_service_port = 8888
    net_socket = net._eoe_socket
    ip, port = net_socket.getpeername()
    assert servo.is_alive()
    assert len(net.scan_slaves()) > 0
    assert isinstance(servo, EthernetServo)
    assert net._eoe_service_init
    assert net._eoe_service_started
    assert net.protocol == NetProt.ETH
    assert net_socket.family == socket.AF_INET
    assert net_socket.type == socket.SOCK_DGRAM
    assert ip == eoe_service_ip
    assert port == eoe_service_port


def test_eoe_connection_wrong_ip_address(mocker):
    net = EoENetwork.__new__(EoENetwork)
    net._eoe_socket = mocker.Mock()
    with pytest.raises(ValueError, match="ip_address must be a subnetwork"):
        net.connect_to_slave(
            slave_id=1,
            ip_address="192.168.2.22",
            dictionary="unused",
        )


@pytest.mark.eoe
@pytest.mark.selection_coverage_exception(
    issue="https://novantamotion.atlassian.net/browse/INGK-1343"
)
def test_eoe_disconnection(setup_descriptor):
    disconnected_servos = []

    def dummy_callback(servo):
        disconnected_servos.append(servo.ip)

    net = EoENetwork(setup_descriptor.ifname)
    servo = net.connect_to_slave(
        slave_id=setup_descriptor.slave,
        ip_address=setup_descriptor.ip,
        dictionary=setup_descriptor.dictionary,
        disconnect_callback=dummy_callback,
    )
    assert servo.target == setup_descriptor.ip

    assert len(disconnected_servos) == 0
    net.disconnect_from_slave(servo)
    assert not net._eoe_service_init
    assert not net._eoe_service_started
    assert len(net.servos) == 0
    assert len(disconnected_servos) == 1
    assert disconnected_servos[0] == setup_descriptor.ip


@pytest.mark.parametrize(
    "cmd, data",
    [
        (EoECommand.EOE_START, None),
        (EoECommand.SCAN, None),
        (EoECommand.INIT, b"example_ifname"),
        (EoECommand.CONFIG, b"\x01\x00\x16\x03\xa8\xc0\x00\xff\xff\xff"),
    ],
)
def test_eoe_command_msg(cmd, data):
    data_bytes = b"" if data is None else data
    data_filling = EoENetwork.NULL_TERMINATOR * (EoENetwork.EOE_MSG_DATA_SIZE - len(data_bytes))
    msg = EoENetwork._build_eoe_command_msg(cmd.value, data_bytes)
    cmd_field = msg[: EoENetwork.EOE_MSG_CMD_SIZE]
    data_field = msg[-EoENetwork.EOE_MSG_DATA_SIZE :]
    assert len(msg) == EoENetwork.EOE_MSG_FRAME_SIZE
    assert int.from_bytes(cmd_field, "little") == cmd.value
    assert data_field == data_bytes + data_filling
