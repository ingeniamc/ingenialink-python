#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L

#include "tsn_backend.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "tsn_clock_sync.h"
#include "tsn_hw_timestamp.h"
#include "tsn_timespec.h"

/** Longest single TAI sleep, so stop() is observed without a condition variable. */
#define STOP_CHECK_INTERVAL_NS 10000000ULL

/** @brief Private state owned by one native backend instance. */
struct tsn_backend {
    /** Worker identifier, valid while thread_created is true. */
    pthread_t thread;

    /** Protects lifecycle flags, payload buffers, and diagnostic counters. */
    pthread_mutex_t mutex;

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

    /** Public lifecycle state, protected by mutex. */
    tsn_backend_state_t state;

    /** Immutable cycle period in nanoseconds, set at creation. */
    uint64_t cycle_period_ns;

    /** Parsed local IPv6 endpoint, bound by tsn_backend_start(). Immutable after creation. */
    struct sockaddr_in6 local_endpoint;

    /** Parsed remote IPv6 endpoint. Immutable after creation. */
    struct sockaddr_in6 remote_endpoint;

    /** Receive budget per cycle in nanoseconds. Immutable after creation. */
    uint64_t receive_timeout_ns;

    /** TX offset within each cycle in nanoseconds. Immutable after creation. */
    uint64_t tx_offset_ns;

    /**
     * UDP socket descriptor, or -1 when no socket is open. Created in STARTING and
     * closed only after the worker has been joined.
     */
    int socket_fd;

    /**
     * Hardware TX timestamping configuration and per-run state. The configuration is
     * immutable after creation. Per-run state is set in STARTING and cleared after join.
     */
    tsn_hw_timestamp_t timestamping;

    /** Latest complete command payload owned by the backend, protected by mutex. */
    uint8_t *command_buffer;

    /**
     * Private copy of command_buffer taken under the mutex at the start of each
     * cycle. Only the worker accesses it, so sendto() can read it without the mutex.
     */
    uint8_t *command_snapshot_buffer;

    /** Fixed command payload size in bytes. */
    size_t command_size;

    /** Latest feedback payload owned by the backend, protected by mutex. */
    uint8_t *feedback_buffer;

    /** Fixed feedback payload size in bytes. */
    size_t feedback_size;

    /**
     * Worker-private receive buffer of feedback_size + 1 bytes. The extra byte
     * detects oversized datagrams. Only the worker accesses it.
     */
    uint8_t *receive_buffer;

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

    /** Number of complete command datagrams successfully sent. */
    uint64_t transmitted_payload_count;

    /** Number of datagrams discarded for an unexpected endpoint or size. */
    uint64_t rejected_feedback_count;

    /** Number of receive windows that ended without a valid feedback. */
    uint64_t feedback_timeout_count;

    /** Number of fatal socket I/O errors observed by the worker. */
    uint64_t socket_error_count;

    /** Latest asynchronous or internal worker error. */
    tsn_backend_error_t last_error;
};

/**
 * Frees the buffers and the instance. Does not destroy pthread objects, so it is
 * also used before synchronization is initialized.
 */
static void free_instance(tsn_backend_t *backend)
{
    tsn_hw_timestamp_free(&backend->timestamping);
    free(backend->receive_buffer);
    free(backend->feedback_buffer);
    free(backend->command_snapshot_buffer);
    free(backend->command_buffer);
    free(backend);
}

/**
 * Destroys the mutex if it is still live. The live flag is cleared only after the
 * destroy succeeds, so a retry does not destroy it twice.
 */
static tsn_backend_error_t release_synchronization(tsn_backend_t *backend)
{
    if (backend->mutex_live) {
        if (pthread_mutex_destroy(&backend->mutex) != 0) {
            return TSN_BACKEND_ERROR_SYNC;
        }
        backend->mutex_live = false;
    }

    return TSN_BACKEND_OK;
}

/**
 * Initializes the mutex. The live flag is set only on success, so a failure leaves
 * nothing to release.
 */
static tsn_backend_error_t init_synchronization(tsn_backend_t *backend)
{
    if (pthread_mutex_init(&backend->mutex, NULL) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    backend->mutex_live = true;
    return TSN_BACKEND_OK;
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
 * Parses a numeric IPv6 address and port. Link-local addresses take their scope
 * from interface_index, which must then be nonzero.
 */
static tsn_backend_error_t parse_endpoint(
    const char *address,
    uint16_t port,
    uint32_t interface_index,
    struct sockaddr_in6 *endpoint
)
{
    memset(endpoint, 0, sizeof(*endpoint));

    if (inet_pton(AF_INET6, address, &endpoint->sin6_addr) != 1) {
        return TSN_BACKEND_ERROR_ENDPOINT;
    }

    if (IN6_IS_ADDR_LINKLOCAL(&endpoint->sin6_addr)) {
        if (interface_index == 0U) {
            return TSN_BACKEND_ERROR_ENDPOINT;
        }
        endpoint->sin6_scope_id = interface_index;
    }

    endpoint->sin6_family = AF_INET6;
    endpoint->sin6_port = htons(port);
    return TSN_BACKEND_OK;
}

/**
 * Validates the UDP configuration and parses both endpoints. Performs no
 * allocation, so a rejected configuration leaves nothing to release.
 */
static tsn_backend_error_t parse_udp_config(
    const tsn_backend_udp_config_t *config,
    uint64_t cycle_period_ns,
    struct sockaddr_in6 *local_endpoint,
    struct sockaddr_in6 *remote_endpoint
)
{
    tsn_backend_error_t error;

    if (config == NULL || config->local_address == NULL || config->remote_address == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (config->remote_port == 0U || config->receive_timeout_ns == 0U ||
        config->receive_timeout_ns > cycle_period_ns) {
        return TSN_BACKEND_ERROR_ENDPOINT;
    }

    error = parse_endpoint(config->local_address, config->local_port, config->interface_index, local_endpoint);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    return parse_endpoint(config->remote_address, config->remote_port, config->interface_index, remote_endpoint);
}

/**
 * Creates the non-blocking IPv6 UDP socket and binds the local endpoint. Called
 * with the mutex held while the backend is STARTING, before the worker exists.
 */
static tsn_backend_error_t open_socket(tsn_backend_t *backend)
{
    int flags;
    int fd;

    fd = socket(AF_INET6, SOCK_DGRAM, IPPROTO_UDP);
    if (fd < 0) {
        return TSN_BACKEND_ERROR_SOCKET;
    }

    flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) != 0) {
        close(fd);
        return TSN_BACKEND_ERROR_SOCKET;
    }

    if (bind(fd, (const struct sockaddr *)&backend->local_endpoint, sizeof(backend->local_endpoint)) != 0) {
        close(fd);
        return TSN_BACKEND_ERROR_BIND;
    }

    backend->socket_fd = fd;
    return TSN_BACKEND_OK;
}

/**
 * Closes the socket if one is open. The descriptor is cleared even when close()
 * fails, so a retry never closes it twice. Caller must ensure the worker is not
 * running.
 */
static tsn_backend_error_t close_socket(tsn_backend_t *backend)
{
    int result;

    if (backend->socket_fd < 0) {
        return TSN_BACKEND_OK;
    }

    result = close(backend->socket_fd);
    backend->socket_fd = -1;
    return result == 0 ? TSN_BACKEND_OK : TSN_BACKEND_ERROR_SOCKET_CLEANUP;
}

/**
 * Releases the hardware timestamping of the current run, then closes the socket.
 * Caller must ensure the worker is not running. Both steps run even if one fails,
 * and the first error is returned.
 */
static tsn_backend_error_t release_run_resources(tsn_backend_t *backend)
{
    tsn_backend_error_t timestamp_error;
    tsn_backend_error_t socket_error;

    timestamp_error = tsn_hw_timestamp_release(&tsn_hw_timestamp_libc_ops, &backend->timestamping, backend->socket_fd);
    socket_error = close_socket(backend);
    return timestamp_error != TSN_BACKEND_OK ? timestamp_error : socket_error;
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
 * Sends the snapshot as one datagram to the configured remote endpoint. Called
 * without the mutex held. EINTR is retried with the same snapshot. Any other
 * error, and any short send, is reported as a failure. EAGAIN is not retried, so
 * the worker never busy-loops.
 */
static bool send_command_snapshot(const tsn_backend_t *backend, int descriptor)
{
    ssize_t sent;

    do {
        sent = sendto(
            descriptor,
            backend->command_snapshot_buffer,
            backend->command_size,
            0,
            (const struct sockaddr *)&backend->remote_endpoint,
            sizeof(backend->remote_endpoint)
        );
    } while (sent < 0 && errno == EINTR);

    return sent >= 0 && (size_t)sent == backend->command_size;
}

/**
 * Runs one worker cycle. Caller must hold the mutex.
 *
 * Copies the latest command into the snapshot while holding the mutex, counts the
 * executed cycle, releases the mutex for sendto(), and reacquires it to record the
 * send result. A successful send increments transmitted_payload_count. A failed
 * send increments socket_error_count and stops the worker with
 * TSN_BACKEND_ERROR_SEND; transmitted_payload_count is not incremented.
 *
 * Returns TSN_BACKEND_OK with the mutex held. Returns TSN_BACKEND_ERROR_SYNC when
 * the mutex could not be reacquired; the mutex is then not held and the caller
 * must exit without accessing shared state.
 */
static tsn_backend_error_t run_cycle(tsn_backend_t *backend)
{
    int descriptor = backend->socket_fd;
    bool sent;

    memcpy(backend->command_snapshot_buffer, backend->command_buffer, backend->command_size);
    backend->cycle_count = add_saturating_u64(backend->cycle_count, 1U);

    if (pthread_mutex_unlock(&backend->mutex) != 0) {
        /* The mutex is still held here, so the failure is recorded and the worker exits normally. */
        worker_fail(backend, TSN_BACKEND_ERROR_SYNC);
        return TSN_BACKEND_OK;
    }

    sent = send_command_snapshot(backend, descriptor);

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (sent) {
        backend->transmitted_payload_count = add_saturating_u64(
            backend->transmitted_payload_count,
            1U
        );
    } else {
        backend->socket_error_count = add_saturating_u64(backend->socket_error_count, 1U);
        worker_fail(backend, TSN_BACKEND_ERROR_SEND);
    }
    return TSN_BACKEND_OK;
}

/**
 * Returns true when source is the configured drive endpoint. Compares the port
 * and address, and the scope only for link-local remotes, so sockaddr_in6
 * padding is never compared.
 */
static bool endpoint_matches(const tsn_backend_t *backend, const struct sockaddr_in6 *source)
{
    const struct sockaddr_in6 *remote = &backend->remote_endpoint;

    if (source->sin6_port != remote->sin6_port ||
        memcmp(&source->sin6_addr, &remote->sin6_addr, sizeof(remote->sin6_addr)) != 0) {
        return false;
    }

    if (IN6_IS_ADDR_LINKLOCAL(&remote->sin6_addr)) {
        return source->sin6_scope_id == remote->sin6_scope_id;
    }
    return true;
}

/**
 * Replaces any unread feedback with a complete payload (latest wins). Caller must
 * hold the mutex.
 */
static void publish_feedback_locked(tsn_backend_t *backend, const uint8_t *payload)
{
    memcpy(backend->feedback_buffer, payload, backend->feedback_size);
    backend->feedback_available = true;
    backend->feedback_update_count = add_saturating_u64(backend->feedback_update_count, 1U);
}

/**
 * Waits for one valid feedback datagram until receive_deadline. Caller must hold
 * the mutex.
 *
 * The mutex is released around ppoll() and recvfrom(). Datagrams from another
 * endpoint or with another size are counted as rejected and the window continues.
 * EINTR, and EAGAIN after readiness, recompute the remaining time from
 * receive_deadline. A window that closes without feedback is counted as a
 * timeout. POLLERR, POLLHUP, POLLNVAL, and other ppoll() or recvfrom() errors are
 * fatal: they increment socket_error_count and stop the worker.
 *
 * Returns TSN_BACKEND_OK with the mutex held. Returns TSN_BACKEND_ERROR_SYNC when
 * the mutex could not be reacquired; the mutex is then not held and the caller
 * must exit without accessing shared state.
 */
static tsn_backend_error_t receive_cycle(tsn_backend_t *backend, const struct timespec *receive_deadline)
{
    int descriptor = backend->socket_fd;

    for (;;) {
        struct timespec now;
        struct timespec timeout;
        struct pollfd poll_descriptor;
        struct sockaddr_in6 source;
        socklen_t source_length = sizeof(source);
        uint64_t remaining_ns;
        ssize_t received = -1;
        int poll_result;
        int poll_errno;
        int receive_errno = 0;

        if (backend->stop_requested) {
            return TSN_BACKEND_OK;
        }

        if (clock_gettime(CLOCK_TAI, &now) != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
            return TSN_BACKEND_OK;
        }

        remaining_ns = tsn_timespec_difference_ns(receive_deadline, &now);
        if (remaining_ns == 0U) {
            backend->feedback_timeout_count = add_saturating_u64(backend->feedback_timeout_count, 1U);
            return TSN_BACKEND_OK;
        }

        timeout.tv_sec = (time_t)(remaining_ns / 1000000000U);
        timeout.tv_nsec = (long)(remaining_ns % 1000000000U);
        poll_descriptor.fd = descriptor;
        poll_descriptor.events = POLLIN;
        poll_descriptor.revents = 0;

        if (pthread_mutex_unlock(&backend->mutex) != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_SYNC);
            return TSN_BACKEND_OK;
        }

        poll_result = ppoll(&poll_descriptor, 1, &timeout, NULL);
        poll_errno = errno;
        /* Fatal flags take priority, so recvfrom() is skipped whenever one is set. */
        if (poll_result > 0 && (poll_descriptor.revents & POLLIN) != 0 &&
            (poll_descriptor.revents & (POLLERR | POLLHUP | POLLNVAL)) == 0) {
            /* The extra byte lets an oversized datagram be detected instead of truncated. */
            received = recvfrom(
                descriptor,
                backend->receive_buffer,
                backend->feedback_size + 1U,
                0,
                (struct sockaddr *)&source,
                &source_length
            );
            receive_errno = errno;
        }

        if (pthread_mutex_lock(&backend->mutex) != 0) {
            return TSN_BACKEND_ERROR_SYNC;
        }

        if (poll_result < 0) {
            if (poll_errno == EINTR) {
                continue;
            }
            backend->socket_error_count = add_saturating_u64(backend->socket_error_count, 1U);
            worker_fail(backend, TSN_BACKEND_ERROR_POLL);
            return TSN_BACKEND_OK;
        }

        if (poll_result == 0) {
            /* A stop request ends the window early, so it is not a feedback timeout. */
            if (!backend->stop_requested) {
                backend->feedback_timeout_count = add_saturating_u64(backend->feedback_timeout_count, 1U);
            }
            return TSN_BACKEND_OK;
        }

        if ((poll_descriptor.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0) {
            backend->socket_error_count = add_saturating_u64(backend->socket_error_count, 1U);
            worker_fail(backend, TSN_BACKEND_ERROR_POLL);
            return TSN_BACKEND_OK;
        }

        if ((poll_descriptor.revents & POLLIN) == 0) {
            continue;
        }

        if (received < 0) {
            if (receive_errno == EINTR || receive_errno == EAGAIN || receive_errno == EWOULDBLOCK) {
                continue;
            }
            backend->socket_error_count = add_saturating_u64(backend->socket_error_count, 1U);
            worker_fail(backend, TSN_BACKEND_ERROR_RECEIVE);
            return TSN_BACKEND_OK;
        }

        if (!endpoint_matches(backend, &source) || (size_t)received != backend->feedback_size) {
            backend->rejected_feedback_count = add_saturating_u64(backend->rejected_feedback_count, 1U);
            continue;
        }

        publish_feedback_locked(backend, backend->receive_buffer);
        return TSN_BACKEND_OK;
    }
}

/**
 * Sleeps on CLOCK_TAI until deadline or a stop request. Caller must hold the mutex.
 *
 * The mutex is released around clock_nanosleep(). Each sleep ends after at most
 * STOP_CHECK_INTERVAL_NS, so stop() is observed without a condition variable. Every
 * slice uses the same absolute deadline; EINTR re-enters the loop with that deadline.
 *
 * Returns TSN_BACKEND_OK with the mutex held. Returns TSN_BACKEND_ERROR_SYNC when the
 * mutex could not be reacquired; the mutex is then not held and the caller must exit.
 */
static tsn_backend_error_t wait_for_deadline(tsn_backend_t *backend, const struct timespec *deadline)
{
    for (;;) {
        struct timespec now;
        struct timespec slice_end;
        uint64_t remaining_ns;
        int sleep_result;

        if (backend->stop_requested) {
            return TSN_BACKEND_OK;
        }

        if (clock_gettime(CLOCK_TAI, &now) != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
            return TSN_BACKEND_OK;
        }

        remaining_ns = tsn_timespec_difference_ns(deadline, &now);
        if (remaining_ns == 0U) {
            return TSN_BACKEND_OK;
        }

        if (remaining_ns > STOP_CHECK_INTERVAL_NS) {
            slice_end = now;
            if (!tsn_timespec_add_ns(&slice_end, STOP_CHECK_INTERVAL_NS)) {
                worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
                return TSN_BACKEND_OK;
            }
        } else {
            slice_end = *deadline;
        }

        if (pthread_mutex_unlock(&backend->mutex) != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_SYNC);
            return TSN_BACKEND_OK;
        }

        sleep_result = clock_nanosleep(CLOCK_TAI, TIMER_ABSTIME, &slice_end, NULL);

        if (pthread_mutex_lock(&backend->mutex) != 0) {
            return TSN_BACKEND_ERROR_SYNC;
        }

        if (sleep_result != 0 && sleep_result != EINTR) {
            worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
            return TSN_BACKEND_OK;
        }
    }
}

/**
 * Worker entry point. Holds the mutex while accessing shared state and releases it
 * while sleeping, receiving feedback, or sending the command snapshot.
 *
 * The first deadline is the first global CLOCK_TAI tick strictly after the worker
 * starts, so the first command is not sent immediately. Each cycle waits for its
 * deadline, sends, receives feedback until the earlier of receive_timeout_ns and the
 * next tick, and then moves to the next tick. A late wake-up sends once and skips the
 * ticks it has passed, which are counted but not replayed. Exits after a stop request
 * or an internal failure.
 */
static void *worker_main(void *argument)
{
    tsn_backend_t *backend = argument;
    struct timespec deadline;
    struct timespec next_deadline;
    struct timespec now;
    struct timespec receive_deadline;
    tsn_backend_error_t step_error;
    tsn_backend_error_t outcome;
    uint64_t skipped_ticks = 0U;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return (void *)(uintptr_t)TSN_BACKEND_ERROR_SYNC;
    }

    if (clock_gettime(CLOCK_TAI, &now) != 0) {
        worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
        pthread_mutex_unlock(&backend->mutex);
        return (void *)(uintptr_t)TSN_BACKEND_ERROR_CLOCK;
    }

    if (!tsn_timespec_next_cycle_deadline(&now, backend->cycle_period_ns, backend->tx_offset_ns, &deadline)) {
        worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
        pthread_mutex_unlock(&backend->mutex);
        return (void *)(uintptr_t)TSN_BACKEND_ERROR_THREAD;
    }

    while (!backend->stop_requested) {
        step_error = wait_for_deadline(backend, &deadline);
        if (step_error != TSN_BACKEND_OK) {
            return (void *)(uintptr_t)step_error;
        }
        if (backend->stop_requested) {
            break;
        }

        /* Read after the wake-up so that a late wake-up is measured, not replayed. */
        if (clock_gettime(CLOCK_TAI, &now) != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
            break;
        }
        next_deadline = deadline;
        if (!tsn_timespec_advance_deadline(&next_deadline, &now, backend->cycle_period_ns, &skipped_ticks)) {
            worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
            break;
        }
        backend->missed_cycle_count = add_saturating_u64(backend->missed_cycle_count, skipped_ticks);

        step_error = run_cycle(backend);
        if (step_error != TSN_BACKEND_OK) {
            return (void *)(uintptr_t)step_error;
        }
        if (backend->stop_requested) {
            break;
        }

        if (clock_gettime(CLOCK_TAI, &now) != 0) {
            worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
            break;
        }
        receive_deadline = now;
        if (!tsn_timespec_add_ns(&receive_deadline, backend->receive_timeout_ns)) {
            worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
            break;
        }
        /* The window never extends past the next TX instant. */
        if (tsn_timespec_difference_ns(&receive_deadline, &next_deadline) != 0U) {
            receive_deadline = next_deadline;
        }

        step_error = receive_cycle(backend, &receive_deadline);
        if (step_error != TSN_BACKEND_OK) {
            return (void *)(uintptr_t)step_error;
        }

        deadline = next_deadline;
    }

    outcome = backend->last_error;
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
    tsn_backend_error_t cleanup_error;
    void *worker_result = NULL;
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

    /* Released after the join so the worker can no longer use the descriptor or timestamps. */
    cleanup_error = release_run_resources(backend);
    record_worker_result(backend, worker_result);
    pthread_mutex_unlock(&backend->mutex);
    return cleanup_error;
}

tsn_backend_error_t tsn_backend_create(
    size_t command_size,
    size_t feedback_size,
    uint64_t cycle_period_ns,
    uint64_t tx_offset_ns,
    const tsn_backend_udp_config_t *udp_config,
    const tsn_backend_hw_tx_timestamp_config_t *timestamp_config,
    tsn_backend_t **backend
)
{
    tsn_backend_t *instance;
    tsn_backend_error_t error;
    tsn_backend_error_t cleanup_error;
    struct sockaddr_in6 local_endpoint;
    struct sockaddr_in6 remote_endpoint;

    if (backend == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    *backend = NULL;

    if (command_size == 0 || feedback_size == 0 || feedback_size == SIZE_MAX || cycle_period_ns == 0 ||
        tx_offset_ns >= cycle_period_ns) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    error = parse_udp_config(udp_config, cycle_period_ns, &local_endpoint, &remote_endpoint);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    instance = calloc(1, sizeof(*instance));
    if (instance == NULL) {
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    /* Validated and copied before other allocations, so a rejected config leaves nothing behind. */
    error = tsn_hw_timestamp_init(&instance->timestamping, timestamp_config);
    if (error != TSN_BACKEND_OK) {
        free_instance(instance);
        return error;
    }

    instance->command_buffer = calloc(1, command_size);
    if (instance->command_buffer == NULL) {
        free_instance(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->command_snapshot_buffer = calloc(1, command_size);
    if (instance->command_snapshot_buffer == NULL) {
        free_instance(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->feedback_buffer = calloc(1, feedback_size);
    if (instance->feedback_buffer == NULL) {
        free_instance(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->receive_buffer = calloc(1, feedback_size + 1U);
    if (instance->receive_buffer == NULL) {
        free_instance(instance);
        return TSN_BACKEND_ERROR_ALLOCATION;
    }

    instance->thread_created = false;
    instance->stop_requested = false;
    instance->joining = false;
    instance->state = TSN_BACKEND_STATE_STOPPED;
    instance->local_endpoint = local_endpoint;
    instance->remote_endpoint = remote_endpoint;
    instance->receive_timeout_ns = udp_config->receive_timeout_ns;
    instance->tx_offset_ns = tx_offset_ns;
    instance->socket_fd = -1;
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

    /* Retained on failure; release clears each descriptor and flag, so a retry does not repeat a completed step. */
    error = release_run_resources(backend);
    if (error != TSN_BACKEND_OK) {
        return error;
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
    tsn_backend_error_t socket_error;
    tsn_backend_error_t timestamp_error;
    tsn_clock_sync_status_t clock_sync_status;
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

    if (backend->state != TSN_BACKEND_STATE_STOPPED || backend->thread_created || backend->joining ||
        backend->socket_fd >= 0) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    /* Copied under the mutex before the worker exists, so it never observes a partial command. */
    memcpy(backend->command_buffer, initial_command, command_size);
    backend->stop_requested = false;
    backend->feedback_available = false;
    backend->last_error = TSN_BACKEND_OK;
    backend->state = TSN_BACKEND_STATE_STARTING;

    /* A bind failure leaves no descriptor open, so the caller can retry after freeing the port. */
    socket_error = open_socket(backend);
    if (socket_error != TSN_BACKEND_OK) {
        backend->state = TSN_BACKEND_STATE_STOPPED;
        pthread_mutex_unlock(&backend->mutex);
        return socket_error;
    }

    /* Configured after the socket is bound and before the worker exists. Rolls back on failure. */
    timestamp_error = tsn_hw_timestamp_setup(&tsn_hw_timestamp_libc_ops, &backend->timestamping, backend->socket_fd);
    if (timestamp_error != TSN_BACKEND_OK) {
        (void)close_socket(backend);
        backend->state = TSN_BACKEND_STATE_STOPPED;
        pthread_mutex_unlock(&backend->mutex);
        return timestamp_error;
    }

    /* Informative only: may block up to ~2 s on pmc while STARTING; never changes the result. */
    tsn_clock_sync_check(&clock_sync_status);
    tsn_clock_sync_report_warning(&clock_sync_status);

    /* Held across pthread_create(): the worker blocks on its first lock until this call returns. */
    create_result = pthread_create(&thread, NULL, worker_main, backend);
    if (create_result != 0) {
        (void)release_run_resources(backend);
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
    diagnostics->transmitted_payload_count = backend->transmitted_payload_count;
    diagnostics->rejected_feedback_count = backend->rejected_feedback_count;
    diagnostics->feedback_timeout_count = backend->feedback_timeout_count;
    diagnostics->socket_error_count = backend->socket_error_count;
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
    case TSN_BACKEND_ERROR_ENDPOINT:
        return "invalid UDP endpoint or timing configuration";
    case TSN_BACKEND_ERROR_SOCKET:
        return "socket operation failed";
    case TSN_BACKEND_ERROR_BIND:
        return "socket bind failed";
    case TSN_BACKEND_ERROR_SOCKET_CLEANUP:
        return "socket cleanup failed";
    case TSN_BACKEND_ERROR_SEND:
        return "socket send failed";
    case TSN_BACKEND_ERROR_POLL:
        return "socket poll failed";
    case TSN_BACKEND_ERROR_RECEIVE:
        return "socket receive failed";
    case TSN_BACKEND_ERROR_CLOCK:
        return "CLOCK_TAI read or sleep failed";
    case TSN_BACKEND_ERROR_TIMESTAMP_INTERFACE:
        return "invalid hardware timestamp interface";
    case TSN_BACKEND_ERROR_TIMESTAMP_CONFIG:
        return "hardware timestamp configuration failed";
    case TSN_BACKEND_ERROR_TIMESTAMP_SOCKET:
        return "socket timestamp configuration failed";
    case TSN_BACKEND_ERROR_PHC:
        return "PHC device open failed";
    case TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP:
        return "hardware timestamp cleanup failed";
    default:
        return "unknown backend error";
    }
}
