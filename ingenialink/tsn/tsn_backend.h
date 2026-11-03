#ifndef INGENIALINK_TSN_BACKEND_H
#define INGENIALINK_TSN_BACKEND_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct tsn_backend tsn_backend_t;

typedef enum {
    TSN_BACKEND_OK = 0,
    TSN_BACKEND_ERROR_INVALID_ARGUMENT,
    TSN_BACKEND_ERROR_INVALID_STATE,
    TSN_BACKEND_ERROR_ALLOCATION,
    TSN_BACKEND_ERROR_BUFFER_SIZE,
    TSN_BACKEND_ERROR_THREAD,
    TSN_BACKEND_ERROR_SYNC
} tsn_backend_error_t;

typedef enum {
    TSN_BACKEND_STATE_STOPPED = 0,
    TSN_BACKEND_STATE_RUNNING
} tsn_backend_state_t;

typedef struct {
    tsn_backend_state_t state;
    uint64_t cycle_period_ns;
    uint64_t cycle_count;
    uint64_t command_update_count;
    uint64_t feedback_update_count;
    /* Scheduled ticks skipped after a late wake-up; skipped ticks are not replayed. */
    uint64_t missed_cycle_count;
    /* Last async or internal error; synchronous API errors do not update it. */
    tsn_backend_error_t last_error;
} tsn_backend_diagnostics_t;

/*
 * Creates a stopped backend. Payload sizes are fixed capacities in bytes.
 * cycle_period_ns is the nonzero period in nanoseconds and stays fixed for the backend's lifetime.
 * On failure *backend is set to NULL. On success the caller releases it with tsn_backend_destroy().
 */
tsn_backend_error_t tsn_backend_create(
    size_t command_size,
    size_t feedback_size,
    uint64_t cycle_period_ns,
    tsn_backend_t **backend
);

/* Stops a running worker, then releases the backend. NULL is a no-op. */
void tsn_backend_destroy(tsn_backend_t *backend);

/*
 * Copies initial_command into a stopped backend and starts the cyclic worker.
 * command_size must equal the size given at creation.
 *
 * Validation and invalid-state failures preserve the current backend state.
 * In particular, calling start on a RUNNING backend returns
 * TSN_BACKEND_ERROR_INVALID_STATE and leaves the existing worker running.
 *
 * If worker creation fails after the initial command has been copied, the
 * backend remains STOPPED and the command-buffer contents are unspecified
 * until the next successful start.
 */
tsn_backend_error_t tsn_backend_start(
    tsn_backend_t *backend,
    const uint8_t *initial_command,
    size_t command_size
);

/* Requests the worker to stop, joins it, and returns once it has exited. */
tsn_backend_error_t tsn_backend_stop(tsn_backend_t *backend);

/*
 * Replaces the complete latest command. command_size must equal the size given at creation.
 * Valid only while RUNNING. The bytes are copied before the call returns.
 */
tsn_backend_error_t tsn_backend_write_command(
    tsn_backend_t *backend,
    const uint8_t *command,
    size_t command_size
);

/*
 * Copies the latest unread feedback into feedback and marks it consumed.
 * feedback_capacity must be at least the configured feedback size.
 * On success, *available is set to 0U when no unread feedback exists,
 * or to 1U when feedback is returned.
 * With no unread feedback, *feedback_size is set to 0.
 * With unread feedback, *feedback_size is set to the configured feedback size.
 * On error, feedback remains unread and *available is not written.
 * An error after unread feedback is found still sets *feedback_size to the
 * required size.
 */
tsn_backend_error_t tsn_backend_read_feedback(
    tsn_backend_t *backend,
    uint8_t *feedback,
    size_t feedback_capacity,
    size_t *feedback_size,
    uint8_t *available
);

tsn_backend_error_t tsn_backend_get_state(
    const tsn_backend_t *backend,
    tsn_backend_state_t *state
);

tsn_backend_error_t tsn_backend_get_diagnostics(
    const tsn_backend_t *backend,
    tsn_backend_diagnostics_t *diagnostics
);

/* Returns a static string owned by the library. Do not free it. */
const char *tsn_backend_error_string(tsn_backend_error_t error);

#ifdef __cplusplus
}
#endif

#endif
