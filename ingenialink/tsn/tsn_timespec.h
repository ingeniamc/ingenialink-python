#ifndef INGENIALINK_TSN_TIMESPEC_H
#define INGENIALINK_TSN_TIMESPEC_H

#include <stdbool.h>
#include <stdint.h>
#include <time.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief Private time helpers shared by the native backend and its tests.
 *
 * Not part of the public API. Inputs must be normalized: tv_sec >= 0 and
 * 0 <= tv_nsec < 1000000000.
 */

/**
 * @brief Add a nanosecond duration to a normalized timespec.
 *
 * @param time_point Timespec updated in place. Left unchanged on failure.
 * @param nanoseconds Duration to add.
 * @return true on success, false when the input is NULL or not normalized, or
 *         when tv_sec would exceed the time_t maximum.
 */
bool tsn_timespec_add_ns(struct timespec *time_point, uint64_t nanoseconds);

/**
 * @brief Return later - earlier in nanoseconds.
 *
 * @param later Later timespec.
 * @param earlier Earlier timespec.
 * @return The difference, saturated to UINT64_MAX. Returns 0 when later
 *         precedes earlier or when an input is NULL or not normalized.
 */
uint64_t tsn_timespec_difference_ns(const struct timespec *later, const struct timespec *earlier);

/**
 * @brief Move a periodic deadline to the first grid tick strictly after now.
 *
 * Late ticks are counted in @p skipped_ticks and never replayed.
 *
 * @param deadline Deadline updated in place. Left unchanged on failure.
 * @param now Current time.
 * @param period_ns Non-zero cycle period in nanoseconds.
 * @param skipped_ticks Receives the number of ticks skipped by a late wake-up.
 *                      Written only on success.
 * @return true on success. False when an input pointer is NULL, a timespec is
 *         not normalized, the period is zero, the elapsed duration cannot be
 *         represented in uint64_t nanoseconds, or the resulting deadline
 *         cannot be represented. On failure, deadline and skipped_ticks are
 *         unchanged.
 */
bool tsn_timespec_advance_deadline(
    struct timespec *deadline,
    const struct timespec *now,
    uint64_t period_ns,
    uint64_t *skipped_ticks
);

/**
 * @brief Return the first grid deadline strictly after now.
 *
 * Deadlines follow deadline[n] = n * cycle_period_ns + tx_offset_ns in the
 * clock domain supplied by the caller. The function reads no clock.
 *
 * @param now Normalized current time point.
 * @param cycle_period_ns Non-zero cycle period in nanoseconds.
 * @param tx_offset_ns TX phase within the cycle. Must be less than cycle_period_ns.
 * @param deadline Receives the deadline. Unchanged on failure.
 * @return true on success. False when an input pointer is NULL, now is not
 *         normalized, the period is zero, the offset is not below the period,
 *         or the result cannot be represented.
 */
bool tsn_timespec_next_cycle_deadline(
    const struct timespec *now,
    uint64_t cycle_period_ns,
    uint64_t tx_offset_ns,
    struct timespec *deadline
);

#ifdef __cplusplus
}
#endif

#endif
