# Reliable SDK delivery

The standard-library `ModelGuardClient` remains synchronous and never intercepts model inference. By default, `retry_attempts=0`, preserving fail-fast behavior.

## Bounded retries

For services that can tolerate bounded telemetry-delivery latency, configure retries explicitly:

```python
from modelguard.sdk import ModelGuardClient

client = ModelGuardClient(
    "https://modelguard.internal",
    "fraud-detector",
    "2026-12-15",
    api_key="...",
    timeout=2.0,
    retry_attempts=2,
    retry_backoff=0.2,
    max_retry_backoff=1.0,
)
```

The SDK retries network/timeout failures and HTTP 429 or 5xx responses only. Other HTTP errors fail immediately. Backoff is exponential and capped; numeric `Retry-After` values are also capped. The retry count is limited to five attempts beyond the initial request.

Each request body is serialized once and reused unchanged across attempts. This preserves the prediction event identifier when an ingestion request is retried, allowing the server's idempotency contract to deduplicate a response-lost retry. The default synchronous mode does not create a background queue or persist events locally. Optional durable and asynchronous modes are described below.

## Operational guidance

- Keep retries disabled or very small on latency-sensitive inference paths.
- Prefer sending telemetry after inference or from a separate worker owned by the application.
- Set an explicit timeout and retry budget based on the application's latency budget.
- Treat a final exception as an observable delivery failure; do not silently discard it.
- Never put raw sensitive feature payloads into telemetry merely to improve retry behavior.

Bounded retries alone do not provide offline durability or asynchronous delivery. Those are separate opt-in modes described below; they use a persistent bounded outbox and explicit worker/flush lifecycle. No mode guarantees remote acceptance until the API confirms success.


## Transport and authentication hardening

The SDK validates the base URL structure before sending credentials. Remote endpoints must use HTTPS. Plain HTTP is allowed only for loopback development hosts such as `localhost`, `*.localhost`, and loopback IP addresses. URLs containing user information, query strings, fragments or invalid ports are rejected. Configure `workspace_id` to send the `X-ModelGuard-Workspace` header; this is required when the bearer value is an OIDC access token and also lets API-key clients detect a workspace mismatch. ModelGuard still derives API-key workspace authority from the credential, never from this header.

Default HTTP exceptions expose only the status code; server-controlled response bodies are not copied into exception messages. Retry configuration rejects non-numeric and non-finite timeout/backoff values. `Retry-After` accepts both delta-seconds and HTTP-date values; delays are clamped to `max_retry_backoff`.

## Idempotency across application-level replays

Within one request retry loop, the SDK serializes the payload once and reuses the exact bytes. For application-level prediction replay, persist and pass the same `prediction_id` together with the same prediction content and timestamp. When `event_id` is omitted it defaults to `prediction_id`, allowing the server's existing event-id replay check to recognize the request. When explicitly supplied, persist and reuse that event ID too.

For delayed labels, `log_label` returns an `idempotency_key`. Persist that key and pass it again when replaying the same label delivery. The API stores that key with the label revision and treats an exact replay as a no-op even if a later correction has since arrived. Reusing a key with different label content returns HTTP 409. A new correction must use a new key. Legacy API callers may omit the key and retain the previous exact-latest-duplicate behavior.

The idempotency key is not a delivery receipt. A caller may consider telemetry durably accepted only after the API returns success. This SDK remains synchronous and does not buffer events across process termination.


For a replay after an ambiguous network failure, generate and persist the event identifier/idempotency key **before** the first send, then pass the same identifier and exactly the same payload (including timestamps and source) on every later attempt. An automatically generated key is returned only after a successful API response, so it cannot be recovered from a call that ends in a transport exception.


## Optional durable local outbox

For applications that want telemetry delivery decoupled from the inference call, configure a persistent SQLite outbox:

```python
client = ModelGuardClient(
    "https://modelguard.example",
    "fraud-detector",
    "v1",
    api_key="...",
    buffer_path="./modelguard-outbox.db",
    max_buffer_events=10_000,
    max_buffer_bytes=64 * 1024 * 1024,
)

# These calls commit metadata to the local outbox; they do not contact the API.
client.log_prediction(
    1,
    prediction_id="prediction-123",
    occurred_at="2026-12-15T10:00:00Z",
)

# An application-owned worker or scheduled task drives delivery explicitly.
result = client.flush(limit=100)
print(result)
```

Buffering is opt-in. Without `buffer_path`, the SDK remains synchronous and sends immediately. With a buffer configured, `log_prediction` and `log_label` return after the local SQLite transaction commits; this means **durably queued locally**, not accepted by the ModelGuard server. Only a successful API response moves an item to delivered. A lost response can cause a replay, so stable prediction event IDs and label idempotency keys are preserved across queue restarts.

The outbox uses SQLite WAL mode and `synchronous=FULL`, persists delivery state, leases in-flight items so an interrupted worker can be recovered, retries transient HTTP/network/ambiguous-response failures, and moves permanent HTTP 4xx failures to a dead-letter state. Dead letters can be inspected and explicitly requeued. `flush` is synchronous; this increment does not start background threads or make ingestion asynchronous.

The queue is bounded by both record count and serialized payload bytes. Capacity includes pending, in-flight, delivered-history and dead-letter records. Only confirmed-delivered history is automatically trimmed to the configured bounded tail; dead letters are retained and can therefore consume capacity until operators explicitly requeue or remove them. A full queue raises `BufferFullError`; no event is silently dropped. The SQLite database contains queued request payloads. If opt-in feature collection is used, raw feature values are also present in the local outbox until the corresponding delivered-history entry is pruned/purged or a dead letter is explicitly discarded. The database file is restricted to mode 0600 and symbolic-link database paths are rejected, but the outbox is plaintext SQLite, not an encrypted vault. Use a trusted local filesystem, OS-level disk encryption, protected parent directory, access controls and an appropriate backup/deletion policy. Dead letters retain payloads until explicit operator action. Filesystem/disk failure can still prevent local persistence; a failed enqueue raises rather than claiming acceptance.

Feature payloads remain opt-in: register a model version's immutable feature schema with `client.register_feature_schema(schema_version=..., schema=...)`, then pass both `features={...}` and `schema_version=...` to `log_prediction`. They are validated server-side before persistence. The SDK also accepts the current lifecycle's optional `evaluation_contract_id` and `cohort_member_fingerprint` prediction bindings. Do not include secrets or direct identifiers in feature payloads.

Useful operations are `client.flush(limit=...)`, `client.buffer_status()`, `client.dead_letters()`, `client.requeue_dead_letter(queue_id)`, `client.discard_dead_letter(queue_id)`, `client.purge_delivered()` and `client.close()`. `close()` does not discard pending records. Callers should persist caller-supplied prediction IDs and label idempotency keys before attempting delivery when they need to recover from an ambiguous process/network failure.

The durable `flush` path also carries a parsed `Retry-After` delay from an exhausted HTTP retry into the outbox scheduler; the same maximum-backoff cap applies across process-level flush attempts.


## Outbox destination binding

A durable outbox database is cryptographically bound to its API URL and model identity, plus the configured workspace or a credential fingerprint. Reopening the same database for another endpoint/workspace (or another API-key identity when no workspace ID is provided) fails closed with `BufferScopeError`; it will not silently forward queued telemetry to a different tenant or server. For rotating OIDC tokens, set the stable `workspace_id`; that binding allows token refresh without changing the outbox scope. For credential rotations without a stable workspace header, provide a stable operator-managed `buffer_scope_id` (or drain the queue before changing credentials). SDK-generated queue identifiers are hashed, so arbitrary event IDs and label keys are supported without placing them in queue primary keys.


## Optional asynchronous ingestion worker

For applications that want telemetry submission moved off the prediction call, enable the background worker together with the durable outbox:

```python
client = ModelGuardClient(
    "https://modelguard.example",
    "fraud-detector",
    "v1",
    api_key="...",
    workspace_id="risk-team",
    buffer_path="./modelguard-outbox.db",
    async_ingestion=True,
    worker_batch_size=25,
)

# These calls only commit to the local durable outbox.
client.log_prediction(1, prediction_id="prediction-123")

# Wait up to the supplied timeout for pending/in-flight events to be acknowledged.
result = client.flush(timeout=10)

# Stop the worker and close its database connection.
# Any remaining records stay in the outbox for recovery on the next start.
client.close()
```

`async_ingestion=True` requires `buffer_path`. A single daemon worker drains bounded batches and is woken when an event is enqueued. The synchronous SDK remains the default. The worker does not run in the model inference call; the producer returns after the durable local transaction commits. Queue saturation still raises `BufferFullError` to the producer, so asynchronous mode does not silently drop events.

`flush(timeout=...)` waits for due pending and in-flight records to reach a terminal state (delivered or dead letter) or for the wait deadline to expire. It returns counts, including `timed_out`, and does not hide pending work. HTTP requests still have their own configured `timeout`; the flush wait timeout cannot cancel an in-progress network request. `close(timeout=...)` stops the worker and closes SQLite, but does not discard unacknowledged records or implicitly promise that they were delivered. Call `flush` first when shutdown should wait for remote acknowledgement. If the worker cannot stop within the close timeout, `close` raises `TimeoutError` and leaves the outbox connection open; call `close` again after the in-flight request has completed. The last worker exception type is available through `client.worker_error`, without exposing error text or credentials.


## Explicit ingestion backpressure

The durable outbox supports two explicit producer overflow policies:

- `backpressure_policy="reject"` (default): raise `BufferFullError` immediately when record or byte capacity is exhausted.
- `backpressure_policy="block"`: wait for capacity to become available for at most `enqueue_timeout` seconds, then raise `BufferFullError` without discarding the event.

Oversized events that cannot fit even in an empty buffer are rejected immediately, rather than waiting pointlessly. There is deliberately no silent-drop policy for prediction or label telemetry. In async mode, a blocked producer wakes the local delivery worker to make room sooner. In synchronous buffer mode, another application-owned flusher must free capacity or the enqueue wait expires.

`buffer_status()` reports pending/in-flight/dead-letter counts, queue depth, record and byte limits, available capacity, utilization percentage and the age of the oldest unfinished event. The latter is a local queue-lag signal, not a claim about server processing latency. Worker batch size remains bounded by `worker_batch_size`; the outbox has independent record and byte caps.
