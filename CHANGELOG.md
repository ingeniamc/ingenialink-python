# Changelog

## [Unreleased]
### Added
- Added support for parsing and querying generic XDF register tags.
- Added support for Python 3.13 and 3.14.
- Add `EthercatSlaveGroup` support for configuring PDO maps and activating PDO exchange with selected EtherCAT servos.
- Add PDO mapping support for `SDCPServo`.
- Add PDO exchange for `SDCPServo` through `EthernetNetwork`, with a selectable backend (best-effort by default, or native TSN).

### Changed
- Make the PDO mapping and `PDONetworkManager` protocol-agnostic, so PDO support can be shared by other protocols. EtherCAT behaviour is unchanged.
- `ILWrongWorkingCountError` now inherits from `ILPDOExchangeError`.
- `EthernetNetwork` now inherits from `PDONetwork`.

### Deprecated
- `EthercatServo.check_servo_is_in_preoperational_state`, use `check_pdo_mapping_can_be_modified` instead.

### Fixed
- Validate RPDO serialization before entering SafeOP and improve slave-state recovery when PDO startup fails.
- Ethernet `NetStatusListener` not detecting the drive reconnection on Windows when the socket was recreated while the drive was unreachable. The recreated socket now keeps its original source IP.

### Removed
- Removed support for Python 3.9 and 3.10.

## [7.6.3] - 2026-10-14
### Added
- SDCP support for physical and virtual drives.
- Added cloning and register lookup methods to `ConfigurationFile` and `ConfigRegister`.
- Added `DriveContextRestoreError` and a `RestoreResult` return value for improved error reporting.
- Added Poller `timestamp_origin` to expose the start time used for sample timestamps.

### Changed
- Remove the Cython-based adapter address extension and its build configuration

### Fixed
- A race condition where network state is notified before being updated.
- Avoid unnecessary register writes during drive context restoration when a register already matches its baseline.
- Retry Ethernet drive information reads during network scans after communication errors.
- Recreate the Ethernet UDP socket after disconnection to prevent stale responses from disrupting recovery.
- Corrected the access type of EtherCAT monitoring and disturbance subindex 0 registers.

## [7.6.2] - 2026-08-12
### Added
- Extended the `ConfigurationFile` API with `from_dictionary_defaults()`, `override_values()`, and direct `ConfigurationFile` support in `load_configuration()`.

### Fixed
- FoE process failures during multiple consecutive firmware upgrades.
- Incorrect `AVAILABLE_PDOS` limit for COMOCO products, which restricted the number of PDO maps to two instead of three.
- PDO map insertion order not matching the processing order when multiple maps are active simultaneously.

## [7.6.1] - 2026-04-29
### Added
- Add specialized `ILRegisterAccessError` exception for improved error handling on aborted register read/write operations
- Create config files from DictionaryV3 defaults
- Override configuration file values with values from another configuration file
- Allow to upload configurations from configuration file class

### Fixed
- Fix issues of servo status listener of ethercat drives when the drive is on operational state
- Removed number of PDO mappings pre-flight check

## [7.6.0] - 2026-03-20
### Added
- Add support for tables for XDF and XCF and CSV export. XCF version has been updated to 2.2
- Added context-like behaviour to EtherCAT network

### Changed
- Use store status register to wait for store operations to finish on drives that support it.

### Fixed
- Fix sdo timeout rollback issue during store and firmware loading operations.

## [7.5.2] - 2025-11-24
### Added
- Fix PDO item creation for 0 bits registers.
- Enhanced store and restore methods to ensure compatibility with safe drives.

### Fixed
- Corrected Monitoring/Disturbance register addresses for multi-axis drives.

## [7.5.1] - 2025-09-25
### Added
- Method to export EtherCAT drive configuration to CSV

## [7.5.0] - 2025-08-19
### Added
- Added generic dictionaries specific for communication protocols.
- Method to obtain a canopen/ethercat register from index and subindex.
- Specific methods for complete-access
- Methods to read RPDOs and TPDOs from the ethercat slave.
- Methods to get mapping registers in a PDOMap and respective mapped items.
- Callback mechanism to notify when a servo is disconnected from a network.
- Added PDONetworkManager to manage all the PDO functionalities.

### Fixed
- Default xdf v2 injected safety registers
- Fixed complete-access for reading registers
- Removed value updated notification when accessing with complete access

### Changed
- Added Safety Cyclic types for xdf v3 dictionaries.
- Added full information of the pdo mapping registers for xdf v2.
- Allow to fully read/write CanOpenObjects with complete access

## [7.4.3]
### Fixed
- Safety registers/modules availability.

### Added
- Unknown EtherCAT frame error.

## [7.4.2] - 2025-05-07
### Added
- Implement the scan method for Ethernet networks.
- GIL release control for EtherCAT functions.
- Created ConfigurationFile class, used in load_configuration, save_configuration and check_configuration
- Functions to update pysoem timeouts

### Deprecated
- Changed `Enums` names to follow CapWords convention. Old names are still supported, but will soon be deprecated.

### Changed
- Change dictionary registers groups to objects
- Parse CanOpen object type from xdf v3 dictionaries
- FoE using PySOEM.

### Fixed
- FTP login exception.
- Return False on ECAT node-state check when servo list is empty

## [7.4.1] - 2025-01-28
### Fixed
- Avoid mapping a PDO map twice.
- Recover from a disconnection while PDOs were active.

### Changed
- Virtual monitoring and disturbance disabled for old disturbance.

## [7.4.0] - 2024-12-3
### Added
- Method to subscribe to emergency messages.
- Method to subscribe to register value updates.
- Add is_node_id_dependent property to CanopenRegister
- Methods to get/set the MAC Address of Ethernet drives.
- Methods to read and update registers by bitfield
- Add get_dictionary_description in DictionaryFactory

### Fixed
- Restore CoE communication after a power cycle.
- Catch exception on disconnection when the PCAN is in bus-off state.
- Default of byteArray512 are in bytes

### Changed
- CiA 301 PDO related registers are not saved to the configuration file. 
- Remove an unnecessary argument for a servo status listener callback.
- DictionaryV2 raises an exception if the interface does not match.

## [7.3.5] - 2024-08-23

### Added
- Coco product code attribute to the Dictionary class.
- Enable working with FSoE PDOs and regular PDOs at the same time.

### Changed
- Set the default values of the firmware version, product code, revision number, and part number of the dictionary class to None.
- Store nack error code on NACK exceptions

### Fixed
- Update RPDO values before send process data

## [7.3.4] - 2024-08-08

### Fixed
- CANopen multiple drive connection with Kvaser

## [7.3.3] - 2024-07-15

### Added
- Methods to read/write to the ESC EEPROM.

### Changed
- Raise an exception when a CAN transceiver's driver is not installed.
- Add optional password for the FOE bootloader.
- Add strict mode to the load configuration method.

### Fixed
- SDO Error after a store/restore parameters operation.
- EoE service initialization error when a slave cannot reach the PreOp state. 
- EoE connection recovery after a power cycle.
- Stop the servo status listener when a EtherCAT drive cannot reach the PreOp state.

### Added 
- Support to dictionaries V3 in the virtual drive.
- Arguments in examples and tests.
- Retry sending an Ethernet request after a communication timeout.

## [7.3.2] - 2024-06-05

### Added
- Set RPDOMap values by byte string.
- Function to check if a configuration has been applied to the drive.
- EtherCAT connection example script.
- Typing in examples.

### Changed
- The signature of the load_firmware method of EthercatNetwork is changed to add the boot_in_app argument.
- The polling sampling precision of the Poller is improved.

### Fixed
- Issue when connecting to the virtual drive using an EVE CANopen dictionary.
- Issue when the KVASER transceiver was disconnected.

## [7.3.1] - 2024-05-10

### Fixed
- Bug that when the path to the FoE binary has blank spaces.
- The Interface attribute format in the configuration file.
- CANopen communication re-establishment after a power cycle.
- Exception when scanning drives using an IXXAT tranceiver.

## [7.3.0] - 2024-04-23

### Add
- Dictionary V3 support
- ILWrongWorkingCount exception raised when the working count in PDO is not the expected one.
- Register type for monitoring/disturbance data.
- Support for merging dictionary instances. (It can only be used for merging COM-KIT and CORE dictionaries.)
- Support to socketcan so the canopen communication can be used in Linux.
- Default value and description attributes to registers.
- Read/write functionalities for bit register type.
- Method to set the PDO watchdog time.
- FoE binary compiled for Linux machines.

### Changed
- Dictionary class properties, such as subnodes and interface.
- Add monitoring/disturbance registers to the dictionary if monitoring/disturbance is supported.
- Add PDO registers to the dictionary for EtherCAT drives.
- IXXAT missing DLLs logs are ignored.

### Fixed
- Bug that prevented the slaves to reach Operational state after the PDO exchange is re-started.
- Recover the CoE communication after a power-cycle. The network status listener must be turned on in order for it to work.

## [7.2.0] - 2024-03-13

### Add
- Motor enable and disable features in the virtual drive.
- Emulate control loops in the virtual drive.
- Support to Python 3.9 to 3.12.
- EtherCAT PDO module.
- Store and restore functionalities for subnode 0.
- Add functionalities to update ECAT state machine
- Add send_receive_processdata function
- Add scan_slaves_info method

### Fixed
- Raise exception when ECAT SDO write/read is wrong

### Deprecated
- Support to Python 3.6 to 3.8.

### Changed
- The PCAN transceiver bus is automatically reset when the bus-off state is reached.
- Emergency (EMCY) messages are discarded when using the CoE protocol.
- The enums are represented using dicts in the Register class.

## [7.1.1] - 2024-01-03

### Added
- Missing EtherCAT protocol documentation.

### Fixed
- Import Ingenialink does not raise an error if WinPcap is not installed, but ethercat features are disabled.

## [7.1.0] - 2023-11-28

### Add
- Support for multi-drive in CANopen's NetStatusListener.
- EtherCAT communication via CoE (SDOs).
- Add image attribute to dictionary class.
- Add EthercatDictionary class.
- Add EthercatRegister class.
- Create EtherCAT PDOs example script.

### Fixed
- Fix CANopen load_firmware function.
- Set product name correctly if no dictionary is provided.
- Docstrings from Register constructor and its subclasses are updated.
- CanopenRegister and EthernetRegister have the same signature.
- Add PySOEM to setup.py.
- Exception error when trying to write an int to a register of dtype float.
- Fix acquisition data variable initialization in Poller class.
- Unexpected closing when disconnecting from an EtherCAT (SDOs) drive if servo status listener is active.
- Avoid crashes in the Poller due to read timeouts.
- Poller timer thread not closing after the poller is finished.
- Improve the enable and disable methods of the Servo class.
- Unexpected VCIErrors.

### Changed
- Raise ILValueError when the disturbance data does not fit in a register.

### Deprecated 
- Support to Python 3.6 and 3.7.

## [7.0.4] - 2023-10-11

### Fixed
- Reread when ethernet read a wrong address
- Read strings until NULL character

## [7.0.3] - 2023-09-05

### Add
- Virtual drive.

### Changed
- convert_bytes_to_dtype raises an ILValueError string bytes are wrong
- Wait EoE starts before connect drive
- Remove EDS file path param from CANopen connection. It is no longer necessary.

### Fixed
- Catch EoE service deinit error when disconnecting the drive.
- Log exceptions in read_coco_moco_register function correctly.


## [7.0.2] - 2023-05-22
### Changed
- Read a register instead of doing a ping in the Ethernet's NetStatusListener
- Use inspect instead of pkg_resources to find the path to the FoE application.
- Call FoE application with utf-8 encoding.

### Fixed
- Capture all the ingenialink exceptions in servo status listener
- Truncate NACK error code to a int32

## [7.0.1] - 2023-04-04
### Fixed
- Recover old Monitoring/Disturbance compatibility
- Fix ServoStatusListener for multiaxis

## [7.0.0] - 2023-03-31
### Add
- Interface a Network class with SOEM service
- Add multi-slaves support to EoE service
- Implement stop EoE service feature
- Create mapped register property
- Create project toml file
- Use FoE application to load FW in windows

### Changed
- Update the load_FWs script to only use ingenialink.
- Improve the load_FWs script when using canopen protocol.

### Removed
- Remove numpy from requirements
- Remove binding to the [ingenialink](https://github.com/ingeniamc/ingenialink) C library.
- Move virtual drive from tests to ingenialink.

### Fixed
- NACK error code formatting.
- Fix pytest tests launch
- Wrong float range

## [6.5.1] - 2023-01-17
### Fixed
- Truncate received data in ethernet by the expected data length.
- Don't add PartNumber to the configuration file if it does not exist in the dictionary.
- CAN load firmware error if net_status_listener is disabled.

## [6.5.0] - 2023-01-04
### Added
- Tests are separated by communication protocol.
- Pull request template.

### Changed
- Re-organize the tests by protocol and add a no-connection mark to separate test that do not need a servo connected.
- Remove enums_count as an argument to create a Register.
- Convert enums type from list[dict] to dict.
- Ethernet communication is done using Python's standard library.
- Ethernet network now supports connection to multiple devices.
- Improved tests.
- Improved code formatting.
- Configuration file only stores registers that are stored in non-volatile memory and have access type RW.

### Deprecated 
- TCP support for ethernet devices.


## [6.4.0] - 2022-07-13
### Added
- Support monitoring/disturbance with CANopen protocol.
- Check for IP address validity in change_tcp_ip_parameters function.

### Changed
- On multiaxis drives the function load_configuration now allows to load the configuration of one axis into another.
- Set Ingenialink-C library log level to warning by default.
- Raise ILError on IPB monitoring/disturbance functions when an operation is not successful.

### Deprecated 
- monitoring_data function in ipb/servo use monitoring_channel_data instead.
- All serial protocol functions.
