from cpython.bytes cimport PyBytes_AsString, PyBytes_FromStringAndSize
from libc.stddef cimport size_t
from libc.stdint cimport int64_t, uint8_t, uint16_t, uint32_t, uint64_t


cdef extern from "tsn_backend.h":
    ctypedef struct tsn_backend_t:
        pass

    ctypedef enum tsn_backend_error_t:
        TSN_BACKEND_OK
        TSN_BACKEND_ERROR_INVALID_ARGUMENT
        TSN_BACKEND_ERROR_INVALID_STATE
        TSN_BACKEND_ERROR_ALLOCATION
        TSN_BACKEND_ERROR_BUFFER_SIZE
        TSN_BACKEND_ERROR_THREAD
        TSN_BACKEND_ERROR_SYNC
        TSN_BACKEND_ERROR_ENDPOINT
        TSN_BACKEND_ERROR_SOCKET
        TSN_BACKEND_ERROR_BIND
        TSN_BACKEND_ERROR_SOCKET_CLEANUP
        TSN_BACKEND_ERROR_SEND
        TSN_BACKEND_ERROR_POLL
        TSN_BACKEND_ERROR_RECEIVE
        TSN_BACKEND_ERROR_CLOCK
        TSN_BACKEND_ERROR_TIMESTAMP_INTERFACE
        TSN_BACKEND_ERROR_TIMESTAMP_CONFIG
        TSN_BACKEND_ERROR_TIMESTAMP_SOCKET
        TSN_BACKEND_ERROR_PHC
        TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP
        TSN_BACKEND_ERROR_TIMESTAMP_THREAD
        TSN_BACKEND_ERROR_TIMESTAMP_POLL
        TSN_BACKEND_ERROR_TIMESTAMP_RECEIVE
    ctypedef struct tsn_backend_udp_config_t:
        const char *local_address
        uint16_t local_port
        const char *remote_address
        uint16_t remote_port
        uint32_t interface_index
        uint64_t receive_timeout_ns

    ctypedef struct tsn_backend_hw_tx_timestamp_config_t:
        bint enabled

    ctypedef enum tsn_backend_state_t:
        TSN_BACKEND_STATE_STOPPED
        TSN_BACKEND_STATE_STARTING
        TSN_BACKEND_STATE_RUNNING
        TSN_BACKEND_STATE_STOPPING

    ctypedef struct tsn_backend_diagnostics_t:
        tsn_backend_state_t state
        uint64_t cycle_period_ns
        uint64_t cycle_count
        uint64_t command_update_count
        uint64_t feedback_update_count
        uint64_t missed_cycle_count
        uint64_t transmitted_payload_count
        uint64_t rejected_feedback_count
        uint64_t feedback_timeout_count
        uint64_t socket_error_count
        tsn_backend_error_t last_error
        uint64_t tx_timestamp_count
        uint64_t tx_timestamp_missing_count
        uint8_t tx_error_available  # C bool, one byte
        int64_t tx_error_min_ns
        int64_t tx_error_mean_ns
        int64_t tx_error_max_ns
        uint8_t worker_realtime_scheduling  # C bool, one byte
        uint8_t transparent_hugepage_collapse_enabled  # C bool, one byte
    tsn_backend_error_t tsn_backend_create(
        size_t command_size,
        size_t feedback_size,
        uint64_t cycle_period_ns,
        uint64_t tx_offset_ns,
        const tsn_backend_udp_config_t *udp_config,
        const tsn_backend_hw_tx_timestamp_config_t *timestamp_config,
        tsn_backend_t **backend
    )
    tsn_backend_error_t tsn_backend_stop(tsn_backend_t *backend)
    tsn_backend_error_t tsn_backend_destroy(tsn_backend_t *backend)
    tsn_backend_error_t tsn_backend_start(
        tsn_backend_t *backend,
        const uint8_t *initial_command,
        size_t command_size
    )
    tsn_backend_error_t tsn_backend_write_command(
        tsn_backend_t *backend,
        const uint8_t *command,
        size_t command_size
    )
    tsn_backend_error_t tsn_backend_get_state(const tsn_backend_t *backend, tsn_backend_state_t *state)
    tsn_backend_error_t tsn_backend_get_diagnostics(
        const tsn_backend_t *backend,
        tsn_backend_diagnostics_t *diagnostics
    )
    tsn_backend_error_t tsn_backend_read_feedback(
        tsn_backend_t *backend,
        uint8_t *feedback,
        size_t feedback_capacity,
        size_t *feedback_size,
        uint8_t *available
    )
    const char *tsn_backend_error_string(tsn_backend_error_t error)


cdef object _error_for(tsn_backend_error_t error):
    cdef const char *message = tsn_backend_error_string(error)

    if (
        error == TSN_BACKEND_ERROR_INVALID_ARGUMENT
        or error == TSN_BACKEND_ERROR_ENDPOINT
        or error == TSN_BACKEND_ERROR_TIMESTAMP_INTERFACE
    ):
        return ValueError(message.decode("utf-8"))

    if error == TSN_BACKEND_ERROR_ALLOCATION:
        return MemoryError(message.decode("utf-8"))

    return RuntimeError(message.decode("utf-8"))


cdef void _raise_on_error(tsn_backend_error_t error) except *:
    if error != TSN_BACKEND_OK:
        raise _error_for(error)


STATE_STOPPED = TSN_BACKEND_STATE_STOPPED
STATE_STARTING = TSN_BACKEND_STATE_STARTING
STATE_RUNNING = TSN_BACKEND_STATE_RUNNING
STATE_STOPPING = TSN_BACKEND_STATE_STOPPING


cdef class _Backend:
    cdef tsn_backend_t *_handle
    cdef size_t _command_size
    cdef size_t _feedback_size
    cdef uint64_t _cycle_period_ns
    cdef bytes _local_address
    cdef uint16_t _local_port
    cdef bytes _remote_address
    cdef uint16_t _remote_port
    cdef uint32_t _interface_index
    cdef uint64_t _receive_timeout_ns
    cdef uint64_t _tx_offset_ns
    cdef bint _hw_tx_timestamping
    cdef object _last_diagnostics

    def __cinit__(
        self,
        size_t command_size,
        size_t feedback_size,
        uint64_t cycle_period_ns,
        str local_address not None,
        uint16_t local_port,
        str remote_address not None,
        uint16_t remote_port,
        uint32_t interface_index,
        uint64_t receive_timeout_ns,
        object tx_offset_ns=0,
        bint hw_tx_timestamping=False,
    ):
        self._handle = NULL
        self._last_diagnostics = None
        self._command_size = command_size
        self._feedback_size = feedback_size
        self._cycle_period_ns = cycle_period_ns
        # Encoded copies are kept on the object so the C pointers stay valid while create() runs.
        self._local_address = local_address.encode("utf-8")
        self._local_port = local_port
        self._remote_address = remote_address.encode("utf-8")
        self._remote_port = remote_port
        self._interface_index = interface_index
        self._receive_timeout_ns = receive_timeout_ns
        if tx_offset_ns < 0:
            raise ValueError("tx_offset_ns must be in the range [0, cycle_period_ns)")
        if cycle_period_ns == 0:
            # Zero period is rejected by tsn_backend_create() during running().
            if tx_offset_ns != 0:
                raise ValueError("tx_offset_ns must be in the range [0, cycle_period_ns)")
        elif tx_offset_ns >= cycle_period_ns:
            raise ValueError("tx_offset_ns must be in the range [0, cycle_period_ns)")
        self._tx_offset_ns = tx_offset_ns
        self._hw_tx_timestamping = hw_tx_timestamping

    def running(self, bytes initial_command):
        return _BackendRunningContext(self, initial_command)

    cdef void _ensure_running(self) except *:
        if self._handle == NULL:
            raise RuntimeError("backend is not running")

    cdef void _open(self, bytes initial_command) except *:
        cdef const char *data = initial_command
        cdef tsn_backend_udp_config_t udp_config
        cdef tsn_backend_hw_tx_timestamp_config_t timestamp_config
        cdef tsn_backend_error_t error

        if self._handle != NULL:
            raise RuntimeError("backend already has an active native handle")

        self._last_diagnostics = None
        udp_config.local_address = PyBytes_AsString(self._local_address)
        udp_config.local_port = self._local_port
        udp_config.remote_address = PyBytes_AsString(self._remote_address)
        udp_config.remote_port = self._remote_port
        udp_config.interface_index = self._interface_index
        udp_config.receive_timeout_ns = self._receive_timeout_ns

        timestamp_config.enabled = self._hw_tx_timestamping

        error = tsn_backend_create(
            self._command_size,
            self._feedback_size,
            self._cycle_period_ns,
            self._tx_offset_ns,
            &udp_config,
            &timestamp_config,
            &self._handle,
        )
        if error != TSN_BACKEND_OK:
            self._discard_failed_entry(_error_for(error))

        error = tsn_backend_start(self._handle, <const uint8_t *>data, len(initial_command))
        if error != TSN_BACKEND_OK:
            self._discard_failed_entry(_error_for(error))

    cdef void _discard_failed_entry(self, object entry_error) except *:
        cdef tsn_backend_error_t error

        if self._handle == NULL:
            raise entry_error

        error = tsn_backend_destroy(self._handle)
        if error != TSN_BACKEND_OK:
            # The handle is retained because the worker or a synchronization object may still be live.
            raise _error_for(error) from entry_error

        self._handle = NULL
        raise entry_error

    cdef void _close(self) except *:
        cdef object final_diagnostics

        # Stop first so the snapshot reflects the final counts, including the last collector pass.
        _raise_on_error(tsn_backend_stop(self._handle))
        final_diagnostics = self._diagnostics_snapshot()
        _raise_on_error(tsn_backend_destroy(self._handle))
        self._handle = NULL
        self._last_diagnostics = final_diagnostics

    cdef object _diagnostics_snapshot(self):
        cdef tsn_backend_diagnostics_t snapshot
        _raise_on_error(tsn_backend_get_diagnostics(self._handle, &snapshot))
        return {
            "state": snapshot.state,
            "cycle_period_ns": snapshot.cycle_period_ns,
            "cycle_count": snapshot.cycle_count,
            "command_update_count": snapshot.command_update_count,
            "feedback_update_count": snapshot.feedback_update_count,
            "missed_cycle_count": snapshot.missed_cycle_count,
            "transmitted_payload_count": snapshot.transmitted_payload_count,
            "rejected_feedback_count": snapshot.rejected_feedback_count,
            "feedback_timeout_count": snapshot.feedback_timeout_count,
            "socket_error_count": snapshot.socket_error_count,
            "last_error": snapshot.last_error,
            "tx_timestamp_count": snapshot.tx_timestamp_count,
            "tx_timestamp_missing_count": snapshot.tx_timestamp_missing_count,
            "tx_error_available": bool(snapshot.tx_error_available),
            "tx_error_min_ns": snapshot.tx_error_min_ns,
            "tx_error_mean_ns": snapshot.tx_error_mean_ns,
            "tx_error_max_ns": snapshot.tx_error_max_ns,
            "worker_realtime_scheduling": bool(snapshot.worker_realtime_scheduling),
            "transparent_hugepage_collapse_enabled": bool(snapshot.transparent_hugepage_collapse_enabled),
        }

    @property
    def state(self):
        cdef tsn_backend_state_t current_state
        self._ensure_running()
        _raise_on_error(tsn_backend_get_state(self._handle, &current_state))
        return current_state

    @property
    def diagnostics(self):
        if self._handle != NULL:
            return self._diagnostics_snapshot()
        if self._last_diagnostics is not None:
            return dict(self._last_diagnostics)
        raise RuntimeError("backend has no diagnostics")

    def write_command(self, bytes command):
        cdef const char *data = command
        self._ensure_running()
        _raise_on_error(
            tsn_backend_write_command(self._handle, <const uint8_t *>data, len(command))
        )

    def read_feedback(self):
        cdef bytes feedback = PyBytes_FromStringAndSize(NULL, self._feedback_size)
        cdef size_t feedback_size = 0
        cdef uint8_t available = 0
        self._ensure_running()
        _raise_on_error(
            tsn_backend_read_feedback(
                self._handle,
                <uint8_t *>PyBytes_AsString(feedback),
                self._feedback_size,
                &feedback_size,
                &available
            )
        )

        if available == 0:
            return None

        if available != 1:
            raise RuntimeError("invalid feedback availability value")

        if feedback_size != self._feedback_size:
            raise RuntimeError("unexpected feedback size")

        return feedback


cdef class _BackendRunningContext:
    cdef _Backend _backend
    cdef bytes _initial_command

    def __cinit__(self, _Backend backend, bytes initial_command):
        self._backend = backend
        self._initial_command = initial_command

    def __enter__(self):
        self._backend._open(self._initial_command)
        return self._backend

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            self._backend._close()
        except BaseException as cleanup_error:
            if exc_value is not None:
                raise cleanup_error from exc_value
            raise

        return False
