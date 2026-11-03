#define _POSIX_C_SOURCE 200809L

#include "tsn_backend.h"

#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define NANOSECONDS_PER_SECOND 1000000000L

struct tsn_backend {
    pthread_t thread;
    pthread_mutex_t mutex;
    pthread_cond_t condition;

    bool thread_created;
    bool stop_requested;
    bool joining;

    tsn_backend_state_t state;
    /* Immutable after backend creation. */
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

static void free_instance(tsn_backend_t *backend)
{
    free(backend->feedback_buffer);
    free(backend->command_buffer);
    free(backend);
}

static tsn_backend_error_t init_synchronization(tsn_backend_t *backend)
{
    pthread_condattr_t attributes;
    int result;

    if (pthread_mutex_init(&backend->mutex, NULL) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (pthread_condattr_init(&attributes) != 0) {
        pthread_mutex_destroy(&backend->mutex);
        return TSN_BACKEND_ERROR_SYNC;
    }

    result = pthread_condattr_setclock(&attributes, CLOCK_MONOTONIC);
    if (result == 0) {
        result = pthread_cond_init(&backend->condition, &attributes);
    }
    pthread_condattr_destroy(&attributes);

    if (result != 0) {
        pthread_mutex_destroy(&backend->mutex);
        return TSN_BACKEND_ERROR_SYNC;
    }

    return TSN_BACKEND_OK;
}

static pthread_mutex_t *backend_mutex(const tsn_backend_t *backend)
{
    /* Locking the mutex does not change the logical state of a const backend. */
    return (pthread_mutex_t *)&backend->mutex;
}

static void timespec_add_ns(struct timespec *time_point, uint64_t nanoseconds)
{
    /* A uint64_t nanosecond count spans about 1.8e10 seconds, so tv_sec cannot overflow. */
    time_point->tv_sec += (time_t)(nanoseconds / NANOSECONDS_PER_SECOND);
    time_point->tv_nsec += (long)(nanoseconds % NANOSECONDS_PER_SECOND);
    if (time_point->tv_nsec >= NANOSECONDS_PER_SECOND) {
        time_point->tv_sec += 1;
        time_point->tv_nsec -= NANOSECONDS_PER_SECOND;
    }
}

static uint64_t add_saturating_u64(uint64_t value, uint64_t addend)
{
    if (addend > UINT64_MAX - value) {
        return UINT64_MAX;
    }
    return value + addend;
}

static int timespec_compare(const struct timespec *left, const struct timespec *right)
{
    if (left->tv_sec != right->tv_sec) {
        return left->tv_sec < right->tv_sec ? -1 : 1;
    }
    if (left->tv_nsec != right->tv_nsec) {
        return left->tv_nsec < right->tv_nsec ? -1 : 1;
    }
    return 0;
}

static uint64_t timespec_difference_ns(const struct timespec *later, const struct timespec *earlier)
{
    /* Requires later >= earlier. Results beyond UINT64_MAX saturate. */
    time_t seconds = later->tv_sec - earlier->tv_sec;
    long nanoseconds = later->tv_nsec - earlier->tv_nsec;

    if (nanoseconds < 0) {
        seconds -= 1;
        nanoseconds += NANOSECONDS_PER_SECOND;
    }

    if ((uint64_t)seconds > UINT64_MAX / NANOSECONDS_PER_SECOND) {
        return UINT64_MAX;
    }

    return add_saturating_u64(
        (uint64_t)seconds * NANOSECONDS_PER_SECOND,
        (uint64_t)nanoseconds
    );
}

/*
 * Moves deadline to the first tick strictly after now and counts the stale ticks before it.
 * The tick that expired is executed by the caller and is not counted as missed.
 */
static void schedule_next_deadline(
    tsn_backend_t *backend,
    struct timespec *deadline,
    const struct timespec *now
)
{
    uint64_t period_ns = backend->cycle_period_ns;
    uint64_t lateness_ns;

    if (timespec_compare(now, deadline) <= 0) {
        timespec_add_ns(deadline, period_ns);
        return;
    }

    lateness_ns = timespec_difference_ns(now, deadline);
    backend->missed_cycle_count = add_saturating_u64(
        backend->missed_cycle_count,
        lateness_ns / period_ns
    );

    *deadline = *now;
    timespec_add_ns(deadline, period_ns - (lateness_ns % period_ns));
}

static void worker_fail(tsn_backend_t *backend, tsn_backend_error_t error)
{
    backend->last_error = error;
    backend->stop_requested = true;
}

static void run_cycle_locked(tsn_backend_t *backend)
{
    backend->cycle_count += 1;
}

static void *worker_main(void *argument)
{
    tsn_backend_t *backend = argument;
    struct timespec deadline;
    struct timespec now;
    int result;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return NULL;
    }

    if (clock_gettime(CLOCK_MONOTONIC, &deadline) != 0) {
        worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
        pthread_mutex_unlock(&backend->mutex);
        return NULL;
    }

    run_cycle_locked(backend);
    timespec_add_ns(&deadline, backend->cycle_period_ns);

    while (!backend->stop_requested) {
        result = pthread_cond_timedwait(&backend->condition, &backend->mutex, &deadline);
        if (backend->stop_requested) {
            break;
        }

        /* Spurious wake-ups reach the loop head with the same deadline. */
        if (result == ETIMEDOUT) {
            if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
                worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
                break;
            }
            schedule_next_deadline(backend, &deadline, &now);
            run_cycle_locked(backend);
        } else if (result != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_SYNC);
            break;
        }
    }

    pthread_mutex_unlock(&backend->mutex);
    return NULL;
}

static tsn_backend_error_t stop_worker(tsn_backend_t *backend)
{
    pthread_t thread;
    int broadcast_result;
    int join_result;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (backend->state != TSN_BACKEND_STATE_RUNNING || backend->joining) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    backend->stop_requested = true;
    backend->joining = true;
    thread = backend->thread;
    broadcast_result = pthread_cond_broadcast(&backend->condition);
    pthread_mutex_unlock(&backend->mutex);

    /* Join even if the broadcast failed, because the worker exits at its next wake-up. */
    join_result = pthread_join(thread, NULL);

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    backend->joining = false;
    if (join_result != 0) {
        /* The worker may still be alive, so the backend stays RUNNING and cannot be restarted. */
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_THREAD;
    }

    backend->thread_created = false;
    backend->stop_requested = false;
    backend->state = TSN_BACKEND_STATE_STOPPED;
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

    if (init_synchronization(instance) != TSN_BACKEND_OK) {
        free_instance(instance);
        return TSN_BACKEND_ERROR_SYNC;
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

    *backend = instance;
    return TSN_BACKEND_OK;
}

void tsn_backend_destroy(tsn_backend_t *backend)
{
    if (backend == NULL) {
        return;
    }

    if (backend->thread_created) {
        (void)stop_worker(backend);
        if (backend->thread_created) {
            /* The worker may still use the backend, so its memory is intentionally not released. */
            return;
        }
    }

    pthread_cond_destroy(&backend->condition);
    pthread_mutex_destroy(&backend->mutex);
    free_instance(backend);
}

tsn_backend_error_t tsn_backend_start(
    tsn_backend_t *backend,
    const uint8_t *initial_command,
    size_t command_size
)
{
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

    if (backend->state != TSN_BACKEND_STATE_STOPPED || backend->thread_created) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    memcpy(backend->command_buffer, initial_command, command_size);
    backend->stop_requested = false;

    /* The worker waits on the mutex, so it sees the complete command when it starts. */
    if (pthread_create(&backend->thread, NULL, worker_main, backend) != 0) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_THREAD;
    }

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

    if (backend->state != TSN_BACKEND_STATE_RUNNING) {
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
