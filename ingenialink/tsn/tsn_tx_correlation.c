#define _POSIX_C_SOURCE 200809L

#include "tsn_tx_correlation.h"

#include <stdbool.h>
#include <string.h>

#define NANOSECONDS_PER_SECOND 1000000000L

/* EMPTY is zero, so clearing the struct empties every slot. */
void tsn_tx_correlation_init(tsn_tx_correlation_t *correlation)
{
    tsn_tx_correlation_reset(correlation);
}

void tsn_tx_correlation_reset(tsn_tx_correlation_t *correlation)
{
    if (correlation == NULL) {
        return;
    }

    memset(correlation, 0, sizeof(*correlation));
}

static uint32_t slot_index(uint32_t timestamp_id)
{
    return timestamp_id & (TSN_TX_CORRELATION_CAPACITY - 1U);
}

static bool deadline_is_normalized(const struct timespec *deadline)
{
    return deadline->tv_sec >= 0 && deadline->tv_nsec >= 0 &&
           deadline->tv_nsec < NANOSECONDS_PER_SECOND;
}

tsn_tx_correlation_result_t tsn_tx_correlation_record(
    tsn_tx_correlation_t *correlation,
    uint64_t cycle_sequence,
    const struct timespec *scheduled_deadline,
    uint32_t *timestamp_id
)
{
    tsn_tx_correlation_entry_t *slot;
    uint32_t id;

    if (correlation == NULL || scheduled_deadline == NULL || timestamp_id == NULL) {
        return TSN_TX_CORRELATION_INVALID_ARGUMENT;
    }
    if (!deadline_is_normalized(scheduled_deadline)) {
        return TSN_TX_CORRELATION_INVALID_ARGUMENT;
    }

    id = correlation->next_timestamp_id;
    slot = &correlation->entries[slot_index(id)];
    if (slot->state == TSN_TX_CORRELATION_ENTRY_PENDING) {
        correlation->next_timestamp_id = id + 1U;
        *timestamp_id = id;
        return TSN_TX_CORRELATION_FULL;
    }

    slot->timestamp_id = id;
    slot->cycle_sequence = cycle_sequence;
    slot->scheduled_deadline = *scheduled_deadline;
    slot->state = TSN_TX_CORRELATION_ENTRY_PENDING;
    correlation->pending_count += 1U;
    correlation->next_timestamp_id = id + 1U;

    *timestamp_id = id;
    return TSN_TX_CORRELATION_OK;
}

tsn_tx_correlation_result_t tsn_tx_correlation_resolve(
    tsn_tx_correlation_t *correlation,
    uint32_t timestamp_id,
    uint64_t *cycle_sequence,
    struct timespec *scheduled_deadline
)
{
    tsn_tx_correlation_entry_t *slot;

    if (correlation == NULL || cycle_sequence == NULL || scheduled_deadline == NULL) {
        return TSN_TX_CORRELATION_INVALID_ARGUMENT;
    }

    slot = &correlation->entries[slot_index(timestamp_id)];
    if (slot->state == TSN_TX_CORRELATION_ENTRY_EMPTY || slot->timestamp_id != timestamp_id) {
        return TSN_TX_CORRELATION_UNKNOWN_ID;
    }
    if (slot->state == TSN_TX_CORRELATION_ENTRY_RESOLVED) {
        return TSN_TX_CORRELATION_DUPLICATE_ID;
    }

    *cycle_sequence = slot->cycle_sequence;
    *scheduled_deadline = slot->scheduled_deadline;
    slot->state = TSN_TX_CORRELATION_ENTRY_RESOLVED;
    correlation->pending_count -= 1U;
    return TSN_TX_CORRELATION_OK;
}

uint64_t tsn_tx_correlation_pending_count(const tsn_tx_correlation_t *correlation)
{
    if (correlation == NULL) {
        return 0U;
    }

    return correlation->pending_count;
}
