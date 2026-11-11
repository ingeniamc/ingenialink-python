#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L

#include "tsn_tx_collector.h"

#include <errno.h>
#include <linux/errqueue.h>
#include <linux/net_tstamp.h>
#include <netinet/in.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/uio.h>

#define NANOSECONDS_PER_SECOND 1000000000L

/* Room for one SCM_TIMESTAMPING and one IPV6_RECVERR control message. */
#define ERROR_QUEUE_CONTROL_SIZE \
    (CMSG_SPACE(sizeof(struct scm_timestamping)) + CMSG_SPACE(sizeof(struct sock_extended_err)))

/** Returns true for a normalized, nonzero timestamp. */
static bool hardware_timestamp_is_valid(const struct timespec *timestamp)
{
    if (timestamp->tv_sec < 0 || timestamp->tv_nsec < 0 || timestamp->tv_nsec >= NANOSECONDS_PER_SECOND) {
        return false;
    }

    return timestamp->tv_sec != 0 || timestamp->tv_nsec != 0;
}

/** Extracts the hardware timestamp and the timestamp ID from the control messages. */
static void parse_control_messages(struct msghdr *message, tsn_tx_collector_event_t *event)
{
    struct cmsghdr *control;

    for (control = CMSG_FIRSTHDR(message); control != NULL; control = CMSG_NXTHDR(message, control)) {
        if (
            control->cmsg_level == SOL_SOCKET &&
            control->cmsg_type == SCM_TIMESTAMPING &&
            control->cmsg_len >= CMSG_LEN(sizeof(struct scm_timestamping))
        ) {
            const struct scm_timestamping *timestamps = (const struct scm_timestamping *)CMSG_DATA(control);

            /* Only ts[2] is the raw hardware timestamp. ts[0] and ts[1] are never used as fallbacks. */
            if (hardware_timestamp_is_valid(&timestamps->ts[2])) {
                event->has_timestamp = true;
                event->hardware_timestamp = timestamps->ts[2];
            }
        } else if (
            control->cmsg_level == SOL_IPV6 &&
            control->cmsg_type == IPV6_RECVERR &&
            control->cmsg_len >= CMSG_LEN(sizeof(struct sock_extended_err))
        ) {
            const struct sock_extended_err *extended = (const struct sock_extended_err *)CMSG_DATA(control);

            /* Timestamping completions use ENOMSG and SO_EE_ORIGIN_TIMESTAMPING. Other origins are ignored. */
            if (extended->ee_errno == ENOMSG && extended->ee_origin == SO_EE_ORIGIN_TIMESTAMPING) {
                event->has_id = true;
                event->timestamp_id = extended->ee_data;
            }
        }
    }
}

tsn_backend_error_t tsn_tx_collector_enable_error_queue(int socket_fd)
{
    const int enabled = 1;

    if (socket_fd < 0) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (setsockopt(socket_fd, IPPROTO_IPV6, IPV6_RECVERR, &enabled, sizeof(enabled)) != 0) {
        return TSN_BACKEND_ERROR_TIMESTAMP_SOCKET;
    }

    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_tx_collector_receive(int socket_fd, tsn_tx_collector_event_t *event, bool *received)
{
    uint8_t payload[1];
    union {
        struct cmsghdr alignment;
        uint8_t bytes[ERROR_QUEUE_CONTROL_SIZE];
    } control;
    struct iovec vector;
    struct msghdr message;
    ssize_t result;

    if (socket_fd < 0 || event == NULL || received == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    memset(event, 0, sizeof(*event));
    *received = false;

    do {
        memset(&message, 0, sizeof(message));
        memset(&control, 0, sizeof(control));
        vector.iov_base = payload;
        vector.iov_len = sizeof(payload);
        message.msg_iov = &vector;
        message.msg_iovlen = 1;
        message.msg_control = control.bytes;
        message.msg_controllen = sizeof(control.bytes);
        result = recvmsg(socket_fd, &message, MSG_ERRQUEUE | MSG_DONTWAIT);
    } while (result < 0 && errno == EINTR);

    if (result < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return TSN_BACKEND_OK;
        }
        return TSN_BACKEND_ERROR_TIMESTAMP_RECEIVE;
    }

    *received = true;

    /* A truncated control block may hide the ID or the timestamp, so the message stays unmatched. */
    if ((message.msg_flags & MSG_CTRUNC) == 0) {
        parse_control_messages(&message, event);
    }

    return TSN_BACKEND_OK;
}
