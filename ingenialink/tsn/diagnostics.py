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
