#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L

#include "tsn_hw_timestamp.h"
#include "tsn_platform.h"

#include <fcntl.h>
#include <linux/sockios.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

_Static_assert(
    sizeof(TSN_PLATFORM_INTERFACE_NAME) <= IFNAMSIZ,
    "TSN platform interface name must fit in IFNAMSIZ"
);

static int libc_ioctl(int fd, unsigned long request, void *argument)
{
    return ioctl(fd, request, argument);
}

static int libc_setsockopt(int fd, int level, int name, const void *value, socklen_t length)
{
    return setsockopt(fd, level, name, value, length);
}

static int libc_open(const char *path, int flags)
{
    return open(path, flags);
}

static int libc_close(int fd)
{
    return close(fd);
}

const tsn_hw_timestamp_ops_t tsn_hw_timestamp_libc_ops = {
    libc_ioctl,
    libc_setsockopt,
    libc_open,
    libc_close,
};

/** Keeps the first failure and discards later ones. */
static tsn_backend_error_t first_failure(tsn_backend_error_t current, tsn_backend_error_t next)
{
    return current == TSN_BACKEND_OK ? next : current;
}

/**
 * Fills request for the interface, with config as its ifr_data. The name is copied
 * NUL-terminated, so a short name never leaves stale bytes behind.
 */
static tsn_backend_error_t prepare_interface_request(
    struct hwtstamp_config *config,
    struct ifreq *request
)
{
    const size_t name_length = strlen(TSN_PLATFORM_INTERFACE_NAME);

    if (config == NULL || request == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    /* Zeroed first, so ifr_name stays NUL-terminated. */
    memset(request, 0, sizeof(*request));
    memcpy(request->ifr_name, TSN_PLATFORM_INTERFACE_NAME, name_length);
    request->ifr_data = (void *)config;

    return TSN_BACKEND_OK;
}

/** Issues SIOCGHWTSTAMP or SIOCSHWTSTAMP on the interface. Any ioctl failure is a config error. */
static tsn_backend_error_t interface_ioctl(
    const tsn_hw_timestamp_ops_t *ops,
    int socket_fd,
    unsigned long request_code,
    struct hwtstamp_config *config
)
{
    struct ifreq request;
    tsn_backend_error_t error;

    error = prepare_interface_request(config, &request);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    if (ops->ioctl_fn(socket_fd, request_code, &request) != 0) {
        return TSN_BACKEND_ERROR_TIMESTAMP_CONFIG;
    }

    return TSN_BACKEND_OK;
}

tsn_backend_error_t tsn_hw_timestamp_init(
    tsn_hw_timestamp_t *timestamping,
    const tsn_backend_hw_tx_timestamp_config_t *config
)
{
    if (timestamping == NULL || config == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    memset(timestamping, 0, sizeof(*timestamping));
    timestamping->enabled = config->enabled;
    timestamping->phc_fd = -1;
    return TSN_BACKEND_OK;
}

void tsn_hw_timestamp_free(tsn_hw_timestamp_t *timestamping)
{
    (void)timestamping;
}

/**
 * Reads the current interface policy before any change. A failed read leaves the
 * interface untouched, so the caller must stop.
 */
static tsn_backend_error_t capture_interface_configuration(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
)
{
    struct hwtstamp_config previous;
    tsn_backend_error_t error;

    memset(&previous, 0, sizeof(previous));
    error = interface_ioctl(ops, socket_fd, SIOCGHWTSTAMP, &previous);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    timestamping->previous_interface_config = previous;
    timestamping->previous_interface_config_valid = true;
    return TSN_BACKEND_OK;
}

/**
 * Enables TX on the interface, keeps the previous RX filter, and checks the driver
 * accepted TX. Requires the previous policy to have been captured.
 */
static tsn_backend_error_t enable_interface(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
)
{
    struct hwtstamp_config requested;
    tsn_backend_error_t error;

    /* Without a stored previous policy the change could not be rolled back. */
    if (!timestamping->previous_interface_config_valid) {
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    requested = timestamping->previous_interface_config;
    requested.flags = 0;
    requested.tx_type = HWTSTAMP_TX_ON;

    error = interface_ioctl(ops, socket_fd, SIOCSHWTSTAMP, &requested);
    if (error != TSN_BACKEND_OK) {
        return error;
    }

    /* Recorded before the check, so a rejected TX type is still restored on rollback. */
    timestamping->interface_configuration_changed = true;
    if (requested.tx_type != HWTSTAMP_TX_ON) {
        return TSN_BACKEND_ERROR_TIMESTAMP_CONFIG;
    }

    return TSN_BACKEND_OK;
}

/** Enables the TX timestamp flags on the UDP socket. */
static tsn_backend_error_t enable_socket(const tsn_hw_timestamp_ops_t *ops, tsn_hw_timestamp_t *timestamping, int socket_fd)
{
    const int flags = TSN_HW_TIMESTAMP_SOCKET_FLAGS;

    if (ops->setsockopt_fn(socket_fd, SOL_SOCKET, SO_TIMESTAMPING, &flags, (socklen_t)sizeof(flags)) != 0) {
        return TSN_BACKEND_ERROR_TIMESTAMP_SOCKET;
    }

    timestamping->socket_configured = true;
    return TSN_BACKEND_OK;
}

/** Opens the PHC read-only and close-on-exec. */
static tsn_backend_error_t open_phc(const tsn_hw_timestamp_ops_t *ops, tsn_hw_timestamp_t *timestamping)
{
    int fd;

    fd = ops->open_fn(TSN_PLATFORM_PHC_DEVICE, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return TSN_BACKEND_ERROR_PHC;
    }

    timestamping->phc_fd = fd;
    return TSN_BACKEND_OK;
}

/** Closes the PHC if open. The descriptor is cleared even when close() fails. */
static tsn_backend_error_t close_phc(const tsn_hw_timestamp_ops_t *ops, tsn_hw_timestamp_t *timestamping)
{
    int result;

    if (timestamping->phc_fd < 0) {
        return TSN_BACKEND_OK;
    }

    result = ops->close_fn(timestamping->phc_fd);
    timestamping->phc_fd = -1;
    return result == 0 ? TSN_BACKEND_OK : TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP;
}

/**
 * Writes back the exact policy read at setup, including flags, TX type, and RX filter.
 * The change flag is cleared even when the write fails, so the restore is never retried.
 */
static tsn_backend_error_t restore_interface_configuration(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
)
{
    struct hwtstamp_config restore;
    tsn_backend_error_t error;

    if (!timestamping->interface_configuration_changed) {
        return TSN_BACKEND_OK;
    }

    restore = timestamping->previous_interface_config;
    timestamping->interface_configuration_changed = false;

    error = interface_ioctl(ops, socket_fd, SIOCSHWTSTAMP, &restore);
    return error == TSN_BACKEND_OK ? TSN_BACKEND_OK : TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP;
}

tsn_backend_error_t tsn_hw_timestamp_setup(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
)
{
    tsn_backend_error_t error;

    if (ops == NULL || timestamping == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    if (!timestamping->enabled) {
        return TSN_BACKEND_OK;
    }

    if (timestamping->interface_configuration_changed || timestamping->socket_configured ||
        timestamping->phc_fd >= 0) {
        return TSN_BACKEND_ERROR_INVALID_STATE;
    }

    error = capture_interface_configuration(ops, timestamping, socket_fd);
    if (error == TSN_BACKEND_OK) {
        error = enable_interface(ops, timestamping, socket_fd);
    }
    if (error == TSN_BACKEND_OK) {
        error = enable_socket(ops, timestamping, socket_fd);
    }
    if (error == TSN_BACKEND_OK) {
        error = open_phc(ops, timestamping);
    }

    if (error != TSN_BACKEND_OK) {
        /* Secondary cleanup errors are discarded so the original setup error is reported. */
        (void)tsn_hw_timestamp_release(ops, timestamping, socket_fd);
    }

    return error;
}

tsn_backend_error_t tsn_hw_timestamp_release(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
)
{
    static const int disabled_flags = 0;
    tsn_backend_error_t first_error = TSN_BACKEND_OK;
    int result;

    if (ops == NULL || timestamping == NULL) {
        return TSN_BACKEND_ERROR_INVALID_ARGUMENT;
    }

    first_error = first_failure(first_error, close_phc(ops, timestamping));

    if (timestamping->socket_configured) {
        result = ops->setsockopt_fn(
            socket_fd,
            SOL_SOCKET,
            SO_TIMESTAMPING,
            &disabled_flags,
            (socklen_t)sizeof(disabled_flags)
        );
        timestamping->socket_configured = false;
        if (result != 0) {
            first_error = first_failure(first_error, TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP);
        }
    }

    first_error = first_failure(
        first_error,
        restore_interface_configuration(ops, timestamping, socket_fd)
    );
    timestamping->previous_interface_config_valid = false;

    return first_error;
}
