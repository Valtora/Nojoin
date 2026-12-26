# Nojoin Development Setup

Prerequisites, local checks, CI, code conventions and the release workflow for working on Nojoin from source.

## Core Tooling

### General

- Git
- Docker

### Backend

- Python 3.12
- FFmpeg
- PostgreSQL development headers
- Compiler tools

On Debian or Ubuntu:

```bash
sudo apt install ffmpeg libpq-dev build-essential
```

On Windows, install FFmpeg on `PATH` and the Microsoft Visual C++ Build Tools.

### Frontend

- Node.js 26, as CI and `frontend/Dockerfile` use. `npm run test` needs at least 22.22.2, 24.15 or 26, the versions jsdom (the Vitest DOM environment) supports.
- npm

### Browser Capture

For manual capture checks:

- Chrome or another supported desktop Chromium browser on Windows, Linux or macOS, for shared-audio or microphone-only capture
- Firefox or Safari on desktop, or Chrome on Android or iOS, for microphone-only capture
- Microphone permission in the browser
- PipeWire screen capture, for shared-screen or system audio on Linux

## Fresh Checkout Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements/dev.txt
pre-commit install   # optional: Ruff, whitespace and the doc and Alembic validators on commit

cd frontend
npm install
```

`requirements/dev.txt` is the test stack (with PyPI's torch, which runs on the CPU) plus the lint, format and type tooling. On a GPU host that runs the live processing stack, install `requirements/local.txt` instead. `requirements/backend.txt` and `requirements/worker.txt` are the API and worker runtime sets.

## Required Pull Request Checks

The `CI` workflow in [ci.yml](../.github/workflows/ci.yml) runs on pull requests and on pushes to `main`. A `Detect changes` job classifies the diff with `dorny/paths-filter`, and each heavy job runs only when its paths changed:

| Check | Runs when these changed |
| --- | --- |
| `Backend tests` | `backend/**`, `requirements/**`, `pyproject.toml`, `frontend/src/lib/processingTuning.json`, `scripts/**` |
| `Migrations (Postgres)` | `backend/alembic/**`, `backend/alembic.ini`, `backend/models/**`, `scripts/check_migrations.py`, `requirements/backend.lock` |
| `Python quality` (Ruff lint and format check, file-size and blind-except gates, mypy, the LLM calls against the api image's SDKs) | the `Backend tests` paths |
| `Frontend lint` (ESLint and the contrast gate) | `frontend/**` |
| `Frontend unit tests` | `frontend/**` |
| `Frontend build` | `frontend/**` |
| `Site build` (Astro build and the contrast gate) | `site/**`, `frontend/src/app/tokens.css`, `frontend/scripts/check-contrast.mjs` |
| `Telemetry worker` (tsc and Vitest) | `telemetry/**` |
| `Demo server` (pytest) | `demo/**` |
| `Proton helper` (gofmt, go vet, go test, a static build and a `version` call) | `proton/**`, and the deployment paths |
| `Docs validation`, `Alembic validation`, `Whitespace check`, `Held pin drift check` | always run |
| `Dependency vulnerability scan` (Trivy) | always runs, never fails |

The backend suite runs in two jobs at once, `Backend tests, part 1` and `part 2`, each with four pytest-xdist workers. [suite_shards.py](../backend/tests/suite_shards.py) gives each test file to one part, and every part reports what it collected and what it ran. `Backend tests` then reads the reports with [check_test_shards.py](../scripts/check_test_shards.py) and fails unless every test collected ran in exactly one part. A skipped test counts as run, so the job also names every skip: more than usual means the runner has lost something, such as ffmpeg or Postgres. To change the number of parts, edit the `shard` list in `ci.yml`. The runners have no GPU, so these jobs install torch from PyTorch's CPU index.

A change to a deployment path (`docker/**`, `docker-compose*.yml`, `nginx/**` or `.github/workflows/ci.yml`) also runs the first seven jobs. Other workflow files run only the always-on jobs.

The one required status check is `CI gate`. It depends on every job except the dependency scan, fails if any of them failed or was cancelled, and counts a skipped job as a pass, so it reports on every pull request, documentation-only ones included. `Backend tests` is the exception: when its paths changed, the gate needs a pass, because a skip there means a part never reported.

Local equivalents:

```bash
source .venv/bin/activate
python scripts/check.py           # Ruff lint and format check, whitespace, file size, blind-except reasons, held pins, mypy, doc and Alembic validators, pytest
python scripts/check.py --fix     # apply Ruff fixes and formatting first
python scripts/check.py lint typecheck   # a subset, by name

cd frontend
npm run lint
npm run check:contrast
npm run test
npm run build

# Only when telemetry/ changed
cd ../telemetry
npm ci
npm run typecheck
npm test
```

`pytest` alone runs the suite in one process. With pytest-xdist installed (`pip install pytest-xdist`), `pytest -n 4 --dist worksteal` runs it as a CI job does, and `pytest --shard=1/2` runs one part.

The check names are `lint`, `format`, `whitespace`, `filesize`, `blindexcept`, `heldpins`, `typecheck`, `docs`, `alembic` and `tests`. The demo server's tests are in [demo/README.md](../demo/README.md#tests).

### The Proton Helper

Proton Calendar runs through `nojoin-proton`, a Go program in [proton/](../proton/) that the `api` and `worker-io` images build in a `proton-helper` stage and copy to `/usr/local/bin/nojoin-proton`. Python runs it once per operation with JSON on stdin and stdout; [proton/PROTOCOL.md](../proton/PROTOCOL.md) is the contract, and any change to a request or result changes that file in the same commit. `NOJOIN_PROTON_HELPER` points Nojoin at another binary and `NOJOIN_PROTON_API_BASE_URL` at another API, for tests only: the session's secrets go to whatever host it names.

```bash
cd proton
gofmt -l .                 # must print nothing
go vet ./...
go test ./...              # the fake Proton server (internal/fakeproton) does real SRP and card checks
go build -trimpath -o /tmp/nojoin-proton ./cmd/nojoin-proton
go build -trimpath -o /tmp/nojoin-proton-fake ./cmd/nojoin-proton-fake
printf '{"v":1,"op":"version"}' | /tmp/nojoin-proton
```

The backend's Python tests use a fake helper script and need no Go. The end-to-end test, [test_proton_end_to_end.py](../backend/tests/test_proton_end_to_end.py), runs the real helper against `nojoin-proton-fake` on loopback when both are named:

```bash
NOJOIN_TEST_PROTON_HELPER=/tmp/nojoin-proton NOJOIN_TEST_PROTON_FAKE=/tmp/nojoin-proton-fake \
  pytest backend/tests/test_proton_end_to_end.py
```

`nojoin-proton-fake -listen 0.0.0.0:8080` also serves a throwaway stack: set `NOJOIN_PROTON_API_BASE_URL` on its `api` and `worker-io` to that address, and sign in with the made-up account it prints. Nothing in CI or a sandbox ever contacts Proton's servers.

### Branch Protection

Branch protection lives in GitHub's settings, outside the repository. To restore it on `main`, apply this with an authenticated `gh`:

```bash
gh api -X PUT repos/Valtora/Nojoin/branches/main/protection --input - <<'JSON'
{
  "required_status_checks": {
    "strict": true,
    "contexts": [
      "CI gate"
    ]
  },
  "enforce_admins": true,
  "required_pull_request_reviews": {
    "dismiss_stale_reviews": true,
    "require_code_owner_reviews": false,
    "required_approving_review_count": 0
  },
  "required_linear_history": true,
  "required_conversation_resolution": true,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "restrictions": null
}
JSON
```

`PUT` replaces the whole protection object, so a field left out is switched off.

None of these settings can lock out a sole maintainer. GitHub never lets an author approve their own pull request, so `required_approving_review_count` stays `0` and `require_code_owner_reviews` stays `false` while there is one maintainer; [CODEOWNERS](../.github/CODEOWNERS) still requests a review on every pull request. `enforce_admins` holds the owner to `CI gate` too, and the owner can still change protection under **Settings > Branches**. When a second maintainer joins, set `require_code_owner_reviews` to `true` and `required_approving_review_count` to `1`.

Require `CI gate` and nothing else. The individual CI jobs are skipped when their paths are untouched, and the jobs in [release.yml](../.github/workflows/release.yml) run only on a tag push, so requiring any of them would leave every pull request waiting on a check that never reports. Branch protection does not govern tags in any case: the release gates itself, as [Gated Tag Publication](#gated-tag-publication) describes.

## Verification By Change Scope

- Backend or worker code: `pytest`, or `python scripts/check.py` for every Python gate.
- Bulk database reads or writes whose size follows the data: also `pytest` with `NOJOIN_TEST_POSTGRES_URL` set. See [Bind Parameter Limits](#bind-parameter-limits).
- Alembic migrations: `python3 scripts/validate_alembic.py`, which needs exactly one head, and `python3 scripts/check_migrations.py` against a throwaway Postgres. See [Running Migrations Against Postgres](#running-migrations-against-postgres).
- Frontend code: `npm run lint`, `npm run check:contrast`, `npm run test` and `npm run build`. Once `node_modules` is installed, none of them needs network, so they run in a container on `--network none`. The fonts are in the repository rather than fetched from Google at build time ([DESIGN.md](DESIGN.md#font-files)).
- Design tokens (`frontend/src/app/tokens.css`, `frontend/src/app/palettes.css`, `site/src/styles/site-tokens.css`): `npm run check:contrast`, which fails on any declared pairing below its threshold in any theme or palette. A new token drawn on or behind another needs its pairing added to `frontend/scripts/check-contrast.mjs`. [DESIGN.md](DESIGN.md#accessibility) has the thresholds.
- Marketing site (`site/`): `cd site && npm ci && npm run build` on Node 26. Use `npm ci`, never `npm install`, because an older npm rewrites `site/package-lock.json` in a way CI rejects. [SITE.md](SITE.md) has the preview and review runbook.
- Browser capture: the frontend checks plus the manual checks in [Browser Capture Development](#browser-capture-development).
- Recording actions: change [useRecordingActions.ts](../frontend/src/components/recordings/_hooks/useRecordingActions.ts), not a surface, then run the frontend checks.
- Security-sensitive changes: rerun the checks for the affected auth or session path, and update [SECURITY.md](SECURITY.md) in the same pull request when behaviour changes.
- Documentation only: `python3 scripts/validate_docs.py`.
- Deployment or release workflow: the backend, frontend, docs and Alembic checks together.

## Containerised Source Stack

The repository ships no development compose override. To run the whole stack from source, put the [Localhost Dev Compose Template](#localhost-dev-compose-template) at the end of this document in your ignored `docker-compose.yml`. Building the images needs Docker Engine 28 or later (BuildKit 0.20). It builds the application images locally, names every container `nojoin-dev-*`, keeps PostgreSQL, Redis and Nginx on their upstream images, and serves `https://localhost:14443` from the `frontend` container through the `nginx-dev` proxy.

1. Run `cp .env.example .env` and set `FIRST_RUN_PASSWORD` in `.env`. To use the template's `nojoin_dev` database name, also set `POSTGRES_DB=nojoin_dev` there. Leave `.env.example` unchanged.
2. Copy the template into `docker-compose.yml`. Its `nginx-dev` service also joins an external `proxy_net` network for an edge proxy, so either create that network once with `docker network create proxy_net`, or remove `proxy_net` from `nginx-dev` and from the top-level `networks`.
3. Without an NVIDIA GPU, remove the `deploy` block from `worker-gpu` ([CPU-Only Deployment](DEPLOYMENT.md#cpu-only-deployment)).
4. Give `data/` to uid 10001, the user the images run as: `mkdir -p data && sudo chown 10001:10001 data` ([Data Directory Ownership](DEPLOYMENT.md#data-directory-ownership)).
5. Start the stack:

   ```bash
   docker compose up -d --build
   ```

6. Open `https://localhost:14443`.

### Incremental Rebuild Loop

```bash
docker compose up -d --build api
docker compose up -d --build worker-gpu worker-cpu worker-io worker-parse
docker compose up -d --build frontend
```

- `api`: after API or shared backend changes.
- The four worker lanes: after worker code, dependency or image changes. Name all four. `worker-gpu` and `worker-cpu` run the shared worker image, `worker-io` layers its own image on top of it, and `worker-parse` runs the `worker-io` image.
- `frontend`: after frontend changes you want to see through Nginx.

`frontend` waits for a healthy `api`, and `nginx-dev` for a healthy `api` and `frontend`. Starting a service does not start the services that depend on it, so to bring `https://localhost:14443` back from a stopped stack, name the proxy as well:

```bash
docker compose up -d --build api frontend nginx-dev
```

To discard cached layers, or when the application services drift out of step, rebuild from clean:

```bash
docker compose down
docker compose build --no-cache api worker-gpu worker-cpu worker-io frontend
docker compose up -d --force-recreate
```

`worker-parse` is absent from the build list because it has no build of its own; `--force-recreate` gives it the fresh `worker-io` image.

### Optional Backend Source-Mount Patch

To run Python changes without rebuilding the API and worker images, patch your `docker-compose.yml` as below. The source mount goes once into the shared `x-worker-runtime` anchor, so every lane picks it up, and each lane's command is wrapped in `watchmedo`, which restarts the worker when a `.py` file under `backend/` changes. The pattern is `**/*.py` because watchdog 7 matches it against the whole path: `*.py` matches no file under `backend/`, so the worker would never restart. The API loads a change on `docker compose restart api`.

```yaml
x-worker-runtime: &worker-runtime
  volumes:
    - .:/app
    - ./data:/app/data
    - model_cache:/home/appuser/.cache
    - /sys/class/drm:/sys/class/drm:ro

services:
  api:
    command: uvicorn backend.main:app --host 0.0.0.0 --port 8000
    volumes:
      - .:/app
      - ./data:/app/data
      - model_cache:/shared_model_cache:ro

  worker-gpu:
    command: watchmedo auto-restart --directory=./backend --patterns='**/*.py' --recursive -- celery -A backend.celery_app.celery_app worker -Q gpu --pool=solo --concurrency=1 --loglevel=info

  worker-cpu:
    command: watchmedo auto-restart --directory=./backend --patterns='**/*.py' --recursive -- celery -A backend.celery_app.celery_app worker -Q cpu --pool=prefork --autoscale=3,1 --max-memory-per-child=400000 --loglevel=info

  worker-io:
    command: watchmedo auto-restart --directory=./backend --patterns='**/*.py' --recursive -- celery -A backend.celery_app.celery_app worker -Q io -B -s /app/data/celerybeat-schedule --pool=prefork --autoscale=4,1 --max-memory-per-child=400000 --loglevel=info

  worker-parse:
    command: watchmedo auto-restart --directory=./backend --patterns='**/*.py' --recursive -- celery -A backend.celery_app.celery_app worker -Q parse --max-tasks-per-child=25 --pool=prefork --autoscale=2,1 --max-memory-per-child=400000 --loglevel=info
```

Keep each lane's `-Q`, `--pool`, `--concurrency` or `--autoscale`, `--max-memory-per-child` and `--max-tasks-per-child` as the template has them, and `-B` on `worker-io` alone. A lane without `-Q` drains the GPU queue, where unrouted tasks land, and a second `-B` fires every periodic job twice. The pool is part of the dispatch model, and the parse lane's recycle limit overrides a global default of 500; `backend/tests/test_dev_compose_template.py` fails if a copy drifts. `worker-gpu` restarts itself in place when idle, and `watchmedo` keeps watching it, since the process ID does not change. See [Worker Concurrency Lanes](DEPLOYMENT.md#worker-concurrency-lanes), [Worker Child Recycling](DEPLOYMENT.md#worker-child-recycling) and [Idle Worker Restart](DEPLOYMENT.md#idle-worker-restart).

The patch changes nothing for the frontend: rebuilding `frontend` is still how `https://localhost:14443` updates.

### Optional Host-Run Frontend Workflow

For the fastest UI loop, run Next.js on the host. This is a separate mode: Nginx must proxy to the host process instead of the `frontend` container, which takes a local patch to your `docker-compose.yml` and to the tracked `nginx/nginx.conf` (do not commit it). Rebuilding the `frontend` container then changes nothing at `https://localhost:14443`, and you keep the host process running yourself.

```bash
cd frontend
npm install
NEXT_PUBLIC_API_URL=/api npm run dev -- --hostname 0.0.0.0
```

`npm run dev` serves on port 14141. Development mode is more forgiving than a production build, so run `npm run lint` and `npm run build` before you push.

To run other code on the host against containerised services, start only the services you need, such as `db` and `redis`. The template publishes neither PostgreSQL nor Redis, so add `ports` entries for them in your `docker-compose.yml`.

### Throwaway Stacks and the Fake LLM Server

A stack started for a browser or end-to-end test puts every container on one internal Docker network: Postgres, Redis, the API, the workers, Nginx and the browser that drives it. An internal network reaches its own containers and nothing else. Publish no port, and never use `--network host`, which reaches every service on the host and on its LAN. Give the stack its own data directory, and name each container with one prefix and its role (`agent-e2e-pg`, `agent-e2e-api`, `agent-e2e-fakellm`), so that one filter finds the whole stack when it comes down.

Notes, Meeting Chat, Meeting Edge, AI analytics, glossary and task suggestions, document image parsing and **Test connection** call [scripts/dev/fake_llm_server.py](../scripts/dev/fake_llm_server.py) on that network in place of a model. It answers the Ollama API calls Nojoin makes (`GET /api/tags`, `POST /api/show` and `POST /api/chat`, streamed or not) with canned answers that are the same on every run, and logs each request's task and size but never its text. For a meeting with captures, its notes place the first, write the second's marker inside a list item, name one that does not exist and leave the rest out, so the worker's check has work to do ([Captures In Notes](ARCHITECTURE.md#captures-in-notes)). Its glossary suggestions are six terms, one of them a mishearing, and a person the **Glossary** tab leaves out. Its task suggestions are four tasks: one for Alice Example due the Friday after the meeting date the prompt gives, one assigned to nobody, one for Bob Example with no deadline, and one whose deadline falls before the meeting, which the **Tasks** tab keeps without it. A prompt that holds the list a refresh replaces gets that list back in the same words, with one more task whose detail says how many it held. It lists six models. `fake-llm` accepts images and `fake-text` refuses them, which exercises the downgrade to a structural parse; **Test connection** passes on both, and reads a model the server does not list as one it does not know. Four fail on every chat, for the live calls' backoff: `fake-401` refuses the credential, `fake-429` rate limits with a `Retry-After` of `--retry-after` seconds (60 unless set), `fake-500` answers a server error, and `fake-slow` answers only after `--slow-seconds` (120 unless set, past the 90 s live timeout). Run two servers, one as the primary and one as the fallback, to watch a failing primary back off while the fallback answers. Its context window behaves as Ollama's does, at four bytes a token, so `OLLAMA_CONTEXT_WINDOW=4096` sends a long meeting through the notes-in-parts path.

The server needs only Python's standard library, so it runs in the worker image that `docker compose build worker-gpu` produces, `nojoin-worker:local`:

```bash
docker network create --internal agent-e2e-net
docker run -d --rm --name agent-e2e-fakellm --network agent-e2e-net \
  --memory 256m --memory-swap 256m --user "$(id -u):$(id -g)" \
  --cap-drop ALL --security-opt no-new-privileges \
  -v "$PWD/scripts/dev:/fake:ro" --entrypoint python \
  nojoin-worker:local /fake/fake_llm_server.py --host 0.0.0.0 --port 11434
```

Point the stack's API and workers at it in their environment, then choose `fake-llm` as the model in the setup wizard or **Settings > AI providers**:

```bash
LLM_PROVIDER=ollama
OLLAMA_API_URL=http://agent-e2e-fakellm:11434
```

A URL set in the environment is the install's configured Ollama URL, which the URL check accepts on a private network. `docker logs agent-e2e-fakellm` lists every call the stack made. To tear down, stop `agent-e2e-fakellm` and the stack's other containers, then run `docker network rm agent-e2e-net`.

The [transcription endpoint](ADMIN.md#transcription-endpoint) has a sibling, [scripts/dev/fake_stt_server.py](../scripts/dev/fake_stt_server.py), which answers `POST /v1/audio/transcriptions` and `GET /v1/models` as an OpenAI-compatible speech-to-text service does, also from the standard library alone. It reads the uploaded WAV's length and answers one canned sentence every 5 s, and no speech for a WAV of exact zeros, such as the second of silence **Test connection** sends. It logs each request's model, size and outcome, never its text or key. Its models cover each answer Nojoin must read: `fake-stt` gives OpenAI's top-level word list, `fake-stt-segment-words` a faster-whisper server's words inside segments, `fake-stt-no-words` segments with no words (the forced aligner's case), `fake-stt-no-granularities` refuses `timestamp_granularities[]` with a 400, and `fake-stt-text` answers text with no timestamps. `fake-stt-401`, `fake-stt-429` (with `--retry-after`), `fake-stt-500` and `fake-stt-slow` (with `--slow-seconds`) fail every request, and an upload over 25 MiB gets 413. `--api-key` makes it refuse a request without that bearer key. Run it on the stack's network as the fake LLM server runs, with `/fake/fake_stt_server.py --host 0.0.0.0 --port 8000`, set `TRANSCRIPTION_ENDPOINT_API_KEY` in the API's and workers' environment if you gave it a key, and enter `http://agent-e2e-fakestt:8000/v1` and a model under **Settings > Transcription > Transcription endpoint**, with **OpenAI-compatible service** as the provider. [test_fake_stt_server.py](../backend/tests/test_fake_stt_server.py) runs the real engine against it on loopback.

To check a provider against the real service, [scripts/dev/check_transcription_provider.py](../scripts/dev/check_transcription_provider.py) sends one short clip through Nojoin's own engine and prints the segment and word counts, the language and the first words' timings, never the key or the account ID. It needs the backend's Python dependencies and the provider's key in the environment (`OVH_AI_ENDPOINTS_TOKEN`, `CF_WORKERS_AI_TOKEN` with `CLOUDFLARE_ACCOUNT_ID`, or `TRANSCRIPTION_ENDPOINT_API_KEY`), and sends the first 30 s of the file by default:

```bash
CF_WORKERS_AI_TOKEN=... CLOUDFLARE_ACCOUNT_ID=... \
  python scripts/dev/check_transcription_provider.py --provider cloudflare --audio clip.wav
```

`--provider ovh` needs only the OVHcloud token, and `--provider openai_compatible` also takes `--url` and `--model`. `--live` sends the clip as live captions would (#1143), a request for every 2 s of it with up to 5 s of run-up, and prints each request's time to answer and word count, the median and slowest, how many answers had word timings and how much audio went for each second of the clip. CI never runs it: it spends the provider's allowance.

## Backend Development Notes

```bash
alembic -c backend/alembic.ini upgrade head                           # apply migrations
alembic -c backend/alembic.ini revision --autogenerate -m "message"   # create a revision
python -m backend.startup_canonical_cutover                           # run the legacy recording sweep alone
```

- The Alembic config is `backend/alembic.ini`, and it resolves its paths from its own directory, so `-c` works from any working directory. The API image sets `ALEMBIC_CONFIG` to it, so `docker compose exec api alembic ...` needs no `-c`.
- Never delete or rename a committed Alembic revision.
- The API image's entrypoint runs Alembic (`backend.startup_migrations`), then the canonical cutover sweep for pending legacy recordings, then the server. `NOJOIN_SKIP_STARTUP_CANONICAL_CUTOVER=1` skips the sweep for local debugging, and `NOJOIN_STARTUP_CANONICAL_CUTOVER_BATCH_SIZE` sets its batch size (default `100`).
- The dev template sets `NOJOIN_AUTO_REPAIR_MISSING_ALEMBIC_REVISIONS=true` on `api`. A database stamped with a revision that is missing from your checkout is then restamped to the current head before `alembic upgrade head`. Use it only on disposable databases; on a persistent one, repair the graph or the stamp by hand.

### Running Migrations Against Postgres

`validate_alembic.py` checks only the revision graph. `check_migrations.py` runs the chain on a real Postgres: base to head on an empty database; then it seeds awkward values, downgrades the newest migration and applies it again with that data present; then it asserts the database is at head.

```bash
docker run -d --name nojoin-migcheck -e POSTGRES_PASSWORD=test \
  -e POSTGRES_USER=postgres -e POSTGRES_DB=nojoin_migration_check \
  -p 55432:5432 pgvector/pgvector:pg18-trixie

DATABASE_URL=postgresql://postgres:test@localhost:55432/nojoin_migration_check \
  python3 scripts/check_migrations.py

docker rm -f nojoin-migcheck
```

The seed puts JSON `null` in `jsonb` columns, which the manual speaker merge writes when it clears a voiceprint. Postgres may evaluate the two sides of `AND` in either order, so `jsonb_typeof(col) = 'array' AND jsonb_array_length(col) > 0` can still abort on those rows. Use a plain comparison such as `col <> '[]'::jsonb`.

### Bind Parameter Limits

PostgreSQL accepts at most 65535 bind parameters in one statement. asyncpg, the API's driver, stops at 32767, and psycopg 3, the workers' driver, at 65535. SQLAlchemy checks neither, so a multi-row insert or a large `IN` clause builds and then fails at execution once the data is large enough, and a statement between the two limits works in a worker and fails in the API.

When the number of rows or items comes from the data, including a list in a request body, batch it with `bind_batches` from [backend/utils/db_batching.py](../backend/utils/db_batching.py), whose `MAX_BIND_PARAMS` (30000) sits under both limits. Pass `params_per_item` for a multi-row insert, where each row binds every column; the default of 1 suits an `IN` clause.

The suite runs on SQLite, which accepts far more parameters, so a SQLite test passes on a statement Postgres rejects. Tests that need the real limit take the `postgres_test_url` fixture, which skips unless `NOJOIN_TEST_POSTGRES_URL` names a server. CI sets it for `Backend tests`. Locally:

```bash
docker run -d --rm --name nojoin-test-pg \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=nojoin_test \
  -p 55432:5432 pgvector/pgvector:pg18-trixie

NOJOIN_TEST_POSTGRES_URL=postgresql://postgres:postgres@localhost:55432/nojoin_test pytest
```

### Test Reliability

- **Parallel runs.** Under `pytest -n`, [xdist_worker.py](../backend/tests/xdist_worker.py) gives each worker its own database on the `NOJOIN_TEST_POSTGRES_URL` server, named after the worker (`nojoin_test_gw0`), and its own temporary directory, and removes both at the end. The data directory is each process's own already. A run that was killed leaves its databases behind, and the next one replaces them. `pg_locks` and `pg_stat_activity` cover the whole server, so the tests that wait for a lock count only sessions on `current_database()`.
- **Shared API app.** FastAPI resolves an app's routes on its first request, 0.1 to 0.3 s for the whole API. `shared_api_app` in [shared_app.py](../backend/tests/shared_app.py) hands a test an app that keeps its resolved routes from the last one. `conftest.py` clears its dependency overrides after each test, and drops an app the test changed in any other way.
- **Durations.** `pyproject.toml` sets `--durations=15`, so every `pytest` run lists the fifteen slowest tests. If a test you touched is near the top, trim its fixtures or narrow it. A slow test worth keeping gets a tracking issue with the `slow-test` label.
- **Flaky tests.** Report a test that passes and fails with no code change as described in [CONTRIBUTING.md](../.github/CONTRIBUTING.md#reporting-issues); triage adds the `flaky` label. Fix it by removing the nondeterminism (timing, ordering, shared state, network), not by re-running it. A skip or `xfail` needs a linked issue and a stated condition for removing it.
- **No Redis.** `backend/tests/conftest.py` fails any test that opens a Redis connection, printing `Test opened a real Redis connection` and the call site. Take the `stub_celery_dispatch` fixture for a Celery dispatch, `stub_meeting_edge_dispatch` for transcript mutations, or stub the client the code uses. Stub an attribute on a shared object (`celery_app.send_task`) or a function in its defining module; a stub on a package that re-exports a helper misses callers that imported the name earlier.
- **No outside network.** `conftest.py` fails any test that resolves or connects to a host other than loopback, a Unix socket or the host in `NOJOIN_TEST_POSTGRES_URL`, printing `Test reached outside the suite's network`, the host and the call site. A lookup counts as much as a connection, so a URL check that resolves `ollama.example.com` trips it too. Stub the client, or `socket.getaddrinfo` for a URL check as [test_ollama_ssrf_policy.py](../backend/tests/test_ollama_ssrf_policy.py) does. The guard sees Python's socket calls only: a connection made from C (libpq, behind psycopg) shows at its name lookup, and a subprocess not at all. Run the suite on a network with no way out, `--network none` or an internal Docker network beside a Postgres container, to cover those. A test that needs a model talks to the [fake LLM server](#throwaway-stacks-and-the-fake-llm-server) on loopback, as [test_fake_llm_server.py](../backend/tests/test_fake_llm_server.py) does.
- **No model downloads.** `conftest.py` sets `HF_HUB_OFFLINE=1`, so huggingface_hub, and fastembed through it, fail at once instead of downloading a model, and the suite passes the same with or without network. It also fails any test that loads the real text embedding model, printing `Test loaded the real text embedding model` and the call site, because every caller of the embedding service swallows the error. Take the `stub_text_embedding` fixture, which returns one fixed vector per text. A test that means to use the real model from the model cache takes `@pytest.mark.real_text_embedding`.
- **No writes to the checkout.** The backend fixes its data paths on import, so `conftest.py` points `NOJOIN_DATA_DIR` at a temporary directory before it imports anything, and removes the directory after the run. `config.json`, the JWT keyring, the data encryption key, logs, documents and recordings land there, in a test's subprocesses too, and the suite passes on a read-only checkout. pytest's own cache, `.cache/pytest`, is the one write left, and a read-only checkout only warns about it (`-p no:cacheprovider` turns it off). A test that needs a data directory of its own patches `path_manager` onto `tmp_path`, as [test_telemetry.py](../backend/tests/test_telemetry.py) does. `NOJOIN_DATA_DIR` moves a source checkout's `data/` as it does a container's.
- **No checkout `.env`.** `backend.core.db`, `backend.core.redis` and `config_manager` load `.env` when they are imported, and find the checkout's copy from any working directory. `conftest.py` sets `PYTHON_DOTENV_DISABLED=1` before it imports anything, so the suite and a test's subprocesses never read it, as in CI. It also removes `LLM_PROVIDER` and every `GEMINI_`, `OPENAI_`, `ANTHROPIC_` and `OLLAMA_` variable, with their `SECONDARY_` forms, so a provider exported in your shell does not choose one for the tests either. A test that needs one sets it with `monkeypatch.setenv`. Pass `NOJOIN_TEST_POSTGRES_URL` and any other test setting on the command line, not in `.env`.
- **Model registry.** `conftest.py` imports `backend.models.registry`, so a test module behaves the same alone as in the full suite. `test_api_mapper_configuration.py` checks that each real entry point registers every model.
- **Postgres setup.** A test that needs the models' tables on Postgres calls `fresh_schema` from [postgres_setup.py](../backend/tests/postgres_setup.py) in a schema of its own. The schema is built once per session and emptied for each test after that, and built again if a test changed its objects. A migration test brings its empty scratch database to the revision before the one it tests with `migrate_empty_database`, which runs Alembic once per revision in a session and copies the result.
- **Image boundaries.** CI installs the API and worker requirements together, so a test passes on an import that one of the images cannot make. `test_api_torch_boundary.py` imports API modules with torch blocked, and `test_worker_import_boundary.py` imports worker modules with FastAPI and the API's other packages blocked ([Worker imports](#audio-processing--ml-operations)).
- **ffmpeg.** Tests that run real media through ffmpeg skip when `shutil.which("ffmpeg")` finds nothing. CI installs Ubuntu's full ffmpeg 6.1; the images ship their own trimmed 8.1 build ([The FFmpeg Build](#the-ffmpeg-build)). A test that depends on one version's behaviour should say which. Make and inspect fixtures with `FFMPEG` and `FFPROBE` from [media_tools.py](../backend/tests/media_tools.py), never a bare `"ffmpeg"`: the images' build has no lavfi sources and few encoders, so inside an image `NOJOIN_TEST_FFMPEG` and `NOJOIN_TEST_FFPROBE` name a full build for fixtures while the code under test runs the image's own. To simulate a host without ffmpeg, point `PATH` at an empty directory with `monkeypatch.setenv`.

### Native Nemotron Runtime Checks

[The evaluation](evaluation/nemotron-710.md) separates official weight checks, native accuracy and the failed numerical match with NeMo. The [regression fixture](../backend/tests/fixtures/nemotron/README.md) records extraction, hashes, packet times and tolerances. Live labels use the production scheduler; the independent [final speaker pass](ARCHITECTURE.md#final-speaker-pass) combines community-1 with offline Nemotron when eligible.

CPU CI replays recorded window results through the production scheduler, checking PCM slices, overlapping clips, hashes, first/end-of-file flags, cache continuity and frame availability times. It needs no model weights, GPU, network or ffmpeg and tests scheduling rather than inference. Combined-engine tests must exercise both engines' packet loop: backlogs and paced overlapping clips must produce identical model calls, switch times and speaker mappings. Inject at `infer_window`, before packet scheduling completes.

Tests must distinguish fp32 probability sums for live line decisions from float16 `> 0.5` activity for routing. Cover the live switch at 200 active frames on each of eight channels, stable turn IDs through back-fill and re-clustering, permanent gap/failure fallback, unique display numbers, line callbacks without side effects, manual names/assignments, and restart decisions saved before DB publication. Each new behavioural test needs a deliberate mutation that makes it fail. Declare development accuracy thresholds before held-out checks; historical mappings that used future labels cannot validate production. Count every transcript line, including those beyond the last native frame.

Final-pass tests cover eligibility, eighth-channel routing (all eight channels full, or one short of `FULL_SLOT_SECONDS`), float32 interval thresholds, overlap mapping and ties, separate identities, duplicate intervals and short fragments. Check unchanged community fallback, sequential model release, cancellation/time-limit propagation and downstream pipeline order. Keep live line-accuracy comparisons separate from final DER; neither describes named-person recognition or end-to-end ASR quality.

```bash
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 pytest -q backend/tests/test_nemotron_*.py
python scripts/check_held_pins.py --offline
python scripts/evaluate_nemotron.py --recorded-only
```

The real inference regression skips unless `NOJOIN_RUN_NEMOTRON_INFERENCE=1`, CUDA is available and `NOJOIN_NEMOTRON_MODEL_DIR` names the exact verified local snapshot. That path is a test-only asset selection, not a production repository/revision override. Run it in a throwaway GPU container with network disabled after preparing the three assets; it never downloads from pytest. It checks the production loader, independent CPU/CUDA frontend equivalence, recorded probabilities and cache checkpoints against the same checkpoint revision, whatever Transformers and Torch versions are installed. Frontend tolerances are separate from posterior/cache tolerances. Regeneration is an explicit developer operation described in the fixture README, never part of pytest.

The Transformers pin in `requirements/worker.txt` is inherited by CI and local requirements and moves with ordinary Dependabot updates. Nothing refuses another installed version: the loaders check classes, configuration, geometry, weight keys and shapes, and the asset manifest names only the checkpoint revision and file digests, so a bump does not re-prepare unchanged model files. Run the real inference regression above on a Transformers bump; it compares outputs, not versions. The installed Transformers and torch versions are part of Nemotron's runtime fingerprint, so a capture whose saved live cache predates a bump of either is not resumed with Nemotron; its labels continue with clustering. A checkpoint change still needs new golden and comparison evidence. The worker image constructs the native model and processor without weights or network to catch missing dependencies during the build. API and CPU-worker import tests guard the lazy ML boundary.

Run the backend suite once with ffmpeg and ffprobe absent from `PATH` as well as the normal checks. No test may contact Redis; take `stub_celery_dispatch` when exercising preparation dispatch.

## Browser Capture Development

Capture code lives in `frontend/src/lib/capture/`. After a capture change, check whichever of these apply:

- Shared recording layout: follow recording → paused → resumed → uploading after Stop → queued → processing → processed, then a processing failure → error. The title editor, tags, calendar link, mobile back button and tabs stay in the same shell. The header swaps waveform/transport for upload stages, queue/progress/ETA/discard, then the existing player; the transcript remains visible throughout.
- Delay Stop's metadata responses while the local uploader drains a backlog: finalising guards and upload stage/backlog remain accurate. Reopen queued and processing recordings, including a file import: each reads the in-flight transcript without showing browser transport or a waveform for the import. Block the first settled full transcript read, then allow a retry; the feed stays until success. Repeat with an authoritative empty result and check old feed/metadata text disappears.
- While recording A, browse recording B and back: B's header has no transport for A, and the recording bar above it still controls A without covering B's title or tags. Open A on a second device: server status, transcript, notes and documents remain available, with no local transport; interrupted-capture recovery stays in the global dialog.
- Change desktop/mobile tabs and reopen remembered tabs during capture and processing. Generated Notes, Analytics and Chat must not start finished-recording work. Transcript/group/menu, speaker, note and file playback and all export paths stay unavailable until settled; repeat by starting reprocessing with an export dialog already open. Finished missing-audio/error behaviour remains intact.
- Shared side panels: in recording, paused, uploading, queued, processing, processed and error states, open **Speakers**, **Your notes**, **Captures** and **Meeting Edge** on desktop and mobile. **Your notes** shows once per layout: in the side column on desktop and as a tab after **Meeting notes** on a phone, never both. Check remembered selection after reload, Left/Right wrapping and Home/End, collapse to the desktop rail and reopen each panel. Resize mobile to desktop while a mobile-only panel is selected, then back; selection/focus stays usable and capture continues.
- Leave a note draft with a file attached, navigate between tabs, then Stop and wait for the finished transcript. Keep text, file and the typing-start time, Before/After, chosen-line and selected-text placements, each shown above the box; only its **✕** or another choice from the composer's **⋯** retargets them. A draft kept by an older build in the removed "at send" mode restores as typing start. A new blank finished draft goes before the transcript, and an After choice from **⋯** survives sending another note; during capture a Before/After choice applies to one note. Keep one composer and one draft recovery owner, including with an empty transcript; failed notes/uploads retain Retry/Discard and pending point/selection notes stay by their lines. Attach a document from the header with Documents already open and check parsing status refreshes there.
- Meeting Edge: preserve stored summary, questions, history and focus through Stop, processed/error, reload, reprocessing and disabling the installation setting. Its focus/context controls are read-only after capture ends; type just before the transition and check the pending debounce never writes afterwards. Delay both a successful update and a failed update past Stop; neither may replace the retained result or show an error after capture. Error toasts occur only during active/paused capture and appear once per recording/message. A run already started may finish while paused; existing uploading/queued/processing eligibility stays intact.
- Supported-browser gating: system audio and the **Recording source** select in desktop Chromium on Windows, Linux and macOS; **Recording source** offering **Microphone only** (the default) and **Microphone and an audio device** in desktop Firefox and desktop Safari; **Microphone only** with no choice and no **Audio device** on a phone or tablet.
- Desktop Firefox and desktop Safari: Start records the selected microphone with no share picker, and the notice says audio from other tabs and apps is not recorded. Check the waveform, live transcript, pause and resume, **Resume recording** after a reload (no share picker), Stop and final processing.
- Recording source (#958): no select beside any Start. With no saved choice, Start from the recordings list, collapsed rail and dashboard's Meet Now card opens the share picker. **Cancel** there asks **Record your microphone only?**; **Record microphone only** records with no picker, **Share system audio** opens it again, **Cancel** starts nothing. A tab or screen shared without its audio option says **Your share has no sound** before anything records. Set **Microphone only** in Settings > Recording: Start records with no picker, and the waveform, live transcription, pause/resume, Stop and final processing work. Set **Ask each time**: Start opens the chooser with **Microphone and system audio** focused, and **Cancel** in the picker comes back to it. Reload during a recording and choose **Resume recording**: a microphone-only meeting asks nothing, a system-audio one opens the picker, whatever the setting says now. Change the microphone in Settings > Recording and check Recording source remains.
- Microphone and an audio device (#793), in desktop Chromium, real Firefox on Linux with a PipeWire or PulseAudio monitor, and real Firefox on Windows with VB-CABLE: **Audio device** beside **Microphone** lists only **None** at first in Firefox, then the monitor or CABLE Output once **Refresh devices** has asked for the microphone (#1163); **Microphone** keeps a chosen microphone rather than snapping back to **System default**; after a reload both show the device's name, saved when it was chosen, with a note that it may not be connected, and Start records from them without a visit to Settings (#1167); a choice saved before #1167 shows **Chosen microphone** or **Chosen device** until one **Refresh devices**; a chosen device that is unplugged shows its saved name with **(not connected)** once the browser lists its inputs by name. With **Microphone** at **System default** and the system's default input set to the device, Start refuses with **The microphone opened the same input as the audio device**. Start records with no share picker; a downloaded recording has the meeting on channel 0 and the microphone on channel 1. With no device chosen, Start asks **Choose an audio device first** and starts nothing; with it unplugged, **Your audio device isn't available** offers **Try again** and **Record microphone only**. Unplug it, or remove the virtual cable, while recording: the recording pauses with a persistent warning and keeps its audio, and Resume opens it again. Reload while paused and choose **Resume recording**: the device opens again with no share picker. **Ask each time** in Chromium lists it in the chooser. Waveform, quiet hint, Stop and final processing.
- Microphone-only Captures: no camera button, a short hint that a shared tab, window or screen is needed, and Alt+Shift+C takes no still. Notes and file attachments still work. Quiet-audio guidance asks about the microphone, without suggesting the share picker.
- Mobile Chrome, and Safari on iOS: microphone-only start, waveform, pause and resume, stop and finalise, and the notice that shared app, tab or system audio is not captured.
- The share picker for a tab, a window and a screen; shared-audio track detection and the missing-audio message.
- Microphone permission, the selected device, and the per-source gain controls in **Settings > Recording**.
- **Release the microphone while paused**, on desktop Chromium and real Chrome on Android and iOS. Off by default, and kept across a reload; with it off, Pause and Resume keep the tracks. With it on, the microphone indicator turns off after Pause and another application can use the mic, while desktop shared audio stays connected. Resume reopens the mic without a share picker, the waveform moves and the recording holds speech from both sides of the pause, with no repeated segment numbers.
- Released-microphone Resume: unplug a chosen mic while paused (Resume warns and uses the default); deny permission or keep the mic busy (the recording stays paused and a second Resume retries). Stop or Discard while released, or during the permission prompt, leaves no microphone running. On a phone, take a call while paused: Resume afterwards records again, or stays paused with the reason.
- Segment creation, sequential upload, FLAC decode on upload, live transcript dispatch, pause and resume, stop and finalise, and discard.
- An upload backlog: block segment uploads in the browser's developer tools, close the tab, reopen it, and check that **Stop and process** uploads what the closed tab recorded before finalising.
- Recovery on page entry: reload the recording's page, and open its link in a fresh tab. Each opens Resume, Stop and process, or Discard, on desktop and phones.
- Two tabs of one browser: pause in A. B shows no badge or dialog for it, refuses **Start Meeting** before any picker, and keeps **Import Audio**. Close A: B's next check adds the badge without a dialog, and reopening the recording, **Start Meeting** or **Import Audio** offers recovery.
- Two browsers or devices: pause in A. B's links gain **Paused, needs attention** after its next check, without a dialog; reopening the recording offers recovery with the other-device warning. Finish in A and B withdraws it.
- A tab closed while signed out, or with its pause blocked: two minutes after its last upload it shows **Interrupted, needs attention**, and opening it in a fresh tab offers recovery. A capture still running in another tab is never offered.
- Double-click **Start Meeting**, or click two Start buttons while the first check is pending: only one `/init` and picker run.
- A browser that never starts audio: headless Firefox in a container with no sound server keeps its audio context suspended. **Start Meeting** reads **Starting meeting...** for 10 seconds, then says the browser did not start audio, releases the microphone, leaves no `UPLOADING` recording and returns to **Start Meeting**, and the next Start is not refused with a 409. A **Resume** after a reload leaves the recording paused with the same explanation, shown once. In **Settings > Recording**, **Start input test** gives up after 10 seconds with the microphone released; **Stop input test** or leaving the page before then releases it at once.
- A pause that does not reach the server: block `/pause` in the developer tools and select **Pause**. The controls read **Paused** with a warning, the elapsed time stops, and once `/pause` is unblocked the pause reaches the server within 30 seconds. **Resume** then carries on with the same capture.
- An outage longer than the upload retries: take the capturing tab offline for about 30 seconds. It settles in paused with **Start Meeting** unavailable, the pause reaches the server once the tab is back online, and **Resume** carries on with the same capture and no gap or repeat in the segment numbers.
- A takeover: start a capture, block its uploads until the recording is offered as interrupted (two minutes), resume it in another browser, then unblock the first tab. The first tab stops with the message that the recording continued elsewhere and offers the audio it had not uploaded as a download, and the finished recording holds the first tab's uploaded audio followed by the second browser's, with no segment replaced.
- A stale recovery dialog: let a capture be offered as interrupted in browser B, resume it in browser C, then choose **Stop and process** or **Discard recording** in B's dialog before B's next check withdraws it. B is refused with the message that the recording continued elsewhere, and C's capture carries on.
- A discard elsewhere: pause a capture, choose **Discard recording** for it in another browser's resume-or-discard dialog, then select **Resume** in the first tab. It stops with the message that the recording was discarded and releases the microphone and shared tab. With a second account signed in from another tab of the first browser instead, the first tab keeps recording and asks for its owner's sign-in.
- A stop elsewhere: pause a capture, choose **Stop and process** for it in another browser's resume-or-discard dialog, then select **Resume** in the first tab. It stops with the message that the recording was already stopped, releases the microphone and shared tab, and shows no recording controls. Any audio that tab had not uploaded is then gone from its IndexedDB queue (`nojoin-capture`) and offered as a download, and the downloaded FLAC plays back that stretch.
- Focus moving to another tab, window or application, which must not pause capture.
- With live speaker labels on: rename a label from its chip during capture, and again while paused (pause first, name, then resume), on desktop and on a phone. The name shows on every line of that label and in Meeting Edge; after **Stop** the processed transcript gives it to the speaker holding that speech, and a rename sent after **Stop** from a second device is refused with a notice.
- In **Speakers**, name a live-label row, choose an existing person through Change identity, then explicitly Add to People for a new name. Ordinary naming creates no person; promotion creates one person and its anchored name together, with no live voiceprint. Check final identity review and genuine stored-speaker Confirm suggestions. Race promotion against Stop, a stale line revision and an unlocked anchor: each refuses without creating a person, and successful promotion refreshes People and the transcript feed.
- With the default live word settling policy (**Refine live words** On with a GPU, 3 matching checks, 10 s of audio checked again) on CUDA: check recent wording revisions and a speaker handover within one sentence, then pause/resume and Stop. Accepted words lock without another decode at closure. Repeat with speaker labels off and with a muted chunk. Block uploads briefly to create a backlog: the lane drops intermediate settling passes and final audio retains every uploaded chunk. Repeat on CPU to confirm ordinary whole-line transcription. Check that an installation without a stored mode inherits Auto and a stored Off stays off.
- On that settled capture, check one growing line updates in place: locked words look normal and unlocked words dimmed/italic. Type a note while audio advances and check its time is when the empty box first gained content, then drag it onto an open line. Select only locked words in an open line, then include an unlocked word: **Add note** is available only for the first selection, while **Copy** always works. On a line still settling, **Note on this line** places the next note at the line's start with no quote, while **Edit text**, **Change speaker** and **Split line** wait for the line to lock. Once it has locked, correct text, assign and name a speaker, and split between timed words: each change survives later settling passes. Replacement text cannot split internally. Stop and reprocess with changed boundaries, an empty result and a failed pass: accepted work stays, ambiguous final wording appears once for review, and failure ends in Error. Export/restore format 3 and repeat; an interrupted capture asks for deliberate reprocessing. Repeat ordinary actions with settling off to check parity, including the existing quoted line note.
- Shared transcript cards: verify source-channel labels only on changes, speaker colours and a name on every line, overlap details and accessible settling descriptions. Confirm the live note composer stays underneath. Follow a new line and growth within the same line, scroll away, then use **Jump to latest**. Keep a correction and a live-name draft open across Pause; refuse a stale revision and check the draft stays available, then accept a save and check it closes. Stop closes an open one. In the capturing tab, timestamp play controls remain visible and disabled while in flight and line menus omit playback; in a listening tab or on another device they play once audio has arrived. Export stays disabled in both. Search works, ordinary live lines remain correction-read-only, and locked-line actions and locked-word selection notes keep their existing permissions. Repeat with **Line break pause** at its default 1 second and verify the 30-second line cap.
- Captures: with a screen shared, the camera button beside the note box and Alt+Shift+C each add a **Screen capture** note holding a still, at the recording's time, and a file pasted or dropped into the note box goes with the note being typed; a microphone-only capture offers no button. Switch desktop/mobile tabs repeatedly and press the shortcut once: exactly one capture note is created. Ending the share still stops the recording, so taking a still must never stop the video track. A failed upload keeps **Retry** and **Discard** on its note, and after **Stop** in the unsaved notes list. **Remove** in the viewer asks first, takes a **Screen capture** note, or a note reading only its file's name, with its file and leaves a captioned note as text, and the line updates without a reload, in another tab too.
- Captures in the meeting notes: record a meeting and take a few image captures, turning **Use in notes** off for some before you stop. The viewer says an image that is on is read once the meeting stops, and the server logs show no parse before then. Check the notes show each once and draw on what only the images that are on say. Move one with **Move up** and **Move down**, drag another, remove a third, and undo each with Ctrl+Z and with the toolbar's **Undo**; reload and check the order held. Tab to the buttons, and check them on a phone, where they always show. Delete the note of a capture the notes show: its place reads **This capture is no longer available.**, and the banner offers to regenerate. Delete the note of one you removed from the notes: no banner. Someone the meeting is shared with to view sees the images and no buttons. Export the notes as PDF and Word, with a portrait image and several images in a row among them: each is where the notes place it, whole, with its time and text under it on the same page, and stays with **Include your notes** unticked. The text export has an `Attached:` line for each.

```bash
cd frontend
npm run test -- src/lib/capture
npm run build
```

On the containerised stack, rebuild with `docker compose up -d --build frontend`. Read [CAPTURE.md](CAPTURE.md) before changing support copy, browser compatibility or troubleshooting guidance.

### Checks At Real Size

Some problems only show on an instance the size of a real one, so smoke UI and capture changes there too, not only with a handful of recordings:

- Use a library of 150 or more recordings in the list, and a long meeting with thousands of transcript lines and hundreds of notes.
- During a live capture, move between recordings and type in the note box, and watch for lag.
- In the React DevTools profiler, or Chrome's Performance panel, check that a meter frame, a clock tick, a playback tick or a keystroke re-renders only what shows it, not every row.

The rule behind these checks: a value that changes often (an animation frame, a clock, playback position, keystrokes, live or polled updates) does not go in shared state, such as a context value or a whole-store subscription, that one component per row reads. The cost is the update rate times the number of readers: a 60 Hz audio meter read once per recordings row froze navigation in #822. Readers select only what they show, and per-row components are memoised with stable props. Say in the PR what you tried.

### Spellcheck Dictionaries

Dictionaries live in `frontend/public/dictionaries/<locale>/` as `index.aff.gz` and `index.dic.gz`. To add or update one, compress the raw files with `gzip -k index.aff index.dic` and commit only the `.gz` files.

## Backend Coding Conventions

### Language & Formatting

- **Formatting and imports**: Ruff formats and sorts imports. Run `ruff format .` and `ruff check --fix .`, or `python scripts/check.py --fix`, or let the pre-commit hook do it.
- **Type hints**: annotate new and changed public and cross-module code. mypy checks only the modules in `[tool.mypy].files` in `pyproject.toml`; add a module there once it is annotated.
- **Error handling**: raise `HTTPException` for HTTP-level errors in endpoints, and catch specific exceptions where recovery differs. A deliberate `except Exception` at a recovery boundary must log actionable context or re-raise with `raise ... from`, and carry `# noqa: BLE001 -- boundary: <reason>`. `scripts/check_blind_excepts.py` fails a bare `# noqa: BLE001`, a blanket `# noqa`, and a missing, one-word or placeholder reason. With no reason worth writing, catch a narrower exception.
- **Logging**: on frequently executed paths, pass `%`-style arguments (`logger.info("processed %s", count)`) instead of an f-string, so a disabled level skips the formatting.
- **Prompts**: build LLM prompts from `(heading, body)` blocks with `backend.utils.prompt_blocks.render_prompt_blocks`. Never use `str.format` or `%` substitution in a prompt: interpolated text is often user-authored, and a stray brace would fail at generation time.

### Complexity & Size Thresholds

- **Complexity**: Ruff `C901` caps McCabe complexity at 10, and `PLR0912`, `PLR0913` and `PLR0915` cap branches, arguments and statements at Ruff's Pylint defaults.
- **File size**: backend Python source may run to 1000 lines (`scripts/check_file_size.py`). Tests (`backend/tests/`, `test_*.py`, `*_test.py`) and Alembic revisions are exempt.

Code that predates the gates is grandfathered through per-file ignores under the complexity baseline in `[tool.ruff.lint.per-file-ignores]` and recorded line counts in `GRANDFATHERED` in `scripts/check_file_size.py`. A grandfathered file fails if it grows past its count. When one shrinks, lower its count, drop the rules it no longer trips, and remove its entries once it is within the limits. Never add an entry.

### Comments

These apply to all tracked source, frontend included.

- **Explain intent**: document an invariant, constraint, risk or compatibility requirement. Do not narrate what the code says.
- **State the rule**: remove musings such as "we can commit here" or "maybe skipped?" and questions inside authorisation rules. Express real uncertainty as an invariant, a fallback policy, an issue reference or a testable assumption, and lock a security or authorisation rule with a test.
- **Keep contract comments**: comments on live and final pipeline alignment, security and authorisation boundaries, migration and compatibility requirements, browser-capture contracts, and non-obvious build or runtime constraints stay. Make them more precise rather than deleting them.

### Data Access & Dependency Injection

- **ORM**: SQLModel, with every model in [backend/models/](../backend/models/).
- **Datetimes**: the schema stores naive UTC. Produce values with `backend.utils.time.utc_now`, and give every `datetime` field on a table model an explicit naive type, `sa_type=DateTime` or `sa_column=Column(DateTime, ...)`. From sqlmodel 0.0.45 a bare `datetime` maps to the timezone-aware `UTCDateTime`, which disagrees with the migrations and raises `ValueError` on the first naive value. [test_model_datetime_columns.py](../backend/tests/test_model_datetime_columns.py) fails on such a column.
- **Dependency injection**: take the database session with `Depends(get_db)` and the user with `Depends(get_current_user)` from `backend.api.deps`, or `get_current_admin_user` (owner, admin or superuser) and `get_current_active_superuser` (superuser only) for privileged routes.
- **Integer parameters and body fields**: type a row id in a query, a path or a request body as `RowId`, a repeated query list of them as `RowIdsQuery`, and paging as `PageOffset` and `PageLimit`, all from [backend/api/params.py](../backend/api/params.py). A request model under `backend/models/` imports `RowId` from [backend/models/int_bounds.py](../backend/models/int_bounds.py) instead, since the worker imports the models and has no FastAPI. Any other integer that reaches a column takes that column's range, `Field(ge=0, le=INTEGER_MAX)` for an INTEGER counter or `le=BIGINT_MAX` for a BIGINT one. Postgres binds ids as BIGINT and LIMIT and OFFSET as INTEGER, and refuses a larger value only when the query runs, which answers 500; these bounds refuse it in validation with the usual 422. [test_bounded_int_params.py](../backend/tests/test_bounded_int_params.py) fails on an integer query or path parameter without both a lower and an upper bound, and [test_bounded_int_bodies.py](../backend/tests/test_bounded_int_bodies.py) on such a field in a request body, unless it is listed with its reason. An MCP tool that hands a caller's value to a route function takes the same type in its own signature, because a direct call skips FastAPI's validation.
- **Text in requests**: Postgres text and jsonb cannot hold a NUL character, and a query that binds one fails when it runs, which answers 500. `refuse_nul_text` in [backend/api/nul_text.py](../backend/api/nul_text.py) is a dependency of `api_router`, so every `/api/v1` route answers 422 for a NUL in its path or query parameters, in the JSON body FastAPI parsed (keys included), or in a form's text fields and file names, before the route's own dependencies run. A new route or field needs nothing. The guard never reads a file's contents, where NUL bytes are ordinary, nor a body the route does not declare and reads itself. A route mounted outside `api_router` takes the dependency itself. MCP tools refuse a NUL in any argument in `_AuthGatedMCPServer.call_tool`. [test_nul_text_requests.py](../backend/tests/test_nul_text_requests.py) sends one through every route.
- **Text stored without a request**: a document's text, what a calendar provider sends and an AI provider's answer reach Postgres without passing that guard, so each drops NUL where Nojoin reads it, with `strip_nul`, `without_nul` (any depth of dicts and lists, keys included) or `json_loads_without_nul` (a JSON answer, where the escape `\u0000` would survive a plain strip) from [backend/utils/nul_chars.py](../backend/utils/nul_chars.py). Text from a new source of that kind goes through one of them before it is stored. They drop the character rather than write U+FFFD in its place, so a UTF-16 file read as UTF-8 keeps its ASCII words searchable. Text and CSV documents are seldom read that way now: they open with `open_text_file` from [text_encoding.py](../backend/processing/documents/text_encoding.py), which takes the encoding from a byte order mark, or from the NULs of UTF-16 saved without one, and a new parser of an uploaded text format opens its file the same way (#1147). A provider's ids are kept as given, since they name the provider's own objects. [test_nul_text_stored_postgres.py](../backend/tests/test_nul_text_stored_postgres.py) stores one of each kind on Postgres.

### System Configuration

- **Configuration store**: `backend.utils.config_manager` handles system and user settings in `data/config.json`. Do not add another store.
- **Config in workers**: each worker process holds its own copy of `config.json`, which the API writes. A `task_prerun` hook in [backend/celery_app.py](../backend/celery_app.py) reloads it before every task, at the cost of one `stat` when the file is unchanged, so a task never calls `config_manager.reload()` itself. Saves write a temporary file and rename it over `config.json`, so a reader never sees a partial file.

### Audio Processing & ML Operations

- **Heavy imports**: import ML libraries such as `torch`, `whisper` and `pyannote` inside Celery task functions under [backend/worker/tasks/](../backend/worker/tasks/), never on API startup paths.
- **Worker imports**: the worker images install `requirements/worker.txt`, which has no FastAPI. A module a worker can import, by any import a task makes, must not import FastAPI or another package only `requirements/backend.txt` installs, inside a function or out. Raise a domain error and turn it into the `HTTPException` in the endpoint. CI installs both sets, so [test_worker_import_boundary.py](../backend/tests/test_worker_import_boundary.py) walks every module a worker can reach and imports them with those packages blocked. A new pin in `backend.txt` alone fails it until its modules join `BACKEND_ONLY_MODULES`.
- **Task dispatch from async code**: never call `celery_app.send_task`, `.delay()` or `.apply_async()` inside an `async def`. Publishing is a blocking socket call, and an unreachable Redis would stall the event loop and every request on it. Use `dispatch_task` from [backend/core/task_dispatch.py](../backend/core/task_dispatch.py), or `dispatch_task_best_effort` where a dispatch failure must not fail the caller. A test fails on inline dispatch inside an `async def`, but it cannot see a synchronous helper that dispatches and is called from a coroutine, so check that case by reading. Worker code dispatches inline, which is safe only under the `solo` and `prefork` pools set in Compose ([Worker Concurrency Lanes](DEPLOYMENT.md#worker-concurrency-lanes)).
- **ASR engines**: transcription dispatches to an engine under [backend/processing/engines/](../backend/processing/engines/) chosen by the `transcription_backend` setting (`whisper` or `parakeet`), or the transcription endpoint's provider. Every engine implements `TranscriptionEngine`, and the Parakeet engine builds on the `OnnxAsrEngine` base class.
- **Window manifests**: read `RecordingAudioWindowManifest.asr_status` for live ASR coverage, not the legacy `status` projection, and never treat `live_processed` as diarisation-complete. Nothing writes the diarisation fields any more; [ARCHITECTURE.md](ARCHITECTURE.md) describes both lanes.
- **Phantom speaker filter** (**Speakers heard only briefly** on the settings page): [phantom_filter.py](../backend/processing/phantom_filter.py) drops or reassigns segments caused by notification sounds or background noise. Its thresholds default from [processing_tuning.py](../backend/processing/processing_tuning.py), and a user's settings can override them.
- **Speaker matching thresholds**: import the named constants from [embedding.py](../backend/processing/embedding.py), such as `IDENTIFICATION_THRESHOLD`, `AUTO_UPDATE_THRESHOLD`, `MARGIN_OF_VICTORY`, `DRIFT_GUARD_THRESHOLD` and `SCAN_MATCH_THRESHOLD`. Never hardcode a threshold elsewhere.
- **PyTorch safe globals**: `torch.load` defaults to `weights_only=True`, which refuses the pyannote classes in model checkpoints. Register them with `torch.serialization.add_safe_globals` before loading a model, as `embedding_core.py` and `diarize.py` do.

## Frontend Coding Conventions

### Architecture & UI Guidelines

- **State**: Zustand. [frontend/src/lib/store.ts](../frontend/src/lib/store.ts) holds global UI state (navigation, selection, filters), with feature stores beside it in `frontend/src/lib/`. Avoid prop drilling.
- **API calls**: all go through [frontend/src/lib/api/](../frontend/src/lib/api/), a barrel that re-exports the typed per-resource clients.
- **Auth**: the browser uses HttpOnly session cookies from `/api/v1/login/session`. Bearer tokens from `/api/v1/login/access-token` are for non-browser clients; never put one in a URL or anywhere else the browser exposes.
- **Framework**: the Next.js App Router ([frontend/src/app/](../frontend/src/app/)) and Tailwind CSS, with functional components in [frontend/src/components/](../frontend/src/components/).
- **TypeScript**: avoid `any`. Update the interfaces in `frontend/src/types/index.ts` first when adding settings or model fields.
- **External stores**: a `useSyncExternalStore` snapshot changes only when the store tells its subscribers it has. A `getSnapshot` that reads the clock, or anything else that moves by itself, can return a new value between two of React's reads, and React then re-renders until it stops with "Maximum update depth exceeded" (#831). Keep the time in the store and advance it from the store's own timer, as `useRecentSegmentKeys` does.
- **Keys in text fields**: a key handler on an input, textarea or editable element that acts on Enter, Escape, Tab or the arrow keys returns first when `isImeComposing(event)` from [imeComposition.ts](../frontend/src/lib/imeComposition.ts) is true. Those keys choose or cancel an input method's candidate while someone types Chinese, Japanese or Korean, and must not also save, send, close or move anything. ProseMirror already ignores them in Tiptap editors, and `Modal` keeps such an Escape from closing its dialog.
- **Terms of use**: the setup step and the notice every other account accepts render [legalTerms.json](../frontend/src/lib/legalTerms.json) through `LegalTerms.tsx`. Change the text there and in [LEGAL.md](LEGAL.md) together: `python3 scripts/validate_docs.py`, which CI runs on every pull request, fails when they differ.
- **Rich text**: create every Tiptap editor with `injectCSS: false`. The CSP's nonce-based `style-src` refuses the `<style>` tag Tiptap would otherwise inject, so ProseMirror's base rules are in `globals.css`. `tiptapStyles.test.ts` fails on an editor without the option, or when a Tiptap upgrade changes those rules.
- **Links in rich text**: give every Tiptap editor `StarterKit.configure({ link: false })` and register [SafeLink](../frontend/src/lib/SafeLink.ts) instead. StarterKit's own link keeps the `rel`, `target` and `class` a parsed `<a>` brings, and raw HTML in notes and chat is parsed ([SECURITY.md](SECURITY.md#links-in-notes-and-chat)). `SafeLink.test.ts` fails on an editor that keeps StarterKit's link.
- **Test environment**: Vitest runs each test file under jsdom unless the file's first line is `// @vitest-environment node`, which skips about half a second of jsdom setup per file. Add it only when neither the test nor anything it imports reads a browser global such as `window`, `document`, `navigator` or `Blob`.

### Charts

A series that is a person takes that person's meeting colour: the one `buildMeetingSpeakerColors` in [recordingSpeakerUtils.ts](../frontend/src/lib/recordingSpeakerUtils.ts) assigns and the user can change, as drawn in the transcript and the speaker panel. Charts read it through the `--speaker-*` tokens (the seventeen palette keys the panel's dots use), resolved once per surface with `buildSpeakerColors`. Never use a Tailwind colour class in a chart.

A series with no assigned colour takes `--chart-1` to `--chart-8`, and anything past the eighth takes `--chart-other`. Three rules hold for both families:

- **Fixed slots**: a slot follows the entity and never cycles. A filter that changes how many series are shown must not repaint the rest, and a ninth series folds into `--chart-other` instead of repeating slot 1.
- **Themes**: each theme's chart slots are a separate set, validated against that theme's surfaces for colour-vision and normal-vision separation, so changing one means re-validating both. The `--speaker-*` tokens have one value in both themes, like the panel's dots.
- **Labels**: several steps sit below 3:1 on the card, so their pairings in [check-contrast.mjs](../frontend/scripts/check-contrast.mjs) are held to `HAIRLINE`, not `AA_NON_TEXT`. That is acceptable only while every series is labelled directly and its figures also appear as text. A chart without labels must raise those pairings, and several steps would then fail.

PDF and Word exports draw the same charts on the server in `backend/services/exports/`. Their formatting, delivery readings and attribution wording port `formatDuration.ts`, `deliveryInsights.ts` and `AttributionWarning.tsx`, and `backend/tests/test_export_documents.py` pins the parity, so change both sides together.

### UI Duplication Rules

- **Recording actions**: rename, reprocess, archive, discard and the rest are defined once, in [useRecordingActions.ts](../frontend/src/components/recordings/_hooks/useRecordingActions.ts). The recordings rail ([Sidebar.tsx](../frontend/src/components/Sidebar.tsx)) and the header's capture/progress slot ([RecordingCaptureSlot.tsx](../frontend/src/components/RecordingCaptureSlot.tsx)) consume that hook, the recording page takes its audio export and title rename from it, and [sharedRecordingActions.test.tsx](../frontend/src/components/recordings/_hooks/sharedRecordingActions.test.tsx) fails if a surface defines its own.
- **Recording list selection**: the rail's archive, unarchive, bin, restore, permanent delete and tag actions take a list of ids and go through the `/recordings/batch/*` and `/tags/batch/*` routes for one row and for a selection alike, so both say the same thing and offer the same Undo. [recordingListActions.ts](../frontend/src/components/recordings/recordingListActions.ts) holds each view's actions, their labels and icons, and the notification text; [useRecordingSelection.ts](../frontend/src/components/recordings/_hooks/useRecordingSelection.ts) holds the selection, which keeps only the rows on screen. A batch route follows its single-recording route's rules and answers with what it changed (`count`, `skipped`, `recording_ids`), never with what it was sent.

### Frontend Test Reliability

- **No timer left pending.** The shared setup, [test-setup.ts](../frontend/src/test-setup.ts), fails a test that ends with a real `setTimeout` or `setInterval` it armed still pending. The failure reads `This test left a timer pending`, with the delay and the stack that armed it, and points at the line that armed it. Vitest tears jsdom down when a file's last test ends, but Node's timers keep running, so such a timer can fire with no `window` and fail the run after every test has passed (#1003). The check runs after each test, not at the end of the file, where the result would depend on how long the worker happens to live. It runs after `cleanup()` has unmounted what the test rendered, so a component that clears its timers on unmount passes. [pendingTimers.ts](../frontend/src/test/pendingTimers.ts) holds it.
- **Fixing a failure.** Await what the timer does, with `waitFor` or a `find*` query for its effect, as `RecordingCaptureSlot.test.tsx` waits for the refresh that Stop schedules. Answer or end what the timer guards, such as a request a mock never answers. Clear it where the code should, in a component's effect cleanup. Or use `vi.useFakeTimers()`, whose timers never fire on their own and are not checked. Timers armed at import or in `beforeAll` are not checked either, and whatever is still pending once a file's hooks have run is cleared before teardown.
- **The allowlist.** The notification store keeps no handle to its 5 and 10 second dismiss timers, so the setup clears them after every test instead of failing it. [pendingTimerAllowlist.ts](../frontend/src/test/pendingTimerAllowlist.ts) lists the timers that may be left to run, each matched on the file that armed it and a longest delay, with its reason: jsdom's animation frame loop, Tiptap and ProseMirror's short timers around an editor's mount and unmount, and the focus return of a dialog that `cleanup()` unmounts. Before it checks, the setup waits up to 50 ms for the allowed timeouts to fire, so they run in their own test, and Tiptap's deferred destroy lets an editor's plugins clear their own timers. Add a rule only for a timer that no test can reach. A timer our own code arms is fixed in the test or the component.
- **No real requests.** The setup also fails a test whose code sends a real request, as `backend/tests/conftest.py` does for the backend. The failure reads `This test sent a real request, which the test setup refused`, with the method, the URL and the stack that sent it. An axios call a test does not mock goes to the API client's default base URL, `https://localhost:14443/api/v1`: nothing answers there in CI, but on a machine that runs Nojoin the local stack does, and the test then depends on what it says (#1121). The setup wraps `fetch`, `XMLHttpRequest` (axios's transport under jsdom), `WebSocket` and `EventSource`, refuses the request before it leaves the process, as an unreachable server would refuse it, and fails the test once its hooks have run, since the code that sent the request catches the refusal. [realRequests.ts](../frontend/src/test/realRequests.ts) holds it.
- **What counts as real.** A URL that is `http`, `https`, `ws` or `wss` once resolved the way the API resolves it, whatever the host, because localhost is where a local stack answers. `XMLHttpRequest` and `WebSocket` resolve a relative URL against jsdom's page, `http://localhost:3000/`, so a relative URL counts for them. Node's `fetch` has no page to resolve against and rejects a relative URL before it connects, so the spell checker's dictionary fetches go through and fail as before. `data:` and `blob:` URLs never leave the process. Anything that reaches Node's sockets another way, such as axios's Node adapter in a file on the node environment, is refused at `net.Socket.prototype.connect`: every TCP connection, loopback included. A request sent at import or in a `beforeAll` or `afterAll` hook fails the file rather than a test.
- **Fixing a refused request.** Mock the API function the code calls, as the files that stub `getSettings` for `getUserTimeZone` do, or stub `fetch` or `WebSocket` with `vi.stubGlobal`. There is no allowlist, since no test needs a real server. A test of the check itself takes what it caused with `takeRefusedRequests()`.

## Release Workflow and Version Detection

### Unified Release Process

One tag, `vX.Y.Z`, releases the API, worker, worker-io and frontend images together. [scripts/release.py](../scripts/release.py) builds, gates and pushes the images on the maintainer's release host; [release.yml](../.github/workflows/release.yml) then verifies and signs them on GitHub.

**Maintainer steps:**

1. Merge the release's work into `main`.
2. In a pull request, bump [docs/VERSION](VERSION), run `python3 scripts/cut_release_notes.py 0.6.0` to turn [docs/releases/next.md](releases/next.md) into the version's page, and write the release body in [.github/release-notes-template.md](../.github/release-notes-template.md) from that page ([Release Notes](#release-notes)). Merge it.
3. On the release host, run the script with the new version:

   ```bash
   python3 scripts/release.py 0.6.0
   ```

   It pushes the tag, watches the workflow run and prints the release URL. `--no-wait` pushes the tag without watching.
4. Correct the notes after the release in `docs/releases/0.6.0.md` on `main`, which the index links. The body links the copy at the tag, so a correction an operator needs before upgrading also goes into the GitHub release's **Before you upgrade**, in the GitHub Releases UI.
5. Check the public demo refreshed. `demo/refresh.sh` runs hourly on the release host, rebuilds `demo.nojoin.co.uk` for a new release and sends a notification either way. A failed refresh leaves the previous demo running. See [demo/README.md](../demo/README.md).

**What the script does**, stopping at the first failure:

1. Checks that `docs/VERSION` at `origin/main` is the new version and newer than the previous tag, that the tag is not on `origin`, and that every first-parent commit since the previous tag has a green `CI gate`, waiting up to 20 minutes for CI still running. CI on `main` runs only the jobs whose paths a push touched, so a version bump's own run covers little. A commit whose CI can no longer go green, such as one with a test that fails on a dependency released after it and fixed in a later commit, can be released past with `--accept-red <sha>`, once per commit: each must be red and in the range, and the log names it. The release commit itself cannot, because release.yml signs only a commit whose own gate is green. Re-run a flaky commit's failed jobs instead, and a commit with no CI run can be given one through a draft pull request from that commit into a branch at its parent.
2. Builds the four images from a clean worktree of that commit, with no layer cache, in a `nojoin-release` BuildKit builder created for the run, using [docker/release.hcl](../docker/release.hcl). worker-io layers onto the worker built in the same run.
3. Runs the [Release Gates](#release-gates).
4. Builds again from cache with provenance and SBOM attestations, pushes the immutable version and `sha-<commit>` tags, and checks that each pushed image config is the one it scanned.
5. Pushes the tag.

**What [release.yml](../.github/workflows/release.yml) does on the tag push:**

1. Checks the tag is strict `vX.Y.Z` and matches `docs/VERSION`.
2. Checks the tag's commit is on `main` and its latest `CI gate` run passed.
3. Checks every image is on GHCR under both immutable tags, carries provenance and an SBOM, and has a revision label naming the tag's commit. It checks all four before signing any.
4. Signs each image by digest with cosign.
5. Points the rolling `major.minor` and `latest` tags at the signed digests.
6. Publishes the GitHub Release ([Release Notes](#release-notes)).

A tag pushed by hand, without the script, fails at step 3 because its images are not on the registry. The workflow has no manual trigger, and every job checks it is running for a pushed `v*` tag: a run uses the workflow file of the ref it runs on, and the signatures name that ref, so a run from a branch could sign with a workflow nobody released. After a transient failure, re-run the failed jobs of the tag's own run (`gh run rerun <run id> --failed`), which keeps the tag's identity.

**Rehearsing a release.** `--dry-run` runs the checks, the build and every gate, and pushes nothing. It reports the version, tag and CI checks instead of stopping on them, and `--ref` builds any commit, so a branch can be rehearsed before it merges:

```bash
python3 scripts/release.py 0.6.0 --dry-run --ref HEAD
```

The scan downloads a fresh vulnerability database on every run, so a release that passed last week can fail today with no code change. Dry-run before bumping the version when the base images or the unpinned SDKs may have moved.

**Release host requirements.** Docker with a current Buildx (the script uses bake target contexts and the `fs.write` entitlement), [Trivy](https://trivy.dev) on `PATH`, `gh` authenticated for this repository, Python 3.12 or later, and about 25 GB free on the disk holding `~/.cache` and Docker's data. Each run creates the `nojoin-release` builder on the BuildKit image pinned in [docker/Dockerfile.buildkit](../docker/Dockerfile.buildkit), first removing any builder an earlier run left behind. The builder runs a privileged container, so it exists only during the build: the script removes it after the push build, or on a dry run after the images load for the smoke, and also when a run fails or is interrupted. To install Trivy into `~/.local/bin` without sudo:

```bash
curl -sfL https://raw.githubusercontent.com/aquasecurity/trivy/main/contrib/install.sh | sh -s -- -b "$HOME/.local/bin"
```

Pushing needs `docker login ghcr.io` with a classic personal access token that has the `write:packages` scope and nothing else. Give it an expiry: it can publish images under the project's name.

```bash
docker login ghcr.io -u <github-user> --password-stdin
```

Logs, build output and the worktree go under `~/.cache/nojoin-release/<version>/`. A successful run removes them; a failed run keeps them for inspection.

### Runtime Version Detection

The API takes its version from `NOJOIN_SERVER_VERSION`, then `/app/.build-version` (written when the image is built), then `docs/VERSION` in a source checkout. The latest published version comes from the GitHub Releases API, with GHCR tags and the raw `docs/VERSION` on `main` as fallbacks. When a later lookup fails, the API keeps GitHub's last answer until a fallback names a newer release. The security marks it has read stay past that, until GitHub answers again ([Release Notes](#release-notes)).

## Supply-Chain and Release Hardening

Keep these controls intact when changing CI, the release workflow, the release script or a Dockerfile.

### Pinned Actions and Base Images

- Pin every third-party action in [.github/workflows/](../.github/workflows/) to a full commit SHA with a trailing `# vX.Y.Z` comment. Never use a floating tag such as `@v5`, which can be repointed after review.
- Pin every Dockerfile base image by `@sha256:` digest, keeping the readable tag beside it. This includes the release BuildKit image in [docker/Dockerfile.buildkit](../docker/Dockerfile.buildkit), a file nothing builds that exists so Dependabot updates the pin.
- When you upgrade an action or image by hand, change the SHA or digest and its version together.

### Dependency-Update Policy

[.github/dependabot.yml](../.github/dependabot.yml) opens grouped pull requests weekly, with at most five open per ecosystem:

| Ecosystem | Directories | Groups |
| --- | --- | --- |
| GitHub Actions | `/` | `github-actions` |
| pip | `/requirements` | `python-dependencies` |
| npm | `/frontend` | `npm-production`, `npm-development` |
| Docker | `/docker`, `/frontend`, `/demo/server` | `docker-base-images` |
| Docker Compose | `/`, `/demo` | `compose-images`; nginx only. PostgreSQL and Redis follow a moving tag, and a new major of either is a change to plan, since PostgreSQL's needs a data migration |
| Go modules | `/proton` | `go-dependencies`; go-proton-api's version tags are ignored, since they predate the API the helper needs and rank above its pinned master pseudo-version |

Dependabot moves a pinned SHA or digest and its version comment in the same pull request. Never replace a pin with a floating tag to simplify an update. Each `ignore:` entry in the file holds a package below a version, with the reason beside it; remove the entry when its blocker clears. Dependabot does not read the nginx pin in this guide's [compose template](#localhost-dev-compose-template), so move that copy in the same pull request.

The maintainer ([CODEOWNERS](../.github/CODEOWNERS)) reviews update pull requests like any other change. A green CI run and a read of the changelog for breaking changes are the bar for a routine update; groups that touch runtime dependencies (`npm-production`, `python-dependencies`, base images) get a closer look. Security updates come first and merge once CI is green, and one is often what clears a release blocked by the image scan. A fixable CRITICAL or HIGH finding that cannot be taken yet can be accepted for a limited time with a dated, justified entry in [.github/trivyignore](../.github/trivyignore); [SECURITY.md](SECURITY.md#vulnerability-scanning-and-severity-policy) sets the policy. Findings with no upstream fix never block the release.

Between releases, [requirements-scan.yml](../.github/workflows/requirements-scan.yml) runs Trivy over `requirements/`, the API image's lock included, every Tuesday. It uses the release gate's severity policy and exceptions. On a finding it opens one `requirements-advisory` issue that lists the advisory, the package and the fixed version, and updates that issue while it is open. The run fails if Trivy read no packages from the lock or from worker.txt. It can also be started from the Actions tab.

### The API Image Lock

[requirements/backend.lock](../requirements/backend.lock) names every Python package in the api image, at one version and with its hashes. [docker/Dockerfile.api](../docker/Dockerfile.api) installs it with `--require-hashes --only-binary :all:`, so a build takes the reviewed files or fails, and no package runs its own build. The worker images still resolve [requirements/worker.txt](../requirements/worker.txt) at build time.

Edit [requirements/backend.txt](../requirements/backend.txt) and [requirements/base.txt](../requirements/base.txt), never the lock. Then refresh it from the repository root, with [uv](https://docs.astral.sh/uv/) 0.13 or later:

```bash
uv pip compile requirements/backend.txt -o requirements/backend.lock \
  --generate-hashes --only-binary :all: --python-version 3.12 --python-platform linux \
  --no-python-downloads --no-strip-extras --exclude-newer "3 days" \
  --custom-compile-command 'see "The API Image Lock" in docs/DEVELOPMENT.md'
```

- **What moves.** Only what the edit needs: uv keeps every other locked version. Add `--upgrade-package <name>` to move one package, for an advisory on a transitive one for instance, or `--upgrade` to move them all. Do that while preparing a release, because nothing else moves the transitive packages or the AI SDKs in this image.
- **Cooling period.** `--exclude-newer "3 days"` leaves out releases younger than three days, so that a faulty or compromised one has time to be withdrawn. Dependabot's `cooldown` for pip is set to the same three days, so whatever it proposes can be locked. To take a security fix sooner, let that package past it by date, for instance `--exclude-newer-package httpx2=2026-12-24T00:00:00Z`: without that, the command moves a locked release younger than three days back.
- **A package without a wheel.** The command fails. Raise it in the pull request rather than allow a source build, which would run the package's own code.
- **The check.** [test_api_lock.py](../backend/tests/test_api_lock.py) compares the lock with both files offline and fails when they disagree. `Python quality` and `Migrations (Postgres)` install the lock as the image does, and `Python quality` checks the LLM calls against [the SDKs in it](#uncapped-ai-sdks). `Backend tests` install test.txt instead, since they need the worker's packages too. No CI job builds the image, so its next build is at a dry run, a release or a rebuild from source.
- **The demo server.** [demo/server/requirements.txt](../demo/server/requirements.txt) pins the lock's `starlette` and `uvicorn`, and the same test fails while they differ, so copy the new versions there when a refresh moves them. Dependabot does not watch that file, because it would move the two ahead of the lock.
- **Dependabot pull requests.** Dependabot cannot refresh the lock: it recompiles one only when the requirements are edited in a `.in` file. When it moves a package in backend.txt or base.txt past the locked version, `Backend tests` fails until you check out its branch, run the command and push the lock.

### Uncapped AI SDKs

`openai`, `anthropic` and `google-genai` are declared with `>=` only, so each worker image build installs the newest release and a major version arrives with no pull request. The api image takes the version in [its lock](#the-api-image-lock), so it can run an older SDK than the workers until the lock is refreshed. Three tests in [backend/tests/test_llm_services_unified.py](../backend/tests/test_llm_services_unified.py) guard the calls: `test_anthropic_kwargs_are_accepted_by_the_installed_sdk`, `test_openai_kwargs_are_accepted_by_the_installed_sdk` and `test_gemini_kwargs_are_accepted_by_the_installed_sdk` bind the keyword arguments the backend sends against the installed SDK's signatures, and the Gemini test builds its request config from the installed `google.genai.types`, which reject unknown fields. `Backend tests` runs them on the newest SDKs, as the workers have, and `Python quality` on the lock's, so a call has to suit both. A parameter a release removes fails CI. When that happens, update the call sites; do not cap the SDK.

### The FFmpeg Build

The api and worker images do not install Debian's or Ubuntu's ffmpeg package, which pulls in Mesa, LLVM and hundreds of megabytes of video and GPU libraries an audio transcode never loads. Each Dockerfile has an `ffmpeg` stage that compiles a pinned FFmpeg release with only what Nojoin reads and writes, and the runtime copies `ffmpeg`, `ffprobe` and the shared libraries into `/usr/local` (#1055). The two stages are identical, so either image builds on its own and BuildKit shares the work; [test_ffmpeg_build.py](../backend/tests/test_ffmpeg_build.py) fails if they drift apart. In a release, [docker/release.hcl](../docker/release.hcl) builds the stage once as its `ffmpeg` target and hands it to both images.

- **Provenance.** The stage downloads the release tarball, its detached signature and FFmpeg's published signing key from ffmpeg.org. The build fails unless gpg reports a valid signature by the key whose fingerprint is pinned in `FFMPEG_SIGNER_FINGERPRINT`, and unless the tarball matches `FFMPEG_SHA256`. The key's own download proves nothing; the pinned fingerprint is the trust anchor.
- **What is in it.** `--disable-everything --disable-autodetect --disable-network`, then the demuxers, decoders and parsers for every format import accepts ([routes_import_upload.py](../backend/api/v1/endpoints/recordings/routes_import_upload.py)), the encoders and muxers `backend/` and Whisper run (FLAC, libopus, libmp3lame, raw and WAV PCM, WebM, Ogg, MP4 audio), the `aresample` and `aformat` filters and the batch import's `asetpts`, `astats` and `concat`, the `file` and `pipe` protocols, and the image decoders and PNG encoder that carry an upload's cover art into its playback proxy. It also has the raw demuxers FFmpeg types an unlabelled stream with, such as MPEG-PS video: without `mpegvideo`, an `.mpg` file's video probes as MP3 audio and import extracts it. No network protocol, device or hardware acceleration, and no video codec beyond those cover-art images. configure only warns about a component name it does not recognise, or one it drops for a missing dependency, so the stage enables each component on its own and fails on either warning.
- **Linking.** Shared, because torchcodec, which pyannote decodes audio with, links all seven FFmpeg libraries by soname; a static `ffmpeg` alone would leave the worker without them. libopus, libmp3lame and zlib are linked dynamically, from each runtime's own distribution packages, which `apt-get upgrade` patches. The stage builds on Debian bookworm, whose glibc is older than both runtimes'. The build is LGPL (no `--enable-gpl`), and its licence files are in `/usr/local/share/doc/ffmpeg`.
- **Checks.** Each runtime stage runs [docker/check-ffmpeg.sh](../docker/check-ffmpeg.sh), which puts a WAV through every encoder, a resample to 16 kHz mono, a batch import's join and Whisper's raw-sample pipe, and fails on a missing library, a failed step or any protocol beyond `file` and `pipe`. The worker's torchcodec import check then loads the libraries as pyannote does. [test_ffmpeg_formats.py](../backend/tests/test_ffmpeg_formats.py) makes a short file of each supported format with a full build, then checks that the image's build sees the same streams, imports it, and decodes the same audio. Against Ubuntu's 6.1 every case decodes bit for bit, except IMA ADPCM, which differs by rounding, and Matroska tracks with an encoder delay, which FFmpeg 8 trims and 6.1 and 7.1 play as up to 21 ms of leading priming. Run it inside a built worker image with Ubuntu's `ffmpeg` installed beside it and `NOJOIN_TEST_FFMPEG=/usr/bin/ffmpeg NOJOIN_TEST_FFPROBE=/usr/bin/ffprobe`. CI cannot run it against the image, because CI builds no images.

To move the pin:

1. Take the newest point release of an FFmpeg major that the worker's torchcodec supports, from <https://ffmpeg.org/download.html#releases>. torchcodec ships a `libtorchcodec_core<major>.so` for each major it supports; 0.17 covers 4 to 9.
2. Change `FFMPEG_VERSION` and `FFMPEG_SHA256` together in both Dockerfiles. A build with the old hash checks the new release's signature and then fails, printing the tarball's SHA-256, which is a way to read it. Change `FFMPEG_SIGNER_FINGERPRINT` only if FFmpeg announces a new signing key.
3. On a new major, the build fails if configure no longer knows a component name or torchcodec cannot load the libraries.
4. Build the api and worker images and run test_ffmpeg_formats.py, test_import_audio.py, test_import_audio_task.py and test_backup_manager.py in the worker image as above.

The image scan cannot see a library compiled from source, so FFmpeg's security releases reach the images only when the pin moves. [held-pin-watch.yml](../.github/workflows/held-pin-watch.yml) watches for them. On the first of each month it fetches <https://ffmpeg.org/releases/> and runs [scripts/check_ffmpeg_pin.py](../scripts/check_ffmpeg_pin.py), which reads `FFMPEG_VERSION` from both Dockerfiles, fails the run if they disagree or the listing does not show the pinned release, and compares the pin with the newest signed point release of its major.minor branch. When the pin is behind, the job opens one `ffmpeg-pin` issue naming both versions; while that issue is open, a later release updates its title and checklist and adds a comment, and no second issue is opened. A newer branch, such as 9.1 above an 8.1 pin, appears in the run's summary and in the issue for information and never counts as behind, because the script cannot tell whether torchcodec loads it (step 1). The workflow can also be run from the Actions tab, and the check by hand:

```bash
curl -fsSL https://ffmpeg.org/releases/ | python scripts/check_ffmpeg_pin.py -
```

Between runs, read FFmpeg's security page (<https://ffmpeg.org/security.html>) and move the pin straight away for a fix in a component the build includes.

### Held Pins and Unfixable Advisories

Some versions are declared in several files that must agree, and a pin sometimes has to stay below the latest release because a companion package has not shipped a matching build. [scripts/check_held_pins.py](../scripts/check_held_pins.py) covers both. Its `--offline` half runs in CI and in `scripts/check.py`.

#### The torch stack

`torch` is declared in [requirements/test.txt](../requirements/test.txt) for CI, in [requirements/local.txt](../requirements/local.txt) for a GPU host, and through the `pytorch/pytorch` base image in [docker/Dockerfile.worker](../docker/Dockerfile.worker). `MATCHED_STACKS` records the version, and the drift check fails on any declaration that disagrees. The companions move by hand:

- **torchvision** (local.txt only) builds against torch's stable ABI from 0.29.2 and declares `torch>=2.14`, so it no longer moves with every torch bump. The PyTorch base ships the build that matches its torch.
- **torchaudio** is pinned in worker.txt, which test.txt and local.txt include. The PyTorch base has shipped no torchaudio since 2.15.0, so the worker image installs that pin. It is in maintenance mode, builds against torch's stable ABI and declares `torch>=2.11`. 2.11.1 checks only the CUDA major against torch's, where 2.11.0 refused a torch built on another CUDA minor.
- **torchcodec** wheels on PyPI target PyPI torch's CUDA, which cannot load on a base with another CUDA. Dockerfile.worker installs the CPU build of the version worker.txt resolved (it only decodes audio), and the build fails if it does not import.
- **onnxruntime-gpu** is pinned in Dockerfile.worker and has to match the base image's CUDA major: its PyPI builds target CUDA 12 up to 1.26.0 and CUDA 13 from 1.27.0. Its CUDA provider also links cuRAND, which torch stopped depending on in 2.15.0, so Dockerfile.worker installs the cuRAND wheel of the base's CUDA toolkit version. The build checks that `ldconfig` finds cuDNN, cuBLASLt and cuRAND, because a missing library drops every ONNX Runtime session to the CPU with nothing failing.

The base image also fixes the worker's Python minor. The API image, CI, mypy and the Python prerequisite in this guide and in CONTRIBUTING.md must match it: `EXPECTED_PYTHON` and `PYTHON_DECLARATIONS` make the `--offline` run fail on drift, and a Dependabot `ignore:` entry keeps the API base on 3.12. The image tag names the torch version, not Python's, so run `python -V` in a new base before adopting it. The 2.16.0 image ships 3.12.

The worker does not run the base's own interpreter, which is Ubuntu 24.04's and links OpenSSL 3.0, a release with no post-quantum key exchange. Dockerfile.worker installs a [python-build-standalone](https://github.com/astral-sh/python-build-standalone) CPython of the same minor, read from the base's `python3` at build time, which carries its own OpenSSL 3.5 or later, so the worker's outbound TLS offers X25519MLKEM768 by default as the api image's does. The venv runs on that interpreter and reads the base's packages through a `.pth` file that adds `/usr/local/lib/python3.12/dist-packages` and `/usr/lib/python3/dist-packages` after its own, in the order `--system-site-packages` gave them before, so torch, CUDA and every other package load unchanged. uv fetches the interpreter in the builder stage, from the `uv` stage pinned at the top of Dockerfile.worker, and checks the download against the checksum it carries; uv never reaches the runtime image. Each uv release names the python-build-standalone build it installs, so Dependabot's digest bump of that stage is what brings CPython and OpenSSL fixes into the worker. The image scan cannot see the OpenSSL compiled into the interpreter, so keep that pin current. The build fails if the interpreter links an OpenSSL older than 3.5.

The pre-commit hooks must run the release CI pins. `HOOKED_TOOLS` makes the `--offline` run fail when the Ruff hook's `rev` in `.pre-commit-config.yaml` differs from the `ruff` pin in `requirements/lint.txt`. Dependabot bumps the pin and not the hook, so move the `rev` in the same pull request.

To move torch, change test.txt, local.txt, both `FROM` lines in Dockerfile.worker (tag and digest) and `MATCHED_STACKS` together, and check that the torch ranges torchvision and torchaudio declare still include the new torch. Keep the base on the CUDA build PyPI's torch uses (CUDA 13.2 for 2.16.0), so that local.txt installs the same build without an index URL; pip ignores an `--index-url` written on a requirement line. The CUDA minor can move with torch: 2.16.0 has no 13.0 base. The driver floor follows the CUDA major, 580 for CUDA 13, so only a new major moves `MIN_DRIVER_MAJOR` in [gpu_preflight.py](../backend/processing/gpu_preflight.py) and the GPU requirements in [DEPLOYMENT.md](DEPLOYMENT.md#gpu-requirements). Then run VAD, diarisation, Whisper, an ONNX engine and text embeddings on a GPU in the rebuilt worker image, because CI has no GPU and installs torch from PyPI. Time Parakeet as well: ONNX Runtime uses the base's cuDNN and builds each convolution's plan again whenever a window's length changes, so a slower cuDNN costs every window (9.28.1 in the 2.16.0 base adds about 45 ms over 9.26.0). Compare the new base's Python packages with the old one's too, because only a release scans the image: the 2.16.0 base went back to a setuptools with three advisories that have fixes. Dependabot raises the pip and Docker halves as separate pull requests, each of which fails the drift check alone, so combine them.

#### Holding a pin

`HOLDS` is empty: no pin is held under an open advisory. Dependabot's `ignore:` stops version-update pull requests but not security alerts, and an advisory raises a fresh alert each time its range is revised, once per manifest that resolves the package (three for a package in test.txt and local.txt, which [requirements/dev.txt](../requirements/dev.txt) includes). To hold a pin:

1. **Record it in code.** Add a `HOLDS` entry with the blocking package and the version that resolves the advisory. The held package also needs a `MATCHED_STACKS` entry, since the drift check compares the pin with the files through that entry; the script fails a hold without one. Add the matching `ignore:` entry to [dependabot.yml](../.github/dependabot.yml). If the hold constrains anything else, as a held base image fixes Python, encode that constraint too.
2. **Add a Dependabot rule** under **Settings > Code security > Dependabot rules > New rule** (web UI only; there is no API). Set *Target alerts* to `package:<name>`, `ecosystem:<ecosystem>` and `severity:low`, tick **Dismiss alerts**, and choose **Indefinitely**. The rule dismisses again on every revision and every new manifest, and moderate and higher alerts still reach a person.
   - Choose *Indefinitely*, not *Until patch is available*: Dependabot only checks that a patched version exists, not that this graph can install it.
   - Filter on package and severity, not `ghsa_id`, so the rule covers every advisory on the package.
   - Add no scope filter. Dependabot reports these manifests as `runtime`, so a `development` filter, or the preset *Dismiss low impact issues for development-scoped dependencies*, matches nothing.
   - Keep the ecosystem filter: npm has a package called `torch`.
   - *Open a pull request to resolve alerts* cannot be unticked; the `ignore:` entry stops that pull request anyway.
3. **Dismiss the alerts already open**:

   ```bash
   gh api --method PATCH repos/Valtora/Nojoin/dependabot/alerts/<number> \
     -f state=dismissed \
     -f dismissed_reason=tolerable_risk \
     -f dismissed_comment="<why the risk is tolerable and what blocks the fix>"
   ```

   Valid reasons are `fix_started`, `inaccurate`, `no_bandwidth`, `not_used` and `tolerable_risk`, and the comment is capped at 280 characters. Prefer `tolerable_risk` to `not_used` unless you have confirmed that no dependency reaches the vulnerable code.
4. **Watch for the hold clearing.** [held-pin-watch.yml](../.github/workflows/held-pin-watch.yml) runs `scripts/check_held_pins.py` against PyPI monthly and opens one `held-pin` issue when the blocker catches up. It sees only the blocker's version number, and a blocker can drop the coupling without a release, so re-read its compatibility notes whenever an alert on the held package is revised.
5. **Lift it** by moving the whole stack, then deleting the `HOLDS` entry, the `ignore:` entry and the Dependabot rule.

If a held advisory ever rises above the risk the project accepts, drop the blocking dependency rather than widen the hold.

### Image Provenance, SBOM, and Signing

`release.py` pushes every image with BuildKit provenance and SBOM attestations (`--provenance=mode=max --sbom=true`), stored in the image index rather than as cosign attestations. The `sign-images` job in [release.yml](../.github/workflows/release.yml) signs each image with cosign 3 keyless (OIDC) signing, which needs `id-token: write` and binds the signature to the workflow's identity: `release.yml` at `refs/tags/vX.Y.Z`, started by a `push`. Operators are told to require both, so keep the release tag-push only. cosign 2 cannot find these signatures. Operator verification is in [DEPLOYMENT.md](DEPLOYMENT.md#verifying-an-image-before-deploying).

The provenance carries no GitHub builder ID, so the workflow checks each image's `org.opencontainers.image.revision` label against the tag's commit before signing. The script builds from a clean `git worktree`, so nothing untracked reaches an image, and sets `SOURCE_DATE_EPOCH` to the commit time, so every bake of the commit yields the same image config and each pushed config digest must equal the one scanned and smoke tested.

### Gated Tag Publication

Nothing reaches the registry until every gate has passed on the host. In release.yml, `publish-mutable-tags` needs `sign-images` and `publish-release-notes` needs `publish-mutable-tags`, so the rolling `latest` and `major.minor` tags move only after all four images are verified and signed. A failure after the push, in signing for instance, leaves the immutable tags with a failed run but never moves `latest`. Keep this ordering when editing the script or the workflow.

### Release Gates

[scripts/release.py](../scripts/release.py) runs these on the images it has just built, before it pushes anything.

- **Vulnerability and secret scan.** Trivy scans each image's OCI layout with `--severity CRITICAL,HIGH --ignore-unfixed --exit-code 1`, the exceptions in [.github/trivyignore](../.github/trivyignore), and the secret-scanner allow rules in [.github/trivy-secret.yaml](../.github/trivy-secret.yaml).
- **Third-party images.** Trivy also scans the nginx, PostgreSQL and Redis images [docker-compose.example.yml](../docker-compose.example.yml) names, as the registry serves them that day, with the same severities. A finding there never stops the release, and neither does a scan that fails or cannot be read. When it finishes, the script lists each image's findings, or that it has none or could not be scanned, with any warning Trivy gave, such as a distribution past its support. Only the publisher can rebuild those images, often long after the fix exists in the distribution, and a gate would hold back Nojoin's own fixes for that time. For nginx, look for a newer image and move the pin. For PostgreSQL and Redis, an operator gets the publisher's rebuild with `docker compose pull`, so name a serious finding in the release body.
- **Health and privilege smoke.** The same images, loaded into Docker, boot every service of [docker-compose.example.yml](../docker-compose.example.yml) under their own Compose project, `nojoin-release-smoke`, with the data directory on a named volume, nginx publishing no port and `worker-gpu` without the GPU. First, uid 10001 must be able to read every file under `/app` in the api, worker and worker-io images. The volumes then start as an install from before 4.0.0 left them: PostgreSQL initialised by its root entrypoint, a `dump.rdb` written by Redis as root with mode 600, and a model cache owned by uid 1000. Redis and `worker-cpu` must each refuse them and name its command, the one-off commands in [Upgrading From Before 4.0.0](DEPLOYMENT.md#upgrading-from-before-400) run as written there, and once up Redis must still hold its seeded key. This adds about 15 seconds. `api`, `frontend` and `nginx` must reach `healthy` and each worker must log that it is ready. Then no process in any of the nine containers may run as uid 0, read from `docker top` on the host, and no container may mount a Docker socket. Last, every api and worker service must have written the log file the admin log viewer reads ([DEPLOYMENT.md](DEPLOYMENT.md#service-logs)).
- **Subscription CLI tools.** The Claude and Codex CLIs in worker-io are unpinned, so a new release of one could stop honouring what the driver turns its tools off with. [scripts/check_cli_tools.py](../scripts/check_cli_tools.py) runs [backend/tests/claude_cli_check.py](../backend/tests/claude_cli_check.py) and [backend/tests/codex_cli_check.py](../backend/tests/codex_cli_check.py) inside the image, with no network, as `appuser` and with no capabilities: the real driver drives the real CLI against a fake endpoint on the container's loopback, signed in as a made-up account, and the gate fails if any request offers a tool, for the default model, any Claude model Nojoin offers or any model the Codex CLI lists. The Claude check also covers the environment the CLI receives and that the prompt is passed on as written. Neither needs an account. Run it on its own after rebuilding worker-io outside a release, for instance `python3 scripts/check_cli_tools.py nojoin-worker-io:local`.
- **Subscription CLI advisories.** Trivy cannot see inside the Codex CLI, a stripped native binary. [docker/Dockerfile.worker-io](../docker/Dockerfile.worker-io) verifies both subscription CLIs with `npm audit signatures` and records their versions in `/usr/local/share/nojoin/cli-versions.json`, and the script looks each version up in the GitHub advisory database. The CLIs are unpinned, so a hit means rebuilding once the fixed release is on npm.

Some findings need an image-level fix rather than a requirements bump:

- **FFmpeg.** The api and worker images compile FFmpeg from a pinned release ([The FFmpeg Build](#the-ffmpeg-build)), so Trivy reports nothing for it, fixed or not. A fix arrives by moving `FFMPEG_VERSION`; libopus and libmp3lame are distribution packages and are scanned as such.
- **Worker base Python.** The base's own interpreter keeps older copies of packages such as `pillow` and `urllib3` on disk. [docker/Dockerfile.worker](../docker/Dockerfile.worker) upgrades them with `/usr/bin/python3 -m pip install --break-system-packages`, in step with the requirements pins, then removes that system pip. `certifi` has no requirements pin and the worker's venv imports the system copy, so the same step takes its newest release above a floor that keeps the last advisory fix.
- **Base OS packages.** The distribution often ships a fix before the base image is republished, and the PyTorch base is never republished for one. [docker/Dockerfile.api](../docker/Dockerfile.api) and Dockerfile.worker run `apt-get upgrade -y` in both stages. The frontend's runner stage runs `apk upgrade` for the same reason. The builder stages upgrade because pip verifies PyPI against the OS trust store, so a CA the distribution has distrusted stays trusted for the install until the upgrade. Upgrading named packages instead missed `ca-certificates` in the worker (#585). Still merge Dependabot's digest bumps. `linux-libc-dev` findings concern kernel headers, not the host kernel, so a dated trivyignore entry is acceptable where no fixed build exists.
- **A wrong advisory range.** Confirm the fix in the package source, pin every package that ships the affected code, add a dated trivyignore entry citing the evidence, and dismiss the Dependabot alert as `inaccurate`. Entries match on the CVE id alone, so note in the entry that it would also hide a real regression if the pin were lowered.
- **Build tooling.** Remove tools the runtime never runs, as the frontend runner drops `npm` and the worker uninstalls `uv`. Remove a Python tool with pip rather than by deleting its binaries: Trivy reads the package's `dist-info`, which a deleted binary leaves behind.
- **The images' pip.** Dockerfile.api and Dockerfile.worker install their requirements with the hash-pinned pip in [requirements/pip.txt](../requirements/pip.txt), not with the pip and vendored `certifi` their interpreter ships. Each then uninstalls that pip and the interpreter's own. The api runtime has no pip, and the worker keeps only Ubuntu's `python3-pip` from the PyTorch base, which the scan reads as an OS package. worker-io bootstraps a pip from the interpreter's bundled wheel for its one install, moves it to the same pin and removes it in that layer. Dependabot moves the pin and its hashes.
- **A distrusted root CA.** The scan reports some trust stores as outdated packages and cannot see others, so check every bundle an image carries: the OS bundle (`/etc/ssl/certs/ca-certificates.crt`, which the LLM SDKs and huggingface_hub read on Linux through `httpx2`), `certifi`, any pip's vendored `certifi` (Ubuntu's pip reads the OS bundle instead), grpcio's `roots.pem`, Node's built-in store (`require('tls').rootCertificates`) and the native subscription CLIs. The OS bundle carries no names, so grep each bundle for a fragment of the root's base64 PEM, not for its name.
- **Secrets in the build context.** [.dockerignore](../.dockerignore) excludes key and certificate files, with a `**/` prefix so nested paths match. Release builds come from a clean worktree; a local build sees every untracked file the ignore list misses, so the secret scanner can flag a local build and not a release.
- **Secret-scanner false positives.** Add a narrow path allow rule to [.github/trivy-secret.yaml](../.github/trivy-secret.yaml) with a comment saying why the match is not a credential. A rule id in `.github/trivyignore` would switch the rule off everywhere. Never quote the matched text in a file the images copy, which includes everything under `.github/`.

### Release Notes

Each release has notes in two places:

- **The GitHub release body**, written from [.github/release-notes-template.md](../.github/release-notes-template.md): what to do before upgrading, up to five highlights, the upgrade commands and a link to the full notes, with the image digests and the commit list collapsed at the end. **Settings > Updates** in the app shows the same body.
- **The full notes**, one page per version under [docs/releases/](releases/README.md), listed in its index. Each page stays there after its release; the template is rewritten every time.

**While a release collects.** A pull request that changes what a user, an operator or an API client would notice adds its line to [docs/releases/next.md](releases/next.md), under the heading that fits ([CONTRIBUTING.md](../.github/CONTRIBUTING.md#release-notes) has the style). The headings are fixed: Breaking changes; Changes, split into eight areas; Upgrade; Migration; Rollback; Known issues; Browser capture. Pull requests that merge side by side mostly append under different areas, so their conflicts stay small. Reviewers check for the line; no CI job does.

**In the version-bump pull request.** `python3 scripts/cut_release_notes.py X.Y.Z` writes `docs/releases/X.Y.Z.md` from `next.md`, titled with the version and dated today unless `--date YYYY-MM-DD` gives another day. It leaves out the guidance comments and every section still empty, resets `next.md` to its skeleton and lists the version first in the index. It leaves `docs/VERSION` alone, refuses a version that already has a page, and runs on the release host's system Python. `--skeleton` prints the empty `next.md`. Then rewrite the hand-written parts of the template from the new page: **Before you upgrade**, one line for each breaking change and manual step; **What's new**, at most five bullets of one sentence each, with no issue numbers; and **Upgrade**.

**Marking a security release.** A release that fixes a security problem in Nojoin, or in something its images carry that an operator is exposed to, has this section in its body, above **Before you upgrade**:

```markdown
### Security update

- This release fixes a security problem. Update as soon as you can.
```

The heading is what marks it, written exactly so on a line of its own. The app reads it from the published body, outside comments and code blocks: **Settings > Updates** badges the release, and the notification and navigation entry that owners and admins see turn into security ones on every server older than it, ordinary releases published after it included ([USAGE.md](USAGE.md#updates)). Keep the text neutral. Say who is affected and how soon to update, and leave what the problem is and how it could be used to the advisory ([SECURITY.md](SECURITY.md#emergency-security-release-and-artifact-revocation)). An ordinary dependency bump is not a security release. Take the section out again in the next release's template. Adding or removing the heading in a published body on GitHub changes the mark too. Servers on 4.1.2 or earlier do not read it.

**What Docs validation checks.** [scripts/validate_docs.py](../scripts/validate_docs.py) runs in the `Docs validation` job on every pull request and fails when:

- the template has lost `{{VERSION}}`, `{{IMAGE_DIGESTS}}`, `{{CHANGELOG}}` or the link to the full notes at the release's tag. A body without a placeholder publishes without that part, as 2.10.0 shipped with no changelog (#480).
- the template's hand-written part runs past 350 words, or **What's new** past five bullets or 40 words in a bullet. A word is a run of characters with a letter or digit in it, and HTML comments, the placeholders, code blocks and the collapsed blocks are not counted. A release with unusually many breaking changes raises the limits at the top of the script, deliberately, in its own pull request.
- a line of the template is close to the `### Security update` heading but not the same, such as `### Security fixes` or the right words at the wrong level or in another case. The app would read that release as an ordinary one, with no error. The check's output also says whether the template marks a security release.
- `docs/releases/<docs/VERSION>.md` is missing or not in the index, or `next.md` has lost, added or reordered a heading. The skeleton and its headings are defined once, in [scripts/cut_release_notes.py](../scripts/cut_release_notes.py).

**When the release publishes.** After the rolling tags move, `publish-release-notes` finds the previous tag with `git describe`, renders that range with `scripts/render_release_notes.py`, looks up the published digests and fills the template, all from the tag's own checkout. A re-run therefore uses the tag's own template. The commit list is grouped by Conventional Commit type, with the minor commits folded into a block of their own. `make_latest` follows `publish_latest`.

**In the app.** **Settings > Updates** shows a body from 4.0.0 on with its summary open and the digests and commits closed under **Container images** and **Commits**. It shows older bodies as before. An installation on 3.1.0 or earlier shows a 4.0.0 body with the digests and commits open at its end.

Keep two things as they are. The body is written by hand, not derived from the page when the release publishes: a parsing failure at that point would publish the release without notes, as 2.10.0 did. And `next.md` takes no `merge=union` in `.gitattributes`: once a cut has reset the file, a union merge of an older branch can bring released lines back without a conflict.

## Related Docs

- [CAPTURE.md](CAPTURE.md)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [DEPLOYMENT.md](DEPLOYMENT.md)

## Localhost Dev Compose Template

Copy this into your ignored `docker-compose.yml`. Its worker lanes, shared environment and API environment must match `docker-compose.example.yml`; `backend/tests/test_dev_compose_template.py` fails if they drift.

```yaml
name: nojoin-dev

x-logging: &default-logging
  driver: json-file
  options:
    max-size: "10m"
    max-file: "3"

x-shared-app-environment: &shared-app-environment
  DATABASE_URL: postgresql://${POSTGRES_USER:-postgres}:${POSTGRES_PASSWORD:-postgres}@db:5432/${POSTGRES_DB:-nojoin_dev}
  REDIS_URL: redis://:${REDIS_PASSWORD:-change_to_secure_string}@redis:6379/0
  CELERY_BROKER_URL: redis://:${REDIS_PASSWORD:-change_to_secure_string}@redis:6379/0
  CELERY_RESULT_BACKEND: redis://:${REDIS_PASSWORD:-change_to_secure_string}@redis:6379/0
  HF_TOKEN: ${HF_TOKEN:-}
  DEFAULT_TIMEZONE: ${DEFAULT_TIMEZONE:-UTC}
  # Shared, not api-only: the worker lanes resolve the public origin too, for
  # calendar webhook URLs and the telemetry local-origin flag.
  WEB_APP_URL: ${WEB_APP_URL:-https://localhost:14443}
  # Local development stacks should not contribute to the public telemetry
  # dataset; unset it here if you deliberately want to exercise the ping.
  NOJOIN_TELEMETRY_ENABLED: ${NOJOIN_TELEMETRY_ENABLED:-false}
  NOJOIN_TELEMETRY_ENDPOINT: ${NOJOIN_TELEMETRY_ENDPOINT:-}
  # Exports have to be readable by whoever serves them: a worker writes the
  # archive and the API streams it back, so both sides must resolve the same
  # directory. Setting it on one service only breaks the download.
  BACKUP_EXPORT_DIR: ${BACKUP_EXPORT_DIR:-}
  NOJOIN_UMASK: ${NOJOIN_UMASK:-}
  NOJOIN_STORAGE_HYGIENE: ${NOJOIN_STORAGE_HYGIENE:-}
  # Left empty: config_manager reads an empty value as the provider of the
  # only API key set, or else gemini, and the setup wizard can only report that
  # no provider was chosen if the variable reaches it empty.
  LLM_PROVIDER: ${LLM_PROVIDER:-}
  GEMINI_API_KEY: ${GEMINI_API_KEY:-}
  OPENAI_API_KEY: ${OPENAI_API_KEY:-}
  ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY:-}
  OLLAMA_API_URL: ${OLLAMA_API_URL:-http://host.docker.internal:11434}
  # No default here on purpose. config_defaults holds the application default
  # and config_manager skips an empty value, so an unset variable falls
  # through to it; repeating a number here would create a second default to
  # keep in step.
  OLLAMA_CONTEXT_WINDOW: ${OLLAMA_CONTEXT_WINDOW:-}
  SECONDARY_LLM_PROVIDER: ${SECONDARY_LLM_PROVIDER:-}
  SECONDARY_GEMINI_API_KEY: ${SECONDARY_GEMINI_API_KEY:-}
  SECONDARY_OPENAI_API_KEY: ${SECONDARY_OPENAI_API_KEY:-}
  SECONDARY_ANTHROPIC_API_KEY: ${SECONDARY_ANTHROPIC_API_KEY:-}
  SECONDARY_OLLAMA_API_URL: ${SECONDARY_OLLAMA_API_URL:-http://host.docker.internal:11434}
  SECONDARY_OLLAMA_CONTEXT_WINDOW: ${SECONDARY_OLLAMA_CONTEXT_WINDOW:-}
  OVH_AI_ENDPOINTS_TOKEN: ${OVH_AI_ENDPOINTS_TOKEN:-}
  CF_WORKERS_AI_TOKEN: ${CF_WORKERS_AI_TOKEN:-}
  TRANSCRIPTION_ENDPOINT_API_KEY: ${TRANSCRIPTION_ENDPOINT_API_KEY:-}
  DATA_ENCRYPTION_KEY: ${DATA_ENCRYPTION_KEY:-}
  GOOGLE_OAUTH_CLIENT_ID: ${GOOGLE_OAUTH_CLIENT_ID:-}
  GOOGLE_OAUTH_CLIENT_SECRET: ${GOOGLE_OAUTH_CLIENT_SECRET:-}
  MICROSOFT_OAUTH_CLIENT_ID: ${MICROSOFT_OAUTH_CLIENT_ID:-}
  MICROSOFT_OAUTH_CLIENT_SECRET: ${MICROSOFT_OAUTH_CLIENT_SECRET:-}
  MICROSOFT_OAUTH_TENANT_ID: ${MICROSOFT_OAUTH_TENANT_ID:-common}

# Runtime settings shared by every worker lane. Deliberately carries no image:
# or build:, so the one lane that runs a different image (worker-parse) cannot
# inherit the wrong one. A YAML merge key replaces a whole key; it never merges
# the values under it.
x-worker-runtime: &worker-runtime
  volumes:
    - ./data:/app/data
    - model_cache:/home/appuser/.cache
    - /sys/class/drm:/sys/class/drm:ro
  cap_drop: [ALL]
  security_opt: [no-new-privileges:true]
  depends_on:
    db:
      condition: service_healthy
    redis:
      condition: service_healthy
  extra_hosts:
    - host.docker.internal:host-gateway
  restart: unless-stopped
  networks:
    - nojoin_net
  logging: *default-logging

# The lanes that run the shared worker image built from Dockerfile.worker.
# worker-io overrides the image and build below; worker-parse must not use this
# anchor at all, because it runs the worker-io image and would otherwise tag a
# plain worker build as nojoin-dev-worker-io:local.
x-worker-base: &worker-base
  <<: *worker-runtime
  build:
    context: .
    dockerfile: docker/Dockerfile.worker
  image: nojoin-dev-worker:local
  pull_policy: never

x-worker-environment: &worker-environment
  <<: *shared-app-environment
  NOJOIN_CODEX_PATH: ${NOJOIN_CODEX_PATH:-}
  XDG_CACHE_HOME: /home/appuser/.cache
  HF_HOME: /home/appuser/.cache/huggingface
  OMP_NUM_THREADS: 2
  MKL_NUM_THREADS: 2
  OPENBLAS_NUM_THREADS: 2
  VECLIB_MAXIMUM_THREADS: 2
  NUMEXPR_NUM_THREADS: 2

services:
  db:
    container_name: nojoin-dev-db
    image: pgvector/pgvector:pg18-trixie
    user: postgres
    read_only: true
    tmpfs: [/tmp, "/var/run/postgresql:uid=999,gid=999"]
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    volumes:
      - postgres_data:/var/lib/postgresql
    environment:
      POSTGRES_USER: ${POSTGRES_USER:-postgres}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-postgres}
      POSTGRES_DB: ${POSTGRES_DB:-nojoin_dev}
    healthcheck:
      test:
        [
          "CMD-SHELL",
          "pg_isready -U ${POSTGRES_USER:-postgres} -d ${POSTGRES_DB:-nojoin_dev}",
        ]
      interval: 5s
      timeout: 5s
      retries: 5
    restart: unless-stopped
    networks:
      - nojoin_net
    logging: *default-logging

  redis:
    container_name: nojoin-dev-redis
    image: redis:alpine
    user: redis
    read_only: true
    tmpfs: [/tmp]
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    # Stops with the command that gives a volume Redis wrote as root, before
    # 4.0.0, back to its user (docker-compose.example.yml).
    command:
      - /bin/sh
      - -ec
      - |
        for path in /data /data/* /data/appendonlydir/*; do
          [ -e "$$path" ] || continue
          [ -r "$$path" ] && [ -w "$$path" ] && { [ ! -d "$$path" ] || [ -x "$$path" ]; } && continue
          echo "nojoin: $$path is not readable and writable by uid $$(id -u), the user Redis runs as." >&2
          echo "nojoin: From the directory that holds docker-compose.yml, run this once. It runs as root, for this one command only:" >&2
          echo "nojoin:   docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown redis -R redis:redis /data" >&2
          echo "nojoin: then start Nojoin again; see \"Data Directory Ownership\" in docs/DEPLOYMENT.md." >&2
          exit 1
        done
        printf 'requirepass %s\n' "$$REDIS_PASSWORD" > /tmp/redis.conf
        exec redis-server /tmp/redis.conf
    environment:
      REDIS_PASSWORD: ${REDIS_PASSWORD:-change_to_secure_string}
      REDISCLI_AUTH: ${REDIS_PASSWORD:-change_to_secure_string}
    volumes:
      - redis_data:/data
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      timeout: 5s
      retries: 5
    restart: unless-stopped
    networks:
      - nojoin_net
    logging: *default-logging

  api:
    container_name: nojoin-dev-api
    build:
      context: .
      dockerfile: docker/Dockerfile.api
    image: nojoin-dev-api:local
    pull_policy: never
    volumes:
      - ./data:/app/data
      - model_cache:/shared_model_cache:ro
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    environment:
      <<: *shared-app-environment
      MCP_ENABLED: ${MCP_ENABLED:-true}
      MCP_ANONYMOUS_DISCOVERY: ${MCP_ANONYMOUS_DISCOVERY:-false}
      NOJOIN_AUTO_REPAIR_MISSING_ALEMBIC_REVISIONS: ${NOJOIN_AUTO_REPAIR_MISSING_ALEMBIC_REVISIONS:-true}
      FIRST_RUN_PASSWORD: ${FIRST_RUN_PASSWORD:?Set FIRST_RUN_PASSWORD in .env}
      XDG_CACHE_HOME: /shared_model_cache
      HF_HOME: /shared_model_cache/huggingface
      # Trust proxies by IP or CIDR, never by container name, whenever the edge
      # proxy runs on a network the API is not itself attached to: the API
      # resolves these entries at startup and drops any name it cannot resolve,
      # logging only a count, so every external client shares one rate-limit bucket.
      NOJOIN_TRUSTED_PROXIES: ${NOJOIN_TRUSTED_PROXIES:-127.0.0.1,::1,nginx}
      NOJOIN_OIDC_ISSUER: ${NOJOIN_OIDC_ISSUER:-}
      NOJOIN_OIDC_CLIENT_ID: ${NOJOIN_OIDC_CLIENT_ID:-}
      NOJOIN_OIDC_CLIENT_SECRET: ${NOJOIN_OIDC_CLIENT_SECRET:-}
      NOJOIN_OIDC_DISPLAY_NAME: ${NOJOIN_OIDC_DISPLAY_NAME:-}
      NOJOIN_OIDC_SCOPES: ${NOJOIN_OIDC_SCOPES:-}
      NOJOIN_OIDC_USERNAME_CLAIM: ${NOJOIN_OIDC_USERNAME_CLAIM:-}
      NOJOIN_OIDC_GROUPS_CLAIM: ${NOJOIN_OIDC_GROUPS_CLAIM:-}
      NOJOIN_OIDC_ALLOWED_GROUPS: ${NOJOIN_OIDC_ALLOWED_GROUPS:-}
      NOJOIN_OIDC_ADMIN_GROUPS: ${NOJOIN_OIDC_ADMIN_GROUPS:-}
      NOJOIN_OIDC_AUTO_CREATE: ${NOJOIN_OIDC_AUTO_CREATE:-}
      NOJOIN_PASSWORD_LOGIN: ${NOJOIN_PASSWORD_LOGIN:-}
      NOJOIN_STALL_WATCHDOG_ENABLED: ${NOJOIN_STALL_WATCHDOG_ENABLED:-}
      NOJOIN_STALL_WATCHDOG_INTERVAL_SECONDS: ${NOJOIN_STALL_WATCHDOG_INTERVAL_SECONDS:-}
      NOJOIN_STALL_WATCHDOG_LAG_THRESHOLD_SECONDS: ${NOJOIN_STALL_WATCHDOG_LAG_THRESHOLD_SECONDS:-}
      NOJOIN_STALL_WATCHDOG_PRESSURE_THRESHOLD: ${NOJOIN_STALL_WATCHDOG_PRESSURE_THRESHOLD:-}
    depends_on:
      db:
        condition: service_healthy
      redis:
        condition: service_healthy
    healthcheck:
      test:
        [
          "CMD-SHELL",
          "python -c \"import json, sys, urllib.request; req = urllib.request.Request('http://127.0.0.1:8000/api/health', headers={'X-Forwarded-Proto': 'https'}); data = json.load(urllib.request.urlopen(req, timeout=3)); sys.exit(0 if data.get('status') == 'ok' else 1)\"",
        ]
      interval: 10s
      timeout: 5s
      retries: 12
      start_period: 30s
    extra_hosts:
      - host.docker.internal:host-gateway
    restart: unless-stopped
    networks:
      - nojoin_net
    logging: *default-logging

  # Four worker lanes, matching production. Each drains one Celery queue (see
  # backend/celery_app.py TASK_ROUTES), so local work is routed exactly as it is
  # live. Worker Concurrency Lanes in docs/DEPLOYMENT.md explains the split.
  #
  # GPU lane: finalize, live ASR, embeddings. Single-slot (--pool=solo
  # --concurrency=1). This is the ONLY worker with GPU access; remove the deploy
  # block on a CPU-only host.
  worker-gpu:
    <<: *worker-base
    container_name: nojoin-dev-worker-gpu
    environment:
      <<: *worker-environment
      NVIDIA_VISIBLE_DEVICES: ${NVIDIA_VISIBLE_DEVICES:-all}
      NVIDIA_DRIVER_CAPABILITIES: ${NVIDIA_DRIVER_CAPABILITIES:-compute,utility}
      WHISPER_ENABLE_WORD_TIMESTAMPS: ${WHISPER_ENABLE_WORD_TIMESTAMPS:-true}
      NOJOIN_WORKER_IDLE_RECYCLE_MINUTES: ${NOJOIN_WORKER_IDLE_RECYCLE_MINUTES:-}
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
    command:
      [
        "celery", "-A", "backend.celery_app.celery_app", "worker",
        "-Q", "gpu", "--pool=solo", "--concurrency=1", "--loglevel=info",
      ]

  # CPU lane: proxy generation, backups, and the ffmpeg transcode of segments
  # from clients older than FLAC capture. No GPU. The prefork lanes autoscale
  # from one child and replace a child that has used more than 400,000 KiB.
  worker-cpu:
    <<: *worker-base
    container_name: nojoin-dev-worker-cpu
    environment: *worker-environment
    command:
      [
        "celery", "-A", "backend.celery_app.celery_app", "worker",
        "-Q", "cpu", "--pool=prefork", "--autoscale=3,1",
        "--max-memory-per-child=400000", "--loglevel=info",
      ]

  # IO/LLM lane: Meeting Edge, notes, chat embeddings, calendar sync, cleanup.
  # Owns Celery Beat (-B) so the periodic jobs fire exactly once across the
  # stack. No other lane may carry -B.
  worker-io:
    <<: *worker-base
    container_name: nojoin-dev-worker-io
    # CLI OAuth AI mode needs Node plus the subscription CLIs, layered on the
    # shared worker image by docker/Dockerfile.worker-io.
    image: nojoin-dev-worker-io:local
    build:
      context: .
      dockerfile: docker/Dockerfile.worker-io
      # Build the shared worker base FIRST, then layer worker-io on it. Without
      # this the two builds run in parallel and worker-io can ship stale code on
      # the previous base.
      additional_contexts:
        worker_base: "service:worker-gpu"
      args:
        WORKER_BASE_IMAGE: worker_base
    environment: *worker-environment
    command:
      [
        "celery", "-A", "backend.celery_app.celery_app", "worker",
        "-Q", "io", "-B", "-s", "/app/data/celerybeat-schedule",
        "--pool=prefork", "--autoscale=4,1", "--max-memory-per-child=400000",
        "--loglevel=info",
      ]

  # Document parsing, isolated from every other lane. A parse has no page cap,
  # so one large upload can hold a worker slot for a long time; on the io lane
  # that would degrade Meeting Edge during a live meeting. Reuses the worker-io
  # IMAGE (no extra build) because visual parsing may route through a
  # subscription CLI whose binaries ship only there.
  worker-parse:
    # *worker-runtime, NOT *worker-base: this lane runs the worker-io image, so
    # inheriting the base build would build Dockerfile.worker and tag the result
    # nojoin-dev-worker-io:local, racing worker-io for that tag.
    <<: *worker-runtime
    container_name: nojoin-dev-worker-parse
    image: nojoin-dev-worker-io:local
    pull_policy: never
    depends_on:
      worker-io:
        condition: service_started
    environment: *worker-environment
    command:
      [
        "celery", "-A", "backend.celery_app.celery_app", "worker",
        "-Q", "parse", "--max-tasks-per-child=25",
        "--pool=prefork", "--autoscale=2,1", "--max-memory-per-child=400000",
        "--loglevel=info",
      ]

  frontend:
    container_name: nojoin-dev-frontend
    build:
      context: ./frontend
      dockerfile: Dockerfile
      args:
        NEXT_PUBLIC_API_URL: ${NEXT_PUBLIC_API_URL:-/api}
    environment:
      NEXT_PUBLIC_API_URL: ${NEXT_PUBLIC_API_URL:-/api}
    image: nojoin-dev-frontend:local
    pull_policy: never
    read_only: true
    tmpfs: [/tmp, "/app/.next/cache:uid=1001,gid=1001,mode=0700"]
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    depends_on:
      api:
        condition: service_healthy
    healthcheck:
      test: ["CMD-SHELL", "wget -q --spider http://127.0.0.1:14141/"]
      interval: 10s
      timeout: 5s
      retries: 12
      start_period: 15s
    restart: unless-stopped
    networks:
      - nojoin_net
    logging: *default-logging

  nginx-dev:
    container_name: nojoin-dev-nginx
    image: nginx:1.31.10-alpine@sha256:7fc0fb4af7bf006aeb31aea88069976060f8f0a0a86b667126742cc17f4e31ae
    user: "10001:10001"
    read_only: true
    tmpfs: [/tmp]
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    ports:
      - "${NOJOIN_BIND_ADDRESS:-127.0.0.1}:14141:8080"
      - "${NOJOIN_BIND_ADDRESS:-127.0.0.1}:14443:8443"
    volumes:
      - ./nginx/nginx.conf:/etc/nginx/nginx.conf:ro
      - ./nginx:/etc/nginx/certs:ro
      - ./data/tls:/etc/nginx/tls:ro
      - ./docker/init-ssl.sh:/docker-entrypoint.d/99-init-ssl.sh:ro
    depends_on:
      frontend:
        condition: service_healthy
      api:
        condition: service_healthy
    healthcheck:
      test:
        [
          "CMD-SHELL",
          "curl -k -f -s -o /dev/null https://127.0.0.1:8443/api/health && curl -k -f -s -o /dev/null https://127.0.0.1:8443/",
        ]
      interval: 10s
      timeout: 5s
      retries: 12
      start_period: 10s
    restart: unless-stopped
    networks:
      nojoin_net:
      proxy_net:
        aliases:
          - nojoin-dev-nginx
    logging: *default-logging

volumes:
  postgres_data:
  model_cache:
  redis_data:

networks:
  nojoin_net:
    driver: bridge
  proxy_net:
    external: true
```
