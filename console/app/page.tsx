"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

type Model = { model_id: string; display_name?: string; created_at?: string };
type ApiResult = { models?: Model[]; valid?: boolean; detail?: string; [key: string]: unknown };

const api = async (path: string, key: string, workspace: string, init: RequestInit = {}) => {
  const response = await fetch(`/backend${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${key}`,
      "X-ModelGuard-Workspace": workspace,
      ...init.headers,
    },
    cache: "no-store",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data as ApiResult;
};

export default function Home() {
  const [key, setKey] = useState("");
  const [workspace, setWorkspace] = useState("default");
  const [connected, setConnected] = useState(false);
  const [models, setModels] = useState<Model[]>([]);
  const [auditValid, setAuditValid] = useState<boolean | null>(null);
  const [status, setStatus] = useState("Connect an API key to inspect your workspace.");
  const [busy, setBusy] = useState(false);
  const [modelId, setModelId] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [retentionPayload, setRetentionPayload] = useState(JSON.stringify({data_class:"prediction_events",policy_version:"v1",retention_days:90,enabled:true},null,2));
  const [retrainingPayload, setRetrainingPayload] = useState(JSON.stringify({request_id:"request-001",model_id:"risk",model_version:"1",investigation_id:"investigation-id"},null,2));
  const [approvalRequestId, setApprovalRequestId] = useState("request-001");
  const [approvalReason, setApprovalReason] = useState("");
  const [approverKey, setApproverKey] = useState("");
  const [evaluationContractPayload, setEvaluationContractPayload] = useState(JSON.stringify({
    contract_id: "production-v1",
    contract: {
      schema_version: 1,
      task: {kind: "binary_classification", metric: "accuracy", label_definition: "ground-truth binary outcome", positive_label: "1"},
      input: {schema_fingerprint: "sha256:" + "1".repeat(64), preprocessing_fingerprint: "sha256:" + "2".repeat(64)},
      population: {definition_fingerprint: "sha256:" + "3".repeat(64), sampling_fingerprint: "sha256:" + "4".repeat(64)},
      evaluation: {protocol_version: "v1", exclusions_fingerprint: "sha256:" + "5".repeat(64), aggregation: "per_observation"}
    }
  }, null, 2));
  const [evaluationRunPayload, setEvaluationRunPayload] = useState(JSON.stringify({
    run_id: "incumbent-run-001", model_version: "1", contract_id: "production-v1",
    performance_kind: "classification", window_start: "2026-12-01T00:00:00Z",
    window_end: "2026-12-08T00:00:00Z", labels_as_of: "2026-12-15T00:00:00Z",
    minimum_sample_size: 100,
    execution_attestation: {
      key_id: "operator-provisioned-evaluator-key",
      signature: "base64-ed25519-signature",
      evaluator_version: "1.0.0",
      evaluator_image_digest: "sha256:" + "a".repeat(64)
    }
  }, null, 2));
  const [candidatePayload, setCandidatePayload] = useState(JSON.stringify({
    candidate_id:"risk-v2",model_id:"risk",incumbent_run_id:"incumbent-run-001",
    candidate_run_id:"candidate-run-001",constraints:{accuracy:{minimum:0.85,max_regression:0.01}},
    minimum_sample_size:100,temporal_policy:"independent_pairs",confidence:0.95,bootstrap_resamples:2000
  },null,2));
  const [canaryPayload, setCanaryPayload] = useState(JSON.stringify({
    deployment_id:"deployment-001",model_id:"risk",model_version:"2",
    window_start:"2026-12-25T00:00:00Z",window_end:"2026-12-25T01:00:00Z",
    minimum_requests:100,maximum_error_rate:0.02,maximum_p95_latency_ms:300,
    maximum_regression:0.02,requests:1000,errors:0,p95_latency_ms:150,regression:0,
    telemetry_attestation:{
      key_id:"operator-provisioned-canary-key",signature:"base64-ed25519-signature",
      agent_version:"1.0.0",agent_image_digest:"sha256:" + "b".repeat(64)
    }
  },null,2));
  const [operationBusy, setOperationBusy] = useState("");
  const [operationResult, setOperationResult] = useState<{title:string;data:unknown}|null>(null);
  const [artifactFile, setArtifactFile] = useState<File | null>(null);
  const [artifactVersion, setArtifactVersion] = useState("2");
  const [deploymentApprovalPayload, setDeploymentApprovalPayload] = useState(JSON.stringify({
    candidate_id: "risk-v2", model_id: "risk", model_version: "2",
    canary_deployment_id: "deployment-001", reason: "trusted candidate evaluation and signed canary passed"
  }, null, 2));
  const [deploymentPromotionPayload, setDeploymentPromotionPayload] = useState(JSON.stringify({
    model_id: "risk", model_version: "2", approval_id: "approval-id-from-previous-step"
  }, null, 2));
  const [rollbackReason, setRollbackReason] = useState("Rollback after verified post-deployment regression");
  const [monitorModelId, setMonitorModelId] = useState("risk");
  const [monitorVersion, setMonitorVersion] = useState("1");
  const [monitorStart, setMonitorStart] = useState(() => new Date(Date.now() - 7 * 86400000).toISOString());
  const [monitorEnd, setMonitorEnd] = useState(() => new Date().toISOString());
  const [labelsAsOf, setLabelsAsOf] = useState(() => new Date().toISOString());
  const [minimumSamples, setMinimumSamples] = useState("30");
  const [monitorBusy, setMonitorBusy] = useState(false);
  const [monitorResults, setMonitorResults] = useState<Record<string, unknown> | null>(null);
  const [investigationResults, setInvestigationResults] = useState<unknown>(null);
  const [auditEvents, setAuditEvents] = useState<unknown>(null);
  const [deploymentAuditEvents, setDeploymentAuditEvents] = useState<unknown>(null);
  const [alertResults, setAlertResults] = useState<unknown>(null);
  const [alertId, setAlertId] = useState("");
  const [notificationDestinations, setNotificationDestinations] = useState<unknown>(null);
  const [notificationDeliveries, setNotificationDeliveries] = useState<unknown>(null);
  const [notificationPayload, setNotificationPayload] = useState(JSON.stringify({destination_id:"ops-primary",name:"Operations webhook",endpoint_url:"https://hooks.example.com/modelguard",secret:"replace-with-random-secret-value",enabled:true,minimum_severity:"warning",max_attempts:5,backoff_seconds:30},null,2));
  const [notificationDeliveryId, setNotificationDeliveryId] = useState("");
  const [investigationPayload, setInvestigationPayload] = useState(JSON.stringify({
    investigation_id: "investigation-001", model_id: "risk", model_version: "1",
    policy_id: "production", policy_version: "1", profile_id: "production-reference",
    contract_id: "production-v1", performance_kind: "classification", window_start: "2026-12-01T00:00:00Z",
    window_end: "2026-12-08T00:00:00Z", labels_as_of: "2026-12-15T00:00:00Z",
    current_features: {}
  }, null, 2));

  const refresh = useCallback(async () => {
    if (!key) return;
    setBusy(true);
    try {
      const [registry, audit] = await Promise.all([
        api("/api/v1/models", key, workspace),
        api("/api/v1/security/audit/verify", key, workspace),
      ]);
      setModels(registry.models || []);
      setAuditValid(Boolean(audit.valid));
      setConnected(true);
      setStatus("Connected. Registry and security audit endpoints responded.");
    } catch (error) {
      setConnected(false);
      setStatus(error instanceof Error ? error.message : "Unable to connect.");
    } finally {
      setBusy(false);
    }
  }, [key, workspace]);

  useEffect(() => {
    if (key.length >= 32) void refresh();
  }, [key, workspace, refresh]);

  const runJsonOperation = async (title: string, path: string, raw: string, requestKey = key) => {
    setOperationBusy(title);
    setOperationResult(null);
    try {
      const body: unknown = JSON.parse(raw);
      if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Request body must be a JSON object.");
      const response = await api(path, requestKey, workspace, { method: "POST", body: JSON.stringify(body) });
      setOperationResult({title,data:response});
      setStatus(`${title} completed. Review the API evidence below.`);
    } catch (error) {
      setOperationResult({title: `${title} failed`, data:{error:error instanceof Error ? error.message : "Request failed"}});
    } finally { setOperationBusy(""); }
  };

  const uploadDeploymentArtifact = async () => {
    if (!artifactFile || !key) return;
    setOperationBusy("Upload deployment artifact");
    setOperationResult(null);
    try {
      const response = await fetch(
        `/backend/api/v1/models/${encodeURIComponent(monitorModelId)}/versions/${encodeURIComponent(artifactVersion)}/artifact`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${key}`,
            "X-ModelGuard-Workspace": workspace,
            "Content-Type": "application/octet-stream",
          },
          body: artifactFile,
          cache: "no-store",
        },
      );
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Upload failed (${response.status})`);
      setOperationResult({title:"Register deployment artifact",data});
      setStatus("Artifact registered and SHA-256 verified. This creates a local artifact pointer, not a live serving switch.");
    } catch (error) {
      setOperationResult({title:"Register deployment artifact failed",data:{error:error instanceof Error ? error.message : "Upload failed"}});
    } finally {
      setOperationBusy("");
    }
  };

  const loadDeploymentState = async () => {
    setOperationBusy("Load deployment state");
    try {
      const result = await api(
        `/api/v1/lifecycle/deployments/${encodeURIComponent(monitorModelId)}`,
        key, workspace,
      );
      setOperationResult({title:"Deployment state",data:result});
    } catch (error) {
      setOperationResult({title:"Load deployment state failed",data:{error:error instanceof Error ? error.message : "Request failed"}});
    } finally {
      setOperationBusy("");
    }
  };

  const loadDeploymentAudit = async () => {
    setOperationBusy("Load deployment audit");
    try {
      const result = await api(
        `/api/v1/lifecycle/deployments/${encodeURIComponent(monitorModelId)}/audit`,
        key, workspace,
      );
      setDeploymentAuditEvents(result.events ?? result);
      setOperationResult({title:"Deployment audit",data:result});
    } catch (error) {
      setOperationResult({title:"Load deployment audit failed",data:{error:error instanceof Error ? error.message : "Request failed"}});
    } finally {
      setOperationBusy("");
    }
  };


  const applyRetention = async () => {
    try {
      const policy = JSON.parse(retentionPayload) as {data_class?:string;policy_version?:string};
      await runJsonOperation("Apply retention policy","/api/v1/retention/apply",JSON.stringify({
        data_class: policy.data_class, policy_version: policy.policy_version,
      }));
    } catch (error) {
      setOperationResult({title:"Apply retention policy failed",data:{error:error instanceof Error ? error.message : "Invalid policy JSON"}});
    }
  };

  const createModel = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    try {
      await api("/api/v1/models", key, workspace, {
        method: "POST",
        body: JSON.stringify({ model_id: modelId, display_name: displayName }),
      });
      setModelId("");
      setDisplayName("");
      setStatus("Model registered.");
      await refresh();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Registration failed.");
    } finally {
      setBusy(false);
    }
  };

  const countLabel = useMemo(() => new Intl.NumberFormat().format(models.length), [models.length]);

  const monitoringBase = () => `/api/v1/models/${encodeURIComponent(monitorModelId)}/versions/${encodeURIComponent(monitorVersion)}`;
  const runMonitoring = async () => {
    if (!connected || !monitorModelId.trim() || !monitorVersion.trim()) return;
    setMonitorBusy(true);
    setMonitorResults(null);
    const query = new URLSearchParams({
      start: monitorStart, end: monitorEnd, labels_as_of: labelsAsOf,
      min_samples: minimumSamples,
    }).toString();
    const base = monitoringBase();
    const requests: Record<string, Promise<ApiResult>> = {
      classification: api(`${base}/monitoring/performance?${query}`, key, workspace),
      regression: api(`${base}/monitoring/regression?${query}`, key, workspace),
      confidence: api(`${base}/monitoring/confidence?${query}`, key, workspace),
      operations: api(`${base}/monitoring/operations?${new URLSearchParams({
        start: monitorStart, end: monitorEnd, min_events: minimumSamples,
      }).toString()}`, key, workspace),
    };
    const settled = await Promise.all(Object.entries(requests).map(async ([name, request]) => {
      try { return [name, await request] as const; }
      catch (error) { return [name, { error: error instanceof Error ? error.message : "Request failed" }] as const; }
    }));
    setMonitorResults(Object.fromEntries(settled));
    setMonitorBusy(false);
  };

  const loadInvestigationHistory = async () => {
    if (!connected || !monitorModelId.trim() || !monitorVersion.trim()) return;
    setMonitorBusy(true);
    try {
      const data = await api(`${monitoringBase()}/investigations`, key, workspace);
      setInvestigationResults(data);
    } catch (error) {
      setInvestigationResults({ error: error instanceof Error ? error.message : "Request failed" });
    } finally { setMonitorBusy(false); }
  };

  const loadModelAudit = async () => {
    if (!connected || !monitorModelId.trim() || !monitorVersion.trim()) return;
    setMonitorBusy(true);
    try {
      const data = await api(`${monitoringBase()}/audit?limit=100`, key, workspace);
      setAuditEvents(data);
    } catch (error) {
      setAuditEvents({ error: error instanceof Error ? error.message : "Request failed" });
    } finally { setMonitorBusy(false); }
  };


  const loadNotificationDestinations = async () => {
    try { setNotificationDestinations(await api("/api/v1/notifications/destinations", key, workspace)); }
    catch (error) { setNotificationDestinations({error:error instanceof Error ? error.message : "Request failed"}); }
  };
  const loadNotificationDeliveries = async () => {
    try { setNotificationDeliveries(await api("/api/v1/notifications/deliveries?limit=100", key, workspace)); }
    catch (error) { setNotificationDeliveries({error:error instanceof Error ? error.message : "Request failed"}); }
  };
  const createNotificationDestination = async () => {
    try {
      const payload = JSON.parse(notificationPayload);
      await api("/api/v1/notifications/destinations", key, workspace, {method:"POST",body:JSON.stringify(payload)});
      setStatus("Destination created. Its secret is encrypted and will not be shown again.");
      await loadNotificationDestinations();
    } catch (error) { setStatus(error instanceof Error ? error.message : "Destination creation failed."); }
  };
  const retryNotificationDelivery = async () => {
    try {
      await api("/api/v1/notifications/deliveries/" + encodeURIComponent(notificationDeliveryId) + "/retry", key, workspace, {method:"POST"});
      setNotificationDeliveryId("");
      await loadNotificationDeliveries();
      setStatus("Delivery returned to the outbox.");
    } catch (error) { setStatus(error instanceof Error ? error.message : "Retry failed."); }
  };

  const loadAlerts = async () => {
    if (!connected || !monitorModelId.trim() || !monitorVersion.trim()) return;
    setMonitorBusy(true);
    try {
      const data = await api(`${monitoringBase()}/alerts?limit=100`, key, workspace);
      setAlertResults(data);
    } catch (error) {
      setAlertResults({ error: error instanceof Error ? error.message : "Request failed" });
    } finally { setMonitorBusy(false); }
  };

  const acknowledgeAlert = async () => {
    if (!connected || !alertId.trim()) return;
    setMonitorBusy(true);
    try {
      await api(`${monitoringBase()}/alerts/${encodeURIComponent(alertId)}/acknowledge`, key, workspace, { method: "POST" });
      setAlertId("");
      await loadAlerts();
      setStatus("Alert acknowledged and audit event recorded.");
    } catch (error) {
      setAlertResults({ error: error instanceof Error ? error.message : "Acknowledgement failed" });
      setMonitorBusy(false);
    }
  };

  return (
    <main className="shell">
      <aside className="sidebar">
        <div className="brand"><span className="brand-mark">M</span><span>modelguard</span></div>
        <div className="workspace-label">WORKSPACE</div>
        <div className="workspace-pill"><span className="dot" />{workspace}</div>
        <nav className="nav">
          <a className="active" href="#overview">Overview</a>
          <a href="#registry">Model registry</a>
          <a href="#monitoring">Monitoring</a>
          <a href="#investigations">Investigations</a>
          <a href="#alerts">Alerts</a>
          <a href="#notifications">Notifications</a>
          <a href="#retention">Data retention</a>
          <a href="#lifecycle">Lifecycle gates</a>
          <a href="#governance">Governance</a>
        </nav>
        <div className="sidebar-bottom">
          <div className="tiny-label">DEPLOYMENT</div>
          <div className="deployment-state"><span className="dot" />Local API</div>
          <p>Self-hosted control plane</p>
        </div>
      </aside>

      <section className="main">
        <header className="topbar">
          <div><div className="eyebrow">MODEL RELIABILITY / CONTROL PLANE</div><h1>Overview</h1></div>
          <div className="connection"><span className={connected ? "dot" : "dot muted"} />{connected ? "API connected" : "Not connected"}</div>
        </header>

        <section className="connect panel">
          <div className="panel-heading"><div><div className="eyebrow">ACCESS</div><h2>Connect to your ModelGuard API</h2></div><span className="lock">PRIVATE SESSION</span></div>
          <div className="connect-fields">
            <label>Workspace<input value={workspace} onChange={e => setWorkspace(e.target.value)} placeholder="default" /></label>
            <label className="key-field">API key<input type="password" value={key} onChange={e => setKey(e.target.value)} placeholder="Paste a workspace API key" autoComplete="off" /></label>
            <button onClick={() => void refresh()} disabled={busy || key.length < 32}>{busy ? "Checking…" : "Connect"}</button>
          </div>
          <p className="status-line">{status}</p>
          <p className="privacy-note">The key stays in page memory only; it is not saved to local storage. Refreshing this page clears it.</p>
        </section>

        <section id="overview" className="metrics">
          <article className="metric panel"><div className="metric-top">REGISTERED MODELS <span>01</span></div><strong>{countLabel}</strong><p>Models visible in this workspace</p></article>
          <article className="metric panel"><div className="metric-top">AUDIT INTEGRITY <span>02</span></div><strong className="metric-word">{auditValid === null ? "—" : auditValid ? "Verified" : "Failed"}</strong><p>{auditValid === null ? "Connect to verify the audit chain" : auditValid ? "Hash chain check passed" : "Integrity check requires attention"}</p></article>
          <article className="metric panel"><div className="metric-top">LIFECYCLE SAFETY <span>03</span></div><strong className="metric-word">Gated</strong><p>Validation and deployment remain explicit operations</p></article>
        </section>

        <section className="content-grid">
          <article id="registry" className="panel registry">
            <div className="panel-heading"><div><div className="eyebrow">INVENTORY</div><h2>Model registry</h2></div><button className="quiet" onClick={() => void refresh()} disabled={!key || busy}>Refresh</button></div>
            <form className="register-form" onSubmit={createModel}>
              <label>Model ID<input required value={modelId} onChange={e => setModelId(e.target.value)} placeholder="risk-classifier" /></label>
              <label>Display name<input required value={displayName} onChange={e => setDisplayName(e.target.value)} placeholder="Risk classifier" /></label>
              <button type="submit" disabled={!connected || busy}>Register model</button>
            </form>
            <div className="table-head"><span>MODEL</span><span>IDENTIFIER</span><span>STATE</span></div>
            {models.length === 0 ? <div className="empty">No models returned. Connect to an existing workspace or register your first model.</div> :
              models.map(model => <div className="model-row" key={model.model_id}><span>{model.display_name || model.model_id}</span><code>{model.model_id}</code><span className="state-tag">Registered</span></div>)}
          </article>

          <article id="governance" className="panel governance">
            <div className="eyebrow">CONTROL PRINCIPLES</div><h2>Evidence before action.</h2>
            <p>Monitoring signals inform investigations. They do not independently authorize retraining or deployment.</p>
            <div className="principle"><span>01</span><div><b>Investigate</b><small>Correlate drift, performance and operational evidence.</small></div></div>
            <div className="principle"><span>02</span><div><b>Validate</b><small>Compare candidates with the current champion.</small></div></div>
            <div className="principle"><span>03</span><div><b>Approve</b><small>Require an authorized human decision before promotion.</small></div></div>
            <div className="principle"><span>04</span><div><b>Recover</b><small>Verify health and preserve exact rollback artifacts.</small></div></div>
          </article>
        </section>


        <section id="monitoring" className="panel operation-panel">
          <div className="eyebrow">OBSERVABILITY / HISTORICAL EVIDENCE</div><h2>Model monitoring</h2>
          <p className="section-copy">Query persisted prediction, delayed-label and operational windows. Evaluation uses an explicit closed time window and labels-as-of cutoff; insufficient evidence is shown as such, never as a healthy result.</p>
          <div className="monitor-grid">
            <label>Model ID<input value={monitorModelId} onChange={e=>setMonitorModelId(e.target.value)} placeholder="risk-classifier" /></label>
            <label>Model version<input value={monitorVersion} onChange={e=>setMonitorVersion(e.target.value)} placeholder="1" /></label>
            <label>Window start (ISO 8601)<input value={monitorStart} onChange={e=>setMonitorStart(e.target.value)} /></label>
            <label>Window end, exclusive (ISO 8601)<input value={monitorEnd} onChange={e=>setMonitorEnd(e.target.value)} /></label>
            <label>Labels known as of (ISO 8601)<input value={labelsAsOf} onChange={e=>setLabelsAsOf(e.target.value)} /></label>
            <label>Minimum samples / events<input type="number" min="1" max="10000" value={minimumSamples} onChange={e=>setMinimumSamples(e.target.value)} /></label>
          </div>
          <div className="action-row">
            <button disabled={!connected || monitorBusy || !monitorModelId.trim() || !monitorVersion.trim()} onClick={()=>void runMonitoring()}>{monitorBusy ? "Loading…" : "Run monitoring queries"}</button>
            <button className="quiet" disabled={!connected || monitorBusy} onClick={()=>void loadInvestigationHistory()}>Load investigations</button>
            <button className="quiet" disabled={!connected || monitorBusy} onClick={()=>void loadModelAudit()}>Load model audit</button>
          </div>
          {monitorResults && <div className="evidence-output"><div className="subsection-heading"><h3>Monitoring evidence</h3><span className="privacy-note">Each endpoint reports its own evidence status.</span></div><pre>{JSON.stringify(monitorResults,null,2)}</pre></div>}
          {investigationResults !== null && <div className="evidence-output"><h3>Investigation history</h3><pre>{JSON.stringify(investigationResults,null,2)}</pre></div>}
          {auditEvents !== null && <div className="evidence-output"><h3>Model audit history</h3><pre>{JSON.stringify(auditEvents,null,2)}</pre></div>}
        </section>

        <section id="alerts" className="panel operation-panel">
          <div className="eyebrow">ALERT CENTER / HUMAN ACKNOWLEDGEMENT</div><h2>Investigation alerts</h2>
          <p className="section-copy">Warnings and degraded investigation outcomes create durable, model-version-scoped alerts. Insufficient evidence does not create a healthy or failure alert. Acknowledgement is an auditable operator action; it does not resolve the underlying condition.</p>
          <div className="action-row">
            <button disabled={!connected || monitorBusy} onClick={()=>void loadAlerts()}>{monitorBusy ? "Loading…" : "Load alerts"}</button>
          </div>
          {alertResults !== null && <div className="evidence-output"><h3>Alert events</h3><pre>{JSON.stringify(alertResults,null,2)}</pre></div>}
          <div className="monitor-grid">
            <label>Alert ID to acknowledge<input value={alertId} onChange={e=>setAlertId(e.target.value)} placeholder="alert identifier" /></label>
          </div>
          <button disabled={!connected || monitorBusy || !alertId.trim()} onClick={()=>void acknowledgeAlert()}>Acknowledge alert</button>
          <p className="privacy-note">Acknowledgement is idempotent for the same actor. A different actor cannot overwrite an existing acknowledgement.</p>
        </section>


        <section id="notifications" className="panel operation-panel">
          <div className="eyebrow">DELIVERY / WORKSPACE ROUTING</div><h2>Notification destinations</h2>
          <p className="section-copy">Configure HTTPS webhooks on deployment-allowlisted hosts. Credentials are encrypted at rest and never returned. Configuration does not send a test request; a separate supervised worker performs delivery.</p>
          <label>Destination configuration (JSON)<textarea rows={9} value={notificationPayload} onChange={e=>setNotificationPayload(e.target.value)} /></label>
          <div className="action-row">
            <button disabled={!connected} onClick={()=>void createNotificationDestination()}>Create destination</button>
            <button className="quiet" disabled={!connected} onClick={()=>void loadNotificationDestinations()}>Load destinations</button>
            <button className="quiet" disabled={!connected} onClick={()=>void loadNotificationDeliveries()}>Load delivery history</button>
          </div>
          {notificationDestinations !== null && <div className="evidence-output"><h3>Destinations (secrets omitted)</h3><pre>{JSON.stringify(notificationDestinations,null,2)}</pre></div>}
          {notificationDeliveries !== null && <div className="evidence-output"><h3>Delivery receipts and failures</h3><pre>{JSON.stringify(notificationDeliveries,null,2)}</pre></div>}
          <label>Failed delivery ID to retry<input value={notificationDeliveryId} onChange={e=>setNotificationDeliveryId(e.target.value)} placeholder="delivery identifier" /></label>
          <button disabled={!connected || !notificationDeliveryId.trim()} onClick={()=>void retryNotificationDelivery()}>Retry failed delivery</button>
          <p className="privacy-note">Use the alert notify endpoint to enqueue an alert for configured destinations. The worker handles delivery and bounded retry.</p>
        </section>

        <section id="evaluation" className="panel operation-panel">
          <div className="eyebrow">EVALUATION / IMMUTABLE CONTRACTS</div><h2>Register an evaluation contract</h2>
          <p className="section-copy">Declare the task, input/preprocessing, population and evaluation protocol before collecting predictions. The contract is immutable; changing its meaning requires a new contract ID.</p>
          <label>Evaluation contract (JSON)<textarea rows={12} value={evaluationContractPayload} onChange={e=>setEvaluationContractPayload(e.target.value)} /></label>
          <button disabled={!connected || Boolean(operationBusy) || !monitorModelId.trim()} onClick={()=>void runJsonOperation("Register evaluation contract",`/api/v1/models/${encodeURIComponent(monitorModelId)}/evaluation-contracts`,evaluationContractPayload)}>Register contract for selected model</button>
          <div className="subsection-heading"><div className="eyebrow">ARTIFACT / IMMUTABLE STORAGE</div><h3>Register model-version artifacts</h3></div>
          <p className="section-copy">Upload each incumbent and candidate model artifact before creating signed evaluation runs. The evaluator signature binds the exact immutable SHA-256 artifact digest as well as the data snapshot.</p>
          <div className="monitor-grid">
            <label>Artifact model version<input value={artifactVersion} onChange={e=>setArtifactVersion(e.target.value)} /></label>
            <label>Artifact file<input type="file" onChange={e=>setArtifactFile(e.target.files?.[0] ?? null)} /></label>
          </div>
          <button disabled={!connected || Boolean(operationBusy) || !artifactFile || !artifactVersion.trim()} onClick={()=>void uploadDeploymentArtifact()}>Upload and verify artifact</button>

          <div className="subsection-heading"><div className="eyebrow">SERVER-RECOMPUTED RUN</div><h3>Persist a signed evaluation run</h3></div>
          <p className="section-copy">The API recomputes metrics from persisted predictions and delayed labels. A trusted Ed25519 evaluator attestation is required for candidate eligibility; keep the private key outside ModelGuard and submit only its signature.</p>
          <label>Evaluation run (JSON)<textarea rows={13} value={evaluationRunPayload} onChange={e=>setEvaluationRunPayload(e.target.value)} /></label>
          <button disabled={!connected || Boolean(operationBusy) || !monitorModelId.trim()} onClick={()=>void runJsonOperation("Create server-recomputed evaluation run",`/api/v1/models/${encodeURIComponent(monitorModelId)}/evaluation-runs`,evaluationRunPayload)}>Create evaluation run</button>
          <p className="privacy-note">Predictions must reference the registered contract and carry stable cohort-member fingerprints if you need matched-population comparisons. Signatures must come from an operator-provisioned trusted evaluator key.</p>
        </section>

        <section id="investigations" className="panel operation-panel">
          <div className="eyebrow">INVESTIGATION / SERVER-RECOMPUTED EVIDENCE</div><h2>Evaluate an investigation</h2>
          <p className="section-copy">The API recomputes performance, aggregate drift and operational health from one consistent persisted-data snapshot under an immutable policy. Supply the exact registered contract, policy and profile identifiers and aggregate current-feature counts; caller-supplied status claims are not accepted.</p>
          <label>Evidence evaluation request (JSON)<textarea rows={13} value={investigationPayload} onChange={e=>setInvestigationPayload(e.target.value)} /></label>
          <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Evaluate evidence-based investigation","/api/v1/investigations/evaluate",investigationPayload)}>Evaluate and persist investigation</button>
          <p className="privacy-note">A successful evaluation records evidence and a conservative decision. It does not authorize retraining, candidate promotion or deployment.</p>
        </section>

        <section id="retention" className="panel operation-panel">
          <div className="eyebrow">PRIVACY / DATA GOVERNANCE</div><h2>Retention controls</h2>
          <p className="section-copy">Create an immutable workspace policy, then apply it deliberately. Applying expiry is destructive and removes eligible records and linked labels.</p>
          <label>Policy request (JSON)<textarea rows={6} value={retentionPayload} onChange={e=>setRetentionPayload(e.target.value)} /></label>
          <div className="action-row">
            <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Create retention policy","/api/v1/retention/policies",retentionPayload)}>Create policy</button>
            <button className="quiet" disabled={!connected || Boolean(operationBusy)} onClick={()=>void applyRetention()}>Apply expiry</button>
          </div>
          <p className="privacy-note">Check workspace, data class, policy version and legal holds before applying. This is a manual operation; no scheduler is configured.</p>
        </section>

        <section id="lifecycle" className="panel operation-panel">
          <div className="eyebrow">LIFECYCLE / EXPLICIT AUTHORIZATION</div><h2>Retraining authorization</h2>
          <p className="section-copy">The API resolves persisted server-recomputed evidence and revalidates contract-bound degraded performance at approval time. Drift-only, legacy-unbound or insufficient evidence is denied. Approval records permission only; it does not start training.</p>
          <label>Authorization request (JSON)<textarea rows={8} value={retrainingPayload} onChange={e=>setRetrainingPayload(e.target.value)} /></label>
          <div className="action-row">
            <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Evaluate retraining authorization","/api/v1/lifecycle/retraining/authorize",retrainingPayload)}>Evaluate authorization</button>
          </div>
          <label>Request ID to approve<input value={approvalRequestId} onChange={e=>setApprovalRequestId(e.target.value)} /></label>
          <label>Approval reason<input value={approvalReason} onChange={e=>setApprovalReason(e.target.value)} placeholder="Explain why this retraining request is approved" /></label>
          <label>Independent approver API key<input type="password" value={approverKey} onChange={e=>setApproverKey(e.target.value)} placeholder="Use a different admin credential" autoComplete="off" /></label>
          <p className="privacy-note">The approver must be a different principal from the requester. This key is held in page memory only and is not stored.</p>
          <button disabled={!connected || Boolean(operationBusy) || !approvalRequestId.trim() || !approvalReason.trim() || approverKey.length < 32} onClick={()=>void runJsonOperation("Approve retraining request",`/api/v1/lifecycle/retraining/${encodeURIComponent(approvalRequestId)}/approve`,JSON.stringify({reason:approvalReason}),approverKey).finally(()=>setApproverKey(""))}>Approve request</button>

          <div className="subsection-heading"><div className="eyebrow">CANDIDATE EVALUATION</div><h3>Validate candidate against incumbent</h3></div>
          <p className="section-copy">Compare persisted incumbent/candidate evaluation run IDs. Both runs must have matching contract, task, time window, label cutoff and cohort, plus trusted evaluator signatures and sufficient samples. Raw caller-supplied metrics are not eligible.</p>
          <label>Candidate validation request (JSON)<textarea rows={10} value={candidatePayload} onChange={e=>setCandidatePayload(e.target.value)} /></label>
          <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Validate candidate","/api/v1/lifecycle/candidates/validate",candidatePayload)}>Run candidate validation</button>

          <div className="subsection-heading"><div className="eyebrow">ROLLOUT EVIDENCE</div><h3>Verify signed canary telemetry</h3></div>
          <p className="section-copy">The telemetry agent must sign the exact time window, metrics, thresholds, agent identity and immutable artifact SHA-256 with a workspace-trusted Ed25519 key. Unsigned operator-entered metrics are rejected.</p>
          <label>Canary check request (JSON)<textarea rows={10} value={canaryPayload} onChange={e=>setCanaryPayload(e.target.value)} /></label>
          <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Evaluate signed canary","/api/v1/lifecycle/canary/check",canaryPayload)}>Verify signed canary</button>

          <div className="subsection-heading"><div className="eyebrow">EXPLICIT RELEASE APPROVAL</div><h3>Approve candidate deployment</h3></div>
          <label>Deployment approval (JSON)<textarea rows={6} value={deploymentApprovalPayload} onChange={e=>setDeploymentApprovalPayload(e.target.value)} /></label>
          <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Approve candidate deployment","/api/v1/lifecycle/deployments/approve",deploymentApprovalPayload)}>Approve deployment</button>

          <div className="subsection-heading"><div className="eyebrow">PROMOTION / RECOVERY</div><h3>Promote or roll back local artifact pointer</h3></div>
          <label>Promotion request (JSON)<textarea rows={5} value={deploymentPromotionPayload} onChange={e=>setDeploymentPromotionPayload(e.target.value)} /></label>
          <div className="action-row">
            <button disabled={!connected || Boolean(operationBusy)} onClick={()=>void runJsonOperation("Promote candidate artifact pointer","/api/v1/lifecycle/deployments/promote",deploymentPromotionPayload)}>Promote approved artifact</button>
            <button className="quiet" disabled={!connected || Boolean(operationBusy)} onClick={()=>void loadDeploymentState()}>Load current deployment</button>
            <button className="quiet" disabled={!connected || Boolean(operationBusy)} onClick={()=>void loadDeploymentAudit()}>Load deployment audit</button>
          </div>
          <label>Rollback reason<input value={rollbackReason} onChange={e=>setRollbackReason(e.target.value)} /></label>
          <button className="quiet" disabled={!connected || Boolean(operationBusy) || !rollbackReason.trim()} onClick={()=>void runJsonOperation("Rollback deployment artifact pointer",`/api/v1/lifecycle/deployments/${encodeURIComponent(monitorModelId)}/rollback`,JSON.stringify({reason:rollbackReason}))}>Rollback to previous artifact</button>
          {deploymentAuditEvents !== null && <div className="evidence-output"><h3>Deployment audit history</h3><pre>{JSON.stringify(deploymentAuditEvents,null,2)}</pre></div>}
          <p className="privacy-note">These operations update a workspace-isolated local artifact pointer and audit record. They do not change a live inference server; a serving adapter must consume the pointer explicitly.</p>
        </section>

        {operationResult && <section className="panel result-panel" aria-live="polite">
          <div className="panel-heading"><div><div className="eyebrow">API RESPONSE</div><h2>{operationResult.title}</h2></div><button className="quiet" onClick={()=>setOperationResult(null)}>Dismiss</button></div>
          <pre>{JSON.stringify(operationResult.data,null,2)}</pre>
        </section>}

        <section id="operations" className="bottom-note">
          <div><span className="dot" /> API contract mode</div>
          <p>This console exposes evaluation contracts/runs, evidence-based retraining authorization, signed canary verification and explicit local artifact approval/promotion/rollback. Promotion changes a verified local artifact pointer only; it does not execute training or switch a live inference runtime.</p>
        </section>
        <footer>MODELGUARD <span>LOCAL-FIRST · MODEL-AGNOSTIC · AUDITABLE</span></footer>
      </section>
    </main>
  );
}
