# ModelGuard public website

This is the public-facing product and documentation entry point. It is intentionally
separate from the authenticated operational console in `/console`.

## Local development

Requires Node.js 22 or newer.

```bash
cd website
npm install
npm run dev
```

Open http://localhost:3000.

## Production build

```bash
npm install
npm run build
npm run start
```

## Container

```bash
docker build -t modelguard-site .
docker run --rm -p 3000:3000 modelguard-site
```

## Deployment

The site is a standalone Next.js application and can be deployed independently
from the API and console. Configure the deployment platform to use `website/`
as its project root. Attach the final product domain only after DNS, TLS, privacy
and content review have been completed.

The documentation links currently point to the repository's `docs/` directory.
A versioned documentation site and API reference remain release tasks.
