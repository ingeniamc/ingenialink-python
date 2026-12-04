from types import TracebackType
from typing import Final

from .diagnostics import BackendDiagnostics

STATE_STOPPED: Final = 0
STATE_STARTING: Final = 1
STATE_RUNNING: Final = 2
STATE_STOPPING: Final = 3

class _BackendRunningContext:
    def __enter__(self) -> _Backend: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool: ...

class _Backend:
    def __init__(
        self,
        command_size: int,
        feedback_size: int,
        cycle_period_ns: int,
        local_address: str,
        local_port: int,
        remote_address: str,
        remote_port: int,
        interface_index: int,
        receive_timeout_ns: int,
        tx_offset_ns: int = 0,
        hw_tx_timestamping: bool = False,
    ) -> None: ...
    def running(self, initial_command: bytes) -> _BackendRunningContext: ...
    @property
    def state(self) -> int: ...
    @property
    def diagnostics(self) -> BackendDiagnostics: ...
    def write_command(self, command: bytes) -> None: ...
    def read_feedback(self) -> bytes | None: ...
