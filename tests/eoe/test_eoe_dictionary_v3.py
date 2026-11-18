from xml.etree import ElementTree

import pytest

import tests.resources
from ingenialink.bitfield import BitField
from ingenialink.dictionary import Interface, SubnodeType
from ingenialink.ethernet.dictionary import EoEDictionaryV3

SINGLE_AXIS_BASE_SUBNODES = {0: SubnodeType.COMMUNICATION, 1: SubnodeType.MOTION}


def test_read_dictionary():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    expected_device_attr = {
        "path": dictionary_path,
        "version": "3.0",
        "firmware_version": "2.4.1",
        "product_code": 61939713,
        "part_number": "EVS-NET-E",
        "revision_number": 196617,
        "interface": Interface.EoE,
        "subnodes": SINGLE_AXIS_BASE_SUBNODES,
        "is_safe": False,
        "image": "image-text",
    }

    ethercat_dict = EoEDictionaryV3(dictionary_path)

    for attr, value in expected_device_attr.items():
        assert getattr(ethercat_dict, attr) == value


def test_read_dictionary_file_not_found():
    dictionary_path = "false.xdf"

    with pytest.raises(FileNotFoundError):
        EoEDictionaryV3(dictionary_path)


def test_read_dictionary_registers():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    expected_regs_per_subnode = {
        0: [
            "DRV_DIAG_ERROR_LAST_COM",
            "DRV_AXIS_NUMBER",
        ],
        1: ["COMMU_ANGLE_SENSOR", "DRV_STATE_CONTROL"],
    }

    ethercat_dict = EoEDictionaryV3(dictionary_path)

    for subnode in expected_regs_per_subnode:
        assert expected_regs_per_subnode[subnode] == list(ethercat_dict.registers(subnode))


def test_read_mcb_register_tags(tmp_path):
    """MCB tags preserve unknown strings and default to empty when absent."""
    tree = ElementTree.parse(tests.resources.TEST_DICT_ECAT_EOE_v3)
    register_element = tree.find(".//EoEDevice/MCBRegisters/MCBRegister")
    assert register_element is not None
    tags_element = ElementTree.SubElement(register_element, "Tags")
    for tag_value in ("vendor-extension", " vendor-specific ", "vendor-extension"):
        ElementTree.SubElement(tags_element, "Tag").text = tag_value

    dictionary_path = tmp_path / "tagged-eoe.xdf"
    tree.write(dictionary_path, encoding="utf-8", xml_declaration=True)
    dictionary = EoEDictionaryV3(dictionary_path.as_posix())

    assert dictionary.registers(0)["DRV_DIAG_ERROR_LAST_COM"].tags == frozenset({
        "vendor-extension",
        "vendor-specific",
    })
    assert dictionary.registers(0)["DRV_AXIS_NUMBER"].tags == frozenset()
    assert dictionary.has_tags
    assert list(dictionary.get_registers_by_tag("vendor-specific")) == [
        dictionary.registers(0)["DRV_DIAG_ERROR_LAST_COM"]
    ]


def test_has_tags_detects_custom_tags(tmp_path):
    """Tag availability does not depend on specific tag names."""
    tree = ElementTree.parse(tests.resources.TEST_DICT_ECAT_EOE_v3)
    register_element = tree.find(".//EoEDevice/MCBRegisters/MCBRegister")
    assert register_element is not None
    tags_element = ElementTree.SubElement(register_element, "Tags")
    ElementTree.SubElement(tags_element, "Tag").text = "vendor-extension"

    dictionary_path = tmp_path / "custom-tagged-eoe.xdf"
    tree.write(dictionary_path, encoding="utf-8", xml_declaration=True)
    tagged_dictionary = EoEDictionaryV3(dictionary_path.as_posix())
    untagged_dictionary = EoEDictionaryV3(tests.resources.TEST_DICT_ECAT_EOE_v3)

    assert tagged_dictionary.has_tags
    assert not untagged_dictionary.has_tags
    assert list(tagged_dictionary.get_registers_by_tag("absent-tag")) == []


def test_read_dictionary_categories():
    expected_categories = [
        "OTHERS",
        "IDENTIFICATION",
    ]
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3

    ethercat_dict = EoEDictionaryV3(dictionary_path)

    assert ethercat_dict.categories.category_ids == expected_categories


def test_read_dictionary_errors():
    expected_errors = [
        0x00003280,
        0x00002280,
    ]
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3

    ethercat_dict = EoEDictionaryV3(dictionary_path)

    assert list(ethercat_dict.errors) == expected_errors


def test_object_not_exist():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    ethernet_dict = EoEDictionaryV3(dictionary_path)
    with pytest.raises(KeyError):
        ethernet_dict.get_object("NOT_EXISTING_UID", 0)


def test_safety_pdo_not_implemented():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    ethernet_dict = EoEDictionaryV3(dictionary_path)
    with pytest.raises(NotImplementedError):
        ethernet_dict.get_safety_rpdo("NOT_EXISTING_UID")
    with pytest.raises(NotImplementedError):
        ethernet_dict.get_safety_tpdo("NOT_EXISTING_UID")


def test_register_default_values():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    expected_defaults_per_subnode = {
        0: {
            "DRV_DIAG_ERROR_LAST_COM": 0,
            "DRV_AXIS_NUMBER": 1,
            "CIA301_COMMS_RPDO1_MAP": 1,
            "CIA301_COMMS_RPDO1_MAP_1": 268451936,
        },
        1: {"COMMU_ANGLE_SENSOR": 4, "DRV_STATE_CONTROL": 0},
    }
    ethercat_dict = EoEDictionaryV3(dictionary_path)
    for subnode, registers in ethercat_dict._registers.items():
        for register in registers.values():
            assert register.default == expected_defaults_per_subnode[subnode][register.identifier]


def test_register_description():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    expected_description_per_subnode = {
        0: {
            "DRV_DIAG_ERROR_LAST_COM": "Contains the last generated error",
            "DRV_AXIS_NUMBER": "",
            "CIA301_COMMS_RPDO1_MAP": "",
            "CIA301_COMMS_RPDO1_MAP_1": "",
        },
        1: {
            "COMMU_ANGLE_SENSOR": "Indicates the sensor used for angle readings",
            "DRV_STATE_CONTROL": "Parameter to manage the drive state machine. "
            "It is compliant with DS402.",
        },
    }
    ethercat_dict = EoEDictionaryV3(dictionary_path)
    for subnode, registers in ethercat_dict._registers.items():
        for register in registers.values():
            assert (
                register.description
                == expected_description_per_subnode[subnode][register.identifier]
            )


def test_register_bitfields():
    dictionary_path = tests.resources.TEST_DICT_ECAT_EOE_v3
    canopen_dict = EoEDictionaryV3(dictionary_path)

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
