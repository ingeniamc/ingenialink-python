#ifndef INGENIALINK_TSN_TX_COLLECTOR_H
#define INGENIALINK_TSN_TX_COLLECTOR_H

#include <stdbool.h>
#include <stdint.h>
#include <time.h>

#include "tsn_backend.h"

/**
 * @brief One message parsed from the UDP socket error queue.
 *
 * has_timestamp is true only when SCM_TIMESTAMPING ts[2] is a valid hardware
 * timestamp. has_id is true only for a timestamping completion carrying ee_data.
 */
typedef struct {
    /** True when hardware_timestamp holds a usable raw hardware timestamp. */
    bool has_timestamp;

    /** Raw hardware timestamp from ts[2]. Not converted to TAI. */
    struct timespec hardware_timestamp;

    /** True when the message is a timestamping completion with an ID. */
    bool has_id;

    /** Timestamp ID from ee_data, matching the ID assigned by the kernel. */
    uint32_t timestamp_id;
} tsn_tx_collector_event_t;

/**
 * @brief Enable IPV6_RECVERR so that the error queue carries ee_data.
 *
 * Must be called before the first command is sent. The setting is per socket and
 * ends with the socket, so no restore is needed.
 *
 * @param socket_fd Bound IPv6 UDP socket.
 * @return TSN_BACKEND_OK on success. TSN_BACKEND_ERROR_INVALID_ARGUMENT for a negative
 *         socket_fd, and TSN_BACKEND_ERROR_TIMESTAMP_SOCKET when setsockopt() fails.
 */
tsn_backend_error_t tsn_tx_collector_enable_error_queue(int socket_fd);

/**
 * @brief Read one message from the error queue without blocking.
 *
 * @param socket_fd Socket whose error queue is read with MSG_ERRQUEUE.
 * @param event Receives the parsed message. Cleared on every call.
 * @param received Receives true when a message was read, false when the queue is empty.
 * @return TSN_BACKEND_OK when the queue was empty or a message was read. Returns
 *         TSN_BACKEND_ERROR_TIMESTAMP_RECEIVE on any other recvmsg() failure.
 *         Returns TSN_BACKEND_ERROR_INVALID_ARGUMENT for a negative socket_fd or NULL
 *         event or received, without calling recvmsg() or modifying the outputs.
 */
tsn_backend_error_t tsn_tx_collector_receive(
    int socket_fd,
    tsn_tx_collector_event_t *event,
    bool *received
);

#endif
