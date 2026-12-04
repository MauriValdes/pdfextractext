# MS2 — PDF text extraction

MS2 (`pdfextractext`) extracts text from PDF in memory and is stateless. It has no database connection or durable queue. The worker calls it over HTTP through the private Traefik internal endpoint; clients do not receive a public `/extract` route.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness |
| GET | `/ready` | Local initialization readiness |
| POST | `/extract` | Extract PDF and return text/page count |

The integrated Compose registers each replica independently in Consul over HTTPS/TLS. Consul ACL tokens are per-role and supplied from the private local environment; the service can start in degraded mode if Consul is unavailable and retries registration. Admission control is per replica; it does not set a global capacity guarantee.

## Local run and tests

Python 3.12+ and `uv` are required. Prepare `../pdfinfraestructure/.env` locally from its example; never commit it.

```sh
uv sync --locked
uv run --env-file ../pdfinfraestructure/.env uvicorn src.main:app --host 0.0.0.0 --port 8000
uv run --locked pytest -q
```

For integrated deployment, use only `pdfinfraestructure/docker-compose.integration.yml`. Scale replicas from that directory:

```sh
docker compose -f docker-compose.integration.yml up -d --scale extract-service=2
```

Standalone `docker-compose.single.yml` is a development override, not the integrated topology. See the [Infrastructure README](https://github.com/MauriValdes/pdfinfraestructure/blob/integration/stage6-final/README.md) for TLS/ACL setup and system deployment.

## Limits

Extraction is synchronous within an MS2 request but asynchronous relative to client PDF receipt because a separate durable worker makes the call. Result size/latency depends on PDF and host resources. The A27 result is a bounded experiment, not a maximum-capacity or SLO statement.
