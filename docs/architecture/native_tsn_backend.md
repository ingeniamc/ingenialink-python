# Native TSN backend

### Overview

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

### Lifecycle

The supported operation sequence is:

```text
create -> start -> stop -> destroy
```

- `create()` allocates the command and feedback buffers and initializes the mutex and condition variable. No worker exists yet.
- `start()` stores the initial command and creates the worker while holding the mutex, so the worker is recorded with its creation. Calling `start()` while the backend is already running returns an error and leaves the running instance unchanged.
- `stop()` requests termination, wakes the worker, and joins it. On success the backend returns to `STOPPED`.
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
- Worker runtime errors are not raised when the context exits. Read them from `diagnostics` before leaving `running()`.
- If creation fails and the partly created handle cannot be released, ownership remains with the caller, the retained handle may only be passed to `destroy()`, and later `running()` calls on that backend are rejected.
- Python deallocation performs no native call. It never acquires the mutex or joins the worker.

### Python execution context

The private Cython `_Backend` stores backend configuration but does not allocate native resources when constructed. `running(initial_command)` returns a context that creates the native backend and starts the worker on entry.

Leaving the context calls `tsn_backend_destroy()`, which requests worker termination, performs the join, and releases native resources. This cleanup is explicit and may block. Python deallocation performs no native call.

- `running(initial_command)` is the only lifecycle entry point. `_Backend` exposes no start, stop, or close methods.
- If entry fails, the partly created handle is destroyed before the error propagates.
- An exception raised in the context body is propagated after cleanup.
- The same configuration can run in multiple sequential contexts. Each context uses a fresh native handle, so counters start from zero.
- Nested contexts on the same backend are rejected.
- A failed native destroy on context exit keeps ownership with the caller, so later contexts on that backend are rejected. Python deallocation does not retry the release.
- The PDO manager remains independent. A later TSN-specific coordinator can own the context around its process-data loop.

### Thread interaction

Two threads interact with the backend while it is running:

- **Caller thread**: enters `running()`, invokes `write_command()` and `read_feedback()`, and leaves the context to stop the worker.
- **Worker thread**: executes the cyclic schedule independently of the caller.

The mutex prevents the caller and worker threads from modifying shared state at the same time. It protects lifecycle state, command and feedback buffers, and diagnostic counters.

The condition variable allows the worker to sleep until the next deadline without holding the mutex. It is also used by `stop()` to wake the worker immediately and request its termination.

The following diagram focuses on the interaction between both threads. It does not represent exact cycle timing.

```mermaid
sequenceDiagram
    participant Caller as Caller thread
    participant Backend as Native backend
    participant Worker as Worker thread

    Caller->>Backend: enter running(initial_command)
    Backend->>Worker: create worker thread
    Worker->>Backend: execute first cycle
    Worker->>Worker: wait until next deadline
    Note over Backend,Worker: Waiting releases the mutex

    Caller->>Backend: write_command(command)
    Backend-->>Caller: command updated

    Worker->>Worker: deadline reached<br/>reacquire mutex
    Worker->>Backend: execute next cycle

    Caller->>Backend: leave running() (destroy)
    Backend->>Worker: wake and request stop
    Worker-->>Backend: exit
    Backend-->>Caller: released after worker finishes
```

### Cyclic timing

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

The worker executes normally at `0 ms` and `1 ms`. The worker cannot run at the `2 ms` deadline. The additional `3 ms` deadline passes while it is still delayed and is counted as missed. When the worker resumes at `3.5 ms`, it executes one cycle. Normal execution continues at `4 ms`. Overdue cycles are not replayed.

### Command and feedback

Command and feedback payloads are opaque fixed-size byte buffers. The backend does not interpret their contents.

#### Command

The command size is fixed when the backend is created. Entering `running(initial_command)` stores the first complete command before the worker begins cyclic execution. While the backend is running, `write_command(command)` atomically replaces the stored command. Commands with an invalid size are rejected without changing the stored command.

#### Feedback

The feedback size is fixed when the backend is created. The backend stores a feedback buffer, but the current worker does not update it. Therefore, `read_feedback()` returns `None`.

### Diagnostics

The `diagnostics` property returns a consistent snapshot with:

- `state`: current lifecycle state.
- `cycle_period_ns`: configured cycle period.
- `cycle_count`: cycles actually executed.
- `command_update_count`: accepted initial commands and command updates.
- `feedback_update_count`: complete feedback payloads published to the backend.
- `missed_cycle_count`: scheduled ticks skipped after late wake-ups.
- `last_error`: latest asynchronous worker error.

Errors returned directly by API calls do not update `last_error`.
