# Airflow Architecture

## Table of Contents

- [`airflow 3.4.1`](#airflow-341)
- [How a pipeline flows](#how-a-pipeline-flows)
- [Logging](#logging)

## `airflow 3.4.1`

Image `apache/airflow:3.4.1-python3.12` (since 2.0.0, upgraded from 2.10.5).

### Components

| Container               | Command         | Does                                                                                                |
| ----------------------- | --------------- | --------------------------------------------------------------------------------------------------- |
| `airflow-apiserver`     | `api-server`    | UI, REST API (`/api/v2`), and the execution API that running tasks report to                        |
| `airflow-scheduler`     | `scheduler`     | schedules runs and executes the tasks (LocalExecutor); migrates the DB on start                     |
| `airflow-dag-processor` | `dag-processor` | parses `dags/` and stores the serialized DAGs - now its own process, no longer inside the scheduler |

### What's new, and how this repo uses it

- **New UI (React).** It replaces the Flask UI: Grid and Graph views side by side, task logs inline, light and dark themes. The api-server serves it.
- **Tasks don't touch the metadata database.** A task talks to the api-server's execution API (`AIRFLOW__CORE__EXECUTION_API_SERVER_URL`) with a short-lived JWT signed with `AIRFLOW__API_AUTH__JWT_SECRET`. Our state store (`dataflow_sync_state`) is unaffected: it is our own table, reached through the `airflow_metadata_db` connection.
- **Task SDK (`airflow.sdk`).** It is the authoring interface for DAGs (`dag`, `task`, `BaseHook`, `AirflowFailException`). Only `include/adapters/` and `dags/` import it.
- **DAG versioning.** Each change to a DAG's structure is stored as a new version, and a run keeps the version it started with. The UI shows which version a run used.
- **DAG bundles.** DAG files come from a named bundle. Ours is the local `dags-folder`; bundles can also be Git repositories.
- **Pluggable auth managers.** The built-in default is `SimpleAuthManager`. We use the FAB auth manager from the FAB provider (`AIRFLOW__CORE__AUTH_MANAGER`), configured in `config/webserver_config.py`, so the existing users carried over.
- **REST API v2** at `/api/v2`, authenticated with JWT tokens. API v1 is gone.
- **Assets** (formerly Datasets) schedule a DAG when another updates an asset. We don't use them yet.
- **Backfills are run by the scheduler** and can be started from the UI or the API, not only from a CLI process.

### Behaviour changes that show here

- **Run ids are named after the run time.** A 30-minute DAG's 13:30 run is `scheduled__…T13:30:00`; in Airflow 2 it was named after its interval start. `logical_date` replaces `execution_date`.
- **`catchup` defaults to `False`.** Our DAGs set it explicitly anyway.
- **Task logs are JSON lines.** The UI renders them; `make task-log` prints them as stored.
- **`airflow db migrate` is the only setup command** (there is no `db init`). It also migrates the FAB tables.

## How a pipeline flows

Everything is config: a pipeline is YAML plus a source contract, never code. One config file per source system, one DAG per pipeline and schedule, one task per table.

### From config to DAGs (dag-processor, on every parse)

```mermaid
flowchart LR
    subgraph configs["include/configs/"]
        P["pipeline files<br/>mysql.yml, postgres.yml, apis/*.yml"]
        T["_shared/schedules.yml<br/>frequency tiers"]
        C["_shared/connections.yml<br/>connection registry"]
    end
    S["include/schemas/<br/>source contracts"]

    P --> L["loaders/config.py<br/>load_pipelines()"]
    T --> L
    S --> L
    L -->|"valid"| TS["TableSpec per table<br/>grouped into DagSpec"]
    L -->|"invalid file"| ERR["__config_error DAG<br/>names the problem"]
    TS --> F["dags/etl/etl_factory.py<br/>one DAG per DagSpec,<br/>one sync_table task per table"]
    F --> DB[("metadata DB<br/>serialized DAGs")]
    ERR --> DB
    C -.->|"read at run time"| SB["RegistrySecretsBackend<br/>adapters/airflow_secrets.py"]
```

- A table with `enabled: false` gets no task. A pipeline file that fails validation doesn't break the others: it becomes an `__config_error` DAG that fails with the reason.
- The loader checks each table against its contract before any DAG exists: columns, `primary_key`, sink options.

### One task run (scheduler, LocalExecutor)

```mermaid
flowchart TD
    SCH["scheduler starts sync_table<br/>with the TableSpec as JSON"] --> AD["adapters/airflow.py<br/>sync_table_task()"]
    AD -->|"get_conn(conn_id)"| SB["RegistrySecretsBackend<br/>connections.yml + .env"]
    AD --> R["sync/runner.py run()"]

    R --> M["contract → sink types<br/>mappers/type_mapper.py"]
    M --> D{"drift check<br/>table vs contract"}
    D -->|"type changed, column gone,<br/>key changed"| X["TableDriftError<br/>fail, no retry"]
    D -->|"same or only new columns"| W["read watermark<br/>sync/state.py"]

    W --> SRC["source connector<br/>connectors/&lt;system&gt;/extract.py"]
    SRC -->|"batches, streamed"| PR["parsers + transforms<br/>hash / mask / filter"]
    PR --> RN["rename to target columns<br/>+ _sync_at"]
    RN --> K{"key check<br/>per batch"}
    K -->|"null or repeated key"| XK["DuplicateKeyError<br/>fail, no retry"]
    K -->|"ok"| SNK["sink connector<br/>connectors/&lt;system&gt;/load.py<br/>write batch"]
    SNK -->|"next batch"| SRC
    SNK --> FIN["finalize<br/>upsert / append / replace"]
    FIN --> CNT{"upserts: rows with this _sync_at<br/>= rows written?"}
    CNT -->|"no"| XK
    CNT -->|"yes"| SAVE["source commit,<br/>save new watermark"]
    SAVE --> XC["result → XCom<br/>rows read / written, watermark"]
```

- **Batches stream:** a batch is read, checked, written and dropped before the next one is read, so a table is never held in memory.
- **The watermark moves only after the sink finalizes and the counts match.** A failed run re-reads the same rows next time.
- **Errors split two ways.** Data and config problems (drift, duplicate keys, a missing column, a bad contract) fail at once through `fail_fast`. Connection and server errors are retried.
- **Watermarks** live in `airflow.dataflow_sync_state`, one row per `state_key` (source → destination), reached through the `airflow_metadata_db` connection.

### Where the code sits

| Layer | Folder | Knows about |
|---|---|---|
| Orchestration | `dags/`, `include/adapters/` | Airflow - the only code that imports it |
| Config | `include/loaders/`, `include/configs/`, `include/schemas/` | YAML, contracts, validation |
| Run | `include/sync/` | the steps above, state, key checks |
| Systems | `include/connectors/<system>/` | one source and/or sink per system: client, extract, load, drift |
| Shared | `include/models/`, `include/parsers/`, `include/mappers/`, `include/transforms/` | types, value parsing, type mapping, transforms - nothing else in `include/` |

From the terminal, `make trigger`, `runs`, `task-log` and `reset-table` (`include/adapters/ops.py`) drive and inspect the same flow.

## Logging

### How Airflow logs

- **Metadata DB** holds state only (DAG runs, task instances, XComs) - never log text. Airflow has no handler that writes logs to a database.
- **Task logs** are written as files by the worker (here the scheduler, LocalExecutor) and served to the UI by the api-server, which fetches a running task's log from the worker's log server on port 8793.
- **Remote logging** ships each task's log to S3, GCS, Azure Blob, CloudWatch or Elasticsearch/OpenSearch when the task finishes; the UI then reads it back from there.
- **Scheduler / DAG-processor logs** are always local files.

### In this repo

- **Dev:** local `logs/`, kept bounded by the hourly `airflow_log_cleanup` DAG - files older than 14 days are deleted, then oldest-first down to 80% of a 1 GB cap (`AIRFLOW_LOG_MAX_SIZE_MB`, `AIRFLOW_LOG_RETENTION_DAYS`). See `include/maintenance/logs.py` and `dags/maintenance/cleanup_airflow_logs.py`.
- **Prod:** task logs go to S3 (`AIRFLOW_REMOTE_LOG_FOLDER`, local copies deleted after upload); scheduler logs stay local under the same cleanup DAG (2 GB / 7 days). TODOs in `docker-compose-airflow.prod.yml`.
