# Self-hosted Docker Compose

## Scope

This compose profile runs the FastAPI service and Next.js console on one host with a
persistent SQLite volume. The API is not published directly to the host; the console
server proxies API calls over the private Compose network. This is a single-node
development/small-team profile, not a hardened internet-facing deployment.

## Clean installation

1. Install Docker Engine and the Docker Compose plugin.
2. Clone the repository and enter its root.
3. Create a random secret and write it to `.env`:

   ```sh
   umask 077
   printf 'MODELGUARD_API_KEY=%s\n' "$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" > .env
   printf 'MODELGUARD_CONSOLE_PORT=3000\n' >> .env
   ```

4. Build and start:

   ```sh
   docker compose up --build -d
   docker compose ps
   docker compose logs --tail=100 api console
   ```

5. Open `http://localhost:3000`. Paste the API key from `.env` into the console
   connection panel. The key is held in page memory and cleared on refresh.

Optional API configuration can be added to `.env` before starting the stack:

```sh
MODELGUARD_MAX_REQUEST_BODY_BYTES=1048576
MODELGUARD_RETRAINING_ENABLED=false
MODELGUARD_RETRAINING_POLICY_ID=deployment-managed
MODELGUARD_RETRAINING_POLICY_VERSION=1
MODELGUARD_RETRAINING_MIN_LABELED_SAMPLES=30
MODELGUARD_RETRAINING_COOLDOWN_SECONDS=86400
# Configure all three together to enable OIDC for API clients:
# MODELGUARD_OIDC_ISSUER=https://identity.example.com/
# MODELGUARD_OIDC_AUDIENCE=modelguard-api
# MODELGUARD_OIDC_JWKS_URL=https://identity.example.com/.well-known/jwks.json
```

OIDC here configures API bearer-token verification; it does not add browser OIDC
sessions to the current console. The console still uses an API-key connection flow.
6. Verify storage-aware API readiness from inside the API container:

   ```sh
   docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/ready').read().decode())"
   ```

## Persistence and backups

SQLite data is stored in the named volume `modelguard-data`. Stopping or recreating
containers does not remove it. Do not run `docker compose down -v` unless intentionally
destroying all local state. Use the documented SQLite online backup primitive and
off-host encrypted backup procedure; volume persistence is not a backup.

## Security boundary

- API request bodies are limited to 1 MiB by default. Set `MODELGUARD_MAX_REQUEST_BODY_BYTES` in `.env` only when larger telemetry payloads are required, and keep the reverse proxy limit aligned.

- The API is exposed only to the internal Compose network.
- The console is published on the configured host port. Put it behind a TLS-terminating
  reverse proxy before any remote access.
- Configure a high-entropy API key and protect the `.env` file.
- Do not expose the development server or Docker socket.
- Browser OIDC login, CSRF-protected server sessions, multi-node deployment, automatic
  backup scheduling and retention enforcement are not part of this initial compose
  profile.
- This profile has no production readiness claim. Review firewall rules, reverse proxy,
  TLS, secret rotation, backups and recovery before using real model telemetry.

## Clean-install qualification checklist

Run on a clean host or CI runner with Docker and Compose installed:

```sh
docker compose config --quiet
docker compose build --no-cache
docker compose up -d
docker compose ps
curl --fail http://localhost:3000/
docker compose exec api python -c "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8000/ready').status == 200"
docker compose down
```

A successful image build and health check validates packaging, not end-to-end data
durability, security hardening or disaster recovery. Re-run the above with a fresh
volume and verify the registry survives container recreation before production use.
