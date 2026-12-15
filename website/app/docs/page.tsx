const sections = [
  {
    title: "Start here",
    description: "Install the single-host stack, configure credentials and verify the API and console.",
    links: [
      ["Self-hosted installation", "SELF_HOSTED_DOCKER.md"],
      ["Architecture overview", "ARCHITECTURE.md"],
      ["Project README", "../README.md"],
    ],
  },
  {
    title: "Operate ModelGuard",
    description: "Understand evidence collection, monitoring, investigations and the lifecycle safety boundaries.",
    links: [
      ["Investigation workflow", "INVESTIGATIONS.md"],
      ["Lifecycle API and approval gates", "LIFECYCLE_API.md"],
      ["Safety model", "SAFETY_MODEL.md"],
      ["Data retention policy", "DATA_RETENTION_POLICY.md"],
    ],
  },
  {
    title: "Security and recovery",
    description: "Review the threat model, security controls, backups and recovery procedures before handling real telemetry.",
    links: [
      ["Security guide", "SECURITY.md"],
      ["Threat model", "THREAT_MODEL.md"],
      ["Backup and recovery", "BACKUP_AND_RECOVERY.md"],
    ],
  },
  {
    title: "SDK and releases",
    description: "Review delivery guarantees, package publication requirements and the current release gates.",
    links: [
      ["SDK reliability", "SDK_RELIABILITY.md"],
      ["PyPI SDK release", "PYPI_SDK_RELEASE.md"],
      ["Release qualification checklist", "RELEASE_CHECKLIST.md"],
      ["Roadmap and scope", "ROADMAP.md"],
    ],
  },
];

const repositoryDocs = "https://github.com/abeezfaulad/ModelGuard/blob/main/docs/";

export default function DocumentationPage() {
  return (
    <main className="docs-page">
      <header className="topbar">
        <a className="brand" href="/"><span className="brand-mark">M</span><span>modelguard</span></a>
        <nav aria-label="Main navigation">
          <a href="/#platform">Platform</a>
          <a href="/#principles">Safety model</a>
          <a href="/docs" aria-current="page">Documentation</a>
        </nav>
        <a className="nav-cta" href="https://github.com/abeezfaulad/ModelGuard" target="_blank" rel="noreferrer">Source ↗</a>
      </header>
      <section className="docs-hero">
        <div className="eyebrow">MODELGUARD / DOCUMENTATION</div>
        <h1>Build with clarity.<br /><em>Operate with evidence.</em></h1>
        <p>Guides, architecture notes and operational boundaries for the ModelGuard platform. Documentation is versioned with the source so implementation and guidance can be reviewed together.</p>
      </section>
      <section className="docs-grid">
        {sections.map((section, index) => (
          <article className="docs-card" key={section.title}>
            <span className="docs-index">0{index + 1}</span>
            <h2>{section.title}</h2>
            <p>{section.description}</p>
            <ul>
              {section.links.map(([label, file]) => (
                <li key={file}>
                  <a href={file === "../README.md" ? "https://github.com/abeezfaulad/ModelGuard#readme" : repositoryDocs + file} target="_blank" rel="noreferrer">
                    {label}<span aria-hidden="true">↗</span>
                  </a>
                </li>
              ))}
            </ul>
          </article>
        ))}
      </section>
      <section className="docs-notice">
        <span className="eyebrow">DEPLOYMENT SCOPE</span>
        <p>The current Compose profile is a single-host SQLite deployment. It is not a distributed or internet-hardened production topology. Read the security, threat-model and backup guides before connecting production telemetry.</p>
      </section>
      <footer>
        <a className="brand" href="/"><span className="brand-mark">M</span><span>modelguard</span></a>
        <span>MODEL RELIABILITY, WITH EVIDENCE.</span>
        <span><a href="https://github.com/abeezfaulad/ModelGuard" target="_blank" rel="noreferrer">Source on GitHub ↗</a></span>
      </footer>
    </main>
  );
}
