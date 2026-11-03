#include "tsn_backend.h"

#include <stdbool.h>
#include <stdlib.h>

struct tsn_backend {
    tsn_backend_state_t state;
    uint64_t cycle_period_ns;

    uint8_t *command_buffer;
    size_t command_size;

    uint8_t *feedback_buffer;
    size_t feedback_size;
    bool feedback_available;

    uint64_t cycle_count;
    uint64_t command_update_count;
    uint64_t feedback_update_count;
    uint64_t missed_cycle_count;
    tsn_backend_error_t last_error;
};

tsn_backend_error_t tsn_backend_create(
    size_t command_size,
    size_t feedback_size,
    uint64_t cycle_period_ns,
    tsn_backend_t **backend
)
{
    tsn_backend_t *instance;

    if (backend == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    *backend = NULL;

    if (command_size == 0 || feedback_size == 0 || cycle_period_ns == 0) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    instance = calloc(1, sizeof(*instance));
    if (instance == NULL) {
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->command_buffer = calloc(1, command_size);
    if (instance->command_buffer == NULL) {
        free(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->feedback_buffer = calloc(1, feedback_size);
    if (instance->feedback_buffer == NULL) {
        free(instance->command_buffer);
        free(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->state = TSN_BACKEND_STATE_STOPPED;
    instance->cycle_period_ns = cycle_period_ns;
    instance->command_size = command_size;
    instance->feedback_size = feedback_size;
    instance->feedback_available = false;
    instance->last_error = TSN_BACKEND_OK;

    *backend = instance;
    return TSN_BACKEND_OK;
}

void tsn_backend_destroy(tsn_backend_t *backend)
{
    if (backend == NULL) {
        return;
    }

    free(backend->feedback_buffer);
    backend->feedback_buffer = NULL;
    free(backend->command_buffer);
    backend->command_buffer = NULL;
    free(backend);
}

tsn_backend_error_t tsn_backend_set_cycle_period(
    tsn_backend_t *backend,
    uint64_t cycle_period_ns
)
{
    if (backend == NULL || cycle_period_ns == 0) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    backend->cycle_period_ns = cycle_period_ns;
    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_get_state(
    const tsn_backend_t *backend,
    tsn_backend_state_t *state
)
{
    if (backend == NULL || state == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    *state = backend->state;
    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_get_diagnostics(
    const tsn_backend_t *backend,
    tsn_backend_diagnostics_t *diagnostics
)
{
    if (backend == NULL || diagnostics == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    diagnostics->state = backend->state;
    diagnostics->cycle_period_ns = backend->cycle_period_ns;
    diagnostics->cycle_count = backend->cycle_count;
    diagnostics->command_update_count = backend->command_update_count;
    diagnostics->feedback_update_count = backend->feedback_update_count;
    diagnostics->missed_cycle_count = backend->missed_cycle_count;
    diagnostics->last_error = backend->last_error;
    return TSN_BACKEND_OK;
}

const char *tsn_backend_error_string(tsn_backend_error_t error)
{
    switch (error) {
    case TSN_BACKEND_OK:
        return "success";
    case TSN_BACKEND_ERROR_INVALID_ARGUMENT:
        return "invalid argument";
    case TSN_BACKEND_ERROR_INVALID_STATE:
        return "invalid state";
    case TSN_BACKEND_ERROR_ALLOCATION:
        return "allocation failed";
    case TSN_BACKEND_ERROR_BUFFER_SIZE:
        return "invalid buffer size";
    case TSN_BACKEND_ERROR_THREAD:
        return "thread operation failed";
    case TSN_BACKEND_ERROR_SYNC:
        return "synchronization operation failed";
    default:
        return "unknown backend error";
    }
}
