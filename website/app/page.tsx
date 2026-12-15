const docs = "/docs";

const capabilities = [
  {
    number: "01",
    title: "Observe",
    description:
      "Collect model identity, prediction events, delayed labels and operational signals without moving inference into ModelGuard.",
    detail: "Registry · telemetry · historical windows",
  },
  {
    number: "02",
    title: "Investigate",
    description:
      "Connect drift, measured performance and operational evidence. Preserve provenance, freshness and uncertainty instead of flattening them into a score.",
    detail: "Evidence · policies · investigations",
  },
  {
    number: "03",
    title: "Validate",
    description:
      "Apply explicit metric constraints and sample gates to supplied evaluation evidence. A passing result is eligibility, not proof of independent measurement or authorization to deploy.",
    detail: "Candidate checks · sample sufficiency · gates",
  },
  {
    number: "04",
    title: "Recover",
    description:
      "The local artifact controller supports explicit promotion and exact rollback. Integrated cloud deployment orchestration remains a separate adapter/release task.",
    detail: "Approval · deployment controls · rollback",
  },
];

const principles = [
  ["Drift is a signal", "Distribution change is a reason to investigate, not proof that model quality has degraded."],
  ["Unknown is not healthy", "Delayed labels, weak samples and missing evidence stay visible as unknown or inconclusive."],
  ["Validation is not deployment", "A passing candidate is only eligible for a separate, authorized deployment decision."],
  ["Inference stays yours", "Integrate through the API or SDK; your model does not need to run inside ModelGuard."],
];

export default function Home() {
  return (
    <main>
      <header className="topbar">
        <a className="brand" href="#" aria-label="ModelGuard home">
          <span className="brand-mark">M</span>
          <span>modelguard</span>
        </a>
        <nav aria-label="Main navigation">
          <a href="#platform">Platform</a>
          <a href="#principles">Safety model</a>
          <a href={docs} target="_blank" rel="noreferrer">Documentation ↗</a>
        </nav>
        <a className="nav-cta" href="https://github.com/abeezfaulad/ModelGuard" target="_blank" rel="noreferrer">
          View on GitHub <span aria-hidden="true">↗</span>
        </a>
      </header>

      <section className="hero">
        <div className="hero-copy">
          <div className="eyebrow"><span className="pulse" /> MODEL RELIABILITY &amp; LIFECYCLE CONTROL</div>
          <h1>Model behavior changes.<br /><em>Your control should not.</em></h1>
          <p className="hero-lede">
            ModelGuard is a model-agnostic control plane for observing deployed
            machine-learning systems, investigating evidence and governing what
            happens next.
          </p>
          <div className="hero-actions">
            <a className="button-primary" href={docs} target="_blank" rel="noreferrer">Explore the documentation <span>↗</span></a>
            <a className="button-secondary" href="https://github.com/abeezfaulad/ModelGuard" target="_blank" rel="noreferrer">Explore the source</a>
          </div>
          <div className="hero-note"><span className="status-dot" /> Open-source foundation <span className="note-divider">/</span> API + web console + Python SDK</div>
        </div>

        <div className="visual" aria-label="Illustration of an evidence-led model lifecycle">
          <div className="visual-top"><span>MODEL OPERATIONS / FLOW</span><span>01 — 04</span></div>
          <div className="flow-line"><i /><i /><i /><i /></div>
          <div className="flow-nodes">
            <div className="flow-node"><span>01</span><b>Observe</b><small>Live signals</small></div>
            <div className="flow-node"><span>02</span><b>Investigate</b><small>Evidence trail</small></div>
            <div className="flow-node"><span>03</span><b>Validate</b><small>Candidate gate</small></div>
            <div className="flow-node"><span>04</span><b>Recover</b><small>Safe rollback</small></div>
          </div>
          <div className="visual-foot"><span>NO BLIND PROMOTION</span><span>EVERY ACTION ACCOUNTED FOR</span></div>
        </div>
      </section>

      <section className="signal-strip" aria-label="Core product characteristics">
        <div><span>01 /</span> Model-agnostic integration</div>
        <div><span>02 /</span> Evidence-first decisions</div>
        <div><span>03 /</span> Explicit lifecycle controls</div>
        <div><span>04 /</span> Reversible operations</div>
      </section>

      <section className="platform-section" id="platform">
        <div className="section-intro">
          <div className="eyebrow">THE CONTROL LOOP</div>
          <h2>From telemetry<br />to accountable action.</h2>
          <p>One connected workflow. Separate evidence, policy, validation and authorization boundaries.</p>
        </div>
        <div className="capability-list">
          {capabilities.map((item) => (
            <article className="capability" key={item.number}>
              <span className="cap-number">{item.number}</span>
              <div><h3>{item.title}</h3><p>{item.description}</p><small>{item.detail}</small></div>
              <span className="cap-arrow" aria-hidden="true">↗</span>
            </article>
          ))}
        </div>
      </section>

      <section className="architecture">
        <div>
          <div className="eyebrow">A LAYER AROUND YOUR MODELS</div>
          <h2>Keep inference<br />where it belongs.</h2>
          <p>ModelGuard connects to the systems you already operate. The API is the shared contract; the web console is the operator surface; the Python SDK makes telemetry integration straightforward.</p>
        </div>
        <div className="architecture-card">
          <div className="arch-source"><span>YOUR ENVIRONMENT</span><b>Models · Pipelines · Labels</b></div>
          <div className="arch-connector"><i /> <span>REST API / PYTHON SDK</span> <i /></div>
          <div className="arch-core"><span className="brand-mark">M</span><div><b>ModelGuard</b><small>Registry · Evidence · Policy · Lifecycle</small></div></div>
          <div className="arch-output"><div><span>01</span><b>Web console</b></div><div><span>02</span><b>Audit trail</b></div><div><span>03</span><b>Deployment controls</b></div></div>
        </div>
      </section>

      <section className="principles-section" id="principles">
        <div className="eyebrow">SAFETY IS A PRODUCT PROPERTY</div>
        <h2>Evidence before action.</h2>
        <div className="principle-grid">
          {principles.map(([title, description], index) => (
            <article className="principle" key={title}>
              <span>0{index + 1}</span><h3>{title}</h3><p>{description}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="scope-section">
        <div className="eyebrow">CURRENT RELEASE BOUNDARIES</div>
        <h2>Useful today.<br /><em>Honest about what comes next.</em></h2>
        <div className="scope-grid">
          <article>
            <span className="scope-label">IMPLEMENTED FOUNDATION</span>
            <ul>
              <li>Model registry, versioning and telemetry ingestion</li>
              <li>Drift, delayed-label performance and operational evidence</li>
              <li>Policy-backed investigations and auditable lifecycle decisions</li>
              <li>Local candidate validation and single-host artifact rollback</li>
              <li>Self-hosted console and Python SDK with durable delivery options</li>
            </ul>
          </article>
          <article>
            <span className="scope-label">NOT YET RELEASE-QUALIFIED</span>
            <ul>
              <li>Browser OIDC login and managed operator sessions</li>
              <li>Managed training orchestration and isolated training workers</li>
              <li>Integrated cloud deployment adapters and rollout automation</li>
              <li>Distributed multi-node ingestion and production tenant isolation</li>
              <li>External immutable audit anchoring and automated recovery drills</li>
            </ul>
          </article>
        </div>
      </section>

      <section className="closing">
        <div className="eyebrow">BUILD WITH CONTROL</div>
        <h2>Make model operations<br /><em>verifiable.</em></h2>
        <p>Read the architecture, inspect the implementation and follow the project as the platform develops.</p>
        <div className="hero-actions">
          <a className="button-primary" href={docs} target="_blank" rel="noreferrer">Read the docs <span>↗</span></a>
          <a className="button-secondary" href="https://github.com/abeezfaulad/ModelGuard" target="_blank" rel="noreferrer">GitHub repository</a>
        </div>
      </section>

      <footer>
        <a className="brand" href="#"><span className="brand-mark">M</span><span>modelguard</span></a>
        <span>MODEL RELIABILITY, WITH EVIDENCE.</span>
        <span>© {new Date().getFullYear()} ModelGuard · Apache-2.0</span>
      </footer>
    </main>
  );
}
