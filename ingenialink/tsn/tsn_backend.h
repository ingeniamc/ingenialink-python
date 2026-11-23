#ifndef INGENIALINK_TSN_BACKEND_H
#define INGENIALINK_TSN_BACKEND_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief Opaque native TSN backend handle.
 *
 * Instances are created with tsn_backend_create() and released with
 * tsn_backend_destroy(). The internal representation is private to the
 * implementation.
 */
typedef struct tsn_backend tsn_backend_t;

/** @brief Result codes returned by native backend operations. */
typedef enum {
    /** Operation completed successfully. */
    TSN_BACKEND_OK = 0,

    /** One or more arguments are NULL, zero, or otherwise invalid. */
    TSN_BACKEND_ERROR_INVALID_ARGUMENT,

    /** The requested operation is not valid in the current backend state. */
    TSN_BACKEND_ERROR_INVALID_STATE,

    /** Memory allocation failed. */
    TSN_BACKEND_ERROR_ALLOCATION,

    /** A fixed-size command or feedback buffer has an unexpected size. */
    TSN_BACKEND_ERROR_BUFFER_SIZE,

    /** A worker-thread creation, join, or related operation failed. */
    TSN_BACKEND_ERROR_THREAD,

    /** A mutex or other synchronization operation failed. */
    TSN_BACKEND_ERROR_SYNC,

    /**
     * The UDP endpoint configuration is invalid. Returned by tsn_backend_create()
     * when an IPv6 address cannot be parsed, the remote port is zero, the receive
     * timeout is zero or exceeds the cycle period, or a link-local address is given
     * without a nonzero interface index.
     */
    TSN_BACKEND_ERROR_ENDPOINT,

    /** UDP socket creation or configuration failed. Returned by tsn_backend_start(). */
    TSN_BACKEND_ERROR_SOCKET,

    /**
     * Binding the configured local endpoint failed, for example because the port
     * is already in use. Returned by tsn_backend_start().
     */
    TSN_BACKEND_ERROR_BIND,

    /**
     * Closing the UDP socket failed after the worker was joined. Returned by
     * tsn_backend_stop(). The socket is released from the backend regardless.
     */
    TSN_BACKEND_ERROR_SOCKET_CLEANUP,

    /**
     * The worker failed to send a command datagram. Stored in last_error by the
     * worker. The backend transitions to STOPPING and remains there until stop()
     * or destroy() joins the worker.
     */
    TSN_BACKEND_ERROR_SEND,

    /**
     * The worker failed to wait for feedback with ppoll(), or reported a socket
     * error or hangup. Stored in last_error by the worker. The backend transitions
     * to STOPPING and remains there until stop() or destroy() joins the worker.
     */
    TSN_BACKEND_ERROR_POLL,

    /**
     * The worker failed to receive a feedback datagram with recvfrom(). Stored in
     * last_error by the worker. The backend transitions to STOPPING and remains
     * there until stop() or destroy() joins the worker.
     */
    TSN_BACKEND_ERROR_RECEIVE,

    /**
     * The worker could not read CLOCK_TAI or sleep until an absolute TAI deadline.
     * Stored in last_error by the worker. The backend transitions to STOPPING and
     * remains there until stop() or destroy() joins the worker.
     */
    TSN_BACKEND_ERROR_CLOCK,

    /** The configured TSN platform interface is invalid or unavailable. */
    TSN_BACKEND_ERROR_TIMESTAMP_INTERFACE,

    /**
     * SIOCGHWTSTAMP or SIOCSHWTSTAMP failed, or the driver did not enable TX timestamping.
     * A failed read leaves the interface unchanged. Returned by tsn_backend_start().
     * Startup is rolled back, including the restore of the previous policy.
     */
    TSN_BACKEND_ERROR_TIMESTAMP_CONFIG,

    /**
     * Enabling SO_TIMESTAMPING on the UDP socket failed. Returned by
     * tsn_backend_start(). Startup is rolled back.
     */
    TSN_BACKEND_ERROR_TIMESTAMP_SOCKET,

    /**
     * The configured TSN platform PHC cannot be opened. Returned by
     * tsn_backend_start(). Startup is rolled back.
     */
    TSN_BACKEND_ERROR_PHC,

    /**
     * Closing the PHC, clearing socket timestamping, or restoring the interface policy
     * read at startup failed during stop() or destroy(). Release continues, and the
     * descriptor and the changed flag are cleared.
     */
    TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP,

    /**
     * The TX timestamp collector thread could not be created, or could not be joined
     * during stop(). Returned by tsn_backend_start() when creation fails, in which
     * case startup is rolled back. During stop() the resources stay registered for a retry.
     */
    TSN_BACKEND_ERROR_TIMESTAMP_THREAD,

    /**
     * The TX timestamp collector failed to poll the socket error queue. The collector
     * stops and the cyclic worker keeps running.
     */
    TSN_BACKEND_ERROR_TIMESTAMP_POLL,

    /**
     * The TX timestamp collector failed to read the socket error queue with recvmsg().
     * The collector keeps running, and the worker keeps running.
     */
    TSN_BACKEND_ERROR_TIMESTAMP_RECEIVE
} tsn_backend_error_t;

/**
 * @brief IPv6 UDP endpoints and receive budget used by the cyclic worker.
 *
 * The strings are parsed by tsn_backend_create() and are not retained after it
 * returns.
 */
typedef struct {
    /** Numeric IPv6 address to bind locally. Must not be NULL. */
    const char *local_address;

    /** Local UDP port. Zero requests an ephemeral port. */
    uint16_t local_port;

    /** Numeric IPv6 address of the drive. Must not be NULL. */
    const char *remote_address;

    /** Remote UDP port. Must be nonzero. */
    uint16_t remote_port;

    /**
     * Interface index used as the scope of link-local addresses. Must be nonzero
     * when either address is link-local, and is ignored otherwise.
     */
    uint32_t interface_index;

    /**
     * Receive budget per cycle, in nanoseconds. Must be nonzero and no larger than
     * the cycle period. After a command is sent, the receive window also closes at
     * the next cycle tick, so it never extends past the next TX deadline.
     */
    uint64_t receive_timeout_ns;
} tsn_backend_udp_config_t;

/**
 * @brief Optional hardware TX timestamping configuration.
 *
 * When enabled is false, no timestamping system call is made. When enabled is true,
 * the backend uses the private TSN platform interface and PHC settings.
 */
typedef struct {
    /** Requests hardware TX timestamping. False keeps the backend unchanged. */
    bool enabled;
} tsn_backend_hw_tx_timestamp_config_t;

/**
 * @brief Public lifecycle state of a backend instance.
 *
 * Transitions:
 * - create -> STOPPED
 * - start accepted -> STARTING
 * - pthread_create() succeeds -> RUNNING
 * - pthread_create() fails -> STOPPED
 * - stop accepted, or worker internal failure -> STOPPING
 * - worker termination and join bookkeeping complete -> STOPPED
 * - pthread_join() fails -> STOPPING, worker still registered, stop() may retry
 * - pthread_join() succeeds, then post-join bookkeeping fails -> STOPPING, thread
 *   ownership cleared; destroy() releases the backend without joining again
 *
 * STOPPING is observable until the worker is joined, and after a post-join
 * bookkeeping failure. STARTING is set only
 * while start() creates the worker under the mutex, so other threads do not
 * observe it. Command writes and new starts are rejected in both.
 */
typedef enum {
    /** No cyclic worker is active. */
    TSN_BACKEND_STATE_STOPPED = 0,

    /** A start is in progress and the worker has not been published yet. */
    TSN_BACKEND_STATE_STARTING,

    /** A cyclic worker is active and accepts command writes. */
    TSN_BACKEND_STATE_RUNNING,

    /** A stop was requested or the worker failed; cleanup has not completed. */
    TSN_BACKEND_STATE_STOPPING
} tsn_backend_state_t;

/** @brief Snapshot of backend state and lifetime diagnostic counters. */
typedef struct {
    /** Current public lifecycle state. */
    tsn_backend_state_t state;

    /** Immutable cycle period configured at creation, in nanoseconds. */
    uint64_t cycle_period_ns;

    /** Number of cycles actually executed by the worker. */
    uint64_t cycle_count;

    /** Number of accepted initial commands and command updates. */
    uint64_t command_update_count;

    /** Number of complete feedback payloads published by the transport. */
    uint64_t feedback_update_count;

    /**
     * Number of cycles not sent in time. Counts each tick lost to a late wake-up (the expired
     * transmission is dropped and the skipped ticks are not replayed), and each send dropped
     * because it started too late in its cycle. Missed cycles are never replayed.
     */
    uint64_t missed_cycle_count;

    /** Number of complete command datagrams successfully sent. */
    uint64_t transmitted_payload_count;

    /**
     * Number of datagrams discarded because the source endpoint or payload size
     * did not match the configured drive feedback. Rejections share the cycle's
     * receive budget and do not extend it.
     */
    uint64_t rejected_feedback_count;

    /**
     * Number of cycles whose receive budget expired without a valid feedback.
     * A stop request that ends the wait early is not counted.
     */
    uint64_t feedback_timeout_count;

    /** Number of fatal socket I/O errors (poll, receive, or socket error events). */
    uint64_t socket_error_count;

    /**
     * Latest asynchronous or internal worker error.
     * Synchronous API errors do not update this field.
     */
    tsn_backend_error_t last_error;

    /**
     * Number of transmissions with a valid hardware TX timestamp and TAI mapping in the
     * current run. Zero when hardware TX timestamping is disabled.
     */
    uint64_t tx_timestamp_count;

    /**
     * Successful transmissions of the current run without a valid TX timestamp, derived as
     * the run's successful sends minus tx_timestamp_count. Includes completions still
     * pending while the backend runs. Zero when hardware TX timestamping is disabled.
     */
    uint64_t tx_timestamp_missing_count;

    /** True when the tx_error_* statistics contain at least one sample. */
    uint8_t tx_error_available;

    /**
     * Smallest TX error of the current run, in nanoseconds. Negative values are early and
     * positive values are late. Zero when tx_error_available is false.
     */
    int64_t tx_error_min_ns;

    /**
     * Mean TX error of the current run, in nanoseconds, with the same sign convention.
     * Zero when tx_error_available is false.
     */
    int64_t tx_error_mean_ns;

    /**
     * Largest TX error of the current run, in nanoseconds, with the same sign convention.
     * Zero when tx_error_available is false.
     */
    int64_t tx_error_max_ns;

    /**
     * True when the current worker runs with SCHED_FIFO. False when the process lacked the
     * privilege and the worker was started with the default scheduling policy instead.
     */
    uint8_t worker_realtime_scheduling;

    /**
     * True when transparent huge pages are set to "always" system-wide and the process still
     * allows collapse after tsn_backend_create() requested PR_SET_THP_DISABLE. Such a process can
     * see its memory collapsed into huge pages, which can stall the worker.
     */
    uint8_t transparent_hugepage_collapse_enabled;
} tsn_backend_diagnostics_t;

/**
 * @brief Create a stopped native backend instance.
 *
 * Allocates backend-owned command and feedback buffers and initializes the
 * mutex. No worker thread is created
 * until tsn_backend_start() succeeds. The handle must not be shared with other
 * threads until this function returns successfully.
 *
 * @param command_size Fixed command payload size in bytes. Must be nonzero.
 * @param feedback_size Fixed feedback payload size in bytes. Must be nonzero.
 * @param cycle_period_ns Immutable cycle period in nanoseconds. Must be nonzero.
 * @param tx_offset_ns Configured TX offset within each cycle, in nanoseconds.
 *        Must be less than cycle_period_ns - 300000 ns (TX_GUARD_NS), so the send
 *        window has room for the guard. Zero selects the start of the
 *        synchronized cycle. The offset is applied by synchronized cycle
 *        scheduling.
 * @param udp_config IPv6 endpoints and receive budget. Must not be NULL. The
 *        socket is not created here; it is created by tsn_backend_start().
 * @param timestamp_config Optional hardware TX timestamping configuration. Must
 *        not be NULL; use enabled = false to disable it. Nothing is opened here.
 * @param backend Receives the newly allocated handle.
 *
 * @return TSN_BACKEND_OK on success, otherwise an explicit error code.
 *
 * @note On failure, @p backend is set to NULL, except when a synchronization
 *       object could not be released. In that case, @p backend receives a
 *       retained handle that may only be passed to tsn_backend_destroy(). It must
 *       not be started or queried.
 * @note The caller owns the returned handle and must release it with
 *       tsn_backend_destroy().
 */
tsn_backend_error_t tsn_backend_create(
    size_t command_size,
    size_t feedback_size,
    uint64_t cycle_period_ns,
    uint64_t tx_offset_ns,
    const tsn_backend_udp_config_t *udp_config,
    const tsn_backend_hw_tx_timestamp_config_t *timestamp_config,
    tsn_backend_t **backend
);

/**
 * @brief Stop the worker if necessary and release a backend instance.
 *
 * If a worker is still registered, it is stopped and joined first. Once the
 * worker is joined, the remaining synchronization objects are destroyed and the
 * memory is freed, even if the stop reported a secondary error.
 *
 * @param backend Backend handle, or NULL for a no-op.
 *
 * @return TSN_BACKEND_OK only when the backend and all owned resources were
 *         released, and the handle must not be used again. On error, ownership
 *         stays with the caller and the retained handle may only be passed to
 *         tsn_backend_destroy() again.
 *
 * @warning The caller must ensure that no other backend operation runs
 *          concurrently with stop or destroy.
 * @note The TX collector, when registered, is joined after the worker. A failed
 *       collector join keeps it registered, and the same retry rule applies.
 * @note A failed join keeps the worker registered, so a C owner may call this
 *       again to join it. Resources are retained while the worker may still run.
 * @note After a successful join, a later destroy releases the backend without
 *       joining the worker again, even if an earlier stop reported an error.
 * @note The handle is also retained when a synchronization object cannot be
 *       destroyed, because that object is stored inside the handle. A retained
 *       handle must not be used for start, stop, diagnostics, command writes, or
 *       feedback reads.
 * @note Worker runtime errors are not returned here. Read them with
 *       tsn_backend_get_diagnostics() before destroying the backend.
 */
tsn_backend_error_t tsn_backend_destroy(tsn_backend_t *backend);

/**
 * @brief Copy the initial command and start the single cyclic worker.
 *
 * Valid only from the STOPPED state. The command is copied under the mutex
 * before the worker is created, so the worker cannot observe a partial command.
 * Any other state, including STARTING and STOPPING, returns
 * TSN_BACKEND_ERROR_INVALID_STATE and leaves the active worker and command
 * unchanged.
 *
 * @param backend Backend handle in the STOPPED state.
 * @param initial_command Source payload. Must not be NULL. Copied before return.
 * @param command_size Must equal the command size given to tsn_backend_create().
 *
 * @return TSN_BACKEND_OK on success, otherwise an explicit error code.
 *
 * @note On success, exactly one worker is created, the state becomes RUNNING,
 *       and command_update_count is incremented.
 * @note Deadlines use CLOCK_TAI on the global grid n * cycle_period_ns + tx_offset_ns.
 *       The first datagram carries initial_command and is sent at the first grid
 *       deadline strictly after start(), not immediately. The system clock must be
 *       synchronized externally. The backend only reads ptp4l status via pmc; it does
 *       not start, stop, or configure ptp4l or phc2sys.
 * @note The UDP socket is created, configured as non-blocking, and bound to the
 *       local endpoint while the backend is STARTING, before the worker is
 *       created. A socket or bind failure returns TSN_BACKEND_ERROR_SOCKET or
 *       TSN_BACKEND_ERROR_BIND, closes the socket, and returns the backend to
 *       STOPPED without creating a worker.
 * @note TX timing statistics and TX coverage are reset on every successful start. General
 *       diagnostics remain cumulative for the lifetime of the handle. last_error and
 *       unread feedback are also reset at the start of each run. Within a run, a timeout
 *       or a rejected datagram does not clear unread feedback.
 * @note Each cycle sends at most one command datagram, then waits for at most one
 *       valid feedback datagram until receive_timeout_ns elapses or the next tick
 *       arrives, whichever comes first.
 *       Feedback is accepted only from the configured remote endpoint and only
 *       when its size equals the configured feedback size. Invalid datagrams
 *       increment rejected_feedback_count and are discarded. A newer valid
 *       feedback replaces an unread one (latest wins).
 * @note When hardware TX timestamping is enabled, the TX collector thread starts
 *       before the worker. It enables IPV6_RECVERR on the socket and reads the
 *       error queue. A collector start or creation failure rolls back the run.
 * @note If worker creation fails, the collector is stopped, the socket is closed,
 *       the backend returns to STOPPED, and command_update_count is unchanged.
 *       If the collector cannot be joined, the backend stays STOPPING.
 * @note After the socket is bound and before the worker is created, an informative
 *       clock synchronization check runs and may write one warning to stderr. It
 *       never changes the return value or the backend state.
 */
tsn_backend_error_t tsn_backend_start(
    tsn_backend_t *backend,
    const uint8_t *initial_command,
    size_t command_size
);

/**
 * @brief Request worker termination and wait until the worker has exited.
 *
 * Valid in RUNNING, and in STOPPING while the worker still needs to be joined.
 * Requests the stop and joins the worker thread. The worker observes the request
 * within one sleep slice of at most 10 ms.
 * Only one caller may join a worker at a time.
 *
 * @param backend Backend handle.
 *
 * @warning The caller must ensure that no other backend operation runs
 *          concurrently with stop or destroy.
 * @return TSN_BACKEND_OK on success. TSN_BACKEND_ERROR_INVALID_STATE when no
 *         worker can be stopped, including repeated or concurrent stops.
 *         Synchronization or join failures return their explicit error codes.
 *
 * @note A successful call returns with the backend in the STOPPED state and no
 *       socket open.
 * @note If the join fails, the backend stays STOPPING with the worker still
 *       registered, the socket stays open, and stop() may be called again.
 *       The socket is closed only after a successful join.
 * @note A successful join permanently clears thread ownership. The socket is
 *       then closed; a close failure returns TSN_BACKEND_ERROR_SOCKET_CLEANUP and
 *       the socket is released from the backend regardless. If post-join
 *       bookkeeping fails, the mutex error is returned, the backend may stay
 *       STOPPING, and a later tsn_backend_destroy() releases it without joining.
 * @note The worker is joined first, then the TX collector. The collector drains
 *       pending error-queue completions for at most 20 ms after stop is requested.
 *       Socket and timestamp resources are released only after both threads exit.
 * @note A worker failure recorded before the join is reported through last_error.
 * @note A collector creation or join error is returned synchronously by start()
 *       or stop(). Runtime poll and receive errors remain internal and do not
 *       stop the cyclic worker.
 * @note Synchronous errors do not update last_error.
 */
tsn_backend_error_t tsn_backend_stop(tsn_backend_t *backend);

/**
 * @brief Replace the complete latest command payload.
 *
 * Valid only while RUNNING. The bytes are copied before the call returns, so
 * the caller keeps ownership of @p command.
 *
 * @param backend Backend handle in the RUNNING state.
 * @param command Source payload. Must not be NULL.
 * @param command_size Must equal the command size given to tsn_backend_create().
 *
 * @return TSN_BACKEND_OK on success, otherwise an explicit error code.
 *
 * Valid only in RUNNING while no stop has been requested. STARTING, STOPPING,
 * and STOPPED reject the write with TSN_BACKEND_ERROR_INVALID_STATE.
 *
 * @note A successful call increments command_update_count. A failed call leaves
 *       the command buffer and counter unchanged. The worker sends the latest
 *       payload once per cycle, so the update reaches the wire on a later cycle.
 */
tsn_backend_error_t tsn_backend_write_command(
    tsn_backend_t *backend,
    const uint8_t *command,
    size_t command_size
);

/**
 * @brief Copy the latest unread feedback and mark it consumed.
 *
 * Returns the most recent valid feedback published by the worker. If a newer
 * valid feedback arrived before the caller read, the older one is replaced
 * (latest wins). Before any feedback is received, *available is 0U. A successful
 * call with unread feedback consumes it; errors never do.
 *
 * @param backend Backend handle.
 * @param feedback Caller-owned destination buffer. May be NULL only when no
 *                 unread feedback exists.
 * @param feedback_capacity Capacity of @p feedback in bytes. Must be at least
 *                          the configured feedback size when feedback is returned.
 * @param feedback_size Receives 0 when no unread feedback exists, otherwise the
 *                      configured feedback size. Also written when an error is
 *                      returned after unread feedback is found.
 * @param available Receives 0U when no unread feedback exists or 1U when feedback
 *                  is copied. Not written on error.
 *
 * @return TSN_BACKEND_OK on success, TSN_BACKEND_ERROR_BUFFER_SIZE when
 *         feedback_capacity is too small, TSN_BACKEND_ERROR_INVALID_ARGUMENT when
 *         @p feedback is NULL but unread feedback exists, or another explicit
 *         error code.
 */
tsn_backend_error_t tsn_backend_read_feedback(
    tsn_backend_t *backend,
    uint8_t *feedback,
    size_t feedback_capacity,
    size_t *feedback_size,
    uint8_t *available
);

/**
 * @brief Copy the current public lifecycle state.
 *
 * @param backend Backend handle.
 * @param state Receives the current state.
 * @return TSN_BACKEND_OK on success, otherwise an explicit error code.
 *
 * @note The returned value is captured under the backend mutex.
 */
tsn_backend_error_t tsn_backend_get_state(
    const tsn_backend_t *backend,
    tsn_backend_state_t *state
);

/**
 * @brief Copy a consistent snapshot of backend diagnostics.
 *
 * @param backend Backend handle.
 * @param diagnostics Receives the diagnostic snapshot.
 * @return TSN_BACKEND_OK on success, otherwise an explicit error code.
 *
 * @note All fields are copied while holding the backend mutex. TX timing fields are
 *       also copied while holding the dedicated TX timestamp mutex.
 * @note tx_timestamp_missing_count is derived from the successful sends of the current run
 *       and tx_timestamp_count, and is zero when hardware TX timestamping is disabled.
 */
tsn_backend_error_t tsn_backend_get_diagnostics(
    const tsn_backend_t *backend,
    tsn_backend_diagnostics_t *diagnostics
);

/**
 * @brief Return a static human-readable description of an error code.
 *
 * @param error Backend result code. Unknown values yield a generic description.
 * @return Library-owned static string. The caller must not free it.
 */
const char *tsn_backend_error_string(tsn_backend_error_t error);

#ifdef __cplusplus
}
#endif

#endif
