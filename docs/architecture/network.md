# Class Hierarchy (Network)
```mermaid
classDiagram
  class Network {
    <<abstract>>
  }

  class VirtualNetworkBase {
    <<abstract>>
  }

  class EthernetNetworkBase {
    <<abstract>>
  }
  class PDONetwork {
    <<abstract>>
  }
  class EthercatNetworkBase {
    <<abstract>>
  }
  class CanopenNetworkBase {
    <<abstract>>
  }

  class EthernetNetwork
  class VirtualEthernetNetwork

  class EthercatNetwork
  class VirtualEthercatNetwork

  class CanopenNetwork
  class VirtualCanopenNetwork
  class VirtualSDCPNetwork

  Network <|-- EthernetNetworkBase
  Network <|-- EthercatNetworkBase
  Network <|-- CanopenNetworkBase
  Network <|-- VirtualSDCPNetwork

  EthernetNetworkBase <|-- EthernetNetwork
  PDONetwork <|-- EthernetNetwork
  EthernetNetworkBase <|-- VirtualEthernetNetwork
  VirtualEthernetNetwork *-- VirtualNetworkBase

  EthercatNetworkBase <|-- EthercatNetwork
  EthercatNetworkBase <|-- VirtualEthercatNetwork
  VirtualEthercatNetwork *-- VirtualNetworkBase

  CanopenNetworkBase <|-- CanopenNetwork
  CanopenNetworkBase <|-- VirtualCanopenNetwork
  VirtualCanopenNetwork *-- VirtualNetworkBase
```
- **`Network` (base)**: Common API for connecting, scanning, and tracking devices.
- **`*NetworkBase` (protocol base)**: Shared protocol rules (what a “device” is, how to identify it).
- **`*Network` (real)**: Talks to real hardware and drivers. `EthernetNetwork` is also a `PDONetwork`, so it can exchange cyclic PDOs with SDCP servos (see [sdcp-pdos.md](../../tech_docs/sdcp-pdos.md)).
- **`VirtualNetworkBase` (virtual common)**: Shared socket transport and virtual device registry.
- **`Virtual*Network` (virtual protocol)**: Protocol-specific virtual behavior and device creation (composes `VirtualNetworkBase`).