"""Time-Sensitive Networking protocol support."""

from ingenialink.ethernet.tsn.process_data import (
    NativeTSNOptions,
    PDOBackend,
    is_native_tsn_backend_available,
)

__all__ = [
    "NativeTSNOptions",
    "PDOBackend",
    "is_native_tsn_backend_available",
]
