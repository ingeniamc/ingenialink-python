#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L

#include "tsn_backend.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "tsn_clock_sync.h"
#include "tsn_hw_timestamp.h"
#include "tsn_timespec.h"
#include "tsn_tx_collector.h"
#include "tsn_tx_correlation.h"

/** Longest single TAI sleep, so stop() is observed without a condition variable. */
#define STOP_CHECK_INTERVAL_NS 10000000ULL

/** Longest wait for error-queue events before the collector checks for a stop request. */
#define TX_COLLECTOR_POLL_TIMEOUT_MS 10

/** Pause after a collector pass that read nothing, so a socket error does not spin. */
#define TX_COLLECTOR_IDLE_PAUSE_NS 1000000L

/** Time budget for draining completions of the last command after a stop request. */
#define TX_COLLECTOR_FINAL_DRAIN_NS 20000000ULL

/**
 * SCHED_FIFO priority of the cyclic worker. Kept below the default PREEMPT_RT IRQ thread
 * priority (50), so the NIC interrupt threads can still preempt the worker.
 */
#define WORKER_REALTIME_PRIORITY 49

/**
 * Margin kept before the next cycle boundary. A send that starts later than
 * period - offset - guard after its deadline is dropped instead of reaching the wire late.
 * The typical send-to-wire latency is below 100 us, so 300 us leaves room for valid sends.
 */
#define TX_GUARD_NS 300000U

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
     * Maximum lateness of a send after its deadline, in nanoseconds. Immutable after creation.
     */
    uint64_t send_limit_ns;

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

    /** True when the current worker runs with SCHED_FIFO. Set at each start. Protected by mutex. */
    bool worker_realtime_scheduling;

    /** True when THP can stall the worker, evaluated at each start. Protected by mutex. */
    bool transparent_hugepage_collapse_enabled;

    /** TX timestamp correlation table. Protected by tx_timestamp_mutex. */
    tsn_tx_correlation_t tx_correlation;

    /**
     * Protects the correlation table, collector flags, and TX statistics. Lock order:
     * mutex, then tx_timestamp_mutex. The collector never takes mutex.
     */
    pthread_mutex_t tx_timestamp_mutex;

    /** True while tx_timestamp_mutex is initialized and not yet destroyed. */
    bool tx_timestamp_mutex_live;

    /** Collector thread identifier, valid while tx_timestamp_thread_created is true. */
    pthread_t tx_timestamp_thread;

    /** True after the collector thread is created and until it is joined. */
    bool tx_timestamp_thread_created;

    /** Requests collector termination. Protected by tx_timestamp_mutex. */
    bool tx_timestamp_stop_requested;

    /** Latest internal TX collector error. Protected by tx_timestamp_mutex. */
    tsn_backend_error_t tx_timestamp_last_error;

    /** Successful sends in the current run. Protected by mutex. */
    uint64_t tx_run_transmitted_payload_count;

    /** Per-run TX statistics. Reset at each start. Protected by tx_timestamp_mutex. */
    uint64_t tx_timestamp_count;
    bool tx_error_available;
    int64_t tx_error_min_ns;
    int64_t tx_error_mean_ns;
    int64_t tx_error_max_ns;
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
    if (backend->tx_timestamp_mutex_live) {
        if (pthread_mutex_destroy(&backend->tx_timestamp_mutex) != 0) {
            return TSN_BACKEND_ERROR_SYNC;
        }
        backend->tx_timestamp_mutex_live = false;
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
 * Initializes the mutex. The live flag is set only on success, so a failure leaves
 * nothing to release.
 */
static tsn_backend_error_t init_synchronization(tsn_backend_t *backend)
{
    if (pthread_mutex_init(&backend->mutex, NULL) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    backend->mutex_live = true;

    if (pthread_mutex_init(&backend->tx_timestamp_mutex, NULL) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    backend->tx_timestamp_mutex_live = true;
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

/** Returns the TX timestamp mutex for use by const getters. See backend_mutex(). */
static pthread_mutex_t *tx_backend_mutex(const tsn_backend_t *backend)
{
    return (pthread_mutex_t *)&backend->tx_timestamp_mutex;
}

/** Returns value + addend, clamped to UINT64_MAX on overflow. */
static uint64_t add_saturating_u64(uint64_t value, uint64_t addend)
{
    if (addend > UINT64_MAX - value) {
        return UINT64_MAX;
    }
    return value + addend;
}

/** Converts a normalized timespec to int64_t nanoseconds. Returns false when it does not fit. */
static bool timespec_to_ns_i64(const struct timespec *value, int64_t *nanoseconds)
{
    const int64_t per_second = 1000000000LL;
    int64_t seconds;
    int64_t remainder;

    if (value->tv_sec < 0 || value->tv_nsec < 0 || value->tv_nsec >= per_second) {
        return false;
    }

    seconds = (int64_t)value->tv_sec;
    remainder = (int64_t)value->tv_nsec;
    if (seconds > (INT64_MAX - remainder) / per_second) {
        return false;
    }

    *nanoseconds = seconds * per_second + remainder;
    return true;
}

/** Computes left - right into result. Returns false on int64_t overflow. */
static bool subtract_i64_checked(int64_t left, int64_t right, int64_t *result)
{
    if ((right > 0 && left < INT64_MIN + right) || (right < 0 && left > INT64_MAX + right)) {
        return false;
    }

    *result = left - right;
    return true;
}

/** Adds one to a saturating counter. */
static void increment_counter(uint64_t *counter)
{
    *counter = add_saturating_u64(*counter, 1U);
}

/* Rounds toward zero. Keeps the previous mean if sample - mean is not representable. */
static int64_t update_mean_i64(int64_t mean, int64_t sample, uint64_t count)
{
    int64_t difference;

    if (count == 0U || count > (uint64_t)INT64_MAX ||
        !subtract_i64_checked(sample, mean, &difference)) {
        return mean;
    }

    return mean + difference / (int64_t)count;
}

/** Clears the per-run TX statistics. Caller must hold mutex and tx_timestamp_mutex. */
static void reset_tx_statistics(tsn_backend_t *backend)
{
    backend->tx_run_transmitted_payload_count = 0U;
    backend->tx_timestamp_count = 0U;
    backend->tx_error_available = false;
    backend->tx_error_min_ns = 0;
    backend->tx_error_mean_ns = 0;
    backend->tx_error_max_ns = 0;
}

/** Adds one valid TX error sample. Caller must hold tx_timestamp_mutex. */
static void record_tx_error_sample(tsn_backend_t *backend, int64_t error_ns)
{
    uint64_t next_count = add_saturating_u64(backend->tx_timestamp_count, 1U);

    if (!backend->tx_error_available) {
        backend->tx_error_min_ns = error_ns;
        backend->tx_error_mean_ns = error_ns;
        backend->tx_error_max_ns = error_ns;
        backend->tx_error_available = true;
    } else {
        if (error_ns < backend->tx_error_min_ns) {
            backend->tx_error_min_ns = error_ns;
        }
        if (error_ns > backend->tx_error_max_ns) {
            backend->tx_error_max_ns = error_ns;
        }
        backend->tx_error_mean_ns = update_mean_i64(backend->tx_error_mean_ns, error_ns, next_count);
    }

    backend->tx_timestamp_count = next_count;
}

/* Run sends without a valid TX timestamp, clamped at zero during a live read. */
static uint64_t tx_timestamp_missing_count(
    uint64_t run_transmitted_payload_count,
    uint64_t tx_timestamp_count
)
{
    if (tx_timestamp_count >= run_transmitted_payload_count) {
        return 0U;
    }

    return run_transmitted_payload_count - tx_timestamp_count;
}

/**
 * Maps a hardware TX timestamp from PHC to TAI and computes its error against the scheduled
 * deadline. Reads the PHC through the open descriptor, so the caller must not hold
 * tx_timestamp_mutex. Returns false when the clock sync rejects the measurement or a value
 * overflows.
 */
static bool measure_tx_error_ns(
    const tsn_backend_t *backend,
    const struct timespec *hardware_timestamp,
    const struct timespec *scheduled_deadline,
    int64_t *error_ns
)
{
    int64_t timestamp_phc_ns;
    int64_t deadline_tai_ns;
    int64_t phc_minus_tai_ns;
    uint64_t uncertainty_ns;
    int64_t physical_tx_tai_ns;

    if (!timespec_to_ns_i64(hardware_timestamp, &timestamp_phc_ns) ||
        !timespec_to_ns_i64(scheduled_deadline, &deadline_tai_ns)) {
        return false;
    }

    if (!tsn_clock_sync_measure_phc_minus_tai(
            backend->timestamping.phc_fd,
            &phc_minus_tai_ns,
            &uncertainty_ns
        )) {
        return false;
    }

    if (!subtract_i64_checked(timestamp_phc_ns, phc_minus_tai_ns, &physical_tx_tai_ns) ||
        !subtract_i64_checked(physical_tx_tai_ns, deadline_tai_ns, error_ns)) {
        return false;
    }

    return true;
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

typedef enum {
    SEND_OK,
    SEND_LATE,
    SEND_FAILED,
    SEND_CLOCK_FAILED
} send_outcome_t;

/**
 * Sends the snapshot as one datagram to the configured remote endpoint. Called
 * without the mutex held. EINTR is retried with the same snapshot. Any other
 * error, and any short send, is reported as a failure. EAGAIN is not retried, so
 * the worker never busy-loops.
 *
 * With confirm_neighbor, the send carries MSG_CONFIRM. The previous cycle received a
 * valid feedback from the drive, so its neighbor entry is reachable and confirming it
 * keeps the kernel from re-resolving the address and holding the datagram.
 */
static bool send_command_snapshot(const tsn_backend_t *backend, int descriptor, bool confirm_neighbor)
{
    ssize_t sent;
    int flags = confirm_neighbor ? MSG_CONFIRM : 0;

    do {
        sent = sendto(
            descriptor,
            backend->command_snapshot_buffer,
            backend->command_size,
            flags,
            (const struct sockaddr *)&backend->remote_endpoint,
            sizeof(backend->remote_endpoint)
        );
    } while (sent < 0 && errno == EINTR);

    return sent >= 0 && (size_t)sent == backend->command_size;
}

/**
 * Checks the send deadline and, when the send is on time, sends the snapshot and records
 * its ID with hardware TX timestamping. Caller holds tx_timestamp_mutex when timestamping is
 * enabled, so the collector cannot resolve the ID before it is recorded. A record that evicts
 * a pending entry does not fail the send.
 *
 * The clock is read immediately before sendto(). A send started more than send_limit_ns after
 * its deadline is dropped, because it would not reach the wire within its cycle.
 */
static send_outcome_t send_in_window(
    tsn_backend_t *backend,
    int descriptor,
    uint64_t cycle_sequence,
    const struct timespec *scheduled_deadline,
    bool confirm_neighbor
)
{
    struct timespec now;
    uint32_t timestamp_id = 0U;

    if (clock_gettime(CLOCK_TAI, &now) != 0) {
        return SEND_CLOCK_FAILED;
    }

    if (tsn_timespec_send_is_late(scheduled_deadline, &now, backend->send_limit_ns)) {
        return SEND_LATE;
    }

    if (!send_command_snapshot(backend, descriptor, confirm_neighbor)) {
        return SEND_FAILED;
    }

    if (backend->timestamping.enabled) {
        (void)tsn_tx_correlation_record(
            &backend->tx_correlation,
            cycle_sequence,
            scheduled_deadline,
            &timestamp_id
        );
    }
    return SEND_OK;
}

/**
 * Runs send_in_window(). With hardware TX timestamping enabled, tx_timestamp_mutex is held
 * across the clock read, sendto(), and record(). A lock failure is reported as a send failure.
 */
static send_outcome_t send_and_record(
    tsn_backend_t *backend,
    int descriptor,
    uint64_t cycle_sequence,
    const struct timespec *scheduled_deadline,
    bool confirm_neighbor
)
{
    send_outcome_t outcome;

    if (!backend->timestamping.enabled) {
        return send_in_window(backend, descriptor, cycle_sequence, scheduled_deadline, confirm_neighbor);
    }

    if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
        return SEND_FAILED;
    }

    outcome = send_in_window(backend, descriptor, cycle_sequence, scheduled_deadline, confirm_neighbor);

    pthread_mutex_unlock(&backend->tx_timestamp_mutex);
    return outcome;
}

/**
 * Runs one worker cycle. Caller must hold the mutex.
 *
 * Copies the latest command into the snapshot while holding the mutex, releases the mutex
 * for the send, and reacquires it to record the result:
 *   - SEND_OK: cycle_count and transmitted_payload_count increment.
 *   - SEND_LATE: the tick is missed; cycle_count does not increment and nothing is sent.
 *   - SEND_FAILED: socket_error_count increments and the worker stops with TSN_BACKEND_ERROR_SEND.
 *   - SEND_CLOCK_FAILED: the worker stops with TSN_BACKEND_ERROR_CLOCK.
 *
 * Returns TSN_BACKEND_OK with the mutex held. Returns TSN_BACKEND_ERROR_SYNC when
 * the mutex could not be reacquired; the mutex is then not held and the caller
 * must exit without accessing shared state.
 */
static tsn_backend_error_t run_cycle(
    tsn_backend_t *backend,
    const struct timespec *scheduled_deadline,
    bool confirm_neighbor
)
{
    int descriptor = backend->socket_fd;
    uint64_t cycle_sequence = backend->cycle_count;
    send_outcome_t outcome;

    memcpy(backend->command_snapshot_buffer, backend->command_buffer, backend->command_size);

    if (pthread_mutex_unlock(&backend->mutex) != 0) {
        /* The mutex is still held here, so the failure is recorded and the worker exits normally. */
        worker_fail(backend, TSN_BACKEND_ERROR_SYNC);
        return TSN_BACKEND_OK;
    }

    outcome = send_and_record(backend, descriptor, cycle_sequence, scheduled_deadline, confirm_neighbor);

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    switch (outcome) {
    case SEND_OK:
        backend->cycle_count = add_saturating_u64(backend->cycle_count, 1U);
        backend->transmitted_payload_count = add_saturating_u64(
            backend->transmitted_payload_count,
            1U
        );
        if (backend->timestamping.enabled) {
            backend->tx_run_transmitted_payload_count = add_saturating_u64(
                backend->tx_run_transmitted_payload_count,
                1U
            );
        }
        break;
    case SEND_LATE:
        backend->missed_cycle_count = add_saturating_u64(backend->missed_cycle_count, 1U);
        break;
    case SEND_FAILED:
        backend->socket_error_count = add_saturating_u64(backend->socket_error_count, 1U);
        worker_fail(backend, TSN_BACKEND_ERROR_SEND);
        break;
    case SEND_CLOCK_FAILED:
        worker_fail(backend, TSN_BACKEND_ERROR_CLOCK);
        break;
    default:
        worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
        break;
    }
    return TSN_BACKEND_OK;
}

/**
 * Returns true when POLLERR only reports queued TX completions. Only applies when hardware
 * TX timestamping is enabled. SO_ERROR is checked, so a real socket error stays fatal.
 * Caller must hold the mutex.
 */
static bool error_queue_pending(const tsn_backend_t *backend)
{
    int socket_error = 0;
    socklen_t length = sizeof(socket_error);

    if (!backend->timestamping.enabled) {
        return false;
    }

    if (getsockopt(backend->socket_fd, SOL_SOCKET, SO_ERROR, &socket_error, &length) != 0) {
        return false;
    }

    return socket_error == 0;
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
static tsn_backend_error_t receive_cycle(
    tsn_backend_t *backend,
    const struct timespec *receive_deadline,
    bool *feedback_received
)
{
    int descriptor = backend->socket_fd;

    *feedback_received = false;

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
        /*
         * With hardware TX timestamping, POLLERR can also mean queued TX completions. The
         * collector drains those, so a readable datagram is still received.
         */
        if (poll_result > 0 && (poll_descriptor.revents & POLLIN) != 0 &&
            (poll_descriptor.revents & (POLLHUP | POLLNVAL)) == 0 &&
            (backend->timestamping.enabled || (poll_descriptor.revents & POLLERR) == 0)) {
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

        if ((poll_descriptor.revents & (POLLHUP | POLLNVAL)) != 0 ||
            ((poll_descriptor.revents & POLLERR) != 0 && !error_queue_pending(backend))) {
            backend->socket_error_count = add_saturating_u64(backend->socket_error_count, 1U);
            worker_fail(backend, TSN_BACKEND_ERROR_POLL);
            return TSN_BACKEND_OK;
        }

        if ((poll_descriptor.revents & POLLIN) == 0) {
            /* Only queued TX completions are pending. Yield so the collector can drain them. */
            if ((poll_descriptor.revents & POLLERR) != 0) {
                sched_yield();
            }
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
        *feedback_received = true;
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
 * next tick, and then moves to the next tick. A wake-up within the current cycle sends
 * once. Once a later tick has passed, the expired transmission is dropped, the skipped
 * ticks are counted, and the worker waits for the next future deadline. Missed cycles
 * are never replayed. Exits after a stop request or an internal failure.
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
    bool peer_confirmed = false;
    bool feedback_received = false;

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
        skipped_ticks = 0U;
        next_deadline = deadline;
        if (!tsn_timespec_advance_deadline(&next_deadline, &now, backend->cycle_period_ns, &skipped_ticks)) {
            worker_fail(backend, TSN_BACKEND_ERROR_THREAD);
            break;
        }

        if (skipped_ticks > 0U) {
            /* The expired transmission is dropped; missed cycles are never replayed. */
            backend->missed_cycle_count = add_saturating_u64(
                backend->missed_cycle_count,
                add_saturating_u64(skipped_ticks, 1U)
            );
            peer_confirmed = false;
            deadline = next_deadline;
            continue;
        }

        step_error = run_cycle(backend, &deadline, peer_confirmed);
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

        step_error = receive_cycle(backend, &receive_deadline, &feedback_received);
        if (step_error != TSN_BACKEND_OK) {
            return (void *)(uintptr_t)step_error;
        }
        peer_confirmed = feedback_received;

        deadline = next_deadline;
    }

    outcome = backend->last_error;
    pthread_mutex_unlock(&backend->mutex);
    return (void *)(uintptr_t)outcome;
}

/**
 * Reports whether this process can have its memory collapsed into transparent huge pages:
 * THP is "always" system-wide and the process has not disabled it with PR_SET_THP_DISABLE.
 * Missing or unreadable sysfs reports false.
 */
static bool transparent_hugepage_collapse_enabled(void)
{
    static const char sysfs_path[] = "/sys/kernel/mm/transparent_hugepage/enabled";
    char buffer[128];
    ssize_t length;
    int descriptor;

    if (prctl(PR_GET_THP_DISABLE, 0, 0, 0, 0) != 0) {
        return false;
    }

    descriptor = open(sysfs_path, O_RDONLY);
    if (descriptor < 0) {
        return false;
    }
    length = read(descriptor, buffer, sizeof(buffer) - 1U);
    (void)close(descriptor);
    if (length <= 0) {
        return false;
    }

    buffer[length] = '\0';
    return strstr(buffer, "[always]") != NULL;
}

/**
 * Creates the worker with SCHED_FIFO at WORKER_REALTIME_PRIORITY. When the process lacks
 * the privilege (EPERM), the worker is created with the default attributes instead, so the
 * backend still runs without real-time scheduling. Returns the pthread_create() result and
 * reports in realtime whether the worker runs with SCHED_FIFO.
 */
static int create_worker_thread(pthread_t *thread, tsn_backend_t *backend, bool *realtime)
{
    pthread_attr_t attributes;
    struct sched_param parameters;
    int create_result = EPERM;

    *realtime = false;
    memset(&parameters, 0, sizeof(parameters));
    parameters.sched_priority = WORKER_REALTIME_PRIORITY;

    if (pthread_attr_init(&attributes) == 0) {
        if (pthread_attr_setinheritsched(&attributes, PTHREAD_EXPLICIT_SCHED) == 0 &&
            pthread_attr_setschedpolicy(&attributes, SCHED_FIFO) == 0 &&
            pthread_attr_setschedparam(&attributes, &parameters) == 0) {
            create_result = pthread_create(thread, &attributes, worker_main, backend);
        }
        (void)pthread_attr_destroy(&attributes);
    }

    if (create_result == 0) {
        *realtime = true;
        return 0;
    }
    if (create_result != EPERM) {
        return create_result;
    }

    return pthread_create(thread, NULL, worker_main, backend);
}

/**
 * Records a joined worker's result in last_error. The caller must hold the mutex. The
 * state changes later, after the collector and the run resources are released.
 */
static void record_worker_result(tsn_backend_t *backend, void *worker_result)
{
    tsn_backend_error_t worker_error = (tsn_backend_error_t)(uintptr_t)worker_result;

    if (worker_error != TSN_BACKEND_OK && backend->last_error == TSN_BACKEND_OK) {
        backend->last_error = worker_error;
    }
}

/** Stores the latest internal collector error. Takes tx_timestamp_mutex. */
static void record_tx_collector_error(tsn_backend_t *backend, tsn_backend_error_t error)
{
    if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
        return;
    }

    backend->tx_timestamp_last_error = error;

    pthread_mutex_unlock(&backend->tx_timestamp_mutex);
}

/**
 * Handles one parsed completion. Only a completion with a valid mapped timestamp is
 * counted. Any other outcome leaves its send counted as missing. The mapping is measured
 * without tx_timestamp_mutex. Returns an error only when a lock fails.
 */
static tsn_backend_error_t publish_tx_event(
    tsn_backend_t *backend,
    const tsn_tx_collector_event_t *event
)
{
    uint64_t cycle_sequence = 0U;
    struct timespec scheduled_deadline = {0, 0};
    struct timespec hardware_timestamp;
    tsn_tx_correlation_result_t result;
    int64_t error_ns = 0;

    if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (!event->has_id) {
        pthread_mutex_unlock(&backend->tx_timestamp_mutex);
        return TSN_BACKEND_OK;
    }

    result = tsn_tx_correlation_resolve(
        &backend->tx_correlation,
        event->timestamp_id,
        &cycle_sequence,
        &scheduled_deadline
    );

    if (result != TSN_TX_CORRELATION_OK) {
        /* Duplicate and unknown IDs are not counted, so each send is counted at most once. */
        if (result != TSN_TX_CORRELATION_DUPLICATE_ID && result != TSN_TX_CORRELATION_UNKNOWN_ID) {
            backend->tx_timestamp_last_error = TSN_BACKEND_ERROR_INVALID_ARGUMENT;
        }
        pthread_mutex_unlock(&backend->tx_timestamp_mutex);
        return TSN_BACKEND_OK;
    }

    if (!event->has_timestamp) {
        pthread_mutex_unlock(&backend->tx_timestamp_mutex);
        return TSN_BACKEND_OK;
    }

    hardware_timestamp = event->hardware_timestamp;
    pthread_mutex_unlock(&backend->tx_timestamp_mutex);

    if (!measure_tx_error_ns(backend, &hardware_timestamp, &scheduled_deadline, &error_ns)) {
        return TSN_BACKEND_OK;
    }

    if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    record_tx_error_sample(backend, error_ns);
    pthread_mutex_unlock(&backend->tx_timestamp_mutex);
    return TSN_BACKEND_OK;
}

/**
 * Reads error-queue messages until the queue is empty or an error occurs. Sets
 * drained_any when at least one message was read.
 */
static tsn_backend_error_t drain_error_queue(tsn_backend_t *backend, bool *drained_any)
{
    tsn_tx_collector_event_t event;
    tsn_backend_error_t error;
    bool received = false;

    *drained_any = false;

    for (;;) {
        error = tsn_tx_collector_receive(backend->socket_fd, &event, &received);
        if (error != TSN_BACKEND_OK) {
            return error;
        }

        if (!received) {
            return TSN_BACKEND_OK;
        }

        *drained_any = true;
        error = publish_tx_event(backend, &event);
        if (error != TSN_BACKEND_OK) {
            return error;
        }
    }
}

/**
 * TX collector entry point. Polls the socket for POLLERR and drains the error queue.
 * Internal errors are stored in tx_timestamp_last_error and never stop the worker. A poll
 * failure ends the collector. A recvmsg failure keeps it running with a short pause.
 * On stop, it drains for at most TX_COLLECTOR_FINAL_DRAIN_NS.
 */
static void *tx_timestamp_collector_main(void *argument)
{
    tsn_backend_t *backend = argument;
    struct pollfd poll_descriptor;
    struct timespec pause;
    struct timespec drain_start;
    struct timespec now;
    tsn_backend_error_t error;
    bool stop_requested;
    bool drained_any = false;
    int poll_result;

    pause.tv_sec = 0;
    pause.tv_nsec = TX_COLLECTOR_IDLE_PAUSE_NS;
    poll_descriptor.fd = backend->socket_fd;
    poll_descriptor.events = POLLERR;

    for (;;) {
        if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
            return (void *)(uintptr_t)TSN_BACKEND_ERROR_SYNC;
        }
        stop_requested = backend->tx_timestamp_stop_requested;
        pthread_mutex_unlock(&backend->tx_timestamp_mutex);

        if (stop_requested) {
            break;
        }

        poll_descriptor.revents = 0;
        poll_result = poll(&poll_descriptor, 1, TX_COLLECTOR_POLL_TIMEOUT_MS);
        if (poll_result < 0) {
            if (errno == EINTR) {
                continue;
            }
            record_tx_collector_error(backend, TSN_BACKEND_ERROR_TIMESTAMP_POLL);
            break;
        }

        if ((poll_descriptor.revents & POLLNVAL) != 0) {
            record_tx_collector_error(backend, TSN_BACKEND_ERROR_TIMESTAMP_POLL);
            break;
        }

        if ((poll_descriptor.revents & POLLERR) == 0) {
            continue;
        }

        error = drain_error_queue(backend, &drained_any);
        if (error == TSN_BACKEND_ERROR_SYNC) {
            return (void *)(uintptr_t)error;
        }
        if (error != TSN_BACKEND_OK) {
            record_tx_collector_error(backend, error);
        }

        /* Without a message, POLLERR reports a socket error. Pause so the loop cannot spin. */
        if (error != TSN_BACKEND_OK || !drained_any) {
            nanosleep(&pause, NULL);
        }
    }

    if (clock_gettime(CLOCK_MONOTONIC, &drain_start) != 0) {
        return (void *)(uintptr_t)TSN_BACKEND_OK;
    }

    for (;;) {
        error = drain_error_queue(backend, &drained_any);
        if (error == TSN_BACKEND_ERROR_SYNC) {
            return (void *)(uintptr_t)error;
        }
        if (error != TSN_BACKEND_OK) {
            record_tx_collector_error(backend, error);
            break;
        }

        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0 ||
            tsn_timespec_difference_ns(&now, &drain_start) >= TX_COLLECTOR_FINAL_DRAIN_NS) {
            break;
        }

        nanosleep(&pause, NULL);
    }

    return (void *)(uintptr_t)TSN_BACKEND_OK;
}

/**
 * Enables error-queue reads, resets the correlation state for the run, and creates the
 * collector thread. Does nothing when hardware TX timestamping is disabled. Caller must
 * hold the mutex and must not hold tx_timestamp_mutex.
 */
static tsn_backend_error_t start_tx_collector(tsn_backend_t *backend)
{
    tsn_backend_error_t error;
    int create_result;

    if (!backend->timestamping.enabled) {
        return TSN_BACKEND_OK;
    }

    error = tsn_tx_collector_enable_error_queue(backend->socket_fd);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    tsn_tx_correlation_reset(&backend->tx_correlation);
    backend->tx_timestamp_stop_requested = false;
    backend->tx_timestamp_last_error = TSN_BACKEND_OK;
    reset_tx_statistics(backend);
    pthread_mutex_unlock(&backend->tx_timestamp_mutex);

    create_result = pthread_create(
        &backend->tx_timestamp_thread,
        NULL,
        tx_timestamp_collector_main,
        backend
    );
    if (create_result != 0) {
        return TSN_BACKEND_ERROR_TIMESTAMP_THREAD;
    }

    backend->tx_timestamp_thread_created = true;
    return TSN_BACKEND_OK;
}

/**
 * Requests collector termination and joins it. Returns TSN_BACKEND_OK when no collector
 * is registered. A failed join keeps the thread registered for a retry. Caller must not
 * hold tx_timestamp_mutex.
 */
static tsn_backend_error_t stop_tx_collector(tsn_backend_t *backend)
{
    void *collector_result = NULL;

    if (!backend->tx_timestamp_thread_created) {
        return TSN_BACKEND_OK;
    }

    if (pthread_mutex_lock(&backend->tx_timestamp_mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }
    backend->tx_timestamp_stop_requested = true;
    pthread_mutex_unlock(&backend->tx_timestamp_mutex);

    if (pthread_join(backend->tx_timestamp_thread, &collector_result) != 0) {
        return TSN_BACKEND_ERROR_TIMESTAMP_THREAD;
    }

    backend->tx_timestamp_thread_created = false;
    return (tsn_backend_error_t)(uintptr_t)collector_result;
}

/**
 * Requests worker and collector termination and joins both threads. The worker is joined
 * first, so the collector still drains the completions of the last command. A successful
 * join permanently clears thread ownership, so a thread is never joined again. A failed
 * join keeps its ownership and the state for a retry. Resources are released only after
 * both threads have exited. Lifecycle operations must not run concurrently with each other.
 */
static tsn_backend_error_t stop_worker(tsn_backend_t *backend)
{
    pthread_t thread;
    tsn_backend_error_t cleanup_error;
    tsn_backend_error_t collector_error;
    void *worker_result = NULL;
    int join_result;
    bool worker_registered;

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    if (backend->joining || (!backend->thread_created && !backend->tx_timestamp_thread_created) ||
        (backend->state != TSN_BACKEND_STATE_RUNNING && backend->state != TSN_BACKEND_STATE_STOPPING)) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    backend->state = TSN_BACKEND_STATE_STOPPING;
    backend->stop_requested = true;
    worker_registered = backend->thread_created;
    if (worker_registered) {
        backend->joining = true;
    }
    thread = backend->thread;
    pthread_mutex_unlock(&backend->mutex);

    if (worker_registered) {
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
            /* Ownership is already cleared, so a later destroy() does not join the worker again. */
            return TSN_BACKEND_ERROR_SYNC;
        }
        record_worker_result(backend, worker_result);
        pthread_mutex_unlock(&backend->mutex);
    }

    /* The collector outlives the worker, so it is joined only after the worker has exited. */
    collector_error = stop_tx_collector(backend);
    if (backend->tx_timestamp_thread_created) {
        /* Join failed: resources stay registered and the state stays STOPPING for a retry. */
        return collector_error;
    }

    if (pthread_mutex_lock(&backend->mutex) != 0) {
        return TSN_BACKEND_ERROR_SYNC;
    }

    /* Released after both threads are joined, so no thread can use the descriptor or timestamps. */
    cleanup_error = release_run_resources(backend);
    if (cleanup_error == TSN_BACKEND_OK) {
        cleanup_error = collector_error;
    }
    backend->stop_requested = false;
    backend->state = TSN_BACKEND_STATE_STOPPED;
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

    /* A zero send limit means no send can meet the guard, so every cycle would be counted as missed. */
    if (command_size == 0 || feedback_size == 0 || feedback_size == SIZE_MAX || cycle_period_ns == 0 ||
        tx_offset_ns >= cycle_period_ns ||
        tsn_timespec_send_limit_ns(cycle_period_ns, tx_offset_ns, TX_GUARD_NS) == 0U) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    error = parse_udp_config(udp_config, cycle_period_ns, &local_endpoint, &remote_endpoint);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    /* Process-wide and best effort: if the kernel refuses, the diagnostic reports the real THP state. */
    (void)prctl(PR_SET_THP_DISABLE, 1, 0, 0, 0);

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
    instance->send_limit_ns = tsn_timespec_send_limit_ns(cycle_period_ns, tx_offset_ns, TX_GUARD_NS);
    instance->socket_fd = -1;
    instance->cycle_period_ns = cycle_period_ns;
    instance->command_size = command_size;
    instance->feedback_size = feedback_size;
    instance->feedback_available = false;
    instance->last_error = TSN_BACKEND_OK;
    tsn_tx_correlation_init(&instance->tx_correlation);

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

    if (backend->thread_created || backend->tx_timestamp_thread_created) {
        stop_error = stop_worker(backend);
        if (backend->thread_created || backend->tx_timestamp_thread_created) {
            /* A thread may still use the backend, so it must not be freed. */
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
    tsn_backend_error_t collector_error;
    bool worker_realtime = false;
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
        backend->tx_timestamp_thread_created || backend->socket_fd >= 0) {
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    /* Copied under the mutex before the worker exists, so it never observes a partial command. */
    memcpy(backend->command_buffer, initial_command, command_size);
    backend->stop_requested = false;
    backend->feedback_available = false;
    backend->last_error = TSN_BACKEND_OK;
    backend->worker_realtime_scheduling = false;
    backend->transparent_hugepage_collapse_enabled = transparent_hugepage_collapse_enabled();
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

    /* Started before the worker, so every completion of the run has a collector to read it. */
    collector_error = start_tx_collector(backend);
    if (collector_error != TSN_BACKEND_OK) {
        (void)release_run_resources(backend);
        backend->state = TSN_BACKEND_STATE_STOPPED;
        pthread_mutex_unlock(&backend->mutex);
        return collector_error;
    }

    /* Informative only: may block up to ~2 s on pmc while STARTING; never changes the result. */
    tsn_clock_sync_check(&clock_sync_status);
    tsn_clock_sync_report_warning(&clock_sync_status);

    /* Held across pthread_create(): the worker blocks on its first lock until this call returns. */
    create_result = create_worker_thread(&thread, backend, &worker_realtime);
    if (create_result != 0) {
        (void)stop_tx_collector(backend);
        if (backend->tx_timestamp_thread_created) {
            /* The collector still runs, so the socket stays until stop() or destroy(). */
            backend->state = TSN_BACKEND_STATE_STOPPING;
        } else {
            (void)release_run_resources(backend);
            backend->state = TSN_BACKEND_STATE_STOPPED;
        }
        pthread_mutex_unlock(&backend->mutex);
        return TSN_BACKEND_ERROR_THREAD;
    }

    backend->thread = thread;
    backend->thread_created = true;
    backend->worker_realtime_scheduling = worker_realtime;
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
    diagnostics->worker_realtime_scheduling = backend->worker_realtime_scheduling;
    diagnostics->transparent_hugepage_collapse_enabled = backend->transparent_hugepage_collapse_enabled;

    /* Lock order is mutex, then tx_timestamp_mutex. Both are released on every path below. */
    if (pthread_mutex_lock(tx_backend_mutex(backend)) != 0) {
        pthread_mutex_unlock(backend_mutex(backend));
        return TSN_BACKEND_ERROR_SYNC;
    }

    diagnostics->tx_timestamp_count = backend->tx_timestamp_count;
    /* Derived from the run's sends and valid TX timestamps. Includes pending completions. */
    diagnostics->tx_timestamp_missing_count = 0U;
    if (backend->timestamping.enabled) {
        diagnostics->tx_timestamp_missing_count = tx_timestamp_missing_count(
            backend->tx_run_transmitted_payload_count,
            backend->tx_timestamp_count
        );
    }
    diagnostics->tx_error_available = backend->tx_error_available;
    diagnostics->tx_error_min_ns = backend->tx_error_min_ns;
    diagnostics->tx_error_mean_ns = backend->tx_error_mean_ns;
    diagnostics->tx_error_max_ns = backend->tx_error_max_ns;

    pthread_mutex_unlock(tx_backend_mutex(backend));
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
    case TSN_BACKEND_ERROR_TIMESTAMP_THREAD:
        return "TX timestamp collector thread failed";
    case TSN_BACKEND_ERROR_TIMESTAMP_POLL:
        return "TX timestamp error queue poll failed";
    case TSN_BACKEND_ERROR_TIMESTAMP_RECEIVE:
        return "TX timestamp error queue receive failed";
    default:
        return "unknown backend error";
    }
}
