#define _POSIX_C_SOURCE 200809L

#include "tsn_timespec.h"

#include <limits.h>
#include <time.h>

#define NANOSECONDS_PER_SECOND 1000000000ULL

/** Returns the largest value representable by time_t, assuming a width of at most 64 bits. */
static uint64_t time_t_max_value(void)
{
    unsigned int bits = (unsigned int)(sizeof(time_t) * CHAR_BIT);
    bool is_signed = (time_t)-1 < (time_t)0;

    if (is_signed) {
        return (1ULL << (bits - 1U)) - 1ULL;
    }
    if (bits >= 64U) {
        return UINT64_MAX;
    }
    return (1ULL << bits) - 1ULL;
}

/** Returns -1, 0, or 1 when left is before, equal to, or after right. */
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

/** Returns true for a non-NULL timespec that satisfies the input contract. */
static bool timespec_is_normalized(const struct timespec *time_point)
{
    return time_point != NULL && time_point->tv_sec >= 0 &&
           time_point->tv_nsec >= 0 && time_point->tv_nsec < (long)NANOSECONDS_PER_SECOND;
}

bool tsn_timespec_add_ns(struct timespec *time_point, uint64_t nanoseconds)
{
    uint64_t whole_seconds;
    uint64_t total_nanoseconds;
    uint64_t current_seconds;
    uint64_t seconds_room;

    if (!timespec_is_normalized(time_point)) {
        return false;
    }

    whole_seconds = nanoseconds / NANOSECONDS_PER_SECOND;
    total_nanoseconds = (uint64_t)time_point->tv_nsec + nanoseconds % NANOSECONDS_PER_SECOND;
    current_seconds = (uint64_t)time_point->tv_sec;
    seconds_room = time_t_max_value() - current_seconds;

    if (total_nanoseconds >= NANOSECONDS_PER_SECOND) {
        total_nanoseconds -= NANOSECONDS_PER_SECOND;
        whole_seconds += 1U;
    }

    if (whole_seconds > seconds_room) {
        return false;
    }

    time_point->tv_sec = (time_t)(current_seconds + whole_seconds);
    time_point->tv_nsec = (long)total_nanoseconds;
    return true;
}

uint64_t tsn_timespec_difference_ns(const struct timespec *later, const struct timespec *earlier)
{
    uint64_t seconds;
    uint64_t fraction;
    uint64_t later_nanoseconds;
    uint64_t earlier_nanoseconds;

    if (!timespec_is_normalized(later) || !timespec_is_normalized(earlier)) {
        return 0U;
    }

    later_nanoseconds = (uint64_t)later->tv_nsec;
    earlier_nanoseconds = (uint64_t)earlier->tv_nsec;

    if (timespec_compare(later, earlier) < 0) {
        return 0U;
    }

    /* Both seconds are non-negative and later >= earlier, so the modular subtraction is exact. */
    seconds = (uint64_t)later->tv_sec - (uint64_t)earlier->tv_sec;

    if (later_nanoseconds >= earlier_nanoseconds) {
        fraction = later_nanoseconds - earlier_nanoseconds;
    } else {
        /* Borrowing is safe: when the nanoseconds order is reversed, the seconds difference is at least 1. */
        seconds -= 1U;
        fraction = later_nanoseconds + NANOSECONDS_PER_SECOND - earlier_nanoseconds;
    }

    if (seconds > (UINT64_MAX - fraction) / NANOSECONDS_PER_SECOND) {
        return UINT64_MAX;
    }

    return seconds * NANOSECONDS_PER_SECOND + fraction;
}

bool tsn_timespec_advance_deadline(
    struct timespec *deadline,
    const struct timespec *now,
    uint64_t period_ns,
    uint64_t *skipped_ticks
)
{
    struct timespec next;
    uint64_t lateness_ns;
    uint64_t skipped = 0U;
    int comparison;

    if (skipped_ticks == NULL || period_ns == 0U || !timespec_is_normalized(deadline) ||
        !timespec_is_normalized(now)) {
        return false;
    }

    comparison = timespec_compare(now, deadline);
    if (comparison < 0) {
        /* Early wake-up: the current deadline is still the next grid tick. */
        next = *deadline;
    } else if (comparison == 0) {
        next = *deadline;
        if (!tsn_timespec_add_ns(&next, period_ns)) {
            return false;
        }
    } else {
        lateness_ns = tsn_timespec_difference_ns(now, deadline);
        /* UINT64_MAX also covers an exact difference; both are treated as unrepresentable. */
        if (lateness_ns == UINT64_MAX) {
            return false;
        }
        skipped = lateness_ns / period_ns;
        /* Advancing from now by the remainder stays on the grid and avoids multiplication overflow. */
        next = *now;
        if (!tsn_timespec_add_ns(&next, period_ns - lateness_ns % period_ns)) {
            return false;
        }
    }

    *deadline = next;
    *skipped_ticks = skipped;
    return true;
}

/** Adds two uint64_t values; result is unchanged on overflow. */
static bool checked_add_u64(uint64_t left, uint64_t right, uint64_t *result)
{
    if (left > UINT64_MAX - right) {
        return false;
    }
    *result = left + right;
    return true;
}

/** Multiplies two uint64_t values; result is unchanged on overflow. */
static bool checked_mul_u64(uint64_t left, uint64_t right, uint64_t *result)
{
    if (left != 0U && right > UINT64_MAX / left) {
        return false;
    }
    *result = left * right;
    return true;
}

bool tsn_timespec_next_cycle_deadline(
    const struct timespec *now,
    uint64_t cycle_period_ns,
    uint64_t tx_offset_ns,
    struct timespec *deadline
)
{
    struct timespec result;
    uint64_t now_ns;
    uint64_t cycle_index;
    uint64_t cycle_start;
    uint64_t candidate;
    uint64_t seconds;

    if (deadline == NULL || !timespec_is_normalized(now) || cycle_period_ns == 0U ||
        tx_offset_ns >= cycle_period_ns) {
        return false;
    }

    if (!checked_mul_u64((uint64_t)now->tv_sec, NANOSECONDS_PER_SECOND, &now_ns) ||
        !checked_add_u64(now_ns, (uint64_t)now->tv_nsec, &now_ns)) {
        return false;
    }

    cycle_index = now_ns / cycle_period_ns;
    if (!checked_mul_u64(cycle_index, cycle_period_ns, &cycle_start) ||
        !checked_add_u64(cycle_start, tx_offset_ns, &candidate)) {
        return false;
    }

    /* Equality is not strictly future, so the candidate moves to the next cycle. */
    if (candidate <= now_ns) {
        if (!checked_add_u64(candidate, cycle_period_ns, &candidate)) {
            return false;
        }
    }

    seconds = candidate / NANOSECONDS_PER_SECOND;
    if (seconds > time_t_max_value()) {
        return false;
    }

    result.tv_sec = (time_t)seconds;
    result.tv_nsec = (long)(candidate % NANOSECONDS_PER_SECOND);
    *deadline = result;
    return true;
}

uint64_t tsn_timespec_send_limit_ns(uint64_t period_ns, uint64_t offset_ns, uint64_t guard_ns)
{
    if (guard_ns >= period_ns || offset_ns >= period_ns - guard_ns) {
        return 0U;
    }

    return period_ns - offset_ns - guard_ns;
}

bool tsn_timespec_send_is_late(const struct timespec *deadline, const struct timespec *now, uint64_t limit_ns)
{
    /* A NULL or non-normalized input yields 0 from the difference, so it is never reported as late. */
    return tsn_timespec_difference_ns(now, deadline) > limit_ns;
}
