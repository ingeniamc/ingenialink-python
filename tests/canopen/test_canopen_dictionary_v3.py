from xml.etree import ElementTree

import pytest

import tests.resources.canopen
import tests.resources.ethernet
from ingenialink import CanopenRegister
from ingenialink.bitfield import BitField
from ingenialink.canopen.dictionary import CanopenDictionaryV3
from ingenialink.dictionary import CanOpenObjectType, Interface, SubnodeType
from ingenialink.ethernet.dictionary import SDCPDictionaryV3
from ingenialink.exceptions import ILDictionaryParseError

SINGLE_AXIS_BASE_SUBNODES = {0: SubnodeType.COMMUNICATION, 1: SubnodeType.MOTION}


def test_read_dictionary():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    expected_device_attr = {
        "path": dictionary_path,
        "version": "3.0",
        "firmware_version": "2.4.1",
        "product_code": 61939713,
        "part_number": "EVS-NET-C",
        "revision_number": 196617,
        "interface": Interface.CAN,
        "subnodes": SINGLE_AXIS_BASE_SUBNODES,
        "is_safe": False,
        "image": "image-text",
    }

    canopen_dict = CanopenDictionaryV3(dictionary_path)

    for attr, value in expected_device_attr.items():
        assert getattr(canopen_dict, attr) == value


def test_read_dictionary_file_not_found():
    dictionary_path = "false.xdf"

    with pytest.raises(FileNotFoundError):
        CanopenDictionaryV3(dictionary_path)


def test_read_dictionary_registers():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    expected_regs_per_subnode = {
        0: [
            "DRV_DIAG_ERROR_LAST_COM",
            "DRV_AXIS_NUMBER",
            "CIA301_COMMS_RPDO1",
            "CIA301_COMMS_RPDO1_1",
            "CIA301_COMMS_RPDO1_2",
            "CIA301_COMMS_RPDO1_3",
            "CIA301_COMMS_RPDO1_MAP",
            "CIA301_COMMS_RPDO1_MAP_1",
        ],
        1: ["COMMU_ANGLE_SENSOR", "DRV_STATE_CONTROL"],
    }

    canopen_dict = CanopenDictionaryV3(dictionary_path)

    for subnode in expected_regs_per_subnode:
        subnode_registers = canopen_dict.registers(subnode)
        assert expected_regs_per_subnode[subnode] == list(subnode_registers)
        for reg in subnode_registers.values():
            assert isinstance(reg, CanopenRegister)


@pytest.mark.parametrize(
    "dictionary_path, dictionary_class, device_element, register_id, axis",
    [
        (
            tests.resources.canopen.TEST_DICT_CAN_V3,
            CanopenDictionaryV3,
            "CANDevice",
            "DRV_DIAG_ERROR_LAST_COM",
            0,
        ),
        (
            tests.resources.ethernet.TEST_DICT_SDCP_v3,
            SDCPDictionaryV3,
            "ETH-SDCP",
            "DRV_ID_PRODUCT_CODE",
            1,
        ),
    ],
)
def test_read_canopen_subitem_tags(
    tmp_path, dictionary_path, dictionary_class, device_element, register_id, axis
):
    """CAN and SDCP subitems preserve custom tags and support tag lookup."""
    tree = ElementTree.parse(dictionary_path)
    subitem = tree.find(f'.//{device_element}//Subitem[@id="{register_id}"]')
    assert subitem is not None
    tags_element = ElementTree.SubElement(subitem, "Tags")
    ElementTree.SubElement(tags_element, "Tag").text = "vendor-extension"

    dictionary_path = tmp_path / "tagged-canopen.xdf"
    tree.write(dictionary_path, encoding="utf-8", xml_declaration=True)
    dictionary = dictionary_class(dictionary_path.as_posix())

    assert dictionary.has_tags
    register = dictionary.registers(axis)[register_id]
    assert register.tags == frozenset({"vendor-extension"})
    assert list(dictionary.get_registers_by_tag("vendor-extension")) == [register]


def test_read_dictionary_registers_multiaxis():
    expected_num_registers_per_subnode = {0: 4, 1: 1, 2: 1}
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3_AXIS

    canopen_dict = CanopenDictionaryV3(dictionary_path)
    assert canopen_dict.subnodes == {
        0: SubnodeType.COMMUNICATION,
        1: SubnodeType.MOTION,
        2: SubnodeType.MOTION,
    }
    for subnode in expected_num_registers_per_subnode:
        num_registers = len(canopen_dict.registers(subnode))
        assert num_registers == expected_num_registers_per_subnode[subnode]


def test_read_dictionary_categories():
    expected_categories = [
        "OTHERS",
        "IDENTIFICATION",
    ]
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3

    canopen_dict = CanopenDictionaryV3(dictionary_path)

    assert canopen_dict.categories.category_ids == expected_categories


def test_read_dictionary_errors():
    expected_errors = [
        0x00003280,
        0x00002280,
    ]
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3

    canopen_dict = CanopenDictionaryV3(dictionary_path)

    assert list(canopen_dict.errors) == expected_errors


def test_read_xdf_register():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    idx = 0x580F
    subidx = 0x00
    reg_id = "DRV_DIAG_ERROR_LAST_COM"
    subnode = 0

    canopen_dict = CanopenDictionaryV3(dictionary_path)
    target_register = canopen_dict.registers(subnode)[reg_id]

    assert isinstance(target_register, CanopenRegister)
    assert target_register.idx == idx
    assert target_register.subidx == subidx


def test_object():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    canopen_dict = CanopenDictionaryV3(dictionary_path)
    canopen_object = canopen_dict.get_object("CIA301_COMMS_RPDO1_MAP", 0)
    assert canopen_object.uid == "CIA301_COMMS_RPDO1_MAP"
    assert canopen_object.object_type == CanOpenObjectType.RECORD
    reg_subindex = [0, 1]
    reg_uids = ["CIA301_COMMS_RPDO1_MAP", "CIA301_COMMS_RPDO1_MAP_1"]
    reg_index = [0x1600, 0x1600]
    for index, reg in enumerate(canopen_object.registers):
        assert isinstance(reg, CanopenRegister)
        assert reg.idx == reg_index[index]
        assert reg.identifier == reg_uids[index]
        assert reg.subidx == reg_subindex[index]


def test_object_not_exist():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    canopen_dict = CanopenDictionaryV3(dictionary_path)
    with pytest.raises(KeyError):
        canopen_dict.get_object("NOT_EXISTING_UID", 0)


def test_safety_pdo_not_implemented():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    canopen_dict = CanopenDictionaryV3(dictionary_path)
    with pytest.raises(NotImplementedError):
        canopen_dict.get_safety_rpdo("NOT_EXISTING_UID")
    with pytest.raises(NotImplementedError):
        canopen_dict.get_safety_tpdo("NOT_EXISTING_UID")


def test_wrong_dictionary():
    with pytest.raises(
        ILDictionaryParseError, match="Dictionary cannot be used for the chosen communication"
    ):
        CanopenDictionaryV3(tests.resources.TEST_DICT_ECAT_EOE_v3, Interface.CAN)


@pytest.mark.parametrize(
    "dictionary_path",
    [
        tests.resources.canopen.TEST_DICT_CAN_V3,
        tests.resources.canopen.TEST_DICT_CAN_V3_AXIS,
    ],
)
def test_register_default_values(dictionary_path):
    expected_defaults_per_subnode = {
        0: {
            "DRV_DIAG_ERROR_LAST_COM": 0,
            "DRV_AXIS_NUMBER": 1,
            "CIA301_COMMS_RPDO1_MAP": 1,
            "CIA301_COMMS_RPDO1_MAP_1": 268451936,
            "CIA301_COMMS_RPDO1": 3,
            "CIA301_COMMS_RPDO1_1": 2,
            "CIA301_COMMS_RPDO1_2": 1,
            "CIA301_COMMS_RPDO1_3": 0,
        },
        1: {"COMMU_ANGLE_SENSOR": 4, "DRV_STATE_CONTROL": 0},
        2: {
            "COMMU_ANGLE_SENSOR": 4,
        },
    }
    canopen_dict = CanopenDictionaryV3(dictionary_path)
    for subnode, registers in canopen_dict._registers.items():
        for register in registers.values():
            assert register.default == expected_defaults_per_subnode[subnode][register.identifier]


@pytest.mark.parametrize(
    "dictionary_path",
    [
        tests.resources.canopen.TEST_DICT_CAN_V3,
        tests.resources.canopen.TEST_DICT_CAN_V3_AXIS,
    ],
)
def test_register_description(dictionary_path):
    expected_description_per_subnode = {
        0: {
            "DRV_DIAG_ERROR_LAST_COM": "Contains the last generated error",
            "DRV_AXIS_NUMBER": "",
            "CIA301_COMMS_RPDO1_MAP": "",
            "CIA301_COMMS_RPDO1_MAP_1": "",
            "CIA301_COMMS_RPDO1": "",
            "CIA301_COMMS_RPDO1_1": "COB-Id used",
            "CIA301_COMMS_RPDO1_2": "Transmission type",
            "CIA301_COMMS_RPDO1_3": "Inhibit time",
        },
        1: {
            "COMMU_ANGLE_SENSOR": "Indicates the sensor used for angle readings",
            "DRV_STATE_CONTROL": "Parameter to manage the drive state machine. "
            "It is compliant with DS402.",
        },
        2: {
            "COMMU_ANGLE_SENSOR": "Indicates the sensor used for angle readings",
        },
    }
    canopen_dict = CanopenDictionaryV3(dictionary_path)
    for subnode, registers in canopen_dict._registers.items():
        for register in registers.values():
            assert (
                register.description
                == expected_description_per_subnode[subnode][register.identifier]
            )


def test_register_bitfields():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    canopen_dict = CanopenDictionaryV3(dictionary_path)

    for registers in canopen_dict._registers.values():
        for register in registers.values():
            if register.identifier == "DRV_STATE_CONTROL":
                assert register.bitfields == {
                    "SWITCH_ON": BitField.bit(0),
                    "VOLTAGE_ENABLE": BitField.bit(1),
                    "QUICK_STOP": BitField.bit(2),
                    "ENABLE_OPERATION": BitField.bit(3),
                    "RUN_SET_POINT_MANAGER": BitField.bit(4),
                    "FAULT_RESET": BitField.bit(7),
                    "OPERATION_MODE_SPECIFIC": BitField(8, 15),
                }
            else:
                assert register.bitfields is None


def test_register_is_node_id_dependent():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    canopen_dict = CanopenDictionaryV3(dictionary_path)
    assert canopen_dict.registers(0)["CIA301_COMMS_RPDO1_1"].is_node_id_dependent
    assert not canopen_dict.registers(0)["CIA301_COMMS_RPDO1_2"].is_node_id_dependent
    assert not canopen_dict.registers(0)["CIA301_COMMS_RPDO1_3"].is_node_id_dependent


def test_registers_from_canopen_objects_have_object_reference():
    dictionary_path = tests.resources.canopen.TEST_DICT_CAN_V3
    ethercat_dict = CanopenDictionaryV3(dictionary_path)

    for obj in ethercat_dict.all_objs():
        for reg in obj.registers:
            assert reg.obj is obj
            assert ethercat_dict.get_register(reg.identifier).obj is obj
