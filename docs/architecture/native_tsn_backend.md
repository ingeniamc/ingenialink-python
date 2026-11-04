# Native TSN backend

## Overview

The native TSN backend manages a cyclic worker and stores fixed-size command and feedback payloads.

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

## Lifecycle

The backend follows this lifecycle:

```text
create -> start -> stop -> destroy
```

- `create()` initializes the backend in the `STOPPED` state.
- `start()` starts the worker thread and changes the state to `RUNNING`.
- `stop()` requests the worker to stop, waits for it to finish, and returns the backend to `STOPPED`.
- `destroy()` stops the worker when necessary and releases the backend resources.

Calling `start()` while the backend is already running returns an error and leaves the running instance unchanged.

## Thread interaction

Two threads interact with the backend while it is running:

- **Caller thread**: invokes `start()`, `write_command()`, `read_feedback()`, and `stop()`.
- **Worker thread**: executes the cyclic schedule independently of the caller.

The mutex prevents the caller and worker threads from modifying shared state at the same time. It protects lifecycle state, command and feedback buffers, and diagnostic counters.

The condition variable allows the worker to sleep until the next deadline without holding the mutex. It is also used by `stop()` to wake the worker immediately and request its termination.

The following diagram focuses on the interaction between both threads. It does not represent exact cycle timing.

```mermaid
sequenceDiagram
    participant Caller as Caller thread
    participant Backend as Native backend
    participant Worker as Worker thread

    Caller->>Backend: start(initial_command)
    Backend->>Worker: create worker thread
    Worker->>Backend: execute first cycle
    Worker->>Backend: wait until next deadline
    Note over Backend,Worker: Waiting releases the mutex

    Caller->>Backend: write_command(command)
    Backend-->>Caller: command updated

    Backend-->>Worker: deadline reached
    Note over Backend,Worker: Worker reacquires the mutex
    Worker->>Backend: execute next cycle

    Caller->>Backend: stop()
    Backend->>Worker: wake and request stop
    Worker-->>Backend: exit
    Backend-->>Caller: stopped after worker finishes
```

## Cyclic timing

The cycle period is configured in `create()` and remains fixed for the lifetime of the backend.

The first cycle runs immediately after `start()`. Later cycles follow absolute deadlines from a monotonic clock. This prevents the execution time of one cycle from accumulating as timing drift.

The following timeline shows normal execution followed by a delayed worker. The period is 1 ms.

```mermaid
sequenceDiagram
    participant Clock as Monotonic clock
    participant Worker as Worker thread

    Clock->>Worker: 0 ms · start()
    Worker->>Worker: Cycle 1<br/>cycle_count = 1<br/>missed_cycle_count = 0

    Clock->>Worker: 1 ms · deadline
    Worker->>Worker: Cycle 2<br/>cycle_count = 2<br/>missed_cycle_count = 0

    Clock--xWorker: 2 ms · deadline<br/>worker delayed
    Clock--xWorker: 3 ms · deadline skipped

    Note over Clock,Worker: Worker resumes at 3.5 ms
    Worker->>Worker: Cycle 3<br/>cycle_count = 3<br/>missed_cycle_count = 1

    Clock->>Worker: 4 ms · next deadline
    Worker->>Worker: Cycle 4<br/>cycle_count = 4<br/>missed_cycle_count = 1
```

The worker executes normally at `0 ms` and `1 ms`. It cannot run at the `2 ms` deadline and remains delayed when the `3 ms` deadline passes. When it resumes at `3.5 ms`, it executes one cycle and records the additional `3 ms` deadline as missed. Normal execution continues at `4 ms`. Overdue cycles are not replayed.

## Command and feedback

Command and feedback payloads are opaque fixed-size byte buffers. The backend does not interpret their contents.

### Command

The command size is fixed when the backend is created. `start(initial_command)` stores the first complete command before the worker begins cyclic execution. While the backend is running, `write_command(command)` atomically replaces the stored command. Commands with an invalid size are rejected without changing the stored command.

### Feedback

The feedback size is fixed when the backend is created. The backend stores a feedback buffer, but the current worker does not update it. Therefore, `read_feedback()` returns `None`.

## Diagnostics

The `diagnostics` property returns a consistent snapshot with:

- `state`: current lifecycle state.
- `cycle_period_ns`: configured cycle period.
- `cycle_count`: cycles actually executed.
- `command_update_count`: accepted initial commands and command updates.
- `feedback_update_count`: complete feedback payloads published to the backend.
- `missed_cycle_count`: scheduled ticks skipped after late wake-ups.
- `last_error`: latest asynchronous worker error.

Errors returned directly by API calls do not update `last_error`.
