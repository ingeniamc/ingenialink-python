from typing import TypedDict

class BackendDiagnostics(TypedDict):
    state: int
    cycle_period_ns: int
    cycle_count: int
    command_update_count: int
    feedback_update_count: int
    missed_cycle_count: int
    last_error: int

class _Backend:
    def __init__(
        self,
        command_size: int,
        feedback_size: int,
        cycle_period_ns: int,
    ) -> None: ...
    @property
    def state(self) -> int: ...
    @property
    def diagnostics(self) -> BackendDiagnostics: ...
    def start(self, initial_command: bytes) -> None: ...
    def stop(self) -> None: ...
    def write_command(self, command: bytes) -> None: ...
    def read_feedback(self) -> bytes | None: ...
