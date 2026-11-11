#ifndef TSN_TX_CORRELATION_H
#define TSN_TX_CORRELATION_H

#include <stdint.h>
#include <time.h>

/*
 * Private bounded table of pending TX transmissions, keyed by timestamp ID.
 * Capacity is fixed. The caller must serialize record, resolve, and reset.
 * INVALID_ARGUMENT, UNKNOWN_ID, and DUPLICATE_ID preserve state and outputs.
 * FULL consumes and returns the next timestamp ID without creating a pending
 * entry, because the corresponding send was already accepted by the kernel.
 * Deadlines must be normalized. IDs wrap from UINT32_MAX to 0. Duplicate
 * detection holds only until a slot is reused. No physical timestamp is stored.
 */

/* Must be a power of two so that index = timestamp_id & (capacity - 1). */
#define TSN_TX_CORRELATION_CAPACITY 256U

_Static_assert(
    (TSN_TX_CORRELATION_CAPACITY & (TSN_TX_CORRELATION_CAPACITY - 1U)) == 0U,
    "TX correlation capacity must be a power of two"
);

typedef enum {
    TSN_TX_CORRELATION_ENTRY_EMPTY = 0,
    TSN_TX_CORRELATION_ENTRY_PENDING,
    TSN_TX_CORRELATION_ENTRY_RESOLVED,
} tsn_tx_correlation_entry_state_t;

typedef struct {
    uint32_t timestamp_id;
    uint64_t cycle_sequence;
    struct timespec scheduled_deadline;
    tsn_tx_correlation_entry_state_t state;
} tsn_tx_correlation_entry_t;

typedef struct {
    tsn_tx_correlation_entry_t entries[TSN_TX_CORRELATION_CAPACITY];
    uint32_t next_timestamp_id;
    uint64_t pending_count;
} tsn_tx_correlation_t;

typedef enum {
    TSN_TX_CORRELATION_OK = 0,
    TSN_TX_CORRELATION_INVALID_ARGUMENT,
    TSN_TX_CORRELATION_FULL,
    TSN_TX_CORRELATION_UNKNOWN_ID,
    TSN_TX_CORRELATION_DUPLICATE_ID,
} tsn_tx_correlation_result_t;

/* Tolerates NULL. Equivalent to reset(). */
void tsn_tx_correlation_init(tsn_tx_correlation_t *correlation);

/* Drops all pending and resolved entries and restarts IDs at zero. Tolerates NULL. */
void tsn_tx_correlation_reset(tsn_tx_correlation_t *correlation);

/*
 * Registers a transmission and returns its ID. Returns FULL when the slot for the next
 * ID still holds a pending entry. FULL still consumes and returns that ID, but does not
 * overwrite the slot or increment pending_count.
 */
tsn_tx_correlation_result_t tsn_tx_correlation_record(
    tsn_tx_correlation_t *correlation,
    uint64_t cycle_sequence,
    const struct timespec *scheduled_deadline,
    uint32_t *timestamp_id
);

/*
 * Consumes the pending entry for timestamp_id. Returns DUPLICATE_ID when the ID was
 * already resolved and its slot is not reused yet, and UNKNOWN_ID otherwise.
 */
tsn_tx_correlation_result_t tsn_tx_correlation_resolve(
    tsn_tx_correlation_t *correlation,
    uint32_t timestamp_id,
    uint64_t *cycle_sequence,
    struct timespec *scheduled_deadline
);

/* Returns the number of pending entries. Returns 0 for NULL. */
uint64_t tsn_tx_correlation_pending_count(const tsn_tx_correlation_t *correlation);

#endif
