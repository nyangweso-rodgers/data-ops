# Apache Airflow - config-driven ELT

Every pipeline in this project is written as YAML, not Python. A pipeline config says where data
comes from and where it goes. A source contract says what the data is. Airflow DAGs are generated
from the configs.

## Table Of Contents

- [Setup](#setup)
- [How it works](#how-it-works)
- [Adding a pipeline](#adding-a-pipeline)
- [Pipeline configs](#pipeline-configs)
- [Source contracts](#source-contracts)
- [Connections](#connections)
- [DAGs](#dags)
- [Pipelines today](#pipelines-today)
- [Integrating dbt with Airflow](#integrating-dbt-with-airflow)
- [Resources and Further Reading](#resources-and-further-reading)

# Setup

Everything runs in Docker from this folder. Variables come from the repo root's `.env` (and
`ports.env`). The containers get only the ones listed under `environment` in the compose files.

```sh
make dev-up-build    # build the image and start Airflow (first start initializes the metadata DB)
make connections     # every connection: who uses it, unset variables, and a live connect check
make dags            # the generated DAGs
make import-errors   # anything that failed to import
```

Then trigger the test pipelines (`etl_quotes_api_to_postgres_local__daily_30mins`,
`etl_quotes_api_to_mysql_local__daily_30mins`) in the UI to check the setup end to end.

| Command | What it does |
|---|---|
| `make test` | unit tests, locally (no Airflow needed) |
| `make test-dags` | all tests, including DAG integrity, inside the running scheduler |
| `make sync` / `make lock` | create the local `.venv` from `uv.lock` / re-resolve it after editing `pyproject.toml` |
| `make build` | rebuild the image without cache |
| `make help` | every target |

Python packages come from the `[airflow]` extra of `pyproject.toml`, which the `Dockerfile`
installs with `uv pip install`. To add one, add it there, run `make lock`, then rebuild.

# How it works

```
include/configs/<source>.yml   pipeline config: source → destination, tables, schedule, write mode
include/schemas/...yml         source contract: columns, types, the source's key
          │
          ▼
include/loaders/               validates both when the configs load → TableSpec per table
dags/etl/etl_factory.py        one DAG per (pipeline × frequency tier), one task per table
          │
          ▼  (each task)
include/sync/runner.py         extract → transforms → load, in batches; saves the watermark
include/connectors/<system>/   client.py (connection), extract.py (source), load.py (sink)
include/mappers/type_mapper.py source type → destination type, from explicit tables
include/models/                the shapes every layer shares: columns, table layout, Row
include/parsers/               contract type name → parsed value, for JSON / text sources
```

Only `include/adapters/` imports Airflow. The rest of `include/` is orchestrator-agnostic. The
layer rules are in `include/__init__.py`.

The rules that hold everywhere:

- **Explicit, never guessed.** Destinations, batch sizes, timeouts and source options are all
  set in config. A missing value fails when the configs load, with a message naming what to
  add. Nothing in code falls back to a default or caps a configured value.
- **A broken config only breaks itself.** A block that fails validation becomes a
  `<block>__config_error` DAG that shows the errors. Every other pipeline still loads.
- **Tables come from the contract, and contracts only grow.** A sink creates a missing table
  from the contract and adds new contract columns. Before each run it checks the existing table
  against the contract (the drift check, below). It never drops or retypes a column. Missing
  Postgres schemas and BigQuery datasets are created. A missing database is created only on a connection with
  `create_database: true` (the local test connections).
- **Every row carries `_sync_at`**, one value per run.
- **One row per key, checked.** Where the table keeps one row per `primary_key` value, a batch that
  repeats a key, or has a null in it, fails before it is written, naming the values. After an
  upsert run, the rows carrying the run's `_sync_at` must be as many as it wrote: fewer means rows
  of the same key collapsed across batches. Nothing is ever de-duplicated by the pipeline.
- **Watermarks** for incremental tables live in the `dataflow_sync_state` table in Airflow's own
  Postgres (`airflow_metadata_db`: the local container in dev, RDS in prod), keyed by each table's
  state key.

# Adding a pipeline

1. **Contract.** Describe the source table or API stream in
   `include/schemas/<system>/.../<table>.yml` (see [Source contracts](#source-contracts)).
2. **Connections.** Add any new connection to `include/configs/_shared/connections.yml`, with
   its variables in `.env` and their names in `docker-compose-airflow.base.yml` (see [Connections](#connections)).
3. **Type table.** If this (source, destination) pair is new, add its type table to
   `include/mappers/type_mapper.py`. Unmapped types fail loudly; they are never guessed.
4. **Config block.** Add a block to the source system's file: `include/configs/<source>.yml`, or
   `include/configs/apis/<api>.yml` for APIs.
5. **Check.** Run `make test`, then `make dags` in the running stack.

The quotes test pipeline is a complete example (`include/configs/apis/quotes.yml`):

```yaml
defaults:
  frequency_tier: daily_30mins
  write_mode: upsert # on each table's primary_key
  batch_size: 50
  source_options:
    count: 10 # quotes per run, 1-50

etl_quotes_api_to_postgres_local:
  description: "Test pipeline: random Quotable quotes into the local Postgres"
  source:
    connector: quotes
    conn_id: quotes_api
  destination:
    connector: postgres
    conn_id: local_postgres
    database: quotes_test
    schema: public
  tables:
    - name: random                          # the API stream
      schema_path: apis/quotes/quotes.yml   # the contract
      destination_table: quotes
      primary_key: [id]                     # the destination table's key
      enabled: true                         # false = no task
      destination_options:
        partition_by: null                  # stated, even when unused
```

# Pipeline configs

- **One file per source system:** `mysql.yml`, `postgres.yml`, `apis/jira.yml`. One block per
  (source database → destination). The block name becomes the DAG id prefix:
  `<block>__<frequency_tier>`.
- **Merge order:** file `defaults` → block `defaults` → table, and the most specific wins.
  `source_options`, `destination_options` and `tags` merge key by key.
- **Every table needs** `name`, `schema_path`, `destination_table`, `frequency_tier`,
  `write_mode`, `batch_size`, `primary_key` and `enabled`.
- **`enabled` is each table's on/off switch**, stated on every table and never in `defaults`:
  `true` gives the table a task, `false` still validates it but gives it no task. When every
  table of a `<block>__<frequency_tier>` is off, that DAG isn't created; its run history stays in
  Airflow and comes back with it. To stop runs for a while without a config change, pause the
  DAG in the UI.
- **`primary_key` is the destination table's key**, stated on each table and never in
  `defaults`: a list of contract column names, or `null` for no key. It is the upsert key and the
  table's `PRIMARY KEY` (Postgres, MySQL), its columns are created `NOT NULL`, and it keys Kafka
  messages. `upsert` needs one. It usually matches the contract's `source.primary_key`; when it
  doesn't, the loader logs a warning, because rows the source keeps apart can collapse into one.
- **Database endpoints** (MySQL, Postgres, ClickHouse) must name their `database`. It is used
  exactly as written, never the connection's.
- **Postgres endpoints** must also name their `schema` (a plain lowercase name). Connections
  have no schema, so one connection serves every schema; the endpoint's schema is also the
  session's `search_path`.
- **Each table states its destination's shape** in `destination_options`, with `null` for a
  feature it doesn't use. These keys are never allowed in `defaults`, so one table's layout
  can't silently apply to another:

  | Destination | Keys every table states |
  |---|---|
  | ClickHouse | `engine`, `order_by`, `partition_by` |
  | BigQuery | `partition_by`, `cluster_by` |
  | Postgres, MySQL | `partition_by` (must be `null` for now: partitioned tables aren't supported yet) |

  ```yaml
      - name: customers
        schema_path: mysql/amt/customers.yml
        destination_table: customers
        primary_key: [id]
        enabled: true
        destination_options:
          engine: ReplacingMergeTree
          order_by: [id]
          partition_by: null
  ```
- **Write modes:**
  - `append` inserts every row.
  - `upsert` overwrites a row on the table's `primary_key`. On Postgres and MySQL it does so
    only when the incoming row isn't older (by `incremental_key`). On ClickHouse it is an insert
    into a `ReplacingMergeTree`, which keeps the latest row per key when it merges.
  - `replace` reloads the table through a staging table, so readers never see it empty.
  - BigQuery is `append`/`replace` only: pick the latest row per key at query time.
- **Optional keys:**
  - `incremental_key` reads only rows past the watermark.
  - `column_naming: snake_case` converts `updatedAt` to `updated_at`.
  - `transforms` lists row transforms (`include/transforms/README.md`).
  - `source_options` / `destination_options` are per connector
    (`include/connectors/README.md`).
- **Schedules:** frequency tiers (`on_demand`, `daily_30mins`, `daily`, ...) are defined once in
  `include/configs/_shared/schedules.yml`, in EAT.

The full format, with every key, is in the docstring of `include/loaders/config.py`.

# Source contracts

A contract describes the source data only. It has no destination types, so one contract feeds
every pipeline that reads that table. Destination types come from the type mapper.

```yaml
source:
  type: quotes_api           # picks the type table in include/mappers/type_mapper.py
  endpoint: "/quotes/random" # APIs only: the path this contract describes
  primary_key: [id]          # the source's key - its columns are NOT NULL (the destination's key is the config's)
  columns:
    id:
      source_path: _id       # where the value sits in the record, if not the column name
      type: string
      nullable: false
    tags:
      type: string_list
      nullable: false
```

The config checks its contract when it loads: `incremental_key` and `primary_key` must be active
columns, transforms must fit the column types, and every type must map to the destination.

**A contract's path is its table's full name in that engine**, one folder per real level:

| Source | Full name | Contract |
|---|---|---|
| Postgres | `database.schema.table` | `include/schemas/postgres/<database>/<schema>/<table>.yml` |
| MySQL | `database.table` (MySQL's schema *is* the database) | `include/schemas/mysql/<database>/<table>.yml` |
| APIs | API and stream | `include/schemas/apis/<api>/<stream>.yml` |

A Postgres contract names all three (`source.database`, `source.schema`, `source.table`), and
the pipeline reading it must name the same three (`source.database`, `source.schema`, the
table's `name`). So `schema1.table1` and `schema2.table1` each get their own contract, and a
pipeline can't read one with the other's. Only Postgres contracts take `schema`.

# Connections

Connections are not created in the Airflow UI. Every connection is defined once, in
`include/configs/_shared/connections.yml`, with `${VAR}` references to the root `.env`. Airflow
reads it through a secrets backend (`include/adapters/airflow_secrets.py`). Pipeline configs
refer to connections by `conn_id`, and the config loader rejects one the registry doesn't hold.

The registry is the only place connection values are set: the clients have no defaults. Each
connection type has required settings: for example, every database needs `connect_timeout`, and
every HTTP API needs `connect_timeout` and `read_timeout`. A password must be a `${VAR}`.

`make connections` lists each connection, the pipelines using it and any unset variables, and
connects to each database. Details: `include/connectors/README.md`.

# DAGs

ETL DAGs are not written by hand. `dags/etl/etl_factory.py` builds one DAG per (pipeline ×
frequency tier) from the configs, with one TaskFlow task per table. Each DAG's Docs tab lists its
tables, the config file and the schedule. Every database session a task opens is labelled
`airflow:<dag_id>.<task_id>` (Postgres `application_name`, ClickHouse `client_name`, Kafka
`client.id`), so a slow query leads straight back to its DAG and table.

**Retries only where they can help.** Every task gets 2 retries, 5 minutes apart and doubling.
A failure that would only repeat skips them and fails at once (red, "Not retried - <reason>" in
the log). Connectors decide for their own errors: a `ConnectorValidationError` (wrong config,
contract or data) fails at once, a `ConnectorConnectionError` (can't reach the system, no answer
in time) retries, and the log says whether the source or the destination failed. For other
errors, failing at once covers:

- config and contract errors, and plain `ValueError`/`TypeError`/`KeyError`;
- database errors about the statement or the data: a duplicate key, a NOT NULL violation, a
  missing table or column, no privilege;
- a database that refuses the login or doesn't exist;
- HTTP 4xx answers other than 408 and 429.

Lost connections, timeouts, deadlocks, HTTP 408/429/5xx and any error not listed keep their
retries. The rules are in `include/sync/errors.py`.

**Watching a run.** Open the DAG's **Grid** view (it refreshes while a run is active), click the
task's square and open **Logs**: the log of a running task updates as it writes.

**From the terminal** (from the repo root; in `workflows/airflow/` drop the `airflow-` prefix):

| command | what it does |
|---|---|
| `make airflow-trigger DAG=<dag_id>` | starts a run and follows it to the end: each task's state, then rows read / written. Exits 1 if it failed. Ctrl-C stops watching; the run carries on |
| `make airflow-runs DAG=<dag_id>` | the last 10 runs: state, type, start, duration |
| `make airflow-task-log DAG=<dag_id> [RUN=<run_id>] [TASK=<task_id>]` | the latest attempt's log of each task - the latest run unless `RUN` |
| `make airflow-reset-table STATE_KEY=<state_key> [CONFIRM=yes]` | the full reload a drift or key error asks for: drops the destination table (and leftover staging tables) and deletes its watermark. Without `CONFIRM=yes` it only shows what it would do; it refuses while the DAG is running |

The one hand-written DAG is `dags/maintenance/cleanup_airflow_logs.py` (`airflow_log_cleanup`),
which keeps local logs bounded. See `docs/architecture.md`.

# Pipelines today

| DAG | Source → destination | Schedule |
|---|---|---|
| `etl_amtdb_to_postgres__on_demand` | AMT MySQL accounts, customers → reporting-service `amt` | manual |
| `etl_amtdb_to_postgres__daily` | AMT MySQL products → reporting-service `amt` | daily |
| `etl_amtdb_to_clickhouse__on_demand` | AMT MySQL customers → ClickHouse Cloud `test` | manual |
| `etl_sunculture_ep_to_postgres__on_demand` | FMA Postgres premises → reporting-service `fma` | manual |
| `etl_jira_to_postgres__weekdays_noon` | Jira issues, sprints → reporting-service `jira` | weekdays 12:00 EAT |
| `etl_ccs_to_clickhouse__daily_hourly` | CCS call records → ClickHouse Cloud `ccs` | hourly, Mon-Sat |
| `etl_quotes_api_to_postgres_local__daily_30mins` | Quotable → local Postgres `quotes_test.quotes` (test) | every 30 min |
| `etl_quotes_api_to_mysql_local__daily_30mins` | Quotable → local MySQL `quotes_test` (test) | every 30 min |
| `etl_restcountries_api_to_postgres_local__daily` | REST Countries → local Postgres `public.countries` (test; needs `RESTCOUNTRIES_API_KEY`) | daily 23:30 EAT |
| `etl_worldbank_api_to_postgres_local__daily` | World Bank catalogue (countries, 29.5k indicator definitions, sources, topics, regions, income levels, lending types) and 9 indicators' values (1960-2025) → local Postgres `world_bank` (test) | daily 23:30 EAT |
| `etl_local_postgres_to_clickhouse_cloud__on_demand` | local Postgres `world_bank.indicator_values` → ClickHouse Cloud `test.test_world_bank_indicator_values` (test) | manual |

# Integrating dbt with Airflow

dbt projects live in `dbt/` (models, configurations and `profiles.yml`). **No DAG runs them
yet.** When one does, the options are `astronomer-cosmos`, which renders a dbt project as Airflow
tasks, or a `BashOperator` running `dbt run`. Either would be a hand-written DAG in its own
folder, `dags/dbt/`, beside `dags/etl/` and `dags/maintenance/`.

# Resources and Further Reading

1. `include/connectors/README.md`: connectors, connection settings, source options, write modes
2. `include/transforms/README.md`: row transforms (hashing, masking, filters)
3. `docs/architecture.md`: logging
4. [StackAbuse - Running Airflow Locally with Docker: A Technical Guide](https://stackabuse.com/running-airflow-locally-with-docker-a-technical-guide/?ref=dailydev)
