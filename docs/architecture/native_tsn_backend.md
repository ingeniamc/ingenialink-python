# Native TSN backend

## Contents

- [Overview](#overview)
- [Backend lifecycle](#backend-lifecycle)
  - [Lifecycle](#lifecycle)
  - [Lifecycle states](#lifecycle-states)
  - [Cleanup and failure handling](#cleanup-and-failure-handling)
  - [Python execution context](#python-execution-context)
- [Worker execution](#worker-execution)
  - [Thread interaction](#thread-interaction)
  - [Cyclic timing](#cyclic-timing)
- [IPv6 UDP transport](#ipv6-udp-transport)
  - [UDP transport](#udp-transport)
  - [UDP configuration](#udp-configuration)
  - [Startup](#startup)
  - [Clock synchronization check](#clock-synchronization-check)
  - [Cycle](#cycle)
  - [Feedback validation](#feedback-validation)
  - [Hardware TX timestamp collection](#hardware-tx-timestamp-collection)
  - [Feedback publication and reads](#feedback-publication-and-reads)
  - [Stop, join, and cleanup](#stop-join-and-cleanup)
- [Diagnostics and errors](#diagnostics-and-errors)
  - [Diagnostics semantics](#diagnostics-semantics)
  - [UDP error reference](#udp-error-reference)
- [Command and feedback payloads](#command-and-feedback-payloads)

## Overview

The native TSN backend manages a cyclic worker, stores fixed-size command and feedback payloads, and exchanges them with a remote drive over IPv6 UDP.

IngeniaLink accesses the backend through the Cython `_Backend` wrapper.

```text
IngeniaLink
    |
    v
Cython _Backend
    |
    v
Native TSN backend
```

## Backend lifecycle

### Lifecycle

The supported operation sequence is:

```text
create -> start -> stop -> destroy
```

- `create()` allocates the command and feedback buffers and initializes the mutex. No worker exists yet.
- `start()` stores the initial command and creates the worker while holding the mutex, so the worker is recorded with its creation. Calling `start()` while the backend is already running returns an error and leaves the running instance unchanged.
- `stop()` requests termination and joins the worker. The worker observes the request at the end of the current sleep slice, within at most 10 ms. On success the backend returns to `STOPPED`.
- `destroy()` completes any pending stop, destroys the synchronization objects, and frees the memory. It succeeds only when the handle is fully released. On failure, ownership remains with the caller and the retained handle may only be passed to `destroy()` again.
- Python callers use `running(initial_command)`. See the Python execution context section below.

### Lifecycle states

The backend uses four lifecycle states:

- `STOPPED`: No worker is active. `start()` is accepted.
- `STARTING`: Internal startup transition while `start()` creates the worker. The mutex is held during this transition, so other callers do not observe it.
- `RUNNING`: The worker has been created and command updates are accepted.
- `STOPPING`: A stop was requested or the worker failed. New starts and command updates are rejected. If the worker is still recorded, `stop()` or `destroy()` completes the join.

| Current state | Operation or event | Next state |
|---|---|---|
| `STOPPED` | `start()` accepted | `STARTING` |
| `STARTING` | Worker creation succeeds | `RUNNING` |
| `STARTING` | Worker creation fails | `STOPPED` |
| `RUNNING` | `stop()` requested | `STOPPING` |
| `RUNNING` | Worker failure | `STOPPING` |
| `STOPPING` | Worker termination and join bookkeeping complete | `STOPPED` |
| `STOPPING` | `pthread_join()` fails | `STOPPING` (retryable) |
| `STOPPING` | `pthread_join()` succeeds, post-join bookkeeping fails | `STOPPING` (thread ownership cleared; `destroy()` releases without joining) |

### Cleanup and failure handling

- Asynchronous worker failures move the backend to `STOPPING` when the worker can safely update shared state. The joining caller also collects the worker result and preserves an error that could not be recorded directly. An example is a deadline calculation that cannot be represented. Worker failures are reported through `last_error`. Call `stop()` or `destroy()` to join the worker.
- If `pthread_join()` fails, the backend stays in `STOPPING` with the worker still recorded. The call can be retried.
- A successful `pthread_join()` permanently transfers ownership back to the caller. Even if post-join bookkeeping reports a synchronization error, a later `destroy()` must not join the same thread again and must remain able to release the backend.
- A failed post-join stop does not block release. Once the worker is joined, `destroy()` continues and releases the backend, then returns success only if release completes.
- `destroy()` releases the synchronization objects only after the worker is joined. Live flags record which synchronization objects were already destroyed, so a retry skips them. A partial destruction failure keeps ownership with the caller, and the retained handle may only be passed to `destroy()` again.
- If the mutex cannot be locked before the join, `destroy()` returns the error. Ownership remains with the caller because the worker may still be running, and the retained handle may only be passed to `destroy()` again.
- Worker runtime errors are not raised when the context exits. Read them from `diagnostics` inside or after `running()`.
- If creation fails and the partly created handle cannot be released, ownership remains with the caller, the retained handle may only be passed to `destroy()`, and later `running()` calls on that backend are rejected.
- Python deallocation performs no native call. It never acquires the mutex or joins the worker.

### Python execution context

The private Cython `_Backend` stores backend configuration but does not allocate native resources when constructed. `running(initial_command)` returns a context that creates the native backend and starts the worker on entry.

Leaving the context calls `tsn_backend_stop()`, takes a final diagnostics snapshot, and then calls `tsn_backend_destroy()`, which releases native resources. This cleanup is explicit and may block. Python deallocation performs no native call.

- `running(initial_command)` is the only lifecycle entry point. `_Backend` exposes no start, stop, or close methods.
- If entry fails, the partly created handle is destroyed before the error propagates.
- An exception raised in the context body is propagated after cleanup.
- The same configuration can run in multiple sequential contexts. Each context uses a fresh native handle, so counters start from zero.
- After a successful exit, `diagnostics` returns a copy of the final snapshot of the last context. Before any context, it raises `RuntimeError` with `backend has no diagnostics`. Entering a new context replaces the snapshot with live values.
- Nested contexts on the same backend are rejected.
- A failed native destroy on context exit keeps ownership with the caller, so later contexts on that backend are rejected. Python deallocation does not retry the release.
- The PDO manager remains independent. A later TSN-specific coordinator can own the context around its process-data loop.

## Worker execution

### Thread interaction

Two threads interact with the backend during normal operation. When hardware TX timestamping is enabled, a third thread collects transmission completions:

- **Caller thread**: enters `running()`, invokes `write_command()` and `read_feedback()`, and leaves the context to stop the backend.
- **Worker thread**: executes the cyclic schedule independently of the caller.
- **TX timestamp collector thread**: when enabled, drains the socket error queue and correlates hardware timestamps with scheduled transmissions.

The main mutex protects lifecycle state, command and feedback buffers, and the existing diagnostic counters. A dedicated TX timestamp mutex serializes `sendto()` plus correlation registration with collector-side correlation resolution.

The worker sleeps until each deadline without holding the mutex, in slices of at most 10 ms. `stop()` sets the stop request, and the worker observes it at the end of the current slice.

The worker is created with `SCHED_FIFO` at a fixed priority of 49, so ordinary (`SCHED_OTHER`) threads, including the caller, the TX timestamp collector, `ptp4l`, and `phc2sys`, cannot delay its wake-ups. Priority 49 stays below the default PREEMPT_RT IRQ thread priority (50), so the NIC interrupt threads can still preempt the worker. Without the privilege to use `SCHED_FIFO` (root, `CAP_SYS_NICE`, or a non-zero `RLIMIT_RTPRIO`), the worker is created with the default policy instead and the backend runs normally. `diagnostics["worker_realtime_scheduling"]` reports which case applies. The caller and collector threads keep the caller's scheduling policy.

Transparent huge pages: when the host runs THP in `always` mode, `tsn_backend_create()` calls `prctl(PR_SET_THP_DISABLE)` for the whole process, so the worker's memory cannot be collapsed into huge pages. This is best effort and process-wide, it lasts until the process exits, and it does not need root. `diagnostics["transparent_hugepage_collapse_enabled"]` reports whether collapse is still possible after that call. Setting `madvise` system-wide is still preferred for hosts that run other latency-sensitive processes.

The following diagram focuses on caller and cyclic-worker interaction and omits the optional TX timestamp collector. It does not represent exact cycle timing.

```mermaid
sequenceDiagram
    participant Caller as Caller thread
    participant Backend as Native backend
    participant Worker as Worker thread

    Caller->>Backend: enter running(initial_command)
    Backend->>Worker: create worker thread
    Worker->>Worker: wait until first TAI deadline
    Note over Backend,Worker: Waiting releases the mutex

    Caller->>Backend: write_command(command)
    Backend-->>Caller: command updated

    Worker->>Worker: deadline reached<br/>reacquire mutex
    Worker->>Backend: send command, then receive window

    Caller->>Backend: leave running() (destroy)
    Backend->>Worker: request stop
    Worker-->>Backend: exit
    Backend-->>Caller: released after worker finishes
```

### Cyclic timing

The cycle period and TX offset are configured in `create()` and remain fixed for the lifetime of the backend.

All deadlines use `CLOCK_TAI`. TAI (International Atomic Time) is a continuous time scale without leap-second adjustments. In this setup, `CLOCK_TAI` is synchronized with the gPTP network time through `ptp4l` and `phc2sys`.

The worker sends on the global grid `deadline[n] = n * cycle_period_ns + tx_offset_ns`, so every backend with the same period and offset shares the same phase. The first command is sent at the first grid deadline strictly after `start()`, not immediately. Later cycles stay on this grid and do not accumulate drift from the start time.

The system clock is synchronized outside the backend. The backend does not start, stop, or configure `ptp4l` or `phc2sys`. Its startup clock check only reads `ptp4l` status through `pmc` (see [Clock synchronization check](#clock-synchronization-check)).

The following timeline is illustrative and uses a 1 ms global cycle grid with a TX offset of 0. A deadline is the target execution time on the `CLOCK_TAI` grid. It is not a guarantee that the worker wakes at that exact instant: the operating system can schedule the worker slightly later, and the send happens after that wake-up. The exact start time is not relevant. If `start()` occurs between grid ticks, the worker waits until the next deadline before sending the first command.

```mermaid
sequenceDiagram
    participant Clock as TAI clock
    participant Worker as Worker thread

    Note over Clock,Worker: start() falls between grid ticks (illustrative)
    Clock->>Worker: 1 ms scheduled deadline
    Note over Clock,Worker: Small scheduling wake-up latency (varies per cycle)
    Worker->>Worker: Cycle 1<br/>cycle_count = 1<br/>missed_cycle_count = 0

    Clock->>Worker: 2 ms deadline
    Worker->>Worker: Cycle 2<br/>cycle_count = 2<br/>missed_cycle_count = 0

    Clock--xWorker: 3 ms deadline<br/>worker delayed
    Clock--xWorker: 4 ms deadline skipped

    Note over Clock,Worker: Worker resumes at 4.5 ms
    Worker->>Worker: 3 ms transmission expired<br/>4 ms tick skipped<br/>missed_cycle_count = 2

    Clock->>Worker: 5 ms next deadline
    Worker->>Worker: Cycle 3<br/>cycle_count = 3<br/>missed_cycle_count = 2

    Clock->>Worker: 6 ms deadline
    Worker->>Worker: Cycle 4<br/>cycle_count = 4<br/>missed_cycle_count = 2
```

The worker executes at `1 ms` and `2 ms`. It does not wake for the `3 ms` deadline and remains delayed past the `4 ms` cycle boundary. When the worker resumes at `4.5 ms`, the pending transmission associated with the `3 ms` deadline has expired and is dropped. The expired `3 ms` transmission and the skipped `4 ms` tick each increment `missed_cycle_count`, and the worker waits for the `5 ms` deadline. No transmission is sent at `4.5 ms`, and missed transmissions are never replayed in a later cycle.

The next deadline is still calculated from the absolute `CLOCK_TAI` grid, not from the worker's actual wake-up time. This prevents scheduling latency from accumulating across cycles.

The contract for each wake-up is:

- A wake-up late within the same cycle still transmits once.
- Once the next cycle boundary has passed, the expired transmission is dropped.
- Each tick lost to a late wake-up increments `missed_cycle_count`. The expired transmission counts as one miss, plus each skipped tick.
- A send that would start too late in its cycle is not sent and increments `missed_cycle_count`. See the send step below.
- Missed transmissions are never replayed in a later cycle.
- The worker transmits at most one command datagram per TSN cycle.

A cycle without a transmission is expected after a missed deadline, so empty cycles are not a failure of this contract.

The deadline controls when the worker becomes eligible to resume and call `sendto()`. After the deadline, the operating system must schedule the worker thread before the send is performed, so a small, variable gap between the deadline and the observed transmission is expected. With hardware TX timestamping enabled, each completed send is mapped to TAI and compared with its scheduled deadline. The error of each mapped send feeds the per-run TX error statistics, where a positive value means late. This is a measurement, not a real-time guarantee.

## IPv6 UDP transport

### UDP transport

Each backend instance binds one local IPv6 UDP endpoint and exchanges fixed-size payloads with one remote drive endpoint. Datagrams from any other source address, port, or scope are discarded.

### UDP configuration

| Field | Meaning |
|---|---|
| `local_address`, `local_port` | IPv6 address and port bound by `start()`. |
| `remote_address`, `remote_port` | IPv6 address and port of the drive. `remote_port` must be nonzero. |
| `interface_index` | IPv6 scope ID. Must be nonzero when the endpoint address is link-local. |
| `receive_timeout_ns` | Feedback window opened after each command send. Must be nonzero and must not exceed `cycle_period_ns`. |

The configuration is validated by `tsn_backend_create()`, which runs when `running()` is entered. Invalid endpoint values return `TSN_BACKEND_ERROR_ENDPOINT` and surface in Python as `ValueError` before any socket is opened.

### Hardware TX timestamping

Hardware TX timestamping is optional and disabled by default. It configures the interface and the socket, opens the PHC, collects TX completions from the socket error queue, and correlates them with the sent commands. The TX coverage counters and the TX error statistics are exposed through Python `diagnostics`.

| Python argument | Native field | Meaning |
|---|---|---|
| `hw_tx_timestamping` | `enabled` | Defaults to `False`. When `False`, no timestamping system call is made. When `True`, the backend uses the fixed TSN platform interface `eth1` and PHC `/dev/ptp1`. |

Rules:

- The interface and PHC are fixed constants in the private header `ingenialink/tsn/tsn_platform.h`. They are not configurable from Python. The startup clock check uses the same PHC.
- Enabling is strict. If the interface, the socket, or the PHC cannot be configured, `start()` fails with the matching error and the backend returns to `STOPPED`. There is no software timestamp fallback.
- The interface and the PHC are configured externally. The backend does not create the PHC, start `ptp4l` or `phc2sys`, or change the clock.
- `SIOCSHWTSTAMP` is a per-interface setting that is often shared with `ptp4l`. The backend reads the current policy with `SIOCGHWTSTAMP` before changing it, and restores that exact policy on cleanup. The `rx_filter` set by `ptp4l` is kept. Other processes must not change the setting while a backend runs with timestamping enabled.

Resources configured during `STARTING`, after the socket is bound and before the clock check:

1. `SIOCGHWTSTAMP` reads the current policy (flags, TX type, RX filter). If the read fails, nothing is changed and startup fails. Then `SIOCSHWTSTAMP` enables TX with `HWTSTAMP_TX_ON`, the RX filter read in the previous step, and flags 0. The driver must echo `HWTSTAMP_TX_ON`.
2. `SO_TIMESTAMPING` is set on the socket to 2241 (`SOF_TIMESTAMPING_TX_HARDWARE`, `SOF_TIMESTAMPING_RAW_HARDWARE`, `SOF_TIMESTAMPING_OPT_ID`, `SOF_TIMESTAMPING_OPT_TSONLY`).
3. The PHC device `/dev/ptp1` is opened with `O_RDONLY | O_CLOEXEC`.

If any step fails, the steps already completed are rolled back in reverse order. The interface policy read at startup is restored exactly, and only if the backend changed it. The socket is closed and the backend returns to `STOPPED` with the original error. Errors from the rollback itself are discarded so that the original error is reported.

### Hardware TX timestamp collection

When hardware TX timestamping is enabled, a collector thread reads TX completions from the socket error queue. The collector is separate from the worker. It starts before the worker and stops after the worker has exited.

- `start()` enables `IPV6_RECVERR` on the socket. Without it, the kernel does not queue the extended error messages that carry the timestamp ID.
- Each successful command send records a timestamp ID. `tx_timestamp_mutex` is held across `sendto()` and the record, so the collector cannot resolve an ID before it is recorded. A failed send records no ID.
- A record failure after a successful send does not fail the send. The send stays without a measurement and is counted as missing through the derived count. A refused record leaves no pending entry, so its late completion, if any, is ignored.
- The collector polls the socket for `POLLERR`, reads each message with `MSG_ERRQUEUE | MSG_DONTWAIT`, takes the hardware timestamp from `SCM_TIMESTAMPING` `ts[2]`, and takes the ID from `sock_extended_err.ee_data`, then resolves that ID. A resolved completion is mapped to TAI with `physical_tx_tai = physical_tx_phc - phc_minus_tai`. The offset is measured for each completion through the open PHC descriptor, outside the TX mutex. The result is `physical_tx_tai - scheduled_deadline_tai`, where a positive value means late. Each mapped completion updates the per-run error statistics.
- Only a completion with a valid TAI-mapped timestamp is counted in `tx_timestamp_count`. A completion without a timestamp, without an ID, with an unknown or duplicate ID, or with a timestamp that cannot be mapped to TAI is not counted, so its send remains in `tx_timestamp_missing_count`. None of them stops the worker.
- With timestamping enabled, `POLLERR` on the worker socket can also report queued TX completions. The worker yields and keeps receiving unless `SO_ERROR` reports a real socket error. The collector drains the queue.
- A `poll()` failure or `POLLNVAL` ends the collector with `TSN_BACKEND_ERROR_TIMESTAMP_POLL`. A `recvmsg()` error is stored with `TSN_BACKEND_ERROR_TIMESTAMP_RECEIVE`, and the collector keeps running after a 1 ms pause. Collector runtime errors do not stop the worker. They are stored internally and are not exposed through `diagnostics`. They are not returned by `stop()`.
- If the collector cannot be created, `start()` releases the run resources and returns `TSN_BACKEND_ERROR_TIMESTAMP_THREAD`.

### Startup

`start()` performs the following steps while holding the mutex:

1. Copies the initial command, clears `stop_requested`, `feedback_available`, and `last_error`, and enters `STARTING`.
2. Opens the IPv6 UDP socket and binds the local endpoint. A socket or bind failure returns `TSN_BACKEND_ERROR_SOCKET` or `TSN_BACKEND_ERROR_BIND`, returns the backend to `STOPPED`, and leaves no descriptor open, so the caller can retry.
3. When hardware TX timestamping is enabled, configures it as described in [Hardware TX timestamping](#hardware-tx-timestamping). A failure closes the socket, returns the backend to `STOPPED`, and returns the error.
4. When hardware TX timestamping is enabled, enables `IPV6_RECVERR`, resets the correlation state, and starts the [TX timestamp collector](#hardware-tx-timestamp-collection). A failure releases the run resources, returns the backend to `STOPPED`, and returns the error.
5. Runs the [clock synchronization check](#clock-synchronization-check). It is informative only: it may write one warning to `stderr` and never changes the result of `start()`.
6. Creates the worker while holding the mutex. If creation fails, the collector is stopped and joined, hardware timestamping is released, the socket is closed, and the backend returns to `STOPPED` with `TSN_BACKEND_ERROR_THREAD`. If the collector cannot be joined, the backend stays in `STOPPING` and its resources stay registered for a later `stop()` or `destroy()`.
7. Enters `RUNNING` and counts the initial command as one command update.
8. Computes the first global `CLOCK_TAI` deadline. The first datagram is sent at that deadline, not immediately.

### Clock synchronization check

Before the worker is created, `start()` runs a one-time check of the clock setup. The check is informative only. It does not reconfigure the clock, does not start or stop `ptp4l` or `phc2sys`, and does not change the return value or the backend state. It also does not replace `tsncfg verify`.

The check reads three sources:

- **System clock**: `adjtimex()` must succeed, must not report `TIME_ERROR` or `STA_UNSYNC`, and the kernel TAI offset must be configured. `CLOCK_TAI` must be readable.
- **`CLOCK_TAI` against `/dev/ptp1`**: five samples are taken as `CLOCK_TAI`, PHC, `CLOCK_TAI`. Each offset is the PHC time minus the midpoint of the `CLOCK_TAI` pair, and its uncertainty is the span of that pair. The lowest-uncertainty sample within 10000 ns is used. The offset must be within 5000 ns.
- **`ptp4l` grandmaster**: `timeout 2 pmc -u -b 0 -d 0 -t 1 -s /run/tsncfg/ptp4l.sock "GET TIME_STATUS_NP"` is run (domain 0, transportSpecific 1, the UDS created by `tsncfg`). The output must contain a `RESPONSE MANAGEMENT TIME_STATUS_NP` block, `gmPresent` must be true, and `master_offset` must be within 1000 ns. If the command fails, times out, or returns a malformed or incomplete value, the check reports it as unavailable. The check is informative and does not block the backend. The socket path is not replaced by `/var/run/ptp4l`.

If any condition fails, `start()` writes one message to `stderr` that lists each failed condition, followed by a line stating that cycle timing relative to the network cannot be guaranteed. Nothing is written when all conditions pass.

Notes:

- The check assumes this node is a follower of the grandmaster. A `ptp4l` instance that is not a follower can report a different offset.
- The `pmc` query runs while the mutex is held in `STARTING`, so `start()` can take up to about 2 s longer in the worst case. Other callers wait during this time.
- The `pmc` command targets the socket created by `tsncfg` (`/run/tsncfg/ptp4l.sock`). The default `pmc` socket is not used, because it does not exist when `ptp4l` is started by `tsncfg`; the socket must match the one used by `tsncfg`.

### Cycle

Each cycle has three phases, in this order:

1. **Wait for tick**: the worker sleeps on `CLOCK_TAI` until the next absolute deadline. The wake-up time is measured, and the deadline moves to the first future grid tick. Each skipped tick, plus the expired transmission, is added to `missed_cycle_count` and is not replayed.

2. **Send**: the worker snapshots the command buffer under the mutex and releases it. Right before `sendto()`, it reads `CLOCK_TAI`. If the send would start more than `cycle_period_ns - tx_offset_ns - 300 µs` after its deadline, it is dropped: nothing is sent, `cycle_count` does not advance, and `missed_cycle_count` increments. Otherwise, the worker sends the snapshot with `sendto()`. With hardware TX timestamping, the clock read, send, and ID record are done under `tx_timestamp_mutex`. A successful send increments `cycle_count` and `transmitted_payload_count`. With hardware TX timestamping, it also increments the per-run send counter used for TX coverage. A send failure records `TSN_BACKEND_ERROR_SEND` and moves the backend to `STOPPING`. A clock read failure records `TSN_BACKEND_ERROR_CLOCK`. Offsets with no room for the guard (`tx_offset_ns >= cycle_period_ns - 300 µs`) are rejected when the backend is created, because the send window would be empty and every cycle would be dropped.

3. **Receive window**: the worker waits for feedback until `receive_timeout_ns` elapses or the next grid tick arrives, whichever comes first. The mutex is released during `ppoll()` and `recvfrom()`.

### Feedback validation

A datagram is accepted only if its source endpoint matches the configured remote endpoint and its size equals `feedback_size` exactly. The worker reads one extra byte, so an oversized datagram is detected instead of truncated.

- A datagram that fails validation increments `rejected_feedback_count`, is discarded, and the receive window continues. Rejections share the window; they do not extend it.
- The worker publishes at most one accepted feedback per cycle. The window ends after that publication.
- A window that closes without an accepted datagram increments `feedback_timeout_count`. A window ended by a stop request is not counted as a timeout.
- `POLLHUP` and `POLLNVAL`, and failures of `ppoll()` or `recvfrom()`, are fatal. They record `TSN_BACKEND_ERROR_POLL` or `TSN_BACKEND_ERROR_RECEIVE` in `last_error` and move the backend to `STOPPING`.
- `POLLERR` is fatal unless hardware TX timestamping is enabled and `SO_ERROR` is zero. In that case it only reports queued TX completions, which the collector drains.
- A `POLLIN` datagram is still received when `POLLERR` is also set and timestamping is enabled.

### Feedback publication and reads

- Latest unread wins. A newer accepted feedback replaces any unread payload and increments `feedback_update_count`.
- Timeouts and rejections do not clear unread feedback. It remains readable until it is consumed or a new run starts.
- `read_feedback()` copies the full payload into the caller buffer before marking it consumed. If the caller buffer is too small, the native call returns `TSN_BACKEND_ERROR_BUFFER_SIZE` and the feedback stays unread.
- `read_feedback()` is valid only inside `running()`. Outside it, Python raises `RuntimeError`. `diagnostics` is live inside `running()` and returns the final snapshot after a successful exit.

### Stop, join, and cleanup

`stop()` sets `stop_requested` and joins the worker without holding the mutex. The worker observes the request within one sleep slice of at most 10 ms. The worker is joined first, so the collector still drains the completions of the last command. The collector then receives its stop request, drains the error queue for at most 20 ms, and is joined. A collector creation or join failure is returned by `stop()`. Collector runtime errors are not. Resources are released only after both threads have exited. If a join fails, the backend stays in `STOPPING` and the thread stays registered for a retry.

After the joins, hardware TX timestamping is released first, in this order: the PHC descriptor is closed, `SO_TIMESTAMPING` is set to 0, and `SIOCSHWTSTAMP` restores the exact policy read at startup (flags, TX type, and RX filter). The restore is attempted once. Its failure clears the changed state, so a retry does not restore again. Then the socket is closed and its descriptor is cleared, so a retry does not close it twice. Every release step runs even if an earlier step fails, and the first error is returned. A timestamping release failure returns `TSN_BACKEND_ERROR_TIMESTAMP_CLEANUP`. A socket close failure returns `TSN_BACKEND_ERROR_SOCKET_CLEANUP`, and the socket is still released from the backend.

Leaving `running()` calls `stop()`, which performs the stop and join described above. It then calls `destroy()`, which releases hardware timestamping, the socket, and synchronization objects. Every `running()` entry creates a new native handle, so each context starts with a new socket and its own counters.

## Diagnostics and errors

### Diagnostics semantics

| Counter | Incremented when |
|---|---|
| `cycle_count` | A command is sent on time. A send dropped because it started too late does not count. |
| `transmitted_payload_count` | A command datagram is sent successfully. |
| `command_update_count` | A command is written, including the initial command on entry. |
| `missed_cycle_count` | A tick is lost because the worker is late. Each skipped tick and the expired transmission count once. A send dropped because it started too late in its cycle also counts once. |
| `feedback_update_count` | An accepted feedback is published. |
| `rejected_feedback_count` | A datagram fails source or size validation. |
| `feedback_timeout_count` | A receive window closes without an accepted datagram, excluding stop-ended windows. |
| `socket_error_count` | A fatal socket condition is detected by the worker. |

`worker_realtime_scheduling` is not a counter. It is `True` when the worker of the current run uses `SCHED_FIFO`, and `False` when it fell back to the default policy.

`transparent_hugepage_collapse_enabled` is not a counter. It is `True` when THP is `always` system-wide and the process did not disable it with `PR_SET_THP_DISABLE`. `tsn_backend_create()` requests that for the process, and each `start()` reads the state afterwards, so it is `False` whenever the kernel accepted the request. A `True` value means collapse is still possible and the worker can stall.

Within one native handle, general counters are cumulative. TX timing statistics and TX coverage describe only the current run and are reset by `start()`. Python callers observe general counters from zero in each `running()` context, because each context creates a new handle. `last_error` is cleared on start. Synchronous errors do not change `last_error`.

The TX timing values are a separate group, exposed through Python `diagnostics`. They are reset at each start, so they describe only the current `running()` context. When hardware TX timestamping is disabled, all of them are zero and `tx_error_available` is `False`.

### Hardware TX timing statistics

| Field | Meaning |
|---|---|
| `tx_timestamp_count` | Transmissions of the run with a valid TX timestamp and TAI mapping. |
| `tx_timestamp_missing_count` | Successful transmissions of the run without a valid TX measurement, derived as the run's successful sends minus `tx_timestamp_count`. Includes completions still pending while the backend runs. Zero when hardware TX timestamping is disabled. |
| `tx_error_available` | `True` when at least one sample exists. |
| `tx_error_min_ns`, `tx_error_mean_ns`, `tx_error_max_ns` | Smallest, mean, and largest TX error of the run, in nanoseconds. Zero when `tx_error_available` is `False`. |

- Coverage: after stop, `tx_timestamp_count` and `tx_timestamp_missing_count` sum to the successful sends of the run. While the backend runs, `tx_timestamp_missing_count` can read zero briefly, because a completion may be recorded before the send that caused it is counted as transmitted.
- Formula: `error_ns = physical_tx_tai - scheduled_deadline_tai`, with `physical_tx_tai = physical_tx_phc - phc_minus_tai`.
- Sign: negative values are early, and positive values are late. Zero means the send matched its deadline.
- Min and max are exact. The mean is a running integer mean rounded toward zero on each update, so the rounding can accumulate over a long run. It is an approximation.

### UDP error reference

| Error | Python exception | When it occurs |
|---|---|---|
| `INVALID_ARGUMENT` | `ValueError` | A command size, feedback size, or cycle period is zero. |
| `ENDPOINT` | `ValueError` | An address cannot be parsed, `remote_port` is zero, `receive_timeout_ns` is invalid, or a link-local address has no interface index. |
| `SOCKET` | `RuntimeError` | Socket creation or configuration fails during `start()`. |
| `BIND` | `RuntimeError` | The local endpoint cannot be bound, for example because the port is busy. |
| `SOCKET_CLEANUP` | `RuntimeError` | Closing the socket fails during `stop()`. |
| `TIMESTAMP_INTERFACE` | `ValueError` | Reserved. The current code does not return it. The Python mapping is kept for compatibility. |
| `TIMESTAMP_CONFIG` | `RuntimeError` | `SIOCGHWTSTAMP` or `SIOCSHWTSTAMP` fails, or the driver does not echo `HWTSTAMP_TX_ON`, during `start()`. A failed read leaves the interface unchanged. |
| `TIMESTAMP_SOCKET` | `RuntimeError` | `SO_TIMESTAMPING` fails during `start()`. |
| `PHC` | `RuntimeError` | `/dev/ptp1` cannot be opened during `start()`. |
| `TIMESTAMP_CLEANUP` | `RuntimeError` | A timestamping release step fails during `stop()` or `destroy()`, including the restore of the previous interface policy. |
| `TIMESTAMP_THREAD` | `RuntimeError` | The TX collector cannot be created during `start()`, or cannot be joined during `stop()` or `destroy()`. |
| `TIMESTAMP_POLL` | Not raised | The TX collector's `poll()` failed or the socket reported `POLLNVAL`. The collector stops. The error is kept internally and is not exposed through `diagnostics`. |
| `TIMESTAMP_RECEIVE` | Not raised | The TX collector's error-queue read failed. The collector keeps running. The error is kept internally and is not exposed through `diagnostics`. |
| `SEND`, `POLL`, `RECEIVE`, `CLOCK` | Not raised | The worker failed and stopped. `CLOCK` means `CLOCK_TAI` could not be read or used for an absolute sleep. The error is stored in `last_error` and read through `diagnostics`. |

## Command and feedback payloads

Command and feedback payloads are opaque fixed-size byte buffers. The backend does not interpret their contents.

### Command

The command size is fixed when the backend is created. Entering `running(initial_command)` stores the first complete command before the worker begins cyclic execution. While the backend is running, `write_command(command)` atomically replaces the stored command. Commands with an invalid size are rejected without changing the stored command.
