# Architecture

## The shape of the problem

Provisioning an Ampere A1 instance on Oracle Cloud is not hard. Provisioning one
*safely*, unattended, over two days, is.

The naïve version is a shell loop:

```bash
while ! oci compute instance launch ...; do sleep 10; done
```

That fails in four distinct ways, and each one motivates a piece of this design:

| Failure | Consequence | Answer |
|---|---|---|
| Retries every 10 s | HTTP 429, degraded control plane | A 300 s floor, jittered, one request at a time |
| Cannot tell errors apart | Loops forever on a permission error | An explicit classifier that fails closed |
| A timed-out request may have succeeded | Two instances, same name, allowance blown | Pre-launch query + `opc-retry-token` |
| Nothing checks cost | A PAYG tenancy quietly bills | Measured, non-bypassable ceilings |

## Layers

```mermaid
flowchart TB
    subgraph L1["Interface"]
        CLI["cli.py"]
        UI["ui.py"]
    end

    subgraph L2["Orchestration"]
        Prov["provisioner.py"]
        Doctor["doctor.py"]
    end

    subgraph L3["Policy — pure functions, no I/O"]
        Pol["policies.py"]
        Retry["retry_policy.py"]
        Err["errors.py"]
        Val["validators.py"]
    end

    subgraph L4["Support"]
        Cfg["config.py"]
        Models["models.py"]
        State["state.py"]
        Lock["locking.py"]
        Log["logging_setup.py"]
        Redact["redaction.py"]
        Notify["notifications.py"]
    end

    subgraph L5["Boundary"]
        GW["oci_gateway.py — OciGateway protocol"]
        Img["image_resolver.py"]
        Cap["capacity.py"]
        Usage["usage.py"]
    end

    OCI(["Oracle Cloud Infrastructure"])
    Fake["testing/fake_gateway.py"]

    L1 --> L2
    L2 --> L3
    L2 --> L4
    L2 --> L5
    L5 --> OCI
    L5 -.tests.-> Fake

    style L3 fill:#eef7ee,stroke:#4a7a4a
    style L5 fill:#eef2fb,stroke:#4a5f8a
```

### Why the gateway protocol exists

`OciGateway` is a `Protocol` of about twenty methods expressed entirely in this
project's own dataclasses — `InstanceInfo`, `SubnetInfo`, `CapacityObservation`
— rather than SDK models. It is deliberately *not* a thin passthrough.

Three things follow:

1. **The safety-critical logic is testable.** The guardrails, the error
   classifier, and the retry state machine never touch the SDK, so the entire
   suite runs with no tenancy, no network, and no credential. That is what makes
   it practical to have a test for "a 409 `InvalidatedRetryToken` rotates the
   token and retries once".
2. **SDK churn is contained.** Oracle publishes the `oci` package roughly
   weekly. When a model gains a field, one file changes.
3. **The fake is honest.** `FakeOciGateway` implements the same protocol and
   raises real `oci.exceptions.ServiceError` instances, so the classifier under
   test sees exactly what production sees.

The cost is that `oci_gateway.py` itself is only covered by the opt-in
integration suite. That is the right trade: it is thin translation code with no
branching logic, and mocking the SDK to cover it would only assert the SDK's
shape back at itself.

### Why policy is pure

`policies.py`, `retry_policy.py`, and `errors.py` contain no I/O at all.
`evaluate_guardrails` takes a `ResourceUsage` and returns a `GuardrailDecision`;
measuring the usage is `usage.py`'s job. That separation means the question
"could this launch overspend?" is answered by a pure function you can read in
one sitting, and the question "did we measure correctly?" is answered
separately.

It also makes fail-closed behaviour structural rather than incidental:
`ResourceUsage.unmeasurable(reason)` is a first-class value, and every guardrail
rejects it.

## The provisioning state machine

```mermaid
stateDiagram-v2
    [*] --> ResolveInputs

    ResolveInputs --> ResolveImage: SSH key valid
    ResolveInputs --> Blocked: SSH key missing or private

    ResolveImage --> ResolveDomains: image compatible with the shape
    ResolveImage --> Blocked: no compatible image

    ResolveDomains --> MeasureUsage: domains known
    ResolveDomains --> Blocked: configured domain not in this region

    MeasureUsage --> CheckDuplicates: usage measured
    MeasureUsage --> Blocked: usage unmeasurable

    CheckDuplicates --> AlreadyExists: live instance with this name
    CheckDuplicates --> Blocked: query failed
    CheckDuplicates --> Guardrails: clear

    Guardrails --> Blocked: would exceed the allowance
    Guardrails --> Round: within the allowance

    Round --> Survey: start of round
    Survey --> Attempt: domains ordered
    note right of Survey
        Capacity report, when permitted.
        Reorders only. Never skips a domain.
    end note

    Attempt --> ReCheckDuplicates
    ReCheckDuplicates --> AlreadyExists: appeared since last check
    ReCheckDuplicates --> Blocked: query failed
    ReCheckDuplicates --> Launch: clear

    Launch --> WaitRunning: accepted
    Launch --> Attempt: CAPACITY
    Launch --> Backoff: THROTTLE or transient 5xx
    Launch --> Reconcile: TIMEOUT or InvalidatedRetryToken
    Launch --> Fatal: AUTH, PERMISSION, QUOTA, BILLING, UNKNOWN

    Backoff --> Launch: bounded, 4 attempts max
    Backoff --> Attempt: budget spent

    Reconcile --> AlreadyExists: OCI says it exists
    Reconcile --> Launch: OCI says it does not

    WaitRunning --> Success

    Attempt --> Wait: every domain tried
    Wait --> Round: interval elapsed
    Wait --> Exhausted: max runtime reached
    Wait --> Interrupted: SIGINT or SIGTERM

    Success --> [*]: exit 0
    AlreadyExists --> [*]: exit 0
    Blocked --> [*]: exit 4
    Fatal --> [*]: exit 1
    Exhausted --> [*]: exit 5
    Interrupted --> [*]: exit 130
```

Four invariants hold at every transition:

1. **One request in flight.** No threads, no async, no batching.
2. **Never launch blind.** Every path into `Launch` passes a duplicate check that
   *succeeded*. A failed check goes to `Blocked`, never through.
3. **Fail closed.** `UNKNOWN` is a terminal state, not a retry.
4. **Stop on success.** `Success` has no outgoing edges.

## Error classification

The single most consequential decision in the codebase, made on the combination
of exception type, HTTP status, and OCI service code — never on message text
alone.

```mermaid
flowchart TD
    E([Exception]) --> C{SDK config<br/>exception?}
    C -->|yes| CFG[CONFIG · fatal]
    C -->|no| S{ServiceError?}

    S -->|no| T{Timeout?}
    T -->|yes| TO["TIMEOUT · reconcile"]
    T -->|no| N{Network<br/>or DNS?}
    N -->|yes| TR[TRANSIENT · short backoff]
    N -->|no| U[UNKNOWN · fatal]

    S -->|yes| Q{Quota or<br/>billing code?}
    Q -->|yes| QF["QUOTA / BILLING · fatal"]
    Q -->|no| CAP{Message says<br/>capacity, and<br/>status is plausible?}

    CAP -->|yes| CP["CAPACITY · rotate AD,<br/>wait the long interval"]
    CAP -->|no| K{Known<br/>service code?}

    K -->|yes| MAP["mapped category"]
    K -->|no| ST{Status?}
    ST -->|429| TH[THROTTLE · short backoff]
    ST -->|5xx| TR
    ST -->|4xx| F[fatal by status]
    ST -->|none| U

    style CP fill:#eef7ee,stroke:#4a7a4a
    style U fill:#fdeeee,stroke:#a94a4a
    style TO fill:#fdf3e7,stroke:#a97a3a
```

Two orderings matter and are easy to get wrong:

- **Quota is checked before capacity.** `LimitExceeded` messages are often worded
  like a capacity shortage ("out of capacity for standard-a1-core-count"), but
  "you may not have more" is not "there is none right now". Retrying a quota
  error forever is useless.
- **Capacity is checked before the generic 5xx rule.** Oracle reports a
  host-capacity shortage as `500 InternalError` — a code that does not appear in
  the published common-errors table at all. A classifier keyed only on documented
  codes misses every capacity failure, which is the one case this tool exists
  for.

## The two retry layers

```mermaid
sequenceDiagram
    participant P as provisioner.py
    participant G as oci_gateway.py
    participant SDK as oci SDK
    participant O as OCI

    Note over P: Application layer — minutes
    P->>G: launch_instance(request)
    G->>SDK: launch_instance(details,<br/>opc_retry_token=...,<br/>retry_strategy=NoneRetryStrategy)
    Note over SDK: Transport layer — seconds.<br/>Explicitly disabled for this call.
    SDK->>O: POST /instances
    O-->>SDK: 500 InternalError<br/>"Out of host capacity."
    SDK-->>G: ServiceError
    G-->>P: ServiceError
    Note over P: classify → CAPACITY<br/>rotate AD, or wait 600 s ± jitter
```

Read calls keep the SDK's default strategy: a dropped connection while listing
instances should retry immediately and invisibly. `LaunchInstance` does not,
because the SDK's default checker treats `500 InternalError` as a retryable 5xx
and would fire up to eight launch attempts inside what this tool reports as one
— defeating the availability-domain rotation and producing exactly the request
pattern the project exists to avoid. See
[ADR 0002](adr/0002-separate-sdk-and-capacity-retries.md).

## Idempotency

```mermaid
flowchart LR
    FP["request fingerprint<br/><i>sha256 of region, compartment,<br/>subnet, name, shape, size, image</i>"]
    AD["availability domain"]
    EP["token epoch<br/><i>persisted</i>"]
    TOK["opc-retry-token"]

    FP --> TOK
    AD --> TOK
    EP --> TOK

    style TOK fill:#eef2fb,stroke:#4a5f8a
```

- **The fingerprint** makes the token stable across processes and restarts: the
  same logical request always produces the same token, so a run resumed tomorrow
  reuses today's.
- **The availability domain** is an input because OCI invalidates a token
  presented with a materially different request body. One token across three
  domains earns a `409 InvalidatedRetryToken`.
- **The epoch** advances only when the token must be abandoned — after 20 hours
  (inside Oracle's 24-hour window) or when OCI rejects it. It does *not* advance
  because an attempt failed, which is what makes a timed-out launch safe to
  repeat verbatim.

Full reasoning: [ADR 0004](adr/0004-idempotency-and-duplicate-prevention.md).

## Concurrency and shutdown

There is no concurrency in the engine. The only threading primitive is a
`threading.Event` used as an interruptible sleep:

```python
if self.shutdown.wait(delay):  # returns early when a signal arrives
    self.shutdown.check()  # raises ShutdownRequested
```

Signal handlers do one thing — set the event. Everything else happens on the
main thread, where it can safely touch state and the lock. A `SIGINT` during a
ten-minute wait is noticed instantly rather than ten minutes later.

Shutdown order: finish the in-flight API call → persist state → release the lock
→ log the reason → exit 130.

## Module responsibilities

| Module | Responsibility |
|---|---|
| `cli.py` | Commands, flags, exit codes, error presentation |
| `ui.py` | Console rendering; the `Reporter` protocol the engine depends on |
| `provisioner.py` | The state machine. The only module that sends a launch |
| `doctor.py` | Environment diagnosis, `PASS`/`WARN`/`FAIL`/`SKIP` |
| `policies.py` | Free-tier ceilings and guardrail evaluation. Pure |
| `retry_policy.py` | Interval floor, jitter, deadline, AD rotation. Pure |
| `errors.py` | Exceptions and error classification. Pure |
| `validators.py` | SSH key parsing, static configuration checks |
| `config.py` | Discovery, layering, validation, TOML rendering |
| `models.py` | Configuration and domain models |
| `state.py` | Run state, request fingerprints, idempotency tokens |
| `locking.py` | Machine-wide lock and stale-lock diagnosis |
| `logging_setup.py` | The JSONL audit trail |
| `redaction.py` | All masking, in one place |
| `notifications.py` | Generic JSON webhook, terminal events only |
| `oci_gateway.py` | The `OciGateway` protocol and its SDK implementation |
| `image_resolver.py` | Image discovery and verification |
| `capacity.py` | Compute Capacity Report, as an advisory signal |
| `usage.py` | Measuring live tenancy usage. Fails closed |
| `testing/fake_gateway.py` | Scripted in-memory gateway for tests and the demo |

## Testing strategy

| Suite | What it covers | Needs |
|---|---|---|
| `tests/unit` | Every policy, classifier, and state-machine path | Nothing |
| `tests/e2e` | The installed CLI as a subprocess: exit codes, signals, the lock across processes, state between runs | The package installed |
| `tests/integration` | Read-only calls against a real tenancy | `OCI_CAPACITY_RUN_INTEGRATION=1` |
| `tests/integration` (mutation) | Creating real resources | **Both** `OCI_CAPACITY_RUN_INTEGRATION=1` **and** `OCI_CAPACITY_RUN_MUTATION=1` |

The double opt-in on mutation is deliberate: it is not possible to enable
"integration tests" in a CI job or a shell profile and accidentally provision
compute.
