#ifndef TSN_HW_TIMESTAMP_H
#define TSN_HW_TIMESTAMP_H

#include <linux/net_tstamp.h>
#include <net/if.h>
#include <stdbool.h>
#include <sys/socket.h>

#include "tsn_backend.h"

/* SO_TIMESTAMPING flags requested on the UDP socket. TX only; RX and MSG_ERRQUEUE reads are out of scope. */
#define TSN_HW_TIMESTAMP_SOCKET_FLAGS                                                         \
    (SOF_TIMESTAMPING_TX_HARDWARE | SOF_TIMESTAMPING_RAW_HARDWARE | SOF_TIMESTAMPING_OPT_ID | \
     SOF_TIMESTAMPING_OPT_TSONLY)

/* System call seam. Production uses tsn_hw_timestamp_libc_ops; tests inject mocks. */
typedef struct {
    int (*ioctl_fn)(int fd, unsigned long request, void *argument);
    int (*setsockopt_fn)(int fd, int level, int name, const void *value, socklen_t length);
    int (*open_fn)(const char *path, int flags);
    int (*close_fn)(int fd);
} tsn_hw_timestamp_ops_t;

/* Real system calls. */
extern const tsn_hw_timestamp_ops_t tsn_hw_timestamp_libc_ops;

/* Hardware TX timestamping state. The interface and PHC come from tsn_platform.h. */
typedef struct {
    /** True when hardware TX timestamping was requested at creation. */
    bool enabled;

    /** PHC descriptor for the current run, or -1. */
    int phc_fd;

    /** Interface policy read by SIOCGHWTSTAMP before any change in the current run. */
    struct hwtstamp_config previous_interface_config;

    /** True when previous_interface_config holds a policy read in the current run. */
    bool previous_interface_config_valid;

    /** True after SIOCSHWTSTAMP succeeds, so the previous policy must be restored. */
    bool interface_configuration_changed;

    /** True after SO_TIMESTAMPING succeeds for the current run. */
    bool socket_configured;
} tsn_hw_timestamp_t;

/* Copies the enabled flag and clears the run state. Makes no system calls. */
tsn_backend_error_t tsn_hw_timestamp_init(
    tsn_hw_timestamp_t *timestamping,
    const tsn_backend_hw_tx_timestamp_config_t *config
);

/* No-op: the state owns no dynamic memory. Kept so the backend lifecycle is unchanged. */
void tsn_hw_timestamp_free(tsn_hw_timestamp_t *timestamping);

/*
 * Reads the interface policy with SIOCGHWTSTAMP, enables TX while keeping its RX filter,
 * enables socket timestamping, and opens the PHC. If the policy cannot be read, nothing
 * is changed. On any later failure, rolls back the completed steps and returns the
 * original error. Does nothing when timestamping is disabled.
 */
tsn_backend_error_t tsn_hw_timestamp_setup(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
);

/*
 * Closes the PHC, clears socket timestamping, and restores the interface policy read at
 * setup, in that order. The previous policy is restored, not forced off. Every step runs
 * even after a failure, and each flag and descriptor is cleared. Returns the first error.
 * Idempotent. Must run before the socket is closed.
 */
tsn_backend_error_t tsn_hw_timestamp_release(
    const tsn_hw_timestamp_ops_t *ops,
    tsn_hw_timestamp_t *timestamping,
    int socket_fd
);

#endif
