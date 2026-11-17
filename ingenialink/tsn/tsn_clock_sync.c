#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L

#include "tsn_clock_sync.h"
#include "tsn_platform.h"

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/timex.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define TSN_CLOCK_SYNC_SAMPLE_COUNT 5U
#define TSN_CLOCK_SYNC_TAI_PHC_LIMIT_NS 5000ULL
#define TSN_CLOCK_SYNC_MAX_UNCERTAINTY_NS 10000ULL
#define TSN_CLOCK_SYNC_GRANDMASTER_LIMIT_NS 1000ULL
#define TSN_CLOCK_SYNC_NANOSECONDS_PER_SECOND 1000000000LL
#define TSN_CLOCK_SYNC_LINE_SIZE 256U
#define TSN_CLOCK_SYNC_CLOCKFD 3U
/* pmc's default socket (/var/run/ptp4l) does not exist when ptp4l is started by tsncfg. */
#define TSN_CLOCK_SYNC_PMC_COMMAND "timeout 2 pmc -u -b 0 -d 0 -t 1 -s /run/tsncfg/ptp4l.sock \"GET TIME_STATUS_NP\" 2>&1"
#define TSN_CLOCK_SYNC_TIME_STATUS_HEADER "RESPONSE MANAGEMENT TIME_STATUS_NP"
/* Linux dynamic PHC clock id, as defined by the kernel for an open character device. */
#define TSN_CLOCK_SYNC_FD_TO_CLOCKID(fd) ((clockid_t)((~(unsigned int)(fd) << 3) | TSN_CLOCK_SYNC_CLOCKFD))

static uint64_t magnitude(int64_t value)
{
    return value < 0 ? (uint64_t)0 - (uint64_t)value : (uint64_t)value;
}

bool tsn_clock_sync_offset_within(int64_t offset_ns, uint64_t limit_ns)
{
    return magnitude(offset_ns) <= limit_ns;
}

bool tsn_clock_sync_midpoint_offset(
    int64_t tai_before_ns,
    int64_t phc_ns,
    int64_t tai_after_ns,
    int64_t *offset_ns,
    uint64_t *uncertainty_ns
)
{
    int64_t span;
    int64_t midpoint;

    if (offset_ns == NULL || uncertainty_ns == NULL) {
        return false;
    }

    if (tai_before_ns < 0 || phc_ns < 0 || tai_after_ns < tai_before_ns) {
        return false;
    }

    span = tai_after_ns - tai_before_ns;
    midpoint = tai_before_ns + span / 2;
    *offset_ns = phc_ns - midpoint;
    *uncertainty_ns = (uint64_t)span;
    return true;
}

bool tsn_clock_sync_select_sample(
    const int64_t *offsets_ns,
    const uint64_t *uncertainties_ns,
    size_t count,
    int64_t *offset_ns,
    uint64_t *uncertainty_ns
)
{
    size_t best;
    bool best_is_candidate;
    size_t index;

    if (offsets_ns == NULL || uncertainties_ns == NULL || offset_ns == NULL || uncertainty_ns == NULL) {
        return false;
    }

    if (count == 0U) {
        return false;
    }

    best = 0U;
    best_is_candidate = uncertainties_ns[0] <= TSN_CLOCK_SYNC_MAX_UNCERTAINTY_NS;
    for (index = 1U; index < count; index++) {
        bool candidate = uncertainties_ns[index] <= TSN_CLOCK_SYNC_MAX_UNCERTAINTY_NS;

        if (candidate && !best_is_candidate) {
            best = index;
            best_is_candidate = true;
        } else if (candidate == best_is_candidate && uncertainties_ns[index] < uncertainties_ns[best]) {
            best = index;
        }
    }

    *offset_ns = offsets_ns[best];
    *uncertainty_ns = uncertainties_ns[best];
    return best_is_candidate;
}

static bool timespec_to_ns(const struct timespec *value, int64_t *ns)
{
    int64_t seconds = (int64_t)value->tv_sec;
    int64_t nanoseconds = (int64_t)value->tv_nsec;

    if (seconds < 0 || nanoseconds < 0 || nanoseconds >= TSN_CLOCK_SYNC_NANOSECONDS_PER_SECOND) {
        return false;
    }

    if (seconds > (INT64_MAX - nanoseconds) / TSN_CLOCK_SYNC_NANOSECONDS_PER_SECOND) {
        return false;
    }

    *ns = seconds * TSN_CLOCK_SYNC_NANOSECONDS_PER_SECOND + nanoseconds;
    return true;
}

static void append_format(char *buffer, size_t buffer_size, size_t *used, const char *format, ...)
{
    va_list arguments;
    int written;
    size_t remaining;

    if (*used >= buffer_size) {
        return;
    }

    remaining = buffer_size - *used;
    va_start(arguments, format);
    written = vsnprintf(buffer + *used, remaining, format, arguments);
    va_end(arguments);

    if (written < 0) {
        return;
    }

    if ((size_t)written >= remaining) {
        *used = buffer_size - 1U;
    } else {
        *used += (size_t)written;
    }
}

size_t tsn_clock_sync_format_warning(
    const tsn_clock_sync_status_t *status,
    char *buffer,
    size_t buffer_size
)
{
    size_t used = 0U;
    size_t failures = 0U;

    if (status == NULL || buffer == NULL || buffer_size == 0U) {
        return 0U;
    }

    buffer[0] = '\0';
    if (status->synchronization_verified) {
        return 0U;
    }

    append_format(
        buffer,
        buffer_size,
        &used,
        "Warning: native TSN clock synchronization could not be verified:\n"
    );

    if (!status->system_clock_synchronized) {
        failures += 1U;
        append_format(buffer, buffer_size, &used, "- system clock is marked unsynchronized\n");
    }

    if (!status->tai_offset_configured) {
        failures += 1U;
        append_format(buffer, buffer_size, &used, "- kernel TAI offset is not configured\n");
    }

    if (!status->clock_tai_readable) {
        failures += 1U;
        append_format(buffer, buffer_size, &used, "- CLOCK_TAI cannot be read\n");
    }

    if (!status->phc_readable) {
        failures += 1U;
        append_format(buffer, buffer_size, &used, "- " TSN_PLATFORM_PHC_DEVICE " cannot be read\n");
    }

    if (status->phc_readable && status->clock_tai_readable && !status->tai_matches_phc) {
        failures += 1U;
        if (!status->tai_phc_sampled) {
            append_format(
                buffer,
                buffer_size,
                &used,
                "- CLOCK_TAI and " TSN_PLATFORM_PHC_DEVICE " could not be sampled\n"
            );
        } else if (status->tai_phc_uncertainty_ns > TSN_CLOCK_SYNC_MAX_UNCERTAINTY_NS) {
            append_format(
                buffer,
                buffer_size,
                &used,
                "- CLOCK_TAI and " TSN_PLATFORM_PHC_DEVICE
                " sampling uncertainty is %llu ns (limit: %llu ns)\n",
                (unsigned long long)status->tai_phc_uncertainty_ns,
                (unsigned long long)TSN_CLOCK_SYNC_MAX_UNCERTAINTY_NS
            );
        } else {
            append_format(
                buffer,
                buffer_size,
                &used,
                "- CLOCK_TAI differs from " TSN_PLATFORM_PHC_DEVICE " by %lld ns (limit: %llu ns)\n",
                (long long)status->tai_phc_offset_ns,
                (unsigned long long)TSN_CLOCK_SYNC_TAI_PHC_LIMIT_NS
            );
        }
    }

    if (!status->pmc_executed) {
        failures += 1U;
        append_format(
            buffer,
            buffer_size,
            &used,
            "- ptp4l time status is unavailable (pmc failed, timed out, or returned incomplete data)\n"
        );
    } else if (!status->grandmaster_present) {
        failures += 1U;
        append_format(buffer, buffer_size, &used, "- ptp4l has no grandmaster\n");
    } else if (!status->phc_matches_grandmaster) {
        failures += 1U;
        append_format(
            buffer,
            buffer_size,
            &used,
            "- PHC differs from the grandmaster by %lld ns (limit: %llu ns)\n",
            (long long)status->phc_grandmaster_offset_ns,
            (unsigned long long)TSN_CLOCK_SYNC_GRANDMASTER_LIMIT_NS
        );
    }

    if (failures == 0U) {
        buffer[0] = '\0';
        return 0U;
    }

    append_format(
        buffer,
        buffer_size,
        &used,
        "The backend will start, but cycle timing relative to the network cannot be guaranteed.\n"
    );
    return failures;
}

void tsn_clock_sync_report_warning(const tsn_clock_sync_status_t *status)
{
    char message[TSN_CLOCK_SYNC_WARNING_SIZE];

    if (tsn_clock_sync_format_warning(status, message, sizeof(message)) > 0U) {
        (void)fputs(message, stderr);
    }
}

static const char *skip_blanks(const char *text)
{
    while (*text == ' ' || *text == '\t') {
        text++;
    }

    return text;
}

static bool is_line_end(const char *text)
{
    return *text == '\0' || *text == '\n' || *text == '\r';
}

static bool token_equals(const char *token, size_t length, const char *word)
{
    return length == strlen(word) && strncmp(token, word, length) == 0;
}

static const char *match_name(const char *text, const char *name)
{
    size_t length = strlen(name);

    if (strncmp(text, name, length) != 0) {
        return NULL;
    }

    if (text[length] != '\0' && !isspace((unsigned char)text[length])) {
        return NULL;
    }

    return text + length;
}

static bool parse_grandmaster(const char *text, tsn_clock_sync_pmc_fields_t *fields)
{
    const char *value = skip_blanks(text);
    const char *token_end = value;
    size_t length;
    bool present;

    while (*token_end != '\0' && !isspace((unsigned char)*token_end)) {
        token_end++;
    }

    length = (size_t)(token_end - value);
    if (token_equals(value, length, "true") || token_equals(value, length, "1")) {
        present = true;
    } else if (token_equals(value, length, "false") || token_equals(value, length, "0")) {
        present = false;
    } else {
        return false;
    }

    if (!is_line_end(skip_blanks(token_end))) {
        return false;
    }

    fields->grandmaster_present_seen = true;
    fields->grandmaster_present = present;
    return true;
}

static bool parse_master_offset(const char *text, tsn_clock_sync_pmc_fields_t *fields)
{
    const char *value = skip_blanks(text);
    char *end = NULL;
    long long parsed;

    errno = 0;
    parsed = strtoll(value, &end, 10);
    if (end == value || errno == ERANGE) {
        return false;
    }

    if (!is_line_end(skip_blanks(end))) {
        return false;
    }

    fields->master_offset_seen = true;
    fields->master_offset_ns = (int64_t)parsed;
    return true;
}

bool tsn_clock_sync_parse_pmc_line(const char *line, tsn_clock_sync_pmc_fields_t *fields)
{
    const char *cursor;
    const char *after_name;

    if (line == NULL || fields == NULL) {
        return false;
    }

    cursor = skip_blanks(line);
    after_name = match_name(cursor, "gmPresent");
    if (after_name != NULL) {
        return parse_grandmaster(after_name, fields);
    }

    after_name = match_name(cursor, "master_offset");
    if (after_name != NULL) {
        return parse_master_offset(after_name, fields);
    }

    return true;
}

static void check_system_clock(tsn_clock_sync_status_t *status)
{
    struct timex state;
    struct timespec tai_now;
    int clock_state;

    memset(&state, 0, sizeof(state));
    clock_state = adjtimex(&state);
    status->system_clock_synchronized =
        clock_state != -1 && clock_state != TIME_ERROR && (state.status & STA_UNSYNC) == 0;
    status->tai_offset_configured = state.tai > 0;
    status->clock_tai_readable = clock_gettime(CLOCK_TAI, &tai_now) == 0;
}

/*
 * Takes up to TSN_CLOCK_SYNC_SAMPLE_COUNT PHC-minus-TAI samples from an open PHC descriptor.
 * A clock read failure ends sampling and clears the matching readable flag. Samples whose
 * timespecs cannot be converted are skipped. Returns the number of usable samples.
 */
static size_t collect_phc_minus_tai_samples(
    int phc_fd,
    int64_t *offsets_ns,
    uint64_t *uncertainties_ns,
    bool *tai_readable,
    bool *phc_readable
)
{
    clockid_t phc_clock = TSN_CLOCK_SYNC_FD_TO_CLOCKID(phc_fd);
    size_t valid = 0U;
    size_t attempt;

    for (attempt = 0U; attempt < TSN_CLOCK_SYNC_SAMPLE_COUNT; attempt++) {
        struct timespec before;
        struct timespec phc_time;
        struct timespec after;
        int64_t before_ns;
        int64_t phc_ns;
        int64_t after_ns;
        int64_t sample_offset;
        uint64_t sample_uncertainty;

        if (clock_gettime(CLOCK_TAI, &before) != 0) {
            *tai_readable = false;
            break;
        }

        if (clock_gettime(phc_clock, &phc_time) != 0) {
            *phc_readable = false;
            break;
        }

        if (clock_gettime(CLOCK_TAI, &after) != 0) {
            *tai_readable = false;
            break;
        }

        if (!timespec_to_ns(&before, &before_ns) || !timespec_to_ns(&phc_time, &phc_ns) ||
            !timespec_to_ns(&after, &after_ns)) {
            continue;
        }

        if (!tsn_clock_sync_midpoint_offset(before_ns, phc_ns, after_ns, &sample_offset, &sample_uncertainty)) {
            continue;
        }

        offsets_ns[valid] = sample_offset;
        uncertainties_ns[valid] = sample_uncertainty;
        valid += 1U;
    }

    return valid;
}

bool tsn_clock_sync_measure_phc_minus_tai(int phc_fd, int64_t *offset_ns, uint64_t *uncertainty_ns)
{
    int64_t offsets[TSN_CLOCK_SYNC_SAMPLE_COUNT];
    uint64_t uncertainties[TSN_CLOCK_SYNC_SAMPLE_COUNT];
    int64_t offset = 0;
    uint64_t uncertainty = 0U;
    bool tai_readable = true;
    bool phc_readable = true;
    size_t valid;

    if (phc_fd < 0 || offset_ns == NULL || uncertainty_ns == NULL) {
        return false;
    }

    valid = collect_phc_minus_tai_samples(phc_fd, offsets, uncertainties, &tai_readable, &phc_readable);
    if (!tai_readable || !phc_readable || valid == 0U) {
        return false;
    }

    if (!tsn_clock_sync_select_sample(offsets, uncertainties, valid, &offset, &uncertainty)) {
        return false;
    }

    *offset_ns = offset;
    *uncertainty_ns = uncertainty;
    return true;
}

static void check_tai_phc(tsn_clock_sync_status_t *status)
{
    int64_t offsets[TSN_CLOCK_SYNC_SAMPLE_COUNT];
    uint64_t uncertainties[TSN_CLOCK_SYNC_SAMPLE_COUNT];
    size_t valid;
    int phc_fd;
    int64_t offset = 0;
    uint64_t uncertainty = 0U;
    bool found;

    phc_fd = open(TSN_PLATFORM_PHC_DEVICE, O_RDONLY | O_CLOEXEC);
    if (phc_fd < 0) {
        return;
    }

    status->phc_readable = true;
    valid = collect_phc_minus_tai_samples(
        phc_fd,
        offsets,
        uncertainties,
        &status->clock_tai_readable,
        &status->phc_readable
    );

    (void)close(phc_fd);

    if (!status->phc_readable || !status->clock_tai_readable || valid == 0U) {
        return;
    }

    status->tai_phc_sampled = true;
    found = tsn_clock_sync_select_sample(offsets, uncertainties, valid, &offset, &uncertainty);
    status->tai_phc_offset_ns = offset;
    status->tai_phc_uncertainty_ns = uncertainty;
    status->tai_matches_phc = found && tsn_clock_sync_offset_within(offset, TSN_CLOCK_SYNC_TAI_PHC_LIMIT_NS);
}

static void check_grandmaster(tsn_clock_sync_status_t *status)
{
    FILE *pmc_pipe;
    char line[TSN_CLOCK_SYNC_LINE_SIZE];
    tsn_clock_sync_pmc_fields_t fields;
    bool malformed = false;
    bool time_status_seen = false;
    int wait_status;

    memset(&fields, 0, sizeof(fields));
    pmc_pipe = popen(TSN_CLOCK_SYNC_PMC_COMMAND, "r");
    if (pmc_pipe == NULL) {
        return;
    }

    while (fgets(line, (int)sizeof(line), pmc_pipe) != NULL) {
        if (strstr(line, TSN_CLOCK_SYNC_TIME_STATUS_HEADER) != NULL) {
            time_status_seen = true;
        }

        if (!tsn_clock_sync_parse_pmc_line(line, &fields)) {
            malformed = true;
        }
    }

    wait_status = pclose(pmc_pipe);

    status->pmc_executed = wait_status != -1 && WIFEXITED(wait_status) && WEXITSTATUS(wait_status) == 0 &&
                           time_status_seen && !malformed && fields.grandmaster_present_seen &&
                           fields.master_offset_seen;
    status->grandmaster_present = fields.grandmaster_present_seen && fields.grandmaster_present;
    status->master_offset_available = fields.master_offset_seen;
    status->phc_grandmaster_offset_ns = fields.master_offset_ns;
    status->phc_matches_grandmaster = status->grandmaster_present && fields.master_offset_seen &&
                                      tsn_clock_sync_offset_within(fields.master_offset_ns, TSN_CLOCK_SYNC_GRANDMASTER_LIMIT_NS);
}

void tsn_clock_sync_check(tsn_clock_sync_status_t *status)
{
    if (status == NULL) {
        return;
    }

    memset(status, 0, sizeof(*status));
    check_system_clock(status);
    check_tai_phc(status);
    check_grandmaster(status);

    status->synchronization_verified = status->system_clock_synchronized && status->tai_offset_configured &&
                                       status->clock_tai_readable && status->phc_readable &&
                                       status->tai_matches_phc && status->pmc_executed &&
                                       status->grandmaster_present && status->master_offset_available &&
                                       status->phc_matches_grandmaster;
}
