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

  return (
    <main className="shell">
      <aside className="sidebar">
        <div className="brand"><span className="brand-mark">M</span><span>modelguard</span></div>
        <div className="workspace-label">WORKSPACE</div>
        <div className="workspace-pill"><span className="dot" />{workspace}</div>
        <nav className="nav">
          <a className="active" href="#overview">Overview</a>
          <a href="#registry">Model registry</a>
          <a href="#operations">Operations</a>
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

        <section id="operations" className="bottom-note">
          <div><span className="dot" /> API contract mode</div>
          <p>This console currently uses the existing registry and security-audit API routes. Retraining authorization, canary results and retention controls are not yet exposed as production API endpoints.</p>
        </section>
        <footer>MODELGUARD <span>LOCAL-FIRST · MODEL-AGNOSTIC · AUDITABLE</span></footer>
      </section>
    </main>
  );
}
