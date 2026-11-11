#ifndef TSN_CLOCK_SYNC_H
#define TSN_CLOCK_SYNC_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define TSN_CLOCK_SYNC_WARNING_SIZE 1024U

/* Informative result of the clock synchronization check. Never changes backend results. */
typedef struct {
    bool system_clock_synchronized;
    bool tai_offset_configured;
    bool clock_tai_readable;

    bool phc_readable;
    bool tai_phc_sampled;
    bool tai_matches_phc;
    int64_t tai_phc_offset_ns;
    uint64_t tai_phc_uncertainty_ns;

    bool pmc_executed;
    bool grandmaster_present;
    bool master_offset_available;
    bool phc_matches_grandmaster;
    int64_t phc_grandmaster_offset_ns;

    bool synchronization_verified;
} tsn_clock_sync_status_t;

/* Fields extracted from a pmc TIME_STATUS_NP response. */
typedef struct {
    bool grandmaster_present_seen;
    bool grandmaster_present;
    bool master_offset_seen;
    int64_t master_offset_ns;
} tsn_clock_sync_pmc_fields_t;

/* Runs the system, CLOCK_TAI/PHC, and ptp4l checks, then sets synchronization_verified. */
void tsn_clock_sync_check(tsn_clock_sync_status_t *status);

/* Writes one message listing the failed conditions. Returns the number of failures. */
size_t tsn_clock_sync_format_warning(
    const tsn_clock_sync_status_t *status,
    char *buffer,
    size_t buffer_size
);

/* Emits at most one stderr warning when synchronization_verified is false. */
void tsn_clock_sync_report_warning(const tsn_clock_sync_status_t *status);

/* Computes offset = PHC - midpoint(CLOCK_TAI) and uncertainty = after - before. */
bool tsn_clock_sync_midpoint_offset(
    int64_t tai_before_ns,
    int64_t phc_ns,
    int64_t tai_after_ns,
    int64_t *offset_ns,
    uint64_t *uncertainty_ns
);

/* Selects the lowest-uncertainty sample within the uncertainty limit, or the lowest overall. */
bool tsn_clock_sync_select_sample(
    const int64_t *offsets_ns,
    const uint64_t *uncertainties_ns,
    size_t count,
    int64_t *offset_ns,
    uint64_t *uncertainty_ns
);

/* Returns true when the magnitude of offset_ns is at most limit_ns. */
bool tsn_clock_sync_offset_within(int64_t offset_ns, uint64_t limit_ns);

/*
 * Measures PHC minus CLOCK_TAI on an already open PHC descriptor using the same sampling as
 * the startup check. Outputs are written only on success. Fails when a clock read fails, no
 * sample converts, or no sample is within the uncertainty limit. Does not open the device.
 */
bool tsn_clock_sync_measure_phc_minus_tai(int phc_fd, int64_t *offset_ns, uint64_t *uncertainty_ns);

/* Parses one pmc line. Returns false only for a malformed gmPresent or master_offset value. */
bool tsn_clock_sync_parse_pmc_line(const char *line, tsn_clock_sync_pmc_fields_t *fields);

#endif
