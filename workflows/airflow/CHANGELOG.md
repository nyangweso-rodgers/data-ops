# Changelog

## [2.4.0] - 2027-01-02

**Contributors:** Rodgers Nyangweso

## Added

- **Postgres → ClickHouse test pipeline** `etl_local_postgres_to_clickhouse_cloud` (DAG `…__on_demand`, manual runs only), configured in `configs/postgres.yml`. It reads the World Bank values already in `local_postgres.world_bank.indicator_values` and upserts them into ClickHouse Cloud's shared `test` database, as `test_world_bank_indicator_values` (`ReplacingMergeTree`, ordered by `indicator_id, country_id, date`).
  - The source contract is `schemas/postgres/local_postgres/world_bank/indicator_values.yml`, typed as the Postgres table is (`text`, `float8`, `int4`, `date`, `timestamptz`).
  - Incremental on the source's `_sync_at`. `column_naming: snake_case` lands it as `sync_at`, so it doesn't clash with the `_sync_at` this pipeline adds.
  - Tested twice: 158,004 rows each run, 158,004 after `FINAL`, and Kenya's 2024 population matches Postgres. The watermark saves nothing here: the World Bank pipeline writes every row with one `_sync_at`, so the inclusive `>=` re-reads them all.
- **Postgres contracts name their table in full.** `source.database`, `source.schema` and `source.table` are required. Only Postgres contracts take `schema`: MySQL and the other sources have no schema level, and a `schema:` there fails.

## Changed

- **Postgres contracts live at `include/schemas/postgres/<database>/<schema>/<table>.yml`**, so the same table name in two schemas gets two contracts. `postgres/sunculture_ep/premises.yml` moved to `postgres/sunculture_ep/public/premises.yml` (version 1.2). MySQL stays `<database>/<table>`, APIs `<api>/<stream>`.
- **A pipeline must read the table its Postgres contract names.** The loader compares the contract's `database.schema.table` with the pipeline's `source.database`, `source.schema` and the table's `name`, and fails the config when they differ, naming both.

## [2.3.0] - 2027-01-01

**Contributors:** Rodgers Nyangweso

## Added

- **The World Bank catalogue**: six new streams and tables in `world_bank`, read whole on every run and upserted, with no options. Together with `countries` and `indicator_values`, the pipeline covers every endpoint of the Indicators API.
  - `indicators` (`/v2/indicator`): 29,533 indicator definitions, with name, unit, definition, source, producer and topics. Key `(id, source_id)`: 43 ids sit in two sources. `topics` is a jsonb list of `{id, value}`.
  - `sources` (`/v2/source`): the 71 databases, each with `last_updated`, the date it was last republished.
  - `topics` (`/v2/topic`, 21), `regions` (`/v2/region`, 44, key `code`, since 37 have no `id`), `income_levels` (`/v2/incomelevel`, 7) and `lending_types` (`/v2/lendingtype`, 4).
- **`json` on the World Bank → Postgres type table** (`jsonb`), and contracts for the six streams in `include/schemas/apis/worldbank/`.

## Changed

- **The World Bank DAG runs 8 tasks** and takes about a minute.
- **`indicators` is read in one page** (`batch_size: 30000`). The API's last page repeats records from the page before: its total says 29,544, while 29,533 are unique. The pipeline doesn't de-duplicate, so a paged read would fail the end-of-run key count. If the catalogue outgrows the page size, the count check fails rather than loading copies.

## Fixed

- **The Postgres sink writes `json`/`jsonb` columns.** A list or dict bound for one is sent as psycopg2's `Json`; psycopg2 couldn't adapt a dict. No contract had used `json` with Postgres before.

## [2.2.1] - 2027-01-01

**Contributors:** Rodgers Nyangweso

## Changed

- **World Bank indicators from 1960.** `indicator_values` reads `date: "1960:2025"` (was `"2000:2025"`). It holds 158,004 rows (9 indicators × 266 countries and aggregates × 66 years), 113,199 with a value; the earlier years are often empty. A run takes about 2 minutes (was about 9 s): the API is slower on the older pages, and the whole range is re-read every night.

## [2.2.0] - 2027-01-01

**Contributors:** Rodgers Nyangweso

## Added

- **World Bank pipeline** `etl_worldbank_api_to_postgres_local` (DAG `…__daily`), a test pipeline from the World Bank Indicators API v2 (public, no key) into the local Postgres, schema `world_bank`, which is created on the first run.
  - `world_bank.countries`: every country and aggregate (296), with region, income level, lending type, capital and coordinates. Key `iso2_code`.
  - `world_bank.indicator_values`: one row per indicator, country and year. Key `(indicator_id, country_id, date)`. The first load was 62,244 rows: 9 indicators (population, GDP, GDP per capita, life expectancy, inflation, unemployment, CO₂ per capita, internet use, access to electricity) for 2000-2025.
- **`worldbank` source connector** (`include/connectors/apis/worldbank/`), with streams `countries` (`/v2/country`) and `indicator_values` (`/v2/country/all/indicator/<id>`).
  - `indicator_values` needs `source_options.indicators` (a list of indicator ids) and `source_options.date` (`"2023"` or `"2000:2025"`, as the API takes it). It reads one indicator at a time, in pages of `batch_size`.
  - A refused request (the API answers 200 with a message, e.g. for an unknown indicator) fails at once with `ConnectorValidationError`, naming the API's message.
  - A contract path that no record on the first page carries fails the read, as with REST Countries.
- **`source_last_updated`** on `indicator_values`: the date the World Bank last republished the indicator's source (the page header's `lastupdated`, e.g. 2026-12-16). No record carries an update time of its own. It is recorded for auditing, not used as a watermark.
- The `worldbank_api` connection, the `worldbank_api` → Postgres type table, two contracts in `include/schemas/apis/worldbank/`, and 9 unit tests.

## Changed

- **No watermark for the World Bank.** The API has no "changed since" filter, so each run re-reads the configured `date` range and upserts it, in about 9 s.

## Fixed

- **`make trigger` printed no results on Airflow 3** and crashed after the run finished: `XComModel.get_many` builds a query rather than returning rows. The query now runs on a session.

## Notes

- **Joining with `public.countries`:** `indicator_values.country_iso3_code` matches `countries.alpha_3`, but both sides use `""` for some rows: the World Bank's income groups, and REST Countries' 8 entities without an ISO code. Exclude the aggregates (`world_bank.countries.region_id <> 'NA'`) so `'' = ''` doesn't pair them.

## [2.1.1] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Changed

- **The ClickHouse Cloud variables are now `SC_CH_HOST`, `SC_CH_PORT`, `SC_CH_USER` and `SC_CH_PASSWORD`** (were `SC_CLICKHOUSE_CLOUD_*`), as in the root `.env`. The ECS task definitions expect the same names as keys in the Secrets Manager secret.

## [2.1.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Changed

- **The containers get only the variables Airflow uses,** listed by name in `docker-compose-airflow.base.yml`, instead of the whole root `.env` with every other stack's passwords. The admin user's variables go to the scheduler only, which creates that user.
- **A new connection needs one more step:** list its variables' names in `docker-compose-airflow.base.yml`. The error for a missing variable says so.

## [2.0.0] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Changed

- **Airflow 3.4.1** (from 2.10.5), on `apache/airflow:3.4.1-python3.12`. The plain `3.4.1` tag is Python 3.13; the driver pins and dbt-core 1.7 stay on 3.12, so Python moves as its own step.
- **Three components instead of two.** The webserver is now `airflow-apiserver` (`api-server`: the UI, the REST API at `/api/v2`, and the execution API that running tasks report to), and a separate `airflow-dag-processor` parses the DAG files. The scheduler still runs the tasks (LocalExecutor). This applies to the base, dev, prod and root compose files.
- **Tasks reach the metadata database through the api-server.** `AIRFLOW__CORE__EXECUTION_API_SERVER_URL` is `http://airflow-apiserver:8080/execution/`.
- **Two shared secrets in `.env`, required:** `AIRFLOW__API_AUTH__JWT_SECRET` and `AIRFLOW__API__SECRET_KEY`. Every component gets the same values; compose refuses to start without them.
- **Login through the FAB auth manager** (`AIRFLOW__CORE__AUTH_MANAGER`), still configured by `config/webserver_config.py`, now through `AIRFLOW__FAB__CONFIG_FILE`. Existing users carry over. `AIRFLOW__API__AUTH_BACKENDS` and the `AIRFLOW__WEBSERVER__*` settings are gone.
- **`scripts/init.sh` runs only `airflow db migrate`.** Airflow 3 has no `db init`, and `db migrate` also migrates the FAB tables.
- **Only Airflow 3 imports.** The DAG files and `include/adapters/airflow.py` import `dag`, `task`, `BaseHook` and `AirflowFailException` from `airflow.sdk`; the Airflow 2 fallbacks are removed.
- **`make runs` and `make trigger` use Airflow 3's run model.** Runs are sorted by `logical_date` and `run_after` instead of `execution_date`, and results are read through `XComModel`.
- **`psycopg2-binary` and `mysqlclient` have lower bounds only** (`>=2.9.10`, `>=2.2.7`). The 3.4.1 image ships them through its Postgres and MySQL providers, and an exact pin forced a source build or a downgrade. The `[airflow]` extra (`connexion[swagger-ui]`) and its uv conflicts block are removed.
- **Dev: DAG files are re-scanned every 30 s through `AIRFLOW__DAG_PROCESSOR__REFRESH_INTERVAL`**, the Airflow 3 name for `[scheduler] dag_dir_list_interval`.
- **ECS:** `task-definition.webserver.json` is now `task-definition.apiserver.json` (`api-server`, health check `/api/v2/monitor/health`), and `task-definition.dag-processor.json` is new. All three set the FAB auth manager and `AIRFLOW__CORE__EXECUTION_API_SERVER_URL` (`<API_SERVER_URL>/execution/`), and read the JWT secret and API secret key from Secrets Manager in place of `AIRFLOW__WEBSERVER__SECRET_KEY`. The README covers the third service, the scheduler's route to the api-server on 8080, and live logs from the api-server on 8793.

## Fixed

- **`make test-dags` passes again** (617 tests). The DAG tests use Airflow 3's `DagBag` (no `include_examples`; `op_args` is a tuple). The secrets-backend test's connection had gone stale against the registry rules: it gave a `schema` and lacked the required `connect_timeout` and `sslmode`.

## Notes

- **Run ids are named after the run time.** A 30-minute DAG's 13:30 run is `scheduled__…T13:30:00`; on 2.10.5 it was named after its interval start (`…T13:00:00`).
- **Task logs are JSON lines.** The UI renders them; `make task-log` prints them as stored.
- **Upgrading an existing stack:** stop the 2.10.5 `airflow-webserver` and `airflow-scheduler` containers, build, then start. The scheduler migrates the database on start. Back up the `airflow` schema first; there is no supported downgrade of a migrated database.

## [1.4.1] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Fixed

- **Served-logs fallback in dev.** The scheduler has a stable hostname, `airflow-scheduler`, in `docker-compose-airflow.dev.yml`. Task instances recorded the container id, which changed on every restart and resolved nowhere, so when a log wasn't in the shared `logs/` folder the webserver's fallback to `http://<hostname>:8793` failed. A task that never ran still shows Airflow's "no host" message, since it has no log and no host.

## Changed

- **ECS: the scheduler records its IP on task instances** (`AIRFLOW__CORE__HOSTNAME_CALLABLE=airflow.utils.net.get_host_ip_address`), since a Fargate hostname may not resolve from the webserver.
- **ECS README: live logs need port 8793.** A running task's log reaches S3 only when it finishes; until then the webserver reads it from the scheduler's log server. The scheduler's security group must allow inbound TCP 8793 from the webserver's.

## [1.4.0] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Added

- **`make trigger DAG=<dag_id>`** (root: `make airflow-trigger`). Starts a run and follows it to the end: each task's state as it changes, then every task's result (rows read and written, the new watermark). Exits 1 if the run failed and prints the `task-log` command. Ctrl-C stops watching; the run carries on. A paused DAG is refused.
- **`make runs DAG=<dag_id>`.** The DAG's last 10 runs: state, type, start time and duration.
- **`make task-log DAG=<dag_id> [RUN=<run_id>] [TASK=<task_id>]`.** The latest attempt's log of each task, for the latest run unless `RUN` is given.
- **`make reset-table STATE_KEY=<state_key> [CONFIRM=yes]`.** The full reload that a drift or key error asks for: drops the destination table and its leftover staging tables, and deletes the table's watermark. Without exactly `CONFIRM=yes` it only shows what it would do. It refuses while the table's DAG has a run in progress.
- **`drop_table()` on the SQL sinks** (Postgres, MySQL, ClickHouse, BigQuery), used by `reset-table`. Kafka and S3 refuse: a topic or bucket prefix is cleared by hand.
- The commands live in `include/adapters/ops.py` and run inside the scheduler container.

## Changed

- **Drift errors name the reset command:** `make reset-table STATE_KEY=<key> shows the reset; add CONFIRM=yes to do it.`

## [1.3.0] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Added

- **Duplicate-key check per batch.** Before each write, a batch that repeats a `primary_key` value, or has a null in a key column, fails with `DuplicateKeyError`, naming the values and their counts (e.g. `'' ×2`). Postgres would otherwise refuse the batch without naming the key, and MySQL or ClickHouse would silently keep one row.
- **End-of-run count for upserts.** After an upsert run, the rows carrying the run's `_sync_at` must number as many as the rows written. Fewer means rows with the same key collapsed across batches, which no single batch shows. The count runs after the sink finalizes and before the source commits and the watermark is saved, so the next run re-reads the same rows. No keys are held in memory.
- **Sinks say whether their table keeps one row per key** (`one_row_per_key()`): Postgres and MySQL whenever `primary_key` is set; ClickHouse for upserts only. BigQuery, Kafka and S3 keep every version and are not checked. Postgres, MySQL and ClickHouse count the run's rows with `count_synced()`; ClickHouse counts with `FINAL`.

## Changed

- **Duplicate keys are never retried.** `DuplicateKeyError` is a data or config problem, so the task fails at once. The pipeline never de-duplicates: the fix is a key that is unique in the source.

## [1.2.0] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Added

- **Drift check: contracts only grow.** Before writing anything, every run of a SQL sink (Postgres, MySQL, ClickHouse, BigQuery) compares an existing destination table with its contract. A new contract column is still added. A changed column type, a column the contract no longer has (renamed or removed), or a changed key (`primary_key`; ClickHouse: `order_by`) fails the run with `TableDriftError`, listing every problem. Nothing is altered: the pipeline never retypes, renames or drops a column.
- **The way back from drift is a full reload.** The error says to drop the table, delete its watermark and rerun, and names the watermark row (`state_key` in `dataflow_sync_state`), or says the table has none.
- **Types are compared as each database spells them**, so `varchar(50)` and `character varying(50)`, or BigQuery's `INTEGER` and `INT64`, are the same type. Postgres spells the contract's types itself through a temporary table; ClickHouse through `toTypeName(defaultValueOfTypeName(...))`; MySQL and BigQuery through small normalising functions (`mysql_type()`, `bigquery_type()`).

## Changed

- **Drift is never retried.** `TableDriftError` is a `ConnectorValidationError`, so the task fails at once.
- Nullability is not compared, since columns added to an existing table are always nullable. S3 and Kafka have no table to check.

## [1.1.0] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Added

- **REST Countries pipeline** (`etl_restcountries_api_to_postgres_local__daily`). It reads the REST Countries v5 API with an API key from `RESTCOUNTRIES_API_KEY`, sent as a bearer token, and loads every country into local Postgres `public.countries`, keyed on the API's `uuid`. The contract is `include/schemas/apis/restcountries/countries.yml`; the connection is `restcountries_api`.
- **Incremental REST Countries reads on `last_updated_timestamp`** (from `_meta.lastUpdatedTimestamp`). The API can't filter by update time, so each run fetches the full list and passes on only rows past the saved watermark. Unchanged countries are not rewritten.
- **Missing-field check for REST Countries.** The API ignores field names it doesn't know, so a contract path that no record on the first page has fails the read, naming the path.
- **Fail fast on errors a retry can't fix.** Config, contract, data, permission and HTTP 4xx errors (except 408 and 429) fail the task with `AirflowFailException` instead of using up its retries. Connection problems and everything else are still retried. The rules are in `include/sync/errors.py`.
- **Two connector error kinds.** `ConnectorValidationError` (a config, contract or data problem, never retried) and `ConnectorConnectionError` (the system couldn't be reached, retried). Each error names the side it came from (`source` or `destination`).
- **`include/models/`** holds the shapes every layer shares: `SourceColumn`, `TargetColumn`, `Contract`, `TableSchema`, `Row` and `SchemaError`.
- **`include/parsers/`** turns a raw JSON or text value into its contract type (`integer`, `timestamp`, `epoch_seconds`, `flag` and the rest) for the API, S3 and Kafka sources. The type mapper checks at load time that every type an API table maps has a parser.
- **New contract type `epoch_seconds`** (Unix seconds → UTC timestamp, `timestamptz` in Postgres).

## Changed

- **Removed `include/connectors/records.py`.** Each connector now keeps its own record-to-row and JSON serialization helpers in its `extract.py` or `load.py`. Type parsing moved to `include/parsers/`.
- **S3 and Kafka contracts use the contract type names** (`integer`, `number`, `boolean`), not database type names such as `bigint` or `double`. An unknown type now fails the read.

## [1.0.0] - 2026-12-27

**Contributors:** Rodgers Nyangweso

## Added

- **`enabled` on every table (required).** `true` gives the table a task; `false` still validates it against its contract but gives it no task. When every table of a `<pipeline>__<frequency_tier>` is off, that DAG isn't created. It is set on each table and is not allowed in `defaults`.
- **`primary_key` on every table (required).** A list of contract column names, or `null`. It is the upsert key, the table's `PRIMARY KEY` (Postgres, MySQL), its columns are created `NOT NULL`, and it keys Kafka messages. `write_mode: upsert` needs one. A key that differs from the contract's `source.primary_key` logs a warning.
- **Postgres endpoints name their `schema`** in the pipeline config. The schema is also the session's `search_path`.
- **`airflow_metadata_db` connection** for the Airflow metadata database and the sync-state (watermark) table. Its values come from `AIRFLOW_DB_*`, set by the dev or prod compose file.
- **`airflow` schema for the metadata database**, set by `AIRFLOW_DB_SCHEMA`. `scripts/init.sh` creates it if missing, and the state store creates its own table in it.
- **ECS task definitions** in `deploy/ecs/` (scheduler and webserver) with a README of the prerequisites.

## Fixed

- The Readme's quotes example now matches `include/configs/apis/quotes.yml` (`conn_id: local_postgres`, `schema: public`).

## Changed

- **Removed `active`.** The table key is replaced by `enabled`, with no alias: a leftover `active:` is rejected as an unknown key. Contract columns keep their own `active`.
- **Connections no longer take a `schema`.** One Postgres connection serves every schema; a `schema:` on a connection is rejected.
- **Renamed tier `every_30min` to `daily_30mins`** (same cron: every 30 minutes, 06:00-20:00 EAT). The quotes DAGs are now `etl_quotes_api_to_postgres_local__daily_30mins` and `etl_quotes_api_to_mysql_local__daily_30mins`.
- **Renamed connection `local_postgres_test` to `local_postgres`.** It uses `LOCAL_POSTGRES_DB_*` and creates a pipeline's database if missing.
- **The quotes MySQL table is disabled** (`enabled: false`) until `mysql_user` is granted access to the `quotes_test` database.
- **Moved the DAG factory** from `dags/etl_factory.py` to `dags/etl/etl_factory.py`.
- **Compose files are one per environment.** `docker-compose-airflow.dev.yml` and `docker-compose-airflow.prod.yml` each extend `docker-compose-airflow.base.yml` and choose the metadata database. The Makefile and the root `docker-compose.yml` use a single file per environment.
- **Dev metadata database.** Airflow uses the shared `local_postgres` database (schema `airflow`) in place of the separate `apache_airflow` database, which was dropped.
