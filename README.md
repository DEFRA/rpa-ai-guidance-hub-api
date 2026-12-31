# rpa-ai-guidance-hub-api

This is work-in-progress. See [To Do List](./TODO.md)

- [rpa-ai-guidance-hub-api](#rpa-ai-guidance-hub-api)
  - [Requirements](#requirements)
    - [Python](#python)
    - [Environment Variable Configuration](#environment-variable-configuration)
    - [Linting and Formatting](#linting-and-formatting)
    - [Docker](#docker)
  - [Local development](#local-development)
    - [Setup & Configuration](#setup--configuration)
    - [Development](#development)
    - [Testing](#testing)
    - [Production Mode](#production-mode)
  - [Where code goes](#where-code-goes)
    - [Schemas and models](#schemas-and-models)
    - [Ids](#ids)
    - [Guarding routes](#guarding-routes)
  - [Authentication](#authentication)
    - [Calling the search service](#calling-the-search-service)
  - [API endpoints](#api-endpoints)
  - [Further reading](#further-reading)
  - [Custom Cloudwatch Metrics](#custom-cloudwatch-metrics)
  - [Pipelines](#pipelines)
    - [Dependabot](#dependabot)
    - [SonarCloud](#sonarcloud)
  - [Licence](#licence)
    - [About the licence](#about-the-licence)

## Requirements

### Python

Please install python `>= 3.14` (see `.python-version`) and `pipx` in your environment. This project uses [uv](https://github.com/astral-sh/uv) to manage the environment and dependencies.

```python
# install uv via pipx
pipx install uv

# sync dependencies
uv sync

# source python venv
source .venv/bin/activate

# install the pre-commit hooks
pre-commit install
```

This service uses the [`Fast API`](https://fastapi.tiangolo.com/) Python API framework.

### Environment Variable Configuration

The application uses Pydantic's `BaseSettings` for configuration management in `app/config.py`, automatically mapping environment variables to configuration fields. Configuration is loaded using `python-dotenv` which supports both `.env` files and environment variables.

In CDP, environment variables and secrets need to be set using CDP conventions. See links below:
- [CDP App Config](https://github.com/DEFRA/cdp-documentation/blob/main/how-to/config.md)
- [CDP Secrets](https://github.com/DEFRA/cdp-documentation/blob/main/how-to/secrets.md)

For local development - see [instructions below](#local-development).

#### Core Configuration

`AppConfig` validates everything at startup and refuses to start if a required value is missing
or malformed, naming the offending variable. Copy `.env.example` to `.env` for local development.

| Variable | Required | Description | Default |
| --- | --- | --- | --- |
| `AWS_ACCOUNT` | yes (set by CDP) | 12-digit AWS account ID. Also forms the caller role ARNs, see [Authentication](#authentication) | |
| `SOURCE_DOCS_S3_BUCKET` | yes | Bucket cdp-uploader delivers scanned source documents into | |
| `MANAGED_DOCS_S3_BUCKET` | yes | Bucket converted guides and their pictures are stored in | |
| `MONGO_URI` | for Mongo | MongoDB connection string. The API pings Mongo on startup and exits if it is unreachable | |
| `MONGO_DATABASE` | no | Database name | `rpa-ai-guidance-hub-api` |
| `MONGO_TRUSTSTORE` | no | Name of the `TRUSTSTORE_*` env var holding the CA cert for Mongo TLS | `TRUSTSTORE_CDP_ROOT_CA` |
| `MONGO_FAST_SECONDS` | no | Timeout for single-document Mongo lookups and writes. A timeout answers 503 | `2` |
| `MONGO_STANDARD_SECONDS` | no | Timeout for filtered finds and counts | `5` |
| `MONGO_HEAVY_SECONDS` | no | Timeout for aggregations and bulk operations | `30` |
| `FLOCI_ENDPOINT_URL` | local only | Endpoint of the local AWS emulator ([floci](https://github.com/floci-io/floci)) | |
| `AWS_REGION` | no | AWS region | `eu-west-2` |
| `HOST` / `PORT` | no | Bind address and port | `127.0.0.1` / `8085` |
| `HTTP_PROXY` | no | Outbound proxy | |
| `ENABLE_METRICS` | no | Emit CloudWatch EMF metrics, see [Custom Cloudwatch Metrics](#custom-cloudwatch-metrics) | `false` |
| `STAGING_RETENTION_SECONDS` | no | How long a staged document's minimal parse is kept awaiting user action | `14400` (4 hours) |
| `GUIDE_BATCH_RETENTION_SECONDS` | no | How long a batch of uploaded guides, and its staged documents, are kept awaiting review | `86400` (24 hours) |
| `FEATURE_SBI_BOOKMARKS` | no | Whether a guide can be bookmarked to an SBI, as well as to a case ID. When false, a new SBI is refused (422). Turn it on in the UI too, which otherwise shows the SBI choices disabled | `false` |
| `USE_AUTH` | no | Require a CDP web-identity token on API routes, see [Authentication](#authentication) | `false` |
| `CDP_JWT_ISSUER` | with `USE_AUTH` (set by CDP) | Expected token issuer (`iss`) | |
| `CDP_JWT_JWKS_URI` | with `USE_AUTH` (set by CDP) | URL of the issuer's JWKS, used to verify token signatures | |
| `SEARCH_API_BASE_URL` | yes | The search service's address | |
| `SEARCH_API_AUTH` | no | `none` or `web-identity`, see [Calling the search service](#calling-the-search-service) | `none` |
| `SEARCH_API_AUDIENCE` | no | Audience of the web identity token sent to the search service | `rpa_ai_guidance_hub_search` |
| `WEB_IDENTITY_TOKEN_DURATION_SECONDS` | no | How long each web identity token is asked to last (60-3600) | `300` |
| `WEB_IDENTITY_TOKEN_EARLY_REFRESH_MS` | no | How long before it expires a web identity token is replaced. Must be shorter than the duration | `60000` |

`AWS_ACCOUNT`, `CDP_JWT_ISSUER` and `CDP_JWT_JWKS_URI` are injected automatically by the CDP
platform, so they are never set in a deployed environment's config. They only need to be in `.env`
for local runs.

The `.env` file holds *host-side* values (for example `FLOCI_ENDPOINT_URL=http://localhost:4566`).
`compose.yml` overrides the container-oriented ones, and `tests/test_compose_config.py` guards that.

#### Bedrock Configuration

Bedrock is set up but not in use: this service does not call it, or any other LLM, so it sends no
guide content to a model. `CLAUDE_SONNET_MODEL_CONFIG` is still required, because `AppConfig`
validates it at startup.

| Variable | Required | Description | Example |
| --- | --- | --- | --- |
| `AWS_REGION` | no | AWS region, shared with the other AWS services | `eu-west-2` |
| `CLAUDE_SONNET_MODEL_CONFIG` | yes | Bedrock model configuration | `anthropic.claude-sonnet-4-6,arn:aws:bedrock:eu-west-2:123456789012:application-inference-profile/fake-profile-test` |

Do not set static AWS keys (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`) in CDP. For local
credentials, see [Setup & Configuration](#setup--configuration).

The `CLAUDE_SONNET_MODEL_CONFIG` format is: `model_id,inference_profile[,guardrail_id:guardrail_version]`

#### Reference Data Configuration

The `/reference/*` endpoints (see [API endpoints](#api-endpoints)) serve the option lists for the
metadata capture journey's radio/checkbox questions. Each list is config/env-var driven only - no
database, no admin UI. The following environment variables are **required**; like
`CLAUDE_SONNET_MODEL_CONFIG`, the application refuses to start if one is missing or malformed:

| Variable | Description | Example |
| --- | --- | --- |
| `REFERENCE_SCHEMES` | Options for "Which scheme does this guidance relate to?" | `"Sustainable Farming Incentive\|SFI,Countryside Stewardship\|CS"` |
| `REFERENCE_AUDIENCES` | Options for "Who is this for?" | `"Processor,Team leader"` |
| `REFERENCE_SYSTEMS` | Options for "What systems does this guidance relate to?" | `"CRM,SITI Agri"` |
| `REFERENCE_GUIDANCE_TYPES` | Options for the guidance type question | `"Process guide"` |

In `.env`, put each of these values in quotes, as `.env.example` does: `uv run --env-file` stops reading the file at
the first value with spaces and no quotes.

Each variable's format is a comma-separated list of `label` or `label|short label` entries, in display
order. Each endpoint returns that list as `[{"label": ..., "shortLabel": ...}, ...]`, omitting
`shortLabel` when none is set - see `/docs` for the generated OpenAPI schema.

- The **label** is the option's identity: documents store it and filters match on it. Labels must be
  unique ignoring case (startup fails otherwise). Include any abbreviation in the label itself, e.g.
  `Sustainable Farming Incentive (SFI)`, and don't rename a label in place - add the new one and
  retire the old, as stored guides and saved filters hold the old text.
- The **short label** is display-only (chips, table columns). It is never stored or filtered by, and
  need not be unique.
- Any other consumer-specific encoding (e.g. URL-friendly values for checkbox inputs) is derived by
  the consumer from the label.

### Linting and Formatting

This project uses [Ruff](https://github.com/astral-sh/ruff) for linting and formatting Python code.

#### Running Ruff

To run Ruff from the command line:

```bash
# Run linting with auto-fix
uv run ruff check . --fix

# Run formatting
uv run ruff format .
```

#### Pre-commit Hooks

This project uses [pre-commit](https://pre-commit.com/) to run linting and formatting checks automatically before each commit.

The pre-commit configuration is defined in `.pre-commit-config.yaml`

To set up pre-commit hooks:

```bash
# Set up the git hooks
pre-commit install
```

To run the hooks manually on all files:

```bash
pre-commit run --all-files
```

#### VS Code Configuration

For the best development experience, configure VS Code to use Ruff:

1. Install the [Ruff extension](https://marketplace.visualstudio.com/items?itemName=charliermarsh.ruff) for VS Code
2. Configure your VS Code settings (`.vscode/settings.json`):

```json
{
    "editor.formatOnSave": true,
    "editor.codeActionsOnSave": {
        "source.fixAll.ruff": "explicit",
        "source.organizeImports.ruff": "explicit"
    },
    "ruff.lint.run": "onSave",
    "[python]": {
        "editor.defaultFormatter": "charliermarsh.ruff",
        "editor.formatOnSave": true,
        "editor.codeActionsOnSave": {
            "source.fixAll.ruff": "explicit",
            "source.organizeImports.ruff": "explicit"
        }
    }
}
```

This configuration will:

- Format your code with Ruff when you save a file
- Fix linting issues automatically when possible
- Organize imports according to isort rules

#### Ruff Configuration

Ruff is configured in the `.ruff.toml` file

### Docker

This repository uses Docker throughput its lifecycle i.e. both for local development and the environments. A benefit of this is that environment variables & secrets are managed consistently throughout the lifecycle

See the `Dockerfile` and `compose.yml` for details

## Local development

### Setup & Configuration

Follow the convention below for environment variables and secrets in local development.

**Environment variables:** `.env` file in the project root.

**AWS credentials:** The dummy `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in `.env.example` are enough for Floci. If you are using Bedrock, set one of these in `.env`:
- `AWS_BEARER_TOKEN_BEDROCK`, a Bedrock API key
- real AWS credentials. Remove `AWS_BEARER_TOKEN_BEDROCK`, which is used instead of them if it is set

**Compose directory:** The `compose/` directory contains helper scripts and environment configurations:
- `compose/floci/start.d/10-setup-resources.sh` - This script is used to set up the necessary AWS resources in the local Floci environment. It runs when the Floci container starts, ensuring that your local AWS environment is ready for development.

**Libraries:** Ensure the python virtual environment is configured and libraries are installed using `uv sync`, [as above](#python)

**Pre-Commit Hooks:** Ensure you install the pre-commit hooks, as above

### Development

This app can be run locally by either using the Docker Compose project or project scripts.

#### Using Docker Compose

To run the application using Docker Compose, you can use the following command:

```bash
docker compose up --build
```

If you want to enable hot-reloading, you can press the `w` key once the compose project is running to enable `watch` mode.

#### Running on the host

To run the application directly on the host with its dependencies in Docker:

```bash
# start the dependencies only
docker compose up -d floci mongodb redis

# start the application
uv run --env-file .env rpa-ai-guidance-hub-api
```

This loads configuration from `.env`, and enables hot-reload when `PYTHON_ENV=development`.

The service will then run on `http://localhost:8085`

### Testing

Ensure the python virtual environment is configured and libraries are installed using `uv sync`, [as above](#python)

Testing follows the [FastApi documented approach](https://fastapi.tiangolo.com/tutorial/testing/); using pytest & starlette.

```bash
uv run task test      # the full gate: lint, mypy, the OpenAPI check, then pytest with coverage
uv run pytest         # tests only
uv run task format    # ruff format + ruff check --fix
uv run task lint      # ruff format --check + ruff check (no fixes)
uv run task typecheck # mypy over app/ and tests/
uv run task openapi   # regenerate docs/openapi.json (openapi-check verifies it is current)
```

**Docker is required.** Tests that touch MongoDB, S3, SQS or STS start real containers with
[testcontainers](https://testcontainers.com/) (`tests/support/`), so without a running Docker daemon
those tests fail rather than skip. Everything else runs offline.

**`tests/conftest.py` seeds the required environment variables** before any app import, and
`AppConfig` is a singleton, so a test that needs different config should mock
`app.config.get_config` rather than change env vars after import.

#### Search contract tests

`tests/search/contract/` says what the search service's searches must do. Nothing starts the search
service for them: they run only when `SEARCH_SERVICE_FOR_CONTRACT_TESTS` gives the address of one
that is running, and skip otherwise. In the local stack (`rpa-ai-guidance-hub-dev`) it is at `http://localhost:8086`:

```bash
SEARCH_SERVICE_FOR_CONTRACT_TESTS=http://localhost:8086 uv run pytest tests/search/contract
```

Each test publishes its guides to the search service, waits up to 30 seconds until it can search
them, and deletes them after; so set the service's `INDEX_REFRESH_INTERVAL_SECONDS` low (1 is
enough). A test the search service cannot pass yet is in the `expected_failures` of the module's
`_InTheSearchService`, with the reason. The test fails when the service starts to pass it, so the
list stays true. `tests/search/contract/search_service_under_test.py` holds what the modules share.

#### Auth tests

`tests/auth/` exercises the real authentication flow offline: a request goes through
`PyJWKClient`, signature and claim checks, and the caller check, and the test asserts the response
and the log lines. Nothing touches the network.

- The issuer's JWKS endpoint is played back by [vcrpy](https://vcrpy.readthedocs.io/) from the
  cassettes in `tests/auth/cassettes/` (`record_mode="none"`, so any unexpected request fails the test).
- The keys in `tests/auth/keys/` are **fake**, throwaway keys: they are labelled as such, protect
  nothing, and must never be used anywhere real. They sign the test tokens (`jwks.token("expired")`,
  `jwks.token("forged_signature")` ...; see `tests/auth/jwks.py`), and the cassettes serve their public
  halves. If you regenerate a key, regenerate its public JWK in every cassette that serves it.
- Guards are tested at every level they can be applied: app, router, `include_router`, route and
  handler parameter, plus stacked guards and the real app's wiring.

## Where code goes

### Schemas and models

Each layer knows only the one directly below it:

```text
HTTP JSON  <-  schemas.py   Pydantic: from_model() and conversions to models
                   |
               models.py    dataclasses and enums: to_document() / from_document()
                   |
               Mongo record (a dict)
```

- **`schemas.py`** holds the shapes that cross the HTTP boundary: request bodies,
  response bodies, and payloads other services send us (such as cdp-uploader's
  callback). They are Pydantic, which validates them, writes them into the OpenAPI
  document and spells them in camelCase on the wire. A schema converts to and from
  models, and knows nothing of how anything is stored.
- **`models.py`** holds what the service works with: plain dataclasses and enums,
  with no HTTP in them. A model converts itself to and from the record Mongo stores
  (`to_document()` and `from_document()`), so the stored field names are written
  down once. A model never imports a schema.
- **Routers** only call the conversions; they don't build shapes themselves.
- The role decides the file, not the library: `AppConfig` is Pydantic and lives in
  `config.py`.

### Admin operations

`app/admin/` holds what the hub's admins run on the search index, and
`app/guide_batches/` how they upload guides in bulk. The UI enforces `Hub.Admin` and
vouches for the user, so the API only checks the caller is the UI.

- **Rebuild** (`POST /admin/search-index/rebuild`) sends every document's newest
  version to the search service, as a save does, and deletes nothing first. It answers
  201 at once and runs as a background task (`app/admin/tasks.py`) that the lifespan
  cancels at shutdown; a rebuild cut short is asked for again. The WARNING log line
  it ends with, which carries `requestedBy`, is the only record of how it went.

- **Upload guides in bulk** (`/guides/staging/batches`) takes a zip file of Word documents
  and a `manifest.json` of their details:

  1. The UI asks cdp-uploader for an upload to the source documents bucket, with
     `callback` `<API>/guides/staging/batches/callback`.
  2. The callback records a batch, known by the zip file's `fileId`, and starts the
     import in the background. It checks the whole manifest and
     every document in the zip, matches each guide with the hub's, then stages and
     checks each document as an upload of its own. The API needs to write to the source
     documents bucket for this. The zip can be up to 1GB, and each instance imports one
     batch at a time.
  3. The batch is then `ready`, or `failed` with every problem found
     (`GET /guides/staging/batches/<file id>`). An import cut short by a restart reads as
     failed after 10 minutes: upload the zip again.
  4. `POST /guides/staging/batches/<file id>/conversions` converts the guides chosen.
     Each goes live once its own conversion finishes, and one that is refused does not
     stop the rest.

  A guide is a new version of the guide whose id the manifest gives (`guideId`), else of
  the guide with its SharePoint link, else a new guide. Guides in one manifest can share a
  SharePoint link only if each gives its `guideId`. A new guide that another batch is
  already converting, by its SharePoint link, fails the import, or is refused when it is
  converted if the batch was imported first. `defaults` gives the details that
  guides share:

  ```json
  {
    "defaults": {
      "schemes": ["Countryside Stewardship"],
      "owner": "owner@example.com",
      "goal": "Process a claim",
      "requirements": "Know the scheme",
      "systems": ["CRM"],
      "audience": ["Processor"]
    },
    "guides": [
      {
        "file": "Claims.docx",
        "versionNumber": "1.0",
        "sourceLink": "https://example.sharepoint.com/teams/Team/Claims.docx"
      }
    ]
  }
  ```

  Every detail is required but `guideTitle` (else the document's own title), `guideId`
  and `sha256` (checked when given). Schemes, systems and audience are the reference
  data's labels, or `Not scheme-specific`.

### Ids

`app/guidance/ids.py` gives each kind of id a type of its own (`typing.NewType`), so
mypy refuses one where another belongs:

- **Ours**, `DocumentId` and `VersionId`, are uuids, version 7 (time-ordered), minted
  only by `new_document_id()` and `new_version_id()`. Mongo stores them as native
  uuids; they become text only as an S3 prefix or on the wire, where the OpenAPI
  document says `format: uuid`. A path id that isn't a uuid is refused with 422.
- **Other services'**, cdp-uploader's `UploadId` and `FileId`, are `str`: taken as
  given, not claimed to be uuids. So is the signed-in user's id. For a guide unpacked
  from a batch's zip file we mint both, as version 4 uuids in text; the batch itself is
  known by cdp-uploader's id for the zip file.

### Guarding routes

Routes are guarded by a FastAPI dependency from `app/auth/service.py`, and the guard can go at any level:

```python
from app.auth import callers, service

app = fastapi.FastAPI(
    dependencies=[fastapi.Depends(service.allow_all_known())]
)  # whole app
router = fastapi.APIRouter(
    dependencies=[fastapi.Depends(service.allow_all_known())]
)  # one router


@router.get(
    "/thing",
    dependencies=[fastapi.Depends(service.allow(callers.KnownCallers.GUIDANCE_HUB_UI))],
)
async def thing() -> None: ...  # one route
```

- `allow_all_known()` admits every caller in `KnownCallers`; `allow(*names)` admits only those named.
  Stacking guards is safe: the most restrictive one wins.
- To add a caller, add it to `KnownCallers` in `app/auth/callers.py`. Names are checked when the route
  is declared, so a typo fails at import instead of returning 403s.
- As built, `app/entrypoints/fastapi.py` puts one guard on a router that holds every route except
  `/health`. The guard checks `USE_AUTH` per request, so importing the app needs no configuration.
  A new router should be included there, or guarded itself.
  `tests/auth/test_jwks_integration.py` fails if any documented operation answers a tokenless request
  with something other than 401.

## Authentication

The API can require callers to present a CDP web-identity token. It is **off by default**
(`USE_AUTH=false`) so local development needs nothing; turn it on with `USE_AUTH=true` plus
`CDP_JWT_ISSUER` and `CDP_JWT_JWKS_URI` (CDP supplies both in a deployed environment; set them in `.env` locally). When on, every route except `/health`, the generated
docs (`/docs`, `/redoc`, `/openapi.json`), `POST /guides/staging/callback` and
`POST /guides/staging/batches/callback` needs one. Those callbacks are the routes cdp-uploader
calls, and it sends no token. Each lives on a router of its own (`callback_router`) mounted outside
the authenticated routes, so nothing else gains access;
`tests/auth/test_jwks_integration.py` lists them in `PUBLIC_OPERATIONS`, and
fails if any other route is left open.

**What a caller sends:** `Authorization: Bearer <jwt>`.

**What the API checks, in order:**

1. The header is a bearer token.
2. The token's `kid` matches a key in the issuer's JWKS (fetched from `CDP_JWT_JWKS_URI` and cached;
   PyJWT refreshes it when it sees an unknown `kid`, at most once per cooldown).
3. The signature is valid, the algorithm is `RS256`, `iss` equals `CDP_JWT_ISSUER`, `aud` is
   `rpa_ai_guidance_hub_api`, and `exp` is present and in the future (`nbf`, if present, has passed).
4. The `sub` is a role ARN of the form `arn:aws:iam::<AWS_ACCOUNT>:role/<name>` where `<name>` is a
   known caller (currently `rpa-ai-guidance-hub-ui`), and that caller is allowed on the route.

**Responses.** They are deliberately generic, so a caller cannot probe which check failed; the
specific reason is only in the logs (from the `app.auth.service` logger).

| Status | Detail | Meaning |
| --- | --- | --- |
| 401 | `Missing or malformed bearer token` | No header, wrong scheme, or empty token |
| 401 | `Token has expired` | `exp` has passed |
| 401 | `Invalid token` | Not a JWT, or no matching signing key |
| 403 | `Invalid token` | Bad signature, issuer, audience, algorithm, or a missing/immature claim |
| 403 | `Forbidden` | Valid token, but the subject is not a known caller, or the caller is not allowed on this route |
| 503 | `Unable to verify token at this time` | The JWKS endpoint is unreachable or returned something unusable |

Tokens are never logged, and neither are exceptions' tracebacks for auth failures.

### Calling the search service

`SEARCH_API_AUTH` says how the API's own requests to the search service are authenticated:

- `none` (default): no `Authorization` header. Use this locally: the local stack does not
  set floci up to issue web identity tokens.
- `web-identity`: each request sends a web identity token from AWS STS as a bearer token, issued for
  `SEARCH_API_AUDIENCE`. The API's role must be allowed `sts:GetWebIdentityToken`.

Turn it on here before setting `USE_AUTH=true` on the search service, which then refuses requests
without a token.

Tokens are cached for each audience (`app/common/web_identity.py`). If STS issues none, or the search
service answers 401 or 403, a search answers 502, and a version being indexed is tried again rather
than given up as refused.

## API endpoints

| Endpoint                        | Description                    |
|:--------------------------------| :----------------------------- |
| `GET: /docs`                    | Automatic API Swagger docs (the same document is committed as `docs/openapi.json`; regenerate with `uv run task openapi`) |
| `GET: /health`                  | Health check endpoint          |
| `GET: /health/sqs-worker/status` | Whether uploads can be converted (503 while the queue has a problem, or none is configured) |
| `GET: /reference/schemes`       | Scheme options for the "Which scheme does this guidance relate to?" radios |
| `GET: /reference/audiences`     | Audience options for the "Who is this for?" checkboxes |
| `GET: /reference/systems`       | System options for the "What systems...?" checkboxes |
| `GET: /reference/guidance-types`| Guidance type options |
| `GET: /review/assets`           | Simple example endpoint        |
| `GET: /guides`                  | A page of guides, newest first; `limit`, `cursor`, and repeatable `scheme`, `system`, `audience`, `guidance_type` filters |
| `POST: /guides`                 | Starts converting an upload into a guide (202; 200 if it is converted already; 503 if the job cannot be sent) |
| `GET: /guides/{id}`             | A guide and all its versions   |
| `GET: /guides/{id}/content`     | The Markdown of a guide's newest version, as plain text |
| `GET: /guides/{id}/assets/{name}` | Gets asset content by name   |
| `POST: /guides/staging/callback` | cdp-uploader callback for an uploaded file (202; processed in the background) |
| `GET: /guides/staging/{file_id}` | Conversion outcome of a staged file, and how far its save has got (404 if unknown) |
| `POST: /admin/search-index/rebuild` | Starts sending every guide's newest version to the search service (201 at once; the log says how it went); body `{"requestedBy": ...}` |
| `GET: /guides/staging/batches` | The batches of guides that have not expired, newest first, with how many guides and problems each has |
| `GET: /guides/staging/batches/{file_id}` | How far a batch of guides uploaded as one zip file has got: its guides, and what stops it (404 if unknown or expired) |
| `POST: /guides/staging/batches/callback` | cdp-uploader callback for a zip file of guides (202; imported in the background) |
| `POST: /guides/staging/batches/{file_id}/conversions` | Starts converting the guides chosen from a batch, which go live as each finishes (202; 409 unless it is ready); body `{"fileIds": [...], "convertedBy": {"id": ...}}` |

All routes except `/health`, `/health/sqs-worker/status` and the generated docs require a token when `USE_AUTH=true`, see
[Authentication](#authentication).

## Further reading

- [`docs/guidance-document-storage.md`](./docs/guidance-document-storage.md) - how a parsed guide is laid out in S3
- [`docs/markdown-dialect.md`](./docs/markdown-dialect.md) - the Markdown dialect a parsed guide is written in
- [`docs/openapi.json`](./docs/openapi.json) - the committed OpenAPI document

## Custom Cloudwatch Metrics

`app/common/metrics.py` sends metrics through the
[aws embedded metrics library](https://github.com/awslabs/aws-embedded-metrics-python) in
the Embedded Metric Format (EMF).

**The calls**

The helper has the same calls as the UI's `@defra/cdp-metrics`, so the services'
metrics have the same shape:

```python
from app.common import metrics

metrics.counter("ConversionSaved")
metrics.millis("SomeDuration", 120, {"Size": "small"})
metrics.gauge("SomeLevel", 3)
with metrics.timer("SomeOtherDuration"):
    ...
```

**How it behaves**

- **`ENABLE_METRICS` gates it.** The app's lifespan passes it to `metrics.configure`; when it is off, every call does nothing, so callers never check.
- **It never raises or waits.** Each call queues its metric and returns, as the UI
  does. A thread of the helper's own sends each to the CloudWatch agent sidecar. A
  metric that can't be sent is logged as a warning and dropped. If the agent stops
  reading, up to 1,000 metrics wait, and any more are dropped, with a warning at most
  once a minute.
- **Stopping waits for it, briefly.** Once the queue consumer has stopped, the
  lifespan gives queued metrics up to 2 seconds to be sent (`metrics.drain`); any
  left after that are lost, with a warning, so a stuck agent cannot hold up shutdown.
- **Dimensions:** the ones you pass replace the library's defaults. Keep their values
  few and fixed: never a term, user, guide, file or session id.

**Where metrics go**

The library's own `AWS_EMF_*` variables decide this, and CDP sets them:

- `AWS_EMF_ENVIRONMENT=local` writes EMF lines to stdout. Use this to see metrics when
  running locally.
- Otherwise metrics go over TCP to the CloudWatch agent at `AWS_EMF_AGENT_ENDPOINT`.
- `AWS_EMF_NAMESPACE`, `AWS_EMF_LOG_GROUP_NAME`, `AWS_EMF_LOG_STREAM_NAME` and
  `AWS_EMF_SERVICE_NAME` are also read from the environment.

**Metrics the service sends**

CDP already covers the API's request counts and 5xx responses, MongoDB and the
queues, and search measures its own searches, so the API sends what only it can see:
how an upload gets from cdp-uploader to a saved guide.

Dimensions have a few fixed values each. A time of a conversion is only sent for one
that succeeded, as a failure's time says nothing about how long converting takes.

*An upload's first steps* (`app/guidance/documents/staging/upload_metrics.py`)

| Metric | Unit | Dimensions | When |
|---|---|---|---|
| `UploadCallback` | Count | `Result`: `accepted`, `duplicate` or `empty` | Each file in a callback from cdp-uploader: claimed and its check started, already claimed, or (`empty`, once for the callback) no completed file in it |
| `UploadRejected` | Count | `Reason`: `virus`; `invalid` (empty, too large or the wrong type); `failed` (cdp-uploader could not take it, or gave no code or one we do not know) | A file cdp-uploader refused |
| `UploadParse` | Count | `Outcome`: `parsed`, `invalid` or `error` | The check that a delivered file is a Word document. `error` is the check itself failing (S3 or MongoDB): nothing marks the file's record, which stays in progress, so the upload is left waiting |
| `UploadParseDuration` | Milliseconds | — | A check that found a document: download, full parse and the details read |

*Converting* (`app/guidance/conversion.py`)

| Metric | Unit | Dimensions | When |
|---|---|---|---|
| `ConversionDuration` | Milliseconds | `Size`: `small`, `medium` or `large` by the document's pictures | Everything the queue message did, for a delivery that converted the upload and saved it |
| `ConversionStageDuration` | Milliseconds | `Stage`: `read`, `parse`, `store`, `record` or `index` | Each stage of the same: reading the upload, parsing it, storing its pictures and Markdown, recording its version and document (and its links), and giving it to search |
| `ConversionSaved` | Count | — | An upload saved and handed to search. A delivery that only finishes what an earlier one began counts here but has no time |
| `ConversionFailed` | Count | `Outcome`: `retrying`, `final` or `unfixable` | A delivery failed. `unfixable` is a failure that retrying can't fix, including search refusing the version; `final` is the last delivery, before the message goes to the dead-letter queue |

The sizes' bounds, 10 and 50 pictures, are a guess: move them in `conversion.py` to
where real guides divide.

## Pipelines

### Dependabot

We have added an example dependabot configuration file to the repository. You can enable it by renaming
the [.github/example.dependabot.yml](.github/example.dependabot.yml) to `.github/dependabot.yml`

### SonarCloud

Instructions for setting up SonarCloud can be found in [sonar-project.properties](./sonar-project.properties)

## Licence

THIS INFORMATION IS LICENSED UNDER THE CONDITIONS OF THE OPEN GOVERNMENT LICENCE found at:

<http://www.nationalarchives.gov.uk/doc/open-government-licence/version/3>

The following attribution statement MUST be cited in your products and applications when using this information.

> Contains public sector information licensed under the Open Government license v3

### About the licence

The Open Government Licence (OGL) was developed by the Controller of Her Majesty's Stationery Office (HMSO) to enable
information providers in the public sector to license the use and re-use of their information under a common open
licence.

It is designed to encourage use and re-use of information freely and flexibly, with only a few conditions.
