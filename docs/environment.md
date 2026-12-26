# Environment Variables Reference

All configuration lives in environment variables (`backend/.env` locally,
Render service environment in production). See `backend/.env.example` for
a ready-to-copy template. Full reference:

## General
| Variable | Default | Description |
|---|---|---|
| `APP_NAME` | QTXpert.ai Test Design Agent | Display name |
| `APP_ENV` | local | `local` \| `development` \| `staging` \| `production` |
| `DEBUG` | false | Verbose error responses |
| `LOG_LEVEL` | INFO | Python logging level |
| `CORS_ORIGINS` | localhost origins | Comma-separated allowed origins |

## Database / Cache
| Variable | Description |
|---|---|
| `POSTGRES_URL` | Async SQLAlchemy URL, e.g. `postgresql+asyncpg://user:pass@host:5432/db` |
| `REDIS_URL` | Redis connection string (rate limiting backend, future Celery broker) |

## Auth
| Variable | Description |
|---|---|
| `JWT_SECRET` | Signing secret - set a long random value in production |
| `JWT_ALGORITHM` | Default `HS256` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Default 60 |
| `REFRESH_TOKEN_EXPIRE_MINUTES` | Default 10080 (7 days) |
| `ENTRA_TENANT_ID` / `ENTRA_CLIENT_ID` / `ENTRA_CLIENT_SECRET` | Optional Microsoft Entra ID SSO |

## LLM Provider Selection
| Variable | Description |
|---|---|
| `LLM_PROVIDER` | One of `router` (default), `azure_openai`, `openai`, `anthropic`, `gemini`, `bedrock` |
| `LLM_MODEL` | Model/deployment name used by whichever provider is active |
| `LLM_TEMPERATURE`, `LLM_MAX_TOKENS`, `LLM_REQUEST_TIMEOUT_SECONDS` | Generation tuning |
| `LLM_ROUTER_LOW_COST`, `LLM_ROUTER_STANDARD`, `LLM_ROUTER_COMPLEX`, `LLM_ROUTER_FALLBACK` | Comma-separated `provider:model` routes used for cost-first routing and fallback |
| `LLM_ROUTER_COMPLEX_INPUT_CHARS` | Input length at which the router starts at the complex tier (default `30000`) |
| `LLM_COST_RATES_JSON` | JSON map of `provider:model` to per-million-token `input`/`output` USD rates; powers admin cost estimates |

Per-provider credentials (only the active provider's keys are required):

| Provider | Required variables |
|---|---|
| Azure OpenAI | `AZURE_OPENAI_API_KEY`, `AZURE_ENDPOINT`, `AZURE_OPENAI_API_VERSION`, `AZURE_OPENAI_DEPLOYMENT` |
| OpenAI | `OPENAI_API_KEY` |
| Anthropic | `ANTHROPIC_API_KEY` |
| Gemini | `GOOGLE_API_KEY` |
| Bedrock | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `BEDROCK_MODEL_ID` |
## AWS Application Performance Monitoring (optional)

The Render backend includes opt-in AWS Distro for OpenTelemetry support for
CloudWatch Application Signals and X-Ray. It is disabled by default and does
not change the normal startup path until `AWS_APM_ENABLED=true` is set.

| Variable | Default | Description |
|---|---|---|
| `AWS_APM_ENABLED` | `false` | Starts the ADOT Python auto-instrumenter when `true`. |
| `AWS_APM_SERVICE_NAME` | `qtxpert-backend` | Service name shown in CloudWatch Application Signals. |
| `AWS_APM_ENVIRONMENT` | `production` | Deployment environment dimension. |
| `AWS_APM_TRACE_SAMPLE_RATIO` | `0.05` | Trace sampling ratio; keep bounded to control ingestion cost. |
| `AWS_APM_LOG_GROUP` / `AWS_APM_LOG_STREAM` | unset | Existing CloudWatch Logs group/stream for correlated logs. If either is unset, log export stays off while traces continue. |
| `OTEL_METRICS_EXPORTER` | `none` | Metrics are off by default to avoid duplicate Application Signals ingestion; Render native metrics remain available. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | derived | Optional X-Ray OTLP endpoint override; otherwise `https://xray.$AWS_REGION.amazonaws.com/v1/traces`. |
| `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` | derived | Optional CloudWatch OTLP logs endpoint override. |

See [`docs/AWS_APM.md`](AWS_APM.md) for the IAM policy, Render secret setup,
and validation checklist. Do not reuse an unrestricted Bedrock or root key for
telemetry; use a dedicated least-privilege role/key and rotate it.

Successful model calls are persisted for the admin-only Dashboard AI spend card.
Run the database migration (`alembic upgrade head`) before enabling production
usage reporting. Costs are estimates from `LLM_COST_RATES_JSON`; token usage is
still shown when a model has no configured rate.

## Vector Database (optional, modular)
| Variable | Description |
|---|---|
| `VECTOR_DB_PROVIDER` | `pinecone` or `none` (default) |
| `PINECONE_API_KEY`, `PINECONE_ENVIRONMENT`, `PINECONE_INDEX_NAME` | Required only if provider is `pinecone` |

## Jira / Confluence (optional, for Methods 3 & 4)
| Variable | Description |
|---|---|
| `JIRA_URL`, `JIRA_CLIENT_ID`, `JIRA_CLIENT_SECRET`, `JIRA_REDIRECT_URI` | Jira Cloud OAuth2 app credentials |
| `CONFLUENCE_URL`, `CONFLUENCE_CLIENT_ID`, `CONFLUENCE_CLIENT_SECRET`, `CONFLUENCE_REDIRECT_URI` | Confluence Cloud OAuth2 app credentials |

## Uploads / Rate limiting
| Variable | Default | Description |
|---|---|---|
| `MAX_UPLOAD_SIZE_MB` | 25 | Per-file readable document limit (BRD/export/test-data text inputs) |
| `AUTOPILOT_MAX_UPLOAD_SIZE_MB` | 300 | Per-file APK/IPA limit shared by Autopilot and Design app-source uploads |
| `AUTOPILOT_DEEP_PARSE_MAX_MB` | 64 | Maximum APK size sent to the in-process deep manifest parser on the web instance; larger builds fall back to bounded metadata while remaining executable |
| `AUTOPILOT_VIDEO_MAX_BYTES` | 20 MiB | Maximum size of one functional/UAT video evidence asset |
| `AUTOPILOT_VIDEO_MAX_SECONDS` | 90 | Maximum duration requested from Appium/Playwright for one functional/UAT recording |
| `AUTOPILOT_VIDEO_MAX_ASSETS` | 8 | Maximum functional/UAT recordings retained per safe-suite run |
| `AUTOPILOT_VIDEO_BIT_RATE`, `AUTOPILOT_VIDEO_FPS` | 1,000,000 / 8 | Low-bitrate recording controls used when the device provider accepts them |
| `AUTOPILOT_VIDEO_WIDTH`, `AUTOPILOT_VIDEO_HEIGHT` | 720 / 1280 | Recording dimensions; web capture is additionally capped to 1024×768 |
| `AUTOPILOT_LOCAL_STAGING_TTL_SECONDS` | 3600 | Age after which abandoned `.part`/`.tmp` atomic-write files may be removed; durable job data is retained |
| `DB_POOL_RECYCLE_SECONDS` | 300 | Recycle idle Neon connections before provider sleep/failover leaves stale sockets |
| `DB_CLOSE_TIMEOUT_SECONDS` | 5 | Maximum rollback/close budget so dead Neon sessions cannot mask the original request error |
| `AUTOPILOT_DB_RETRY_ATTEMPTS` | 2 | Bounded retries for durable Autopilot job writes after transient Neon failures |
| `AUTOPILOT_DB_RETRY_BACKOFF_SECONDS` | 0.25 | Initial backoff between durable job-write retries |
| `AUTOPILOT_DISCOVERY_SETTLE_SECONDS` | 4 | Initial/retry wait for a mobile launch screen to become interactive |
| `AUTOPILOT_DISCOVERY_SETTLE_RETRIES` | 3 | Maximum bounded splash-settle retries before retaining launch evidence |
| `ALLOWED_UPLOAD_EXTENSIONS` | pdf,docx,txt,md,json,csv,… | Accepted document, test-data, media and APK/IPA formats |
| `UPLOAD_STORAGE_BACKEND` | postgres_chunks | Shared Upload Repository backend (`postgres_chunks` for compatibility or `object_store` for R2/S3-compatible storage) |
| `UPLOAD_STORAGE_PATH` | ./storage/uploads | Local working path used by the repository fallback; repository metadata and bytes remain project-scoped and reusable |
| `EXECUTION_STALE_AFTER_SECONDS` | 300 | How long a hosted Test Execution run may go without a worker heartbeat before it is closed as interrupted |
| `RATE_LIMIT_PER_MINUTE` | 120 | Request budget per signed-in user, or per address before sign-in |
| `LOGIN_FAILURES_PER_ADDRESS` | 5 | Failed sign-ins to one account from one address before a pause |
| `LOGIN_FAILURES_PER_ACCOUNT` | 20 | Failed sign-ins to one account from all addresses before a pause |
| `LOGIN_FAILURE_WINDOW_MINUTES` | 15 | Length of that pause |
| `MIGRATION_ATTEMPTS` | 5 | Migration tries at startup; in production the release then does not start |

## Frontend (`frontend/.env`)
| Variable | Description |
|---|---|
| `VITE_API_BASE_URL` | Backend API base URL (`/api/v1` locally via Vite proxy, full URL in production) |
