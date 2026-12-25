# Notification delivery reliability and security

## Persistence boundary

For file-backed SQLite deployments, the event store and notification service share the same database file. Investigation evaluation writes the investigation, warning/degraded alert, hash-linked audit event and eligible notification outbox rows through one event-store connection and one transaction. The notification service does not enqueue the same intent afterward through a second connection.

The transaction is all-or-nothing. The qualification suite injects SQLite trigger failures at each insert boundary (investigation, alert, audit and outbox) and verifies no partial records remain. It also verifies:

- recovery after constructing a fresh API and notification-service instance against the same database;
- identical replay does not duplicate the investigation, alert, audit event or outbox delivery;
- eight concurrent independent event-store connections replaying the same investigation create one logical alert, one audit event and one outbox intent;
- workspace-scoped destination selection and existing worker lease fencing.

This guarantee requires a file-backed database shared by the API event store and notification service. Separate in-memory SQLite connections are isolated databases and are not a supported multi-connection durability configuration.

## Delivery semantics

The outbox is **at-least-once**, not exactly-once. A remote endpoint may receive a webhook and the sender may lose the response before recording success. Receivers should deduplicate using the stable delivery ID. Retry/backoff and maximum-attempt policy are persisted with each delivery intent. Lease tokens fence stale workers from completing or rescheduling a delivery after another worker has acquired a newer lease.

Destination disablement/deletion prevents future delivery through the destination safeguards; it cannot retract a webhook already accepted by a remote receiver. A retry after an ambiguous network outcome may deliver the same logical notification again.

## Webhook endpoint security

- Destination configuration is workspace-scoped and secrets are encrypted at rest.
- URL validation rejects unsupported schemes, embedded credentials, query strings and fragments, and enforces configured host allowlists.
- DNS results are checked against non-public address ranges. The selected vetted address is pinned to the actual HTTPS socket connection, while the original hostname remains the TLS SNI and certificate-validation name. The sender does not perform a second independent hostname resolution for the connection.
- Redirects and proxy tunneling are disabled for webhook delivery.
- Response size and network timeouts are bounded.
- Persisted error categories are fixed and non-sensitive; transport exception text and secret-bearing endpoint details are not stored in delivery failure records.

These controls reduce DNS-rebinding/SSRF and secret-leak risks. They do not make arbitrary user-provided endpoints safe without a correctly configured allowlist and a secured deployment network.

## Operator configuration

Set:

- `MODELGUARD_DATABASE` to a persistent file-backed SQLite path shared by the API and notification worker;
- `MODELGUARD_NOTIFICATION_ENCRYPTION_KEY` to a stable secret key from a secret manager;
- `MODELGUARD_WEBHOOK_ALLOWED_HOSTS` to the exact hostnames that may receive outbound notifications;
- worker poll, timeout and retry settings according to the deployment's operational budget.

Back up the database and encryption key together. Losing the encryption key makes stored destination secrets unreadable; restoring the database without the matching key does not restore webhook delivery capability.
