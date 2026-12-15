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
