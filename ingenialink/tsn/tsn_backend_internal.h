#ifndef INGENIALINK_TSN_BACKEND_INTERNAL_H
#define INGENIALINK_TSN_BACKEND_INTERNAL_H

/* Private backend operations. Not part of the public API. */

#include "tsn_backend.h"

/*
 * Copies the latest complete command under the backend mutex. Valid only while RUNNING.
 * command_capacity must be at least the command size given at creation.
 * Must not be called from the worker, which already holds the mutex.
 */
tsn_backend_error_t tsn_backend_copy_command(
    tsn_backend_t *backend,
    uint8_t *command,
    size_t command_capacity,
    size_t *command_size
);

/*
 * Publishes a complete feedback payload, replacing any unread feedback. Valid only while RUNNING.
 * feedback_size must equal the feedback size given at creation.
 */
tsn_backend_error_t tsn_backend_publish_feedback(
    tsn_backend_t *backend,
    const uint8_t *feedback,
    size_t feedback_size
);

#endif
