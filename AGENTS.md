# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Safe Decoder Service is a FastAPI microservice that turns transaction calldata into
human-readable output. It keeps a database of contract ABIs and metadata, fed by hardcoded ABIs,
by downloads from Etherscan/Sourcify/Blockscout, and by events consumed from Safe Transaction
Service via RabbitMQ. Decoding itself is served from an in-memory 4byte-selector map.

## Team and Project Context

- **Team**: Platform
- **Repository**: `safe-global/safe-decoder-service`

### Linear Guidelines

- Create issues under team **Platform** with `Decoder Service` and `Backend` labels
- Add PR links as issue attachments/links
- Prefer including clear acceptance criteria and rollout notes in the issue description

## Development Setup

### Initial Setup
```bash
uv sync --group dev --frozen   # uv.lock is the source of truth, never bypass it
uv run pre-commit install -f   # uv sync does not put .venv/bin on PATH
cp .env.sample .env
```

`ENV_FILE` selects the settings file read by `app/config.py` (pydantic-settings), defaults to
`.env`. `.env.test` points at `localhost` and sets `TEST=True`, which forces `NullPool`.

### Database Migrations
Alembic commands need the settings file, e.g. `ENV_FILE=.env.test uv run alembic upgrade head`.

### Running Tests
Tests need PostgreSQL, Redis and RabbitMQ up, and migrations applied:
```bash
./run_tests.sh   # starts the containers, migrates and runs pytest

# or manually, with containers already running:
export ENV_FILE=.env.test
uv run alembic upgrade head
uv run pytest -rxXs
```

### Linting and Type Checking
```bash
uv run pre-commit run ruff-check --all-files
uv run pre-commit run ruff-format --all-files
uv run mypy .
SKIP=insert-license uv run pre-commit run --all-files
```

### Running the Service Locally
`docker compose up` serves the API at http://localhost:8000 (nginx), the app itself listens on 8888.

### CLI Commands
Typer app in `app/commands/`:
```bash
uv run python -m app.commands.command_cli load-safe-contracts
uv run python -m app.commands.command_cli download-contract <address> <chain_id>
```

## Architecture

### Entrypoints

Three processes share the same code:

1. **Web** (`app/main.py`): FastAPI app, routers mounted under `/api/v1`, plus the unprefixed
   `default` router (docs, health) and the sqladmin panel at `/admin`.
2. **Queue consumer**: started inside the FastAPI lifespan, not a separate process. `QueueProvider`
   binds a durable queue to the `safe-transaction-service-events-with-topics` topic exchange
   with one `*.<TYPE>.*` binding per event type in `CONSUMED_EVENT_TYPES` (the types
   `EventsService` handles), and `EventsService.process_event` turns each event into taskiq
   tasks.
3. **Taskiq worker + scheduler** (`app/workers/tasks.py`): `docker/web/taskiq/worker/run.sh` runs
   both, backed by Redis Streams.

### Layers

Routers use `CamelModel` (fastapi-camelcase) schemas: snake case in Python, camelCase on the wire.

Services are reached through `@cache`d factory functions (`get_contract_metadata_service()`,
`get_safe_contract_service()`, `get_data_decoder_service()` which is `@alru_cache` since it is
async).

### Decoder Lifecycle

`DataDecoderService` keeps a `selector -> ABIFunction` map in memory, built from every ABI in the
database. This is the hot path of the service, so:

- `init()` builds the map with `asyncio.to_thread` in batches of `SELECTOR_BATCH_SIZE` ABIs, since
  building selectors is CPU bound and blocking.
- ABIs are loaded sorted by `relevance` ascending, so the most relevant ABI wins a selector
  collision. `AbiService.load_local_abis_in_database` assigns 100 to Safe contracts, 90 to
  ERC20/721 plus MultiSend/migration/allowance module, and 50 to third parties.
- The load runs in a background task created by the lifespan, never in the startup path: a slow
  or unreachable database would abort the process and restart the container in a loop. It retries
  forever, and only when it finishes does `set_data_decoder_ready(True)` flip, which is what
  `/health/ready` reports.
- `last_abi_id` is a monotonic cursor. `load_new_abis()` (called by the decode endpoint, throttled
  by `DECODER_ABI_RELOAD_SECONDS`) picks up only rows inserted after it, and takes the reload lock
  with a 0.01s timeout so concurrent requests do not queue behind a reload.
- Function arguments are decoded with `decode_abi_with_read_limit` (`app/services/abi_decoding.py`),
  not `eth_abi.decode`. Each call reads at most `MAX_BYTES_READ_PER_INPUT_BYTE` (2) times the size
  of its data, so with `DECODER_MAX_NESTED_DEPTH` the CPU, memory and response size of a request
  stay linear in its size. A canonical encoding reads up to 2x, so the limit cannot be lowered.
  Its tuple decoder checks pointers only in dynamic tuples, so nested static structs are read
  once. A top level call over the limit raises `DecodingLimitExceeded` (422), a nested call over
  it is decoded as `None`. Calls of `DECODE_IN_THREAD_MIN_BYTES` or more are decoded in a thread.
- `get_contract_abi_match` caches the ABI selectors of a contract, and whether it matched on the
  requested chain, in memory for `DECODER_CONTRACT_ABI_CACHE_SECONDS`, "no ABI" results
  included. Decoding and `accuracy` read the same cache, so they agree unless the entry expires
  between the two reads. Contracts are written by the taskiq worker, the CLI and the admin of any
  web pod, so entries cannot be invalidated one by one. `load_new_abis()` clears the whole cache
  when it reads new ABI rows, even if they add no new selector, so a new ABI is used within
  `DECODER_ABI_RELOAD_SECONDS`. A contract linked to an ABI that was already stored (ABIs are
  deduplicated, so no row is added) is only picked up when its entry expires.
- One decode runs at most `DECODER_MAX_CONTRACT_LOOKUPS` contract lookups in the database, with
  one statement and one short database scope per lookup, so no connection is held while the
  calldata is decoded. Addresses in the `get_contract_abi_match` cache do not count. The top
  level `to` is looked up first. Calls to the addresses left without a lookup are decoded from
  the global selector map, the same as when the database is down, and the decode logs one
  warning. After a lookup fails, the rest of the decode does not try the database again.

Decoding accuracy is reported per request: `FULL_MATCH` (address and chain), `PARTIAL_MATCH`
(address only), `ONLY_FUNCTION_MATCH` (selector known from another contract), `NO_MATCH`.
MultiSend and Safe `execTransaction` calldata is decoded recursively into nested
`data_decoded` / `value_decoded` entries, up to `DECODER_MAX_NESTED_DEPTH` levels. Deeper inner
data keeps its raw `value` and has no `value_decoded`, since every level holds its own copy of the
payload and memory grows with the square of its size.

### Database Session Management

`app/datasources/db/database.py` uses an `async_scoped_session` scoped by a `ContextVar`, not by
task. Rules:

- Any code touching the database must run inside `transactional_session_context()` or be decorated
  with `@db_session_context`.
- Only the context that created the scope commits or rolls back, so nested calls never commit
  intermediate state.
- Scopes are kept short on purpose: the connection returns to the pool before response
  serialization or cache writes, since held connections are what exhausts the pool under load.
  `test_get_contracts_releases_session` asserts this.
- The engine uses `NullPool` when `TEST=True`, otherwise the pool class from
  `DATABASE_POOL_CLASS` with `pool_pre_ping` and a server-side
  `idle_in_transaction_session_timeout`.

### Database Models

- **Addresses and hashes are `bytes`** (`LargeBinary`), never checksummed strings: smaller
  indexes and no checksummed/lowercase ambiguity in queries. Convert at the
  boundary with `fast_to_checksum_address` / `fast_is_checksum_address` from `safe_eth`, never
  `Web3.to_checksum_address`.
- Models inherit `SqlQueryBase` (`create()`, `update()`, `get_all()`) and most inherit
  `TimeStampedSQLModel`, where `modified` is updated by SQLAlchemy `onupdate`.
- Query helpers live as classmethods on the model (`get_contracts_without_abi`,
  `get_proxy_contracts`, `get_abis_sorted_by_relevance`), returning `AsyncIterator` where the
  result set can be large.

### Contract Metadata Pipeline

1. An `EXECUTED_MULTISIG_TRANSACTION` event arrives. `EventsService` extracts `to` plus every
   `to` inside MultiSend calldata, and enqueues `get_contract_metadata_task` per address. A new
   chain also enqueues `create_safe_contracts_task_for_new_chains`, guarded by a Redis lock.
2. `get_contract_metadata_task` checks `should_attempt_download`, then queries Etherscan, Sourcify
   and Blockscout through `safe-eth-py` clients. Each client is built per chain with its own
   `*_MAX_REQUESTS` concurrency limit. Building the Sourcify client loads its list of chains
   with a blocking request. When that fails, the download goes on without Sourcify and counts
   as a temporary failure of Sourcify. The list is the same for every chain, so the build is not
   tried again on any chain without a client yet during `SOURCIFY_BUILD_RETRY_SECONDS`. Those
   downloads also go on without Sourcify and count as a temporary failure of Sourcify.
   `should_attempt_download` skips a contract that has an ABI,
   and one whose last checked download failed and is still in its skip time (a Redis key).
   The cron tasks do not run this check, and the midnight one retries contracts up to
   `CONTRACT_MAX_DOWNLOAD_RETRIES`.
3. `process_contract_metadata` stores the ABI and contract, or bumps `fetch_retries` when no ABI
   could be stored. The exception is an inconclusive download, where no client has the contract
   and at least one had a temporary failure (rate limit, HTTP 5xx, 408 or 425, connection
   error): `fetch_retries` stays as it is. When the task was enqueued with
   `skip_attempt_download=True` (the cron tasks and the Safe contracts sync command), it adds one
   at most once every `INCONCLUSIVE_COUNT_INTERVAL_SECONDS` per contract. Any other
   client error (other HTTP 4xx, rejected key, chain not in the plan) is not a temporary
   failure. A failed download that ran the `should_attempt_download` check starts the skip
   time. It is `RETRY_SOON_SKIP_SECONDS` when the download was inconclusive or a client
   returned metadata that could not be stored, up to `MAX_CONSECUTIVE_RETRY_SOON_SKIPS` times
   in a row. After that it is `INCONCLUSIVE_RETRY_LATER_SKIP_SECONDS` for each inconclusive
   download, until a download from an event gets another skip time (downloads of the cron tasks
   do not change the count), and `NOT_FOUND_SKIP_SECONDS` for metadata
   that could not be stored. It is also `NOT_FOUND_SKIP_SECONDS` when no client has the
   contract. A contract with more `fetch_retries` than `CONTRACT_MAX_DOWNLOAD_RETRIES` is not
   retried by the midnight task, and gets `NO_RETRIES_LEFT_SKIP_SECONDS` whatever the result. A
   successful download invalidates the contract's Redis response cache.
4. When the metadata reports a proxy implementation, a follow-up task downloads that contract too.

Cron tasks: `get_missing_contract_metadata_task` (midnight), `update_proxies_task` (05:00),
`update_safe_contracts_info_task` (hourly).

### Redis

Two uses, both in `app/datasources/cache/redis.py` and `app/workers/tasks.py`:

- Response cache of `GET /contracts/{address}`: one key per address and chain, 60s TTL. Only
  requests filtered by one distinct chain and offset 0 are cached, so the key never depends
  on the URL, headers or `limit`, and the number of entries per address is bounded by its contract
  rows. Empty results and responses above `CONTRACT_CACHE_MAX_ENTRY_BYTES` are not stored.
  It has its own client with a short timeout and no retries: Redis errors and timeouts are logged
  and the request is served from the database. A successful download invalidates the entry with
  `del_contract_cache`.
- Taskiq broker: `DeleteOnAckRedisStreamBroker` subclasses `RedisStreamBroker` to `XDEL` an entry
  in the same transaction as the `XACK`, so the stream stays proportional to in-flight messages
  instead of growing forever.

## Configuration

Environment variables are listed in `.env.sample` and `app/config.py`. What those files do not say:

- `DATABASE_URL` must use `postgresql+asyncpg://`.
- `BLOCKSCOUT_API_KEY`: Blockscout PRO API key. Gnosis, Gnosis Chiado and Immutable zkEVM
  are only served by the PRO API, so without it Blockscout is skipped for them. The free plan
  allows 5 requests per second, and `BLOCKSCOUT_MAX_REQUESTS` does not enforce it.
- `ETHERSCAN_MAX_REQUESTS` / `BLOCKSCOUT_MAX_REQUESTS` / `SOURCIFY_MAX_REQUESTS` limit concurrent
  connections per chain and per process, not requests per second.
- `CONTRACT_MAX_DOWNLOAD_RETRIES`: the midnight retry task runs daily, so the default 90 means
  about 3 months when no client has the contract. Its inconclusive downloads count at most once
  every `INCONCLUSIVE_COUNT_INTERVAL_SECONDS`. A download from an event counts only when it is
  not inconclusive. Above this limit, its skip time is `NO_RETRIES_LEFT_SKIP_SECONDS`.
- `DECODER_MAX_DATA_BYTES` matches `API_MAX_TRANSACTION_DATA_BYTES` in Safe Queue Service.
- `DECODER_LOAD_RETRY_SECONDS` is also sent as `Retry-After` while the decoder is not ready.
- `/admin` is mounted only when both `ADMIN_PASSWORD` and `SECRET_KEY` are set.
- `BUILD_COMMIT`: CI passes it as a Docker build argument, local builds leave it unset.
- `DD_APM_ENABLED` is read by `docker/web/datadog_tracer.sh`, not by `app/config.py`. See README
  "Datadog APM".

## Testing Strategy

Tests live in `app/tests/`, mirroring the package layout (`routers/`, `services/`, `datasources/`,
`workers/`, `commands/`).

- Tests are `unittest.IsolatedAsyncioTestCase` subclasses run by pytest, **not** pytest-asyncio
  style functions.
- Database tests extend `AsyncDbTestCase` (`app/tests/datasources/db/async_db_test_case.py`), which
  drops and recreates every table in `asyncSetUp`.
- Use `@db_session_context` on test methods needing database access, or
  `transactional_session_context()` when the test asserts on scope boundaries.
- Build test rows with the factories in `app/tests/datasources/db/factory.py`, mocks live in
  `app/tests/mocks/`.
- Migration tests downgrade and upgrade real revisions, so they restore `head` in `asyncTearDown`.
- Tests require PostgreSQL, Redis and RabbitMQ (provided by CI).

## Code Quality Standards

- **Type hints required**: all functions must have complete type annotations, mypy runs in CI
- **Docstrings in reST style**: docstrings are optional. Add one when the name and the type hints
  don't say enough: side effects, raised errors, or a non-obvious return value. Use reST fields
  (`:param x:` / `:return:` / `:raises X:`), matching the rest of the codebase. Ruff checks the
  format with the `D` rules and the `numpy` convention: a one-line summary in imperative mood
  that ends with a period, then a blank line, then the rest. It does not check the reST fields,
  and it does not report missing docstrings (`D1`)
- **Ruff**: ruff runs its default rules plus the `extend-select` list in `pyproject.toml`. The
  default set depends on the ruff version pinned in `.pre-commit-config.yaml`, so a ruff bump can
  enable new rules. Keep intentional code with `# noqa: <rule>` on the line. For a whole file or
  folder use a `per-file-ignores` entry, and for a rule that does not fit the repo an `ignore`
  entry, each with the reason. Do not change behavior (for example a log level) only
  to satisfy a rule
- **Async/await**: all I/O must be async. CPU-bound work goes through `asyncio.to_thread`
- **SPDX header**: every `.py` file starts with `# SPDX-License-Identifier: FSL-1.1-MIT`,
  inserted by pre-commit
- **No raw SQL**: use SQLModel/SQLAlchemy, except in migrations
- **Descriptive variable names in loops and comprehensions**: `for contract in contracts`, not
  `for c in contracts`. Same rule in comprehensions and generator expressions
- After editing `pyproject.toml`, run `uv lock` and commit both files

## Architectural Decisions and Design Rationale

### Readiness Ignores the Database

**Decision**: `/health/ready` only reports whether the selector map is loaded.

**Rationale**: decoding is served from memory. With the database down the service still decodes
everything it knows about, only reporting a lower accuracy, so failing readiness would take a
working service out of rotation.

### ABI Reload Uses an Id Cursor, Not a Timestamp

**Decision**: `last_abi_id` tracks the highest `Abi.id` loaded, and reloads select rows above it.

**Rationale**: several ABIs inserted in the same transaction share a timestamp, so a timestamp
cursor can skip rows. The `BIGSERIAL` id is monotonic and has no such edge case.

### ABI Deduplication via a Generated Column

**Decision**: `Abi.abi_hash` is a Postgres generated column over the ABI JSON, unique indexed.

**Rationale**: the same ABI arrives from several sources and chains. Hashing in the database keeps
the dedupe rule next to the data, and lets `get_or_create_abi` insert with `ON CONFLICT DO NOTHING`
instead of racing a read-then-write. A conflict then costs a read, not a rolled back transaction.

## GitHub Flow (Branching and PRs)

- Branch from `main` for every change.
- Use short-lived topic branches: `feat/<scope>`, `fix/<scope>`, `refactor/<scope>`, `chore/<scope>`.
- Keep commits focused and atomic; avoid mixing unrelated changes.
- Open PRs against `main`. Each `main` build is tagged `main-<sha7>` and CI deploys it to
  devstaging; `develop` publishes the `develop` tag. A release that is not a pre-release runs
  `production.yml`, which builds `vX.Y.Z` and `latest` and deploys it to production.
- Link the PR to the Linear issue (Platform / Decoder Service).
