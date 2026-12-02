# Class Hierarchy (Servo)
```mermaid
classDiagram
  class Servo {
    <<base>>
  }

  class VirtualServoBase {
    <<abstract>>
  }

  class EthernetServoBase {
    <<abstract>>
  }
  class PDOServo {
    <<abstract>>
  }
  class EthercatServoBase {
    <<abstract>>
  }
  class CanopenServoBase {
    <<abstract>>
  }
  class TSNServoBase {
    <<abstract>>
  }

  class EthernetServo
  class VirtualEthernetServo

  class EthercatServo
  class VirtualEthercatServo

  class CanopenServo
  class VirtualCanopenServo

  class SDCPServoBase {
    <<abstract>>
  }
  class SDCPServo
  class VirtualSDCPServo

  Servo <|-- EthernetServoBase
  Servo <|-- PDOServo
  Servo <|-- CanopenServoBase
  Servo <|-- TSNServoBase
  PDOServo <|-- EthercatServoBase
  PDOServo <|-- SDCPServo

  EthernetServoBase <|-- EthernetServo
  EthernetServoBase <|-- VirtualEthernetServo
  VirtualEthernetServo *-- VirtualServoBase

  EthercatServoBase <|-- EthercatServo
  EthercatServoBase <|-- VirtualEthercatServo
  VirtualEthercatServo *-- VirtualServoBase

  CanopenServoBase <|-- CanopenServo
  CanopenServoBase <|-- VirtualCanopenServo
  VirtualCanopenServo *-- VirtualServoBase
  
  TSNServoBase <|-- SDCPServoBase
  SDCPServoBase <|-- SDCPServo
  SDCPServoBase <|-- VirtualSDCPServo

```
- **`Servo` (base)**: Common API for reading/writing registers and device state.
- **`*ServoBase` (protocol base)**: Shared protocol rules for register access.
- **`PDOServo` (PDO base)**: Protocol-agnostic PDO mapping. Protocols that support PDOs (EtherCAT and SDCP) inherit from it.
- **`*Servo` (real)**: Real hardware implementation.
- **`VirtualServoBase` (virtual common)**: Shared virtual device state + socket helpers.
- **`Virtual*Servo` (virtual protocol)**: Protocol-specific virtual behavior (composes `VirtualServoBase`).