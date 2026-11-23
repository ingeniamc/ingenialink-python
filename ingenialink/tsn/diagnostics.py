"""Type definitions for native TSN backend diagnostics."""

from typing import TypedDict


class BackendDiagnostics(TypedDict):
    """Diagnostic snapshot returned by the native TSN backend."""

    state: int
    cycle_period_ns: int
    cycle_count: int
    command_update_count: int
    feedback_update_count: int
    missed_cycle_count: int
    transmitted_payload_count: int
    rejected_feedback_count: int
    feedback_timeout_count: int
    socket_error_count: int
    last_error: int
    tx_timestamp_count: int
    tx_timestamp_missing_count: int
    tx_error_available: bool
    # Signed: negative values are early, positive values are late.
    tx_error_min_ns: int
    tx_error_mean_ns: int
    tx_error_max_ns: int
    worker_realtime_scheduling: bool
    transparent_hugepage_collapse_enabled: bool
