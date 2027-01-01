# Connectors

One package per system. The DAG factory never imports these directly; it goes through
`include/sync/runner.py`, which looks connectors up in `registry.py` by the
`connector:` name used in `include/configs/`.

```
include/connectors/
  base.py        SourceConnector / SinkConnector / ConnParams / Endpoint / ReadRequest
  registry.py    config name → class (lazy imports - a task only loads its own drivers)
  <system>/
    client.py    establishes and manages connectivity
    extract.py   SourceConnector - reads from the system
    load.py      SinkConnector - writes into the system
  apis/          shared HTTP client + API source base; one folder per API (apis/jira/)
```

Each connector reads and writes its own way: the record → row step (`source_path`) and the
JSON serialization a sink needs live in that connector's `extract.py` / `load.py`. What a
contract type name means (`integer`, `epoch_seconds`, `flag`...) is shared, in
`include/parsers/`, for the sources that hand over JSON or text (APIs, S3, Kafka).

## What each connector supports

| connector  | source | append | upsert | replace | endpoint `database` / `schema` / `table` |
|------------|:------:|:------:|:------:|:-------:|------------------------------------------|
| postgres   | ✓ | ✓ | ✓ `ON CONFLICT` | ✓ stage + `TRUNCATE`/`INSERT` in one transaction | database / schema / table |
| mysql      | ✓ | ✓ | ✓ `ON DUPLICATE KEY` | ✓ stage + atomic `RENAME TABLE` | database / – / table |
| clickhouse | ✓ | ✓ | ✓ needs `*ReplacingMergeTree` | ✓ stage + atomic `EXCHANGE TABLES` | database / – / table |
| bigquery   | ✓ | ✓ load jobs | – warehouse: append-only (see below) | ✓ stage + `DELETE`/`INSERT` transaction | project / dataset / table |
| s3         | ✓ | ✓ new objects | – | ✓ new objects, then old ones deleted (not atomic) | bucket / key prefix / folder |
| kafka      | ✓ | ✓ | ✓ keyed by `primary_key` (compacted topics) | – | – / – / topic |
| jira       | ✓ | | | | – / – / stream (`issues`, `sprints`) |
| ccs        | ✓ | | | | – / – / stream (`calls`) |
| quotes     | ✓ | | | | – / – / stream (`random`) - Quotable, the test pipeline |
| restcountries | ✓ | | | | – / – / stream (`countries`) - REST Countries v5, limit/offset pages of `batch_size` |
| worldbank  | ✓ | | | | – / – / stream (`countries`, `indicators`, `sources`, `topics`, `regions`, `income_levels`, `lending_types`, `indicator_values`) - World Bank Indicators v2, pages of `batch_size` |

`include/loaders/config.py` rejects unsupported modes and bad `destination_options` when the DAGs
are parsed, so a bad config fails at load time, not mid-run. A table's shape is stated on each
table, never in `defaults`, with `null` for a feature it doesn't use (`SINK_OPTION_RULES`,
`PER_TABLE_DESTINATION_OPTIONS`):
- ClickHouse: `engine`, `order_by`, `partition_by`.
- BigQuery: `partition_by`, `cluster_by`.
- Postgres and MySQL: `partition_by`, which must be `null` until partitioned tables are supported.

## Warehouses don't upsert row by row

Transactional databases (Postgres, MySQL) upsert cheaply - an index lookup per key. Warehouses
are built for inserts, so:

- **clickhouse**: upsert is a plain `INSERT` into a `*ReplacingMergeTree`; duplicates collapse
  in background merges. Exact reads before a merge need `FINAL` or `argMax`.
- **bigquery**: **append-only** (plus `replace` for full reloads) - `upsert` is rejected at parse
  time, because a `MERGE` scans the target on every run. A key synced again is a new row; the
  latest row per key is picked at query time by BI / dbt, not by the ETL:
  `QUALIFY ROW_NUMBER() OVER (PARTITION BY <key> ORDER BY <version> DESC, _sync_at DESC) = 1`.

## Upserts never put an older copy back

When a table has an `incremental_key`, upsert treats it as the row's version: an existing row
is overwritten only when the incoming copy's value is **the same or newer** (NULL on either side
also overwrites). Re-reads (`>=` on the watermark, the Jira/CCS lookbacks) can then never
replace a newer row with an older one. Same-version rows are still written, so a backfill
(e.g. to fill a newly added column) works.

- **postgres**: `ON CONFLICT ... DO UPDATE ... WHERE`
- **mysql**: `ON DUPLICATE KEY UPDATE col = IF(<not older>, new, old)`, version column last
- **clickhouse**: already covered by `ReplacingMergeTree(<version column>)`
- Tables without an `incremental_key` get a plain upsert.

## Progress and failure semantics

- **Watermark sources** (SQL databases, BigQuery, S3, Jira, CCS, REST Countries) read
  `incremental_key > / >=` the saved watermark. REST Countries can't filter on the server, so
  it fetches the full list and drops the rows that aren't past the watermark itself. The runner saves the new watermark only after the sink's `finalize()`
  succeeds.
- **The World Bank has no watermark:** no row carries an update time and the API has no
  "changed since" filter, so each run re-reads the configured `date` range and upserts it.
- **Kafka** tracks progress with consumer-group offsets instead (`incremental_key` is not
  allowed). Each run reads up to the end offsets it saw at start, and the runner calls
  `source.commit()` only after the sink's `finalize()` succeeds. A failed run re-reads
  (at-least-once), so pair it with `upsert` or a sink that tolerates duplicates.
- **Staged modes** (replace everywhere; upsert on BigQuery) publish only in `finalize()`.
  A failed run drops its stage and leaves the target untouched.
- **Direct writes** (append; upsert on Postgres/MySQL/ClickHouse) commit per batch. A failed
  run keeps its batches and the next run re-reads from the old watermark, so upserts
  converge and appends can duplicate. **S3** deletes a failed run's objects.

## Connections (Airflow Connection → `ConnParams`)

Every conn_id is defined once, in `include/configs/_shared/connections.yml`. Each field there is a
`${VAR}` read from `.env`, and a password must be one. `database` is the database to connect to
(Airflow receives it as `schema`). A connection has no Postgres schema: it's a server and a
login, and every Postgres source/destination names its own `schema` in the pipeline config,
which also becomes that session's `search_path`. Settings sit beside host/port as flat
keys; `SETTINGS` in `include/loaders/connections.py` lists which ones each conn_type requires
or allows, and the registry hands them to the connector as Airflow's `extra`. The config loader
rejects a conn_id the registry doesn't hold. `include/adapters/airflow_secrets.py` serves the
registry to Airflow as a secrets backend. To check every connection, see who uses it and list
unset variables, run `make connections`.

**The registry is the only place connection values are set: the clients have no defaults.** They
read each value with `ConnParams.require(...)`, which raises `connection <conn_id> has no <key> -
set it in include/configs/_shared/connections.yml` when it is missing. For a registry
connection, the same gap fails earlier, when the configs load. An optional setting that is left out
is not passed to the driver at all. A missing `create_database` means off. Postgres's `postgres` maintenance database,
which a database is created from, is code, not config.

**Session labels.** Each sync task's database sessions are named after it:
`airflow:<dag_id>.<task_id>`, set by `include/adapters/airflow.py` on `ConnParams.session_label`.
On Postgres this is the `application_name`, so it shows in `pg_stat_activity` and in logs with
`%a`. Postgres keeps 63 bytes, so a longer label is cut from the front and the table name
survives. On ClickHouse it's the `client_name`, which shows in
`system.query_log.http_user_agent`. On Kafka it's the `client.id`, which shows in broker logs, metrics and quotas; a `client.id` in the connection extra wins. Sessions opened outside a task, such as `make connections`,
show as `dataflow`. MySQL's driver has no such setting.

The postgres, mysql and clickhouse rows need host, port, login, password and database as well.

| connector  | Airflow conn type | settings (**required**) |
|------------|-------------------|-------|
| postgres   | postgres | **`connect_timeout`** (s), **`statement_timeout`** (ms), **`sslmode`** (disable / allow / prefer / require / verify-ca / verify-full), `create_database` |
| mysql      | mysql | **`connect_timeout`** (s), **`read_timeout`** (s), **`charset`**, `write_timeout`, `create_database` |
| clickhouse | clickhouse | **`connect_timeout`** (s), **`send_receive_timeout`** (s), **`secure`** (true for TLS, e.g. port 8443), `verify`, `ca_cert`, `client_cert`, `client_key`, `settings`, `create_database`. The connection's `database` is only where `create_database` runs |
| bigquery   | google_cloud_platform | extra: `project`, `keyfile_dict` or `key_path` (else ADC), `location` |
| s3         | aws | login/password = access key/secret (else boto3 chain, e.g. an IAM role); extra: `region_name`, `endpoint_url` (MinIO), `bucket` |
| kafka      | kafka | extra is the librdkafka config (`bootstrap.servers`, `security.protocol`, ...); login/password → SASL PLAIN |
| jira       | http | host = site URL, login = email, password = API token; **`connect_timeout`**, **`read_timeout`** (s); `project_keys` |
| ccs        | http | host = `https://api.callcenterstudio.com`, login = client id, password = client secret; **`connect_timeout`**, **`read_timeout`** (s); `tenant` |
| quotes     | http | host = `http://api.quotable.io`, no auth (plain http - the https certificate has been expired at times); **`connect_timeout`**, **`read_timeout`** (s) |
| restcountries | http | host = `https://api.restcountries.com`, password = API key (`RESTCOUNTRIES_API_KEY`, sent as `Authorization: Bearer`); **`connect_timeout`**, **`read_timeout`** (s) |
| worldbank  | http | host = `https://api.worldbank.org`, no auth; **`connect_timeout`**, **`read_timeout`** (s) |

**Pipelines name their database.** Every mysql, postgres and clickhouse source or destination
must set `database` in the pipeline config. A pipeline never falls back to the connection's
database. `include/loaders/config.py` (`DATABASE_REQUIRED`) rejects a block without one when the
configs load, and `base.require_database()` is the run-time backstop. The connection's
`database` is only used for `make connections` (`validate_conn`) and, on ClickHouse, as the
place `create_database` runs. Postgres creates from its `postgres` maintenance database, and MySQL
connects with no database.

The databases share names, so callers never care which database they talk to:

| level | where | what |
|---|---|---|
| connection | `<db>/client.py`, module functions | `get_conn_config`, `connect`, `connection` (a context manager that always closes), `validate_conn` (used by `make connections`), `create_database` (mysql, postgres, clickhouse), `create_schema` (postgres; bigquery = the dataset) |
| table | `<db>/load.py`, methods of the sink | `table_exists()`, `create_table(...)` (from the contract, if missing), `check_drift(...)` (an existing table still matches its contract), `add_columns(schema)` (new contract columns, add-only) |

The connection functions are module functions because the source, the sink, the watermark store
(`include/sync/state.py`) and `make connections` all use them. The table methods belong to the
sink, the only thing that creates tables. They use the sink's own connection and target,
which `prepare()` sets before calling them. The SQL builders (`build_create_table`,
`build_insert`, ...) stay module functions: they're pure text, with no connection.

A sink's `prepare()` runs them in that order. Every create checks first, then creates with
`IF NOT EXISTS` where the database has it, so two tasks starting together don't fail each
other. An existing table is never dropped or retyped. Missing schemas and BigQuery datasets
are always created. A missing **database** is created only on a connection with
`create_database: true`, which only the local test connections set. Elsewhere it fails the
run, so a typo in `database` can't quietly fill a new database.

## Contracts only grow: the drift check

Every run of a SQL sink (postgres, mysql, clickhouse, bigquery) compares an existing table with
its contract before writing anything. Contracts are forward-compatible only:

| change in the contract | what the run does |
|---|---|
| a new column | adds it (nullable) and carries on |
| a column's type changed | fails: `column 'x' is text in the table, integer in the contract` |
| a column renamed or removed | fails, naming the table's columns the contract no longer has |
| the key changed (`primary_key`; ClickHouse: `order_by`) | fails, showing both keys |

A failure is a `TableDriftError` - a validation error, so the task fails at once without
retries. Nothing is altered: the pipeline never retypes, renames or drops a column. To take
the change, drop the table, delete its watermark (the error names its `state_key` in
`dataflow_sync_state`), and rerun: the table is recreated from the contract and fully
reloaded. `make airflow-reset-table STATE_KEY=<state_key>` shows exactly that, and does it with
`CONFIRM=yes` (each sink's `drop_table()`, then the watermark). Otherwise put the contract back.

Types are compared as each database spells them, so `varchar(50)` and
`character varying(50)` are the same type:

- **postgres** - `format_type()` from `pg_attribute`. The contract's columns are created as a
  temporary table in the same transaction, read back the same way, and dropped.
- **mysql** - `information_schema.COLUMNS.COLUMN_TYPE`, both sides through `mysql_type()` (lower
  case, int display widths dropped, `integer` → `int`, `boolean` → `tinyint(1)`).
- **clickhouse** - `system.columns`, and the server's own spelling of the contract's types
  (`toTypeName(defaultValueOfTypeName(...))`). The key is `system.tables.sorting_key`.
- **bigquery** - the table's schema, both sides through `bigquery_type()` (`INTEGER` → `INT64`,
  `REPEATED` → `ARRAY<>`, precision as `NUMERIC(p,s)`). No key: BigQuery tables here have none.

Nullability isn't compared - added columns are always nullable. S3 and Kafka have no table
to check.

## One row per key

A table keyed by `primary_key` must get one row per key. The runner checks it
(`include/sync/keys.py`) wherever the sink says its table keeps one row per key -
`one_row_per_key(mode, primary_key)`:

| sink | one row per key | why |
|---|---|---|
| postgres, mysql | whenever `primary_key` is set | a `PRIMARY KEY` constraint |
| clickhouse | upsert only | `ReplacingMergeTree` keeps one row per ORDER BY key; append keeps every row |
| bigquery, kafka, s3 | never | append-only tables, compacted topics and files keep every version |

- **Per batch, before the write:** a key value twice in one batch, or a null in a key column,
  fails the batch, naming the values (`'' ×8, 'TZA' ×2`). Postgres would otherwise refuse it
  without naming the key, and MySQL / ClickHouse would silently keep one row.
- **After an upsert run:** `count_synced(sync_at)` counts the rows that carry this run's
  `_sync_at` (ClickHouse: with `FINAL`). Fewer than the run wrote means rows of one key collapsed
  across batches. The check runs after the sink finalized and before the source commits and the
  watermark is saved, so the next run re-reads the same rows. No keys are held in memory.

Both raise `DuplicateKeyError` - a data or config problem, never retried. The fix is a key that
is unique in the source. One known false alarm for the count: a source sending rows older than
the stored ones (the version check keeps the stored row) looks the same.

## Source options

No source option has a default. Every value a source reads is **required** (in bold below).
`SOURCE_OPTION_RULES` in `include/loaders/config.py` rejects a config without it when the configs
load, and `Endpoint.require_option()` fails the run for a connector used outside the loader.
`batch_size` is required on every table too: rows per batch, and for APIs, the page size, sent
as set.

- **s3**: **`format`** (jsonl | json | csv | parquet). **`encoding`** for jsonl, json and csv,
  **`delimiter`** for csv. `source_path` can read object metadata: `_file.key`,
  `_file.last_modified`, `_file.size`. Use `_file.last_modified` as the `incremental_key`
  column to skip already-read objects.
- **kafka**: **`format: json`**, **`start`** (earliest | latest), **`poll_timeout`** (s),
  **`max_idle_polls`**, and `group_id` (or the connection's `group.id`). `source_path` can read
  `_kafka.key`, `_kafka.partition`, `_kafka.offset`, `_kafka.timestamp`, `_kafka.topic`.
- **jira**: **`lookback_minutes`** on the `issues` stream (sprints don't read it), and
  `project_keys` (or the connection's).
- **ccs**: **`lookback_minutes`**, **`window_hours`**, and `start_date` (needed until the first
  watermark, UTC `YYYY-MM-DD HH:MM:SS`).
- **quotes**: **`count`** (quotes per run, 1-50).
- **restcountries**: none - `batch_size` is the page size (1-100 on the free plan).
- **worldbank**: none on the lists (`countries`, `indicators`, `sources`, `topics`, `regions`,
  `income_levels`, `lending_types`); **`indicators`** (a list of indicator ids) and **`date`**
  (`"2023"` or `"2000:2025"`, as the API takes it) on `indicator_values`. `batch_size` is the page size.

## Adding a connector

1. Create `include/connectors/<system>/` with `client.py`, then `extract.py` and/or `load.py`.
2. Register the classes in `registry.py`.
3. If it has `destination_options` or can't do every write mode, add rules to `include/loaders/config.py`
   (`SINK_OPTION_RULES`, `SINK_WRITE_MODES`).
4. Raise one of the two connector errors from `base.py`, never a bare `ConnectorError` (a test
   checks): `ConnectorValidationError` when config, contract or data is wrong (the task fails at
   once), `ConnectorConnectionError` when the system can't be reached or doesn't answer in time
   (the task retries). The runner adds whether it came from the source or the destination.
5. Add the driver to `pyproject.toml` (lower bound only if the Airflow image already ships it).
6. Add unit tests with a fake client: `tests/unit/test_<system>.py`.
