# QTXpert.ai - AI Test Design Agent

Enterprise AI Quality Engineering Platform. This module generates
enterprise-grade software test cases from BRDs, Jira/Confluence exports or
live connections, and direct prompts, using a configurable LLM provider
(Azure OpenAI, OpenAI, Anthropic Claude, Google Gemini, or AWS Bedrock).

## Architecture

```
Frontend (React/MUI) -> API Gateway (FastAPI) -> Test Design Service
   -> Agent Layer (LangGraph) -> Prompt Layer -> LLM Gateway (provider abstraction)
   -> Knowledge Layer (Postgres + optional Pinecone) -> Database
```

Monorepo layout:

```
QTXpert.ai/
  frontend/            React 18 + TypeScript + MUI
  backend/
    app/
      agents/          LangGraph workflow (Test Design Agent)
      llm/             Provider-agnostic LLM abstraction
      integrations/    Jira / Confluence OAuth2 clients
      exports/         JSON/CSV/Excel/Markdown/TestRail/Zephyr/Xray/ADO exporters
      api/routes/      FastAPI routers
      database/        SQLAlchemy models + repositories
      services/        Document processing, generation orchestration
    alembic/           Database migrations
    tests/
  docker-compose.yml
  render.yaml
  .github/workflows/ci.yml
```

## Local development

Prerequisites: Docker and Docker Compose.

```bash
cp backend/.env.example backend/.env
# edit backend/.env - set keys for the providers present in your router routes
# (default: cost-first router; single-provider mode remains supported)

docker compose up --build
```

- Frontend: http://localhost:5173
- Backend API docs: http://localhost:8000/api/docs
- Health check: http://localhost:8000/api/v1/health

Database migrations run automatically on backend container start
(`alembic upgrade head`). To create a new migration after changing models:

```bash
cd backend
alembic revision --autogenerate -m "describe the change"
```

### Running without Docker

```bash
# Backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload

# Frontend
cd frontend
cp .env.example .env
npm install
npm run dev
```

## Configuration

All configuration is environment-driven - see `backend/.env.example` for
every key (LLM providers, Jira/Confluence OAuth, Pinecone, JWT, rate
limiting, upload limits). The active LLM provider is selected purely via
`LLM_PROVIDER`; no provider is hardcoded anywhere in the codebase.

### Cost-first model routing

`LLM_PROVIDER=router` selects low-cost models for normalization,
classification, and short requests; standard models for test design work; and
complex models for large inputs, regulatory/UAT analysis, automation scripts,
and root-cause analysis. A provider error or empty response tries the next
target and then escalates tiers. Set `LLM_PROVIDER=azure_openai` (or another
concrete provider) to retain the previous fixed-provider behavior.

Routes are comma-separated `provider:model` values in
`LLM_ROUTER_LOW_COST`, `LLM_ROUTER_STANDARD`, `LLM_ROUTER_COMPLEX`, and
`LLM_ROUTER_FALLBACK`. For Azure, `model` must be the Azure deployment name.
Use `azure_openai:configured` to retain the existing
`AZURE_OPENAI_DEPLOYMENT` as a safe fallback.
Only include providers whose credentials are configured. Each successful call
logs provider, model, tier, input/output tokens, and—when rates are supplied in
`LLM_COST_RATES_JSON`—an estimated USD cost. Usage events are persisted in the
`llm_usage_events` table and are visible to administrators in the Dashboard's
AI spend card (last 30 days by default). The endpoint is
`GET /api/v1/admin/ai-costs?days=30` and requires the admin role. Requests for
models without a configured rate remain visible as unpriced usage so the rate
configuration can be completed without losing the audit trail.

### Evidence-linked defect logging

Failed cases can be converted into one local defect record from either Test
Reports (relational execution results) or the Autopilot safe-suite result
table. The record keeps failed-case metadata, a bounded execution history, and
opaque Upload Repository asset IDs for screenshots, UI hierarchies and
functional videos. Worker-local paths, raw evidence bytes, credentials and
tokens are not copied into the defect record. The UI also offers a Jira draft
destination; it saves a local issue payload first and never creates a remote
Jira issue until an authenticated connector/write scope is added.

The Autopilot endpoints are `GET/POST /api/v1/autopilot/{job_id}/defects` and
`GET /api/v1/autopilot/{job_id}/defects/{defect_id}/jira-draft`. Legacy
execution results continue to use
`POST /api/v1/execution-results/{result_id}/defects`. This is the integration
boundary for a future Jira/ADO/Linear adapter and keeps evidence storage in
the existing project repository.

### Organization integration settings

The Settings page now provides an integration catalogue and a secret-safe
connection registry for Jira, Confluence, GitHub, GitLab, Azure DevOps,
customer test-case repositories, REST/GraphQL APIs, read-only databases,
object storage, and Slack. Connections can be organization- or project-scoped;
only non-secret metadata and opaque secret-manager references such as
`vault://...` or `env://...` are accepted. Admins and QA leads can configure,
validate, and remove their account-scoped connection records, while every user
can save personal defaults and notification preferences. The validation
endpoint is intentionally local-only until a provider adapter and explicit
read/write approval are added. See
[`docs/ORGANIZATION_INTEGRATIONS.md`](docs/ORGANIZATION_INTEGRATIONS.md) for
the connector lifecycle, access-control plan, and provider roadmap.

## Deployment (Render + Neon)

Render runs the frontend and backend web services. Production relational data
is hosted on Neon and is supplied to the backend as the secret `POSTGRES_URL`;
do not apply a Blueprint that creates a second database or overwrites this
connection string. The backend runs `alembic upgrade head` automatically on
container start.

For the lowest-cost operating profile, keep the frontend on Render Free and
keep the backend on Free while the product is lightly used. Free services
sleep and have external-traffic limits, so the production Autopilot profile is
one paid Starter (0.5 CPU / 512 MB) backend with no separate worker until job
volume justifies it. Upgrade only that backend deliberately; do not attach a
Render disk or add a second Render database/cache.

Large uploaded artifacts should use an S3-compatible object store (Cloudflare
R2, Amazon S3 or MinIO) rather than PostgreSQL binary chunks. Set
`UPLOAD_STORAGE_BACKEND=object_store` only after configuring the bucket and
secret credentials in Render. Existing `postgres_chunks` assets remain
readable during migration.

Keep object buckets private, use short-lived signed URLs, verify SHA-256 and
apply lifecycle retention to incomplete uploads and old evidence. Render's
local filesystem is a cache only; it is not a durable shared artifact store.

After the bucket is configured, migrate existing PostgreSQL-backed uploads
from `backend/` with `python scripts/migrate_uploaded_assets.py`. The command
is non-destructive by default; run it first without `--delete-chunks`, verify
the object inventory and checksums, then run
`python scripts/migrate_uploaded_assets.py --cleanup-only --delete-chunks` to
re-verify object sizes and reclaim the old binary rows.

Set the remaining secrets (LLM provider keys, Jira/Confluence credentials,
Pinecone and object-store credentials) directly in the Render dashboard - they
are intentionally left out of `render.yaml`. Push to `main` to deploy.

## Testing

```bash
cd backend
pytest --cov=app
```

The run-recovery integration tests need PostgreSQL. Point `TEST_POSTGRES_URL` at a
disposable database after running `alembic upgrade head` on it; without it they are skipped.

## Extending with future agents

New agents (Requirement Intelligence, Automation Intelligence, Automation
Script Generator, Defect Prediction, Test Execution Intelligence, AI Test
Manager) can be added as new modules under `backend/app/agents/`, sharing
this repo's auth, database models, and LLM abstraction without
refactoring existing code.
