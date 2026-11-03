from cpython.bytes cimport PyBytes_AsString, PyBytes_FromStringAndSize
from libc.stddef cimport size_t
from libc.stdint cimport uint8_t, uint64_t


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

    ctypedef enum tsn_backend_state_t:
        TSN_BACKEND_STATE_STOPPED
        TSN_BACKEND_STATE_RUNNING

    ctypedef struct tsn_backend_diagnostics_t:
        tsn_backend_state_t state
        uint64_t cycle_period_ns
        uint64_t cycle_count
        uint64_t command_update_count
        uint64_t feedback_update_count
        uint64_t missed_cycle_count
        tsn_backend_error_t last_error

    tsn_backend_error_t tsn_backend_create(
        size_t command_size,
        size_t feedback_size,
        uint64_t cycle_period_ns,
        tsn_backend_t **backend
    )
    void tsn_backend_destroy(tsn_backend_t *backend)
    tsn_backend_error_t tsn_backend_set_cycle_period(tsn_backend_t *backend, uint64_t cycle_period_ns)
    tsn_backend_error_t tsn_backend_start(
        tsn_backend_t *backend,
        const uint8_t *initial_command,
        size_t command_size
    )
    tsn_backend_error_t tsn_backend_stop(tsn_backend_t *backend)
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


cdef extern from "tsn_backend_internal.h":
    tsn_backend_error_t tsn_backend_copy_command(
        tsn_backend_t *backend,
        uint8_t *command,
        size_t command_capacity,
        size_t *command_size
    )
    tsn_backend_error_t tsn_backend_publish_feedback(
        tsn_backend_t *backend,
        const uint8_t *feedback,
        size_t feedback_size
    )


cdef void _raise_backend_error(tsn_backend_error_t error):
    cdef const char *message

    if error == TSN_BACKEND_OK:
        return

    message = tsn_backend_error_string(error)

    if error == TSN_BACKEND_ERROR_INVALID_ARGUMENT:
        raise ValueError(message.decode("utf-8"))

    if error == TSN_BACKEND_ERROR_ALLOCATION:
        raise MemoryError(message.decode("utf-8"))

    raise RuntimeError(message.decode("utf-8"))


cdef class _Backend:
    cdef tsn_backend_t *_handle
    cdef size_t _command_size
    cdef size_t _feedback_size

    def __cinit__(self, size_t command_size, size_t feedback_size, uint64_t cycle_period_ns):
        self._handle = NULL
        _raise_backend_error(
            tsn_backend_create(command_size, feedback_size, cycle_period_ns, &self._handle)
        )
        self._command_size = command_size
        self._feedback_size = feedback_size

    def __dealloc__(self):
        tsn_backend_destroy(self._handle)
        self._handle = NULL

    @property
    def state(self):
        cdef tsn_backend_state_t current_state
        _raise_backend_error(tsn_backend_get_state(self._handle, &current_state))
        return current_state

    @property
    def diagnostics(self):
        cdef tsn_backend_diagnostics_t snapshot
        _raise_backend_error(tsn_backend_get_diagnostics(self._handle, &snapshot))
        return {
            "state": snapshot.state,
            "cycle_period_ns": snapshot.cycle_period_ns,
            "cycle_count": snapshot.cycle_count,
            "command_update_count": snapshot.command_update_count,
            "feedback_update_count": snapshot.feedback_update_count,
            "missed_cycle_count": snapshot.missed_cycle_count,
            "last_error": snapshot.last_error,
        }

    def set_cycle_period(self, uint64_t cycle_period_ns):
        _raise_backend_error(tsn_backend_set_cycle_period(self._handle, cycle_period_ns))

    def start(self, bytes initial_command):
        cdef const char *data = initial_command
        _raise_backend_error(
            tsn_backend_start(self._handle, <const uint8_t *>data, len(initial_command))
        )

    def stop(self):
        _raise_backend_error(tsn_backend_stop(self._handle))

    def write_command(self, bytes command):
        cdef const char *data = command
        _raise_backend_error(
            tsn_backend_write_command(self._handle, <const uint8_t *>data, len(command))
        )

    def read_feedback(self):
        cdef bytes feedback = PyBytes_FromStringAndSize(NULL, self._feedback_size)
        cdef size_t feedback_size = 0
        cdef uint8_t available = 0
        _raise_backend_error(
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

    def _publish_feedback_for_test(self, bytes feedback):
        cdef const char *data = feedback
        _raise_backend_error(
            tsn_backend_publish_feedback(self._handle, <const uint8_t *>data, len(feedback))
        )

    def _copy_command_for_test(self):
        cdef bytes command = PyBytes_FromStringAndSize(NULL, self._command_size)
        cdef size_t command_size = 0
        _raise_backend_error(
            tsn_backend_copy_command(
                self._handle,
                <uint8_t *>PyBytes_AsString(command),
                self._command_size,
                &command_size
            )
        )
        if command_size != self._command_size:
            raise RuntimeError("unexpected command size")
        return command
