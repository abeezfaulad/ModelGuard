# ModelGuard product surface and application architecture

**Status:** Proposed architecture decision  
**Scope:** Product surface, runtime boundaries, deployment shape and acceptance criteria  
**Decision:** ModelGuard is a full-stack web application with a separately usable API and SDK. It is not a static marketing website and does not require a desktop client.

## 1. Product form

ModelGuard will ship as one product with three supported interfaces:

1. **Web console** — the primary human interface for workspaces, model registry, monitoring, investigations, retraining, validation, deployment approvals, alerts and audit history.
2. **Versioned REST API** — the stable integration and automation interface used by the console, external systems and deployment adapters.
3. **Python SDK** — a thin, optional client for registering external model identities and versions, recording prediction events and attaching delayed labels. Integrating ModelGuard must not require moving or wrapping the model's inference runtime.

A public product/documentation site may be added, but it is separate from the operational console. A native desktop application is not in the initial scope; the web console must remain responsive and usable on laptop and tablet-sized screens.

## 2. Logical architecture

```text
External models / pipelines
    |  Python SDK or REST ingestion
    v
ModelGuard API (FastAPI)
    |-- identity, workspace and policy enforcement
    |-- registry and event ingestion
    |-- monitoring and historical windows
    |-- evidence and investigations
    |-- retraining orchestration
    |-- candidate validation and approval
    |-- deployment adapters and rollback
    v
Storage and execution
    |-- SQLite: local/single-node profile
    |-- PostgreSQL: multi-user/self-hosted profile
    |-- optional MLflow: experiment tracking
    |-- local worker first; bounded, resource-aware jobs
    ^
    | versioned API
Next.js / TypeScript web console
```

The diagram describes intended boundaries, not a claim that every service or workflow is implemented today.

## 3. Frontend architecture

- Next.js and TypeScript for the web console.
- Tailwind CSS for a consistent, accessible design system.
- Recharts for time-series and distribution visualizations.
- Typed API client generated from or checked against the FastAPI OpenAPI contract.
- Server-side authorization and workspace scoping remain authoritative; hiding a control in the UI is never an authorization boundary.
- Dashboard pages are workflow surfaces, not static metric cards:
  - Overview
  - Model registry and versions
  - Monitoring, drift and performance
  - Investigations and evidence
  - Retraining and experiment tracking
  - Candidate validation and approval
  - Deployment, rollout and rollback
  - Alerts, audit and settings

The console must display evidence freshness, sample sufficiency, uncertainty and explicit unknown states. Drift alone must never be rendered as proof of model degradation.

## 4. Backend and integration boundaries

- Keep the Python core CPU-friendly and framework-independent.
- FastAPI is an optional serving layer, not a requirement for local library use.
- SDK and REST ingestion share one validated event contract and idempotency semantics.
- Model identity and immutable version identity must accompany every prediction event.
- Default ingestion stores predictions and privacy-safe summaries, not raw feature vectors or secrets.
- Feature capture must be opt-in, schema-aware, redactable and governed by retention controls.
- Monitoring, evidence correlation and policy evaluation are distinct from retraining authorization.
- Candidate validation eligibility is distinct from human deployment approval.
- Deployment adapters must support explicit authorization, health checks and exact rollback; adapters must not silently promote candidates.

## 5. Authentication and workspace isolation

The current OIDC work is a bearer access-token verification foundation, not a browser sign-in implementation. Do not describe it as a completed browser login.

Before the console is exposed to users, implement a browser-compatible OIDC authorization-code flow with PKCE through a trusted server-side session boundary, secure and HttpOnly cookies, CSRF protection, session expiry and logout/revocation handling. Do not store provider access tokens in browser local storage.

Every API operation must enforce workspace membership and role permissions on the server. The frontend must never choose a workspace in a way that bypasses server-side membership checks. Keep machine API credentials separate from human browser sessions.

## 6. Deployment profiles

### Local development
- One API process, local SQLite database and local worker.
- CPU-only operation and minimal required dependencies.
- Bind to localhost by default.

### Self-hosted single-node
- Docker Compose for the API, web console, worker and persistent volumes.
- Explicit secrets/configuration, health checks, migrations, backup and restore procedures.
- SQLite only where the documented single-node concurrency and recovery guarantees are sufficient.

### Self-hosted multi-user
- PostgreSQL for concurrent multi-user workloads.
- Separate worker execution and resource limits.
- Workspace isolation, audit export, backup/restore drills and operational monitoring.

### Cloud
- Consider only after self-hosted isolation, upgrade, recovery and scale qualification.
- Preserve the same API, SDK and model-adapter contracts.

## 7. Dependency-ordered implementation plan

1. Complete and independently review the existing registry, ingestion, monitoring, investigation and identity PR chain.
2. Qualify API contracts, authorization, historical monitoring, evidence provenance, concurrency, idempotency and recovery.
3. Implement controlled retraining, experiment tracking and resource limits.
4. Implement candidate-vs-champion validation and fail-closed policy gates.
5. Implement explicit human approval, staged rollout, health checks and exact rollback.
6. Freeze the first stable console-facing API contracts; add browser OIDC sessions and CSRF-safe authentication.
7. Build the Next.js console around real API workflows, beginning with registry → monitoring → investigation.
8. Add Docker Compose, PostgreSQL profile, migrations, backups, restore drills and operator documentation.
9. Qualify cloud deployment only after the self-hosted profile passes security and reliability gates.

## 8. Acceptance criteria for the web console

- A user can register an already-deployed external model and an immutable version without changing its inference runtime.
- A user can inspect prediction ingestion and delayed-label status with timestamps and event provenance.
- Monitoring views show historical windows, baselines, sample sufficiency and uncertainty; missing labels are not presented as healthy.
- A drift warning opens an investigation and never starts retraining by itself.
- Investigations link to persisted evidence, policies, model/version and time windows.
- Retraining is an explicit, reproducible, policy-controlled operation with resource limits.
- Candidate validation fails closed on missing, invalid or non-finite evidence.
- Validation eligibility does not deploy a candidate; deployment requires the configured human approval.
- A staged rollout exposes health evidence and rollback restores the exact prior artifact/version/configuration.
- Browser and API authorization enforce workspace isolation on every server-side operation.
- The complete workflow is testable through API/integration tests, browser-level tests and a documented self-hosted deployment.

## 9. Explicit non-goals for the first web release

- Requiring models to move into ModelGuard's runtime.
- Making a desktop wrapper a prerequisite.
- Automatically retraining or deploying from drift alerts.
- Storing raw sensitive feature payloads by default.
- Claiming distributed scale or cloud readiness from a single-node SQLite deployment.
- Building decorative dashboard pages that are not backed by real, authorized workflows.
