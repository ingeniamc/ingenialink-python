#define _POSIX_C_SOURCE 200809L

#include "tsn_backend.h"

#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "tsn_timespec.h"

/** @brief Private state owned by one native backend instance. */
struct tsn_backend {
    /** Worker identifier, valid while thread_created is true. */
    pthread_t thread;

    /** Protects lifecycle flags, payload buffers, and diagnostic counters. */
    pthread_mutex_t mutex;

    /**
     * Lets the worker wait for an absolute deadline and lets stop() wake it
     * before that deadline.
     */
    pthread_cond_t condition;

    /**
     * True after pthread_create() succeeds and until pthread_join() succeeds.
     * The worker may already have exited while this remains true.
     */
    bool thread_created;

    /**
     * Requests worker termination. Set by stop_worker() or worker_fail();
     * cleared when a worker is started or joined.
     */
    bool stop_requested;

    /** Prevents multiple callers from joining the same worker concurrently. */
    bool joining;

    /** True while the mutex is initialized and not yet destroyed. */
    bool mutex_live;

    /** True while the condition variable is initialized and not yet destroyed. */
    bool condition_live;

    /** Public lifecycle state, protected by mutex. */
    tsn_backend_state_t state;

    /** Immutable cycle period in nanoseconds, set at creation. */
    uint64_t cycle_period_ns;

    /** Latest complete command payload owned by the backend, protected by mutex. */
    uint8_t *command_buffer;

    /** Fixed command payload size in bytes. */
    size_t command_size;

    /** Latest feedback payload owned by the backend, protected by mutex. */
    uint8_t *feedback_buffer;

    /** Fixed feedback payload size in bytes. */
    size_t feedback_size;

    /** True when feedback_buffer contains an unread payload. */
    bool feedback_available;

    /** Number of cycles executed by the worker. */
    uint64_t cycle_count;

    /** Number of accepted initial commands and command updates. */
    uint64_t command_update_count;

    /** Number of complete feedback payloads published by the transport. */
    uint64_t feedback_update_count;

    /** Number of scheduled cycle ticks skipped after late wake-ups. */
    uint64_t missed_cycle_count;

    /** Latest asynchronous or internal worker error. */
    tsn_backend_error_t last_error;
};

/**
 * Frees the buffers and the instance. Does not destroy pthread objects, so it is
 * also used before synchronization is initialized.
 */
static void free_instance(tsn_backend_t *backend)
{
    free(backend->feedback_buffer);
    free(backend->command_buffer);
    free(backend);
}

/**
 * Destroys each synchronization object that is still live. A live flag is cleared
 * only after its object is destroyed, so a retry skips objects already released.
 */
static tsn_backend_error_t release_synchronization(tsn_backend_t *backend)
{
    if (backend->condition_live) {
        if (pthread_cond_destroy(&backend->condition) != 0) {
            return TSN_BACKEND_ERROR_SYNC;
        }
        backend->condition_live = false;
    }

    if (backend->mutex_live) {
        if (pthread_mutex_destroy(&backend->mutex) != 0) {
            return TSN_BACKEND_ERROR_SYNC;
        }
        backend->mutex_live = false;
    }

    return TSN_BACKEND_OK;
}

/**
 * Initializes the mutex and a CLOCK_MONOTONIC condition variable. Failure leaves
 * the live flags set for every object created, so the caller releases exactly those.
 */
static tsn_backend_error_t init_synchronization(tsn_backend_t *backend)
{
    pthread_condattr_t attributes;
    int result;
    int attributes_result;

    if (pthread_mutex_init(&backend->mutex, NULL) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    backend->mutex_live = true;

    result = pthread_condattr_init(&attributes);
    if (result != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    result = pthread_condattr_setclock(&attributes, CLOCK_MONOTONIC);
    if (result == 0) {
        result = pthread_cond_init(&backend->condition, &attributes);
        backend->condition_live = (result == 0);
    }

    attributes_result = pthread_condattr_destroy(&attributes);
    if (result == 0) {
        result = attributes_result;
    }

    return result == 0 ? TSN_BACKEND_OK : TSN_BACKEND_ERROR_SYNC;
}

/**
 * Returns the mutex for use by const getters.
 *
 * Locking changes synchronization state, not the logical backend value exposed
 * through the const handle.
 */
static pthread_mutex_t *backend_mutex(const tsn_backend_t *backend)
{
    return (pthread_mutex_t *)&backend->mutex;
}

/** Returns value + addend, clamped to UINT64_MAX on overflow. */
static uint64_t add_saturating_u64(uint64_t value, uint64_t addend)
{
    if (addend > UINT64_MAX - value) {
        return UINT64_MAX;
    }
    return value + addend;
}

/**
 * Records an asynchronous error, requests worker termination, and moves the
 * backend to STOPPING. Caller must hold the mutex.
 */
static void worker_fail(tsn_backend_t *backend, tsn_backend_error_t error)
{
    backend->last_error = error;
    backend->stop_requested = true;
    backend->state = TSN_BACKEND_STATE_STOPPING;
}

/**
 * Records one executed cycle.
 *
 * The caller must hold the mutex.
 */
static void run_cycle_locked(tsn_backend_t *backend)
{
    backend->cycle_count += 1;
}

/**
 * Worker entry point. Holds the mutex except while waiting. Runs the first cycle
 * immediately, then runs later cycles on absolute CLOCK_MONOTONIC deadlines. Late
 * wake-ups skip stale ticks, which are counted but not replayed. Exits after a
 * stop request or an internal failure.
 */
static void *worker_main(void *argument)
{
    tsn_backend_t *backend = argument;
    struct timespec deadline;
    struct timespec now;
    tsn_backend_error_t outcome = TSN_BACKEND_OK;
    uint64_t skipped_ticks = 0U;
    int result;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return (void *)(uintptr_t)TSN_BACKEND_ERROR_SYNC;
    }

    if (clock_gettime(CLOCK_MONOTONIC, &deadline) != 0) {
        worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
        pthread_mutex_unlock(&backend->mutex);
        return (void *)(uintptr_t)TSN_BACKEND_ERROR_THREAD;
    }

    run_cycle_locked(backend);
    if (!tsn_timespec_add_ns(&deadline, backend->cycle_period_ns)) {
        worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
        pthread_mutex_unlock(&backend->mutex);
        return (void *)(uintptr_t)TSN_BACKEND_ERROR_THREAD;
    }

    while (!backend->stop_requested) {
        /* Atomically releases the mutex while sleeping and reacquires it before returning. */
        result = pthread_cond_timedwait(&backend->condition, &backend->mutex, &deadline);
        if (backend->stop_requested) {
            break;
        }

        /* Spurious wake-ups reach the loop head with the same deadline. */
        if (result == ETIMEDOUT) {
            if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
                outcome = TSN_BACKEND_ERROR_THREAD;
                worker_fail(backend, outcome);
                break;
            }
            if (!tsn_timespec_advance_deadline(&deadline, &now, backend->cycle_period_ns, &skipped_ticks)) {
                outcome = TSN_BACKEND_ERROR_THREAD;
                worker_fail(backend, outcome);
                break;
            }
            backend->missed_cycle_count = add_saturating_u64(backend->missed_cycle_count, skipped_ticks);
            run_cycle_locked(backend);
        } else if (result != 0) {
            outcome = TSN_BACKEND_ERROR_SYNC;
            worker_fail(backend, outcome);
            break;
        }
    }

    pthread_mutex_unlock(&backend->mutex);
    return (void *)(uintptr_t)outcome;
}

/**
 * Records a joined worker's result and returns the backend to STOPPED. The caller
 * must hold the mutex.
 */
static void record_worker_result(tsn_backend_t *backend, void *worker_result)
{
    tsn_backend_error_t worker_error = (tsn_backend_error_t)(uintptr_t)worker_result;

    if (worker_error != TSN_BACKEND_OK && backend->last_error == TSN_BACKEND_OK) {
        backend->last_error = worker_error;
    }

    backend->stop_requested = false;
    backend->state = TSN_BACKEND_STATE_STOPPED;
}

/**
 * Requests worker termination and joins the worker. A successful join permanently
 * clears thread ownership, so the worker is never joined again, even if the
 * post-join bookkeeping below reports an error. A failed join keeps ownership for
 * a retry. Lifecycle operations must not run concurrently with each other.
 */
static tsn_backend_error_t stop_worker(tsn_backend_t *backend)
{
    pthread_t thread;
    void *worker_result = NULL;
    int broadcast_result;
    int join_result;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (backend->joining || !backend->thread_created ||
        (backend->state != TSN_BACKEND_STATE_RUNNING && backend->state != TSN_BACKEND_STATE_STOPPING)) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    backend->state = TSN_BACKEND_STATE_STOPPING;
    backend->stop_requested = true;
    backend->joining = true;
    thread = backend->thread;
    broadcast_result = pthread_cond_broadcast(&backend->condition);
    pthread_mutex_unlock(&backend->mutex);

    /* Joined without the mutex because the worker must acquire it to observe stop_requested. */
    join_result = pthread_join(thread, &worker_result);
    if (join_result != 0) {
        /* The worker may still be alive, so ownership stays set. Only lifecycle operations read joining. */
        backend->joining = false;
        return TSN_BACKEND_ERROR_THREAD;
    }

    /* The worker has exited; no later operation may join this thread again. */
    backend->thread_created = false;
    backend->joining = false;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        /* Ownership is already cleared, so destroy() releases without joining. */
        return TSN_BACKEND_ERROR_SYNC;
    }

    record_worker_result(backend, worker_result);
    pthread_mutex_unlock(&backend->mutex);
    return broadcast_result != 0 ? TSN_BACKEND_ERROR_SYNC : TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_create(
    size_t command_size,
    size_t feedback_size,
    uint64_t cycle_period_ns,
    tsn_backend_t **backend
)
{
    tsn_backend_t *instance;
    tsn_backend_error_t error;
    tsn_backend_error_t cleanup_error;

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
        free_instance(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->feedback_buffer = calloc(1, feedback_size);
    if (instance->feedback_buffer == NULL) {
        free_instance(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->thread_created = false;
    instance->stop_requested = false;
    instance->joining = false;
    instance->state = TSN_BACKEND_STATE_STOPPED;
    instance->cycle_period_ns = cycle_period_ns;
    instance->command_size = command_size;
    instance->feedback_size = feedback_size;
    instance->feedback_available = false;
    instance->last_error = TSN_BACKEND_OK;

    error = init_synchronization(instance);
    if (error != TSN_BACKEND_OK) {
        cleanup_error = release_synchronization(instance);
        if (cleanup_error != TSN_BACKEND_OK) {
            /* A live synchronization object remains, so the handle is returned for the caller. */
            *backend = instance;
            return cleanup_error;
        }

        free_instance(instance);
        return error;
    }

    *backend = instance;
    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_destroy(tsn_backend_t *backend)
{
    tsn_backend_error_t stop_error = TSN_BACKEND_OK;
    tsn_backend_error_t error;

    if (backend == NULL) {
        return TSN_BACKEND_OK;
    }

    if (backend->thread_created) {
        stop_error = stop_worker(backend);
        if (backend->thread_created) {
            /* The worker may still use the backend, so it must not be freed. */
            return stop_error;
        }
    }

    /* A joined worker no longer uses the backend, so a bookkeeping error does not block release. */
    error = release_synchronization(backend);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    free_instance(backend);
    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_start(
    tsn_backend_t *backend,
    const uint8_t *initial_command,
    size_t command_size
)
{
    pthread_t thread;
    int create_result;

    if (backend == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (command_size != backend->command_size) {
        return TSN_BACKEND_ERROR_BUFFER_SIZE;
    }

    if (initial_command == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (backend->state != TSN_BACKEND_STATE_STOPPED || backend->thread_created || backend->joining) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    /* Copied under the mutex before the worker exists, so it never observes a partial command. */
    memcpy(backend->command_buffer, initial_command, command_size);
    backend->stop_requested = false;
    backend->feedback_available = false;
    backend->last_error = TSN_BACKEND_OK;
    backend->state = TSN_BACKEND_STATE_STARTING;

    /* Held across pthread_create(): the worker blocks on its first lock until this call returns. */
    create_result = pthread_create(&thread, NULL, worker_main, backend);
    if (create_result != 0) {
        backend->state = TSN_BACKEND_STATE_STOPPED;
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_THREAD;
    }

    backend->thread = thread;
    backend->thread_created = true;
    backend->state = TSN_BACKEND_STATE_RUNNING;
    backend->command_update_count += 1;
    pthread_mutex_unlock(&backend->mutex);
    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_stop(tsn_backend_t *backend)
{
    if (backend == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    return stop_worker(backend);
}

tsn_backend_error_t tsn_backend_write_command(
    tsn_backend_t *backend,
    const uint8_t *command,
    size_t command_size
)
{
    if (backend == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (command_size != backend->command_size) {
        return TSN_BACKEND_ERROR_BUFFER_SIZE;
    }

    if (command == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (backend->state != TSN_BACKEND_STATE_RUNNING || backend->stop_requested) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    memcpy(backend->command_buffer, command, command_size);
    backend->command_update_count += 1;
    pthread_mutex_unlock(&backend->mutex);
    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_backend_read_feedback(
    tsn_backend_t *backend,
    uint8_t *feedback,
    size_t feedback_capacity,
    size_t *feedback_size,
    uint8_t *available
)
{
    tsn_backend_error_t result = TSN_BACKEND_OK;

    if (backend == NULL || feedback_size == NULL || available == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (!backend->feedback_available) {
        *feedback_size = 0;
        *available = 0U;
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_OK;
    }

    *feedback_size = backend->feedback_size;
    if (feedback_capacity < backend->feedback_size) {
        result = TSN_BACKEND_ERROR_BUFFER_SIZE;
    } else if (feedback == NULL) {
        result = TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    } else {
        /* Unread feedback is consumed only after the complete payload is copied. */
        memcpy(feedback, backend->feedback_buffer, backend->feedback_size);
        backend->feedback_available = false;
        *available = 1U;
    }

    pthread_mutex_unlock(&backend->mutex);
    return result;
}

tsn_backend_error_t tsn_backend_get_state(
    const tsn_backend_t *backend,
    tsn_backend_state_t *state
)
{
    if (backend == NULL || state == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (pthread_mutex_lock(backend_mutex(backend)) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    *state = backend->state;
    pthread_mutex_unlock(backend_mutex(backend));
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

    if (pthread_mutex_lock(backend_mutex(backend)) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    diagnostics->state = backend->state;
    diagnostics->cycle_period_ns = backend->cycle_period_ns;
    diagnostics->cycle_count = backend->cycle_count;
    diagnostics->command_update_count = backend->command_update_count;
    diagnostics->feedback_update_count = backend->feedback_update_count;
    diagnostics->missed_cycle_count = backend->missed_cycle_count;
    diagnostics->last_error = backend->last_error;
    pthread_mutex_unlock(backend_mutex(backend));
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
