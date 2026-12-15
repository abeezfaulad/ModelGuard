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

Each request body is serialized once and reused unchanged across attempts. This preserves the prediction event identifier when an ingestion request is retried, allowing the server's idempotency contract to deduplicate a response-lost retry. The SDK does not create a background queue, persist events locally, or guarantee delivery after process termination.

## Operational guidance

- Keep retries disabled or very small on latency-sensitive inference paths.
- Prefer sending telemetry after inference or from a separate worker owned by the application.
- Set an explicit timeout and retry budget based on the application's latency budget.
- Treat a final exception as an observable delivery failure; do not silently discard it.
- Never put raw sensitive feature payloads into telemetry merely to improve retry behavior.

This feature is not offline buffering, durable delivery, asynchronous batching, or backpressure. Those require a separately designed bounded queue and explicit shutdown/replay semantics.


## Transport and authentication hardening

The SDK validates the base URL structure before sending credentials. Remote endpoints must use HTTPS. Plain HTTP is allowed only for loopback development hosts such as `localhost`, `*.localhost`, and loopback IP addresses. URLs containing user information, query strings, fragments or invalid ports are rejected. Configure `workspace_id` to send the `X-ModelGuard-Workspace` header; this is required when the bearer value is an OIDC access token and also lets API-key clients detect a workspace mismatch. ModelGuard still derives API-key workspace authority from the credential, never from this header.

Default HTTP exceptions expose only the status code; server-controlled response bodies are not copied into exception messages. Retry configuration rejects non-numeric and non-finite timeout/backoff values. `Retry-After` accepts both delta-seconds and HTTP-date values; delays are clamped to `max_retry_backoff`.

## Idempotency across application-level replays

Within one request retry loop, the SDK serializes the payload once and reuses the exact bytes. For application-level prediction replay, persist and pass the same `prediction_id` together with the same prediction content and timestamp. When `event_id` is omitted it defaults to `prediction_id`, allowing the server's existing event-id replay check to recognize the request. When explicitly supplied, persist and reuse that event ID too.

For delayed labels, `log_label` returns an `idempotency_key`. Persist that key and pass it again when replaying the same label delivery. The API stores that key with the label revision and treats an exact replay as a no-op even if a later correction has since arrived. Reusing a key with different label content returns HTTP 409. A new correction must use a new key. Legacy API callers may omit the key and retain the previous exact-latest-duplicate behavior.

The idempotency key is not a delivery receipt. A caller may consider telemetry durably accepted only after the API returns success. This SDK remains synchronous and does not buffer events across process termination.


For a replay after an ambiguous network failure, generate and persist the event identifier/idempotency key **before** the first send, then pass the same identifier and exactly the same payload (including timestamps and source) on every later attempt. An automatically generated key is returned only after a successful API response, so it cannot be recovered from a call that ends in a transport exception.
