# Kafka - Architecture

Streaming and change-data-capture (CDC) stack: a single Kafka broker running in **KRaft mode** (no ZooKeeper), a Schema Registry, two Kafka Connect clusters (Confluent connectors and Debezium CDC) and a web UI.

- [Services](#services)
  - [1. Kafka](#1-kafka-confluentinccp-kafka841)
  - [2. Kafka UI](#2-kafka-ui-ghcriokafbatkafka-uiv151)
  - [3. Schema Registry](#3-schema-registry-confluentinccp-schema-registry841)
  - [4. Kafka Connect](#4-kafka-connect-confluentinccp-kafka-connect841)
  - [5. Debezium](#5-debezium-quayiodebeziumconnect371final)
  - [6. Consumer](#6-consumer-python312-slim)
- [Which tool when](#which-tool-when)
- [Setup](#setup)
  - [Dev & Prod](#dev--prod)
- [Resources & Further Reading](#resources--further-reading)

# Services

| Service                 | Built from `services/`          | Base image                              | Role                                                                           | In-network address                  |
| ----------------------- | ------------------------------- | --------------------------------------- | ------------------------------------------------------------------------------ | ----------------------------------- |
| `kafka`                 | `kafka/Dockerfile`              | `confluentinc/cp-kafka:8.4.1`           | Broker **and** KRaft controller (combined mode)                                | `kafka:29092`                       |
| `kafka-schema-registry` | `cp-schema-registry/Dockerfile` | `confluentinc/cp-schema-registry:8.4.1` | Avro / Protobuf / JSON schemas, stored in Kafka                                | `http://kafka-schema-registry:8081` |
| `kafka-connect`         | `kafka-connect/Dockerfile`      | `confluentinc/cp-kafka-connect:8.4.1`   | Confluent Connect: JDBC source/sink, BigQuery sink, Avro + Protobuf converters | `http://kafka-connect:8083`         |
| `debezium`              | `debezium/Dockerfile`           | `quay.io/debezium/connect:3.7.1.Final`  | Debezium CDC (Postgres via `pgoutput`), Avro + Protobuf converters             | `http://debezium:8083`              |
| `kafka-consumer`        | `consumer/Dockerfile`           | `python:3.12-slim`                      | Our own consumer: topics into MySQL tables, one contract per table             | -                                   |
| `kafka-ui`              | `kafka-ui/Dockerfile`           | `ghcr.io/kafbat/kafka-ui:v1.5.1`        | Topics, consumer groups, schemas **and connectors on both Connect clusters**   | `http://kafka-ui:8080`              |

Host ports come from the root [`ports.env`](../../../ports.env) (`KAFKA_*_HOST_PORT`, `DEBEZIUM_CONNECT_HOST_PORT`); `make ports` lists them.

```mermaid
flowchart LR
    PG[(Postgres<br/>wal_level=logical)] -- CDC --> DBZ[debezium]
    SRC[(Databases / APIs)] -- JDBC source --> CPC[kafka-connect]
    DBZ --> K[(kafka<br/>broker + KRaft controller)]
    CPC <--> K
    CPC -- BigQuery / JDBC sink --> DST[(Warehouses)]
    SR[schema-registry] <--> K
    CPC -. schemas .-> SR
    UI[kafka-ui] -. manages .-> K & SR & CPC & DBZ
```

## 1. Kafka: `confluentinc/cp-kafka:8.4.1`

The broker image (since 2.0.0, upgraded from 7.6.1). It is Confluent's packaging of Apache Kafka: Confluent Platform 8.4 = **Kafka 4.4**. Schema Registry, `kafka-connect` and the Avro / Protobuf converters stay on the same Confluent release.

### How the image works

- **Settings are environment variables.** At start it turns every `KAFKA_X_Y` into `x.y` in the broker's properties file. That is why `config/kafka/kafka.env` is enough, and why the root `.env` must not be loaded into it.
- **It formats the storage itself** on first start, using `CLUSTER_ID`. Data lives in `/var/lib/kafka/data` (the `kafka-data` volume).
- **It runs as `appuser` (uid 1000)**, not root, on Java 25.
- **The Kafka tools are on the `PATH`, without `.sh`:** `docker exec kafka kafka-topics --bootstrap-server kafka:29092 --list`.

### What's new since 7.6.1 (Kafka 3.6), and how this repo uses it

- **KRaft only.** Kafka 4.0 removed ZooKeeper. We already ran KRaft, so nothing had to be migrated.
- **New consumer group protocol.** The broker handles rebalances, so one consumer joining or leaving no longer pauses the whole group. Consumers opt in with `group.protocol=consumer`. Not available here yet (see below).
- **Share groups (queues).** Several consumers can work through the same partition and acknowledge messages one by one, as in a job queue. Production-ready since Kafka 4.2. Not available here yet (see below).

### Behaviour changes that show here

- **New features stay off until the metadata version is raised.** The image runs Kafka 4.4, but the upgraded cluster still stores its metadata as 3.6 (`kafka-features --bootstrap-server kafka:29092 describe`). Raising it is a separate, deliberate step, `kafka-features --bootstrap-server kafka:29092 upgrade --release-version 4.4`, and **it can't be undone**: going back then means restoring a copy of the `kafka-data` volume.
- **No `curl` or `nc` in the image.** Healthchecks use Confluent's `ub` tool (`ub wait`, `ub sr-ready`, `ub connect-ready`).
- **Old clients are refused.** Java clients must be 2.1 or newer.

### Listeners

| Listener         | Bind            | Advertised as                                                     | Used by                              |
| ---------------- | --------------- | ----------------------------------------------------------------- | ------------------------------------ |
| `PLAINTEXT`      | `0.0.0.0:29092` | `kafka:29092`                                                     | everything inside `data-ops-network` |
| `PLAINTEXT_HOST` | `0.0.0.0:9092`  | `localhost:${KAFKA_HOST_PORT}` (prod: `${KAFKA_ADVERTISED_HOST}`) | clients on the host / outside Docker |
| `CONTROLLER`     | `0.0.0.0:29093` | not advertised, not published                                     | KRaft quorum traffic only            |

The advertised host port must equal the published one, which is why both read `KAFKA_HOST_PORT`.

### KRaft

- **Combined mode**: node `1` is both broker and the only controller (`KAFKA_PROCESS_ROLES=broker,controller`, `KAFKA_CONTROLLER_QUORUM_VOTERS=1@kafka:29093`). Kafka 4.0 removed ZooKeeper support, so this is also the upgrade path.
- **Cluster identity**: `CLUSTER_ID` is fixed in the base compose file and formats the `kafka-data` volume on first start. Changing it (or moving to a new cluster) needs a fresh `kafka-data` volume.
- **Replication**: every replication factor is `1` (broker, internal topics, Schema Registry, both Connect clusters) to match the single node. Raise them together if brokers are added.
- **Scaling out**: add nodes with their own `KAFKA_NODE_ID`, list them in `KAFKA_CONTROLLER_QUORUM_VOTERS` (3 controllers for a fault-tolerant quorum), then raise the replication factors.

## 2. Kafka UI: `ghcr.io/kafbat/kafka-ui:v1.5.1`

The web UI for topics, consumer groups, schemas and the connectors on both Connect clusters. kafbat is the maintained continuation of `provectuslabs/kafka-ui`.

- **Use it to inspect and pause, not to configure.** Connectors come from the files in `config/` (see [Connector configs as code](#connector-configs-as-code)).
- **Off in prod** unless started with the `tools` profile.

## 3. Schema Registry: `confluentinc/cp-schema-registry:8.4.1`

Stores the Avro, Protobuf and JSON schemas of the messages, in Kafka itself. Producers and consumers look schemas up here, and each message carries only its schema's id.

### Schema contracts

`schemas/` holds the contract for each published table: the columns to publish and their types. Other columns in the table are ignored.

- **Layout:** `schemas/<system>/<database>/<schema>/<table>/<format>/<table>.<avsc|proto>`, one format per topic. It describes the message value of topic `<database>_<format>.<schema>.<table>` (Debezium's `topic.prefix` is `<database>_<format>`), under the subject `<topic>-value`.
- **The contract picks the columns.** `make kafka-connectors-apply` reads them from the contract and sends them as Debezium's `column.include.list`; don't set that in the connector file. Leave a column out and it isn't published; add one to the table and nothing changes. The primary key must be in the contract.
- **What still stops a connector:** a contract column that is dropped, renamed, retyped or changes nullability. Connectors set `auto.register.schemas=false`, so Connect must find exactly the contract's schema.
- **Apply:** `make kafka-schemas-apply [SYSTEM=] [DATABASE=] [DRY_RUN=1]`, then `make kafka-connectors-apply ...`. Run both after every contract change.
- **Order:** list columns in the table's column order. Protobuf numbers fields in that order, so a Protobuf contract can only grow with columns that come after its last one; Avro can take any column, in its place.
- **Publishing another column:** existing rows get it in Kafka only when they next change.
- **Message:** the current row, with the primary key as a plain string key. A delete is a `null` value for that key; topics are compacted, so Kafka keeps the latest message per key.
- **Types:** `timestamptz` is an ISO 8601 string in UTC, `date` a logical date, arrays stay arrays.
- **Heartbeats** have their own contract in `schemas/debezium/heartbeat/` (see [Slots and heartbeats](#slots-and-heartbeats)).

| Table                             | Format   | Topic                                   |
| --------------------------------- | -------- | --------------------------------------- |
| `local_postgres.public.countries` | Avro     | `local_postgres_avro.public.countries`  |
| `local_postgres.public.quotes`    | Protobuf | `local_postgres_protobuf.public.quotes` |

### Changing a published contract

`make kafka-schemas-apply` refuses a change that would break one of our own sinks or consumers. Schema Registry doesn't: it accepts removing a field, or turning a whole number into a decimal. The check reads who uses each field from `config/kafka-connect/sink/` (`fields.whitelist`) and `config/consumer/` (`columns`).

| Change to a field                 | Nobody uses it                            | A sink or consumer uses it                                                                                                     |
| --------------------------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Add                               | registered                                | registered                                                                                                                     |
| Remove                            | registered                                | refused. Take it out of the sink and consumer files, apply those, then register                                                |
| Change its type or nullability    | Schema Registry's own rules decide        | refused. Change the destination column first, then `make kafka-schemas-apply DATABASE=... ALLOW=<field>`                        |

- **A sink without a `fields.whitelist` uses every field,** so removing any field needs `ALLOW` too.
- **It reads the files, not what is running,** and only knows users in this repo.
- **`DRY_RUN=1` finds removed fields only.** Finding a changed type needs the registry.
- **Going back to an old type after an `ALLOW`** needs `ALLOW` on every later run too: the registry reuses the old version, so the other type stays the latest.

## 4. Kafka Connect: `confluentinc/cp-kafka-connect:8.4.1`

- **About**
  - **Kafka Connect** is a component of **Kafka** that handles the integration between **Kafka** and external systems. It is used to pull data from Debezium and push it to the destination systems.
- The cluster for everything that isn't CDC. (Debezium is itself a set of Kafka Connect connectors; it runs in its own cluster here.)

- **When to use Kafka Connect:**
  1. **Sinks: always.** Delivering topics to a warehouse or database is this cluster's job, whichever source filled the topic.
  2. **JDBC source, when Debezium isn't possible or is more than you need:**
     - you can't get logical replication or replication rights (a read replica, a vendor's database)
     - the data is append-only, or a lookup table where only the latest state matters
     - you want to publish the result of a **query** (a join, a view, renamed or cast columns)

The JDBC source runs a query on a timer and publishes the rows whose timestamp or id moved forward. Only use it on a table where every insert and update sets the timestamp column, and where missing deletes is acceptable.

- **Image:** built from `services/kafka-connect`. The plugins are installed at build time from Confluent Hub: JDBC source/sink, BigQuery sink, Avro and Protobuf converters.
- **Connector configs:** `config/kafka-connect/{source,sink}/<system>/<database>/`
- **Internal topics:** `_cp-kafka-connect-*-storage`

### Connector configs as code

Applies to both Connect clusters, `kafka-connect` and `debezium`.

- **Layout:** `config/<cluster>/<direction>/<system>/<database>/<table>-<format>.json`
  - `cluster`: `kafka-connect` / `debezium`, the service's name. `services/` holds only the image builds
  - `direction`: `source` / `sink` (kafka-connect), `cdc` (debezium)
  - `system`: `postgres`, `mysql`, `bigquery`, `clickhouse`, ... (lowercase)
  - `database`: whatever the system calls its schema container - Postgres/MySQL/ClickHouse database, BigQuery dataset
  - `format`: `json` / `avro` / `protobuf`; the extension is always `.json` (the file is a JSON document)
  - Folders only exist once they hold a file.

  ```
  config/kafka-connect/source/postgres/users/customers-json.json
  config/kafka-connect/sink/bigquery/kafka_dataset/customers-avro.json
  config/debezium/cdc/postgres/users/customers-json.json
  ```

- **Naming:** the connector `"name"` is derived from the path - `<system>-<database>-<table>-<direction>-<format>` (e.g. `postgres-users-customers-source-json`) - and the apply script refuses files where it doesn't match. The format suffix keeps names unique when several variants run on the same cluster.
- **Apply:** `make kafka-connectors-apply [CLUSTER=kafka-connect|debezium] [DIRECTION=source|sink|cdc] [SYSTEM=...] [DATABASE=...] [FORMAT=json|avro|protobuf] [DRY_RUN=1]` sends each matching file with `PUT /connectors/<name>/config` (creates or updates, safe to re-run) and prints connector/task state. E.g. `make kafka-connectors-apply SYSTEM=clickhouse DIRECTION=sink`. The folder is the source of truth; kafka-ui is for inspecting and pausing.
- **Secrets:** configs never contain credentials. They use `${env:PG_SOURCE_USER}` / `${env:PG_SOURCE_PASSWORD}`, resolved by each worker's `EnvVarConfigProvider` from its environment (dev: `LOCAL_POSTGRES_DB_USER` / `LOCAL_POSTGRES_DB_PASSWORD` in the root `.env`; prod: `PG_SOURCE_USER` / `PG_SOURCE_PASSWORD`, both required). The REST API and kafka-ui only ever show the placeholder.
- **Avro / Protobuf:** both Connect images ship Confluent's converters. Set `value.converter` to `io.confluent.connect.avro.AvroConverter` or `io.confluent.connect.protobuf.ProtobufConverter`, plus `value.converter.schema.registry.url`. For Protobuf also set `"value.converter.optional.for.nullables": "true"`, or a `NULL` text column arrives as an empty string.

### Dead-letter topic

Every sink sets aside messages it can't use and carries on. They go to its own topic, `dlq.<connector name>` (e.g. `dlq.mysql-test-countries-sink-avro`), each with headers that give the error and the original topic, partition and offset.

- **Set once for all sinks** in `config/kafka-connect/sink-defaults.json`. `make kafka-connectors-apply` adds those settings to each sink; a setting in the sink's own file wins. Sources and Debezium have no dead-letter topic: Kafka Connect only offers it for sinks.
- **What goes there:** messages that can't be decoded, and rows MySQL refuses (e.g. a value too long for its column), the latter after about 30 s of retries.
- **What doesn't:** messages waiting during a MySQL outage. The task stops instead, and needs a restart: `curl -X POST "localhost:8083/connectors/<name>/restart?includeTasks=true&onlyFailed=true"`.
- **Kept for 30 days,** set in `config/kafka/dead-letter-topics.json` and applied by `make kafka-connectors-apply`. On its own, Connect would create the topic with the broker's 7 days.
- **Nothing replays them.** Read the topic in kafka-ui, fix the cause, then change the row in the source so it is published again.
- **`errors.tolerance: all` needs the dead-letter topic with it.** On its own it drops messages without a trace, so the apply script refuses it.
- **Check the task state, not only the connector's.** When a task has failed, the connector still says `RUNNING`.

## 5. Debezium: `quay.io/debezium/connect:3.7.1.Final`

**The default for publishing database tables.** Debezium reads the database's change log, so it sees every committed change as it happens.

- **When to use Debezium:**
  1. consumers need **deletes**, or **every change** to a row rather than its latest state
  2. the table has no reliable "last updated" column
  3. the table has **array columns** (`quotes.tags`, `countries.continents`, ...)
  4. changes should arrive within seconds, without repeatedly querying the table

What it costs:

- Postgres must run with `wal_level=logical`, and the login needs replication rights
- each connector holds a replication slot (`max_replication_slots` is 10 by default), and Postgres keeps WAL while the connector is stopped
- heartbeats are needed on quiet tables (see [Slots and heartbeats](#slots-and-heartbeats))

How it is set up:

- **Image:** built from `services/debezium`. The connectors come with the Debezium image; Confluent's Avro and Protobuf converters are added at build time.
- **Connector configs:** `config/debezium/cdc/<system>/<database>/`
- **Internal topics:** `debezium-connect-*-storage`

### Slots and heartbeats

- **One slot per connector:** each variant needs its own `slot.name` and `topic.prefix` (one replication slot can only feed one connector). Registering a Debezium connector creates a replication slot in Postgres that retains WAL until it's consumed - delete the connector _and_ drop the slot (`SELECT pg_drop_replication_slot('<slot>')`) when you're done. Debezium relies on Postgres running with `wal_level=logical`, which the postgres stack sets.
- **Heartbeats:** every 10 s each connector writes to `__debezium-heartbeat.<prefix>`. Without that, Postgres keeps WAL for as long as the captured tables are quiet, because Airflow writes to the same database. Heartbeats only release WAL when something is written in the captured database: if only other databases on the server are busy, WAL is held until the next write there. Dropping these messages in a transform stops the WAL release too, so they have their own contract in `schemas/debezium/heartbeat/`.
- **A stopped connector holds WAL** in Postgres until it runs again. When retiring one, delete the connector _and_ its slot.

### Debezium vs JDBC source: what we tested

Both tables from `local_postgres` through each connector, on 2026-12-28. JDBC source 10.7.6 ran in `timestamp` mode on `_sync_at`, polling every 5 s; Debezium was 3.6.3.

|                                                   | Debezium                                                | JDBC source                                                                        |
| ------------------------------------------------- | ------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| First load (258 countries, 272 quotes)            | all rows                                                | all rows                                                                           |
| Array columns                                     | published as arrays                                     | **dropped, with only a log warning**. A query can cast them: `to_json(tags)::text` |
| Update that doesn't touch `_sync_at`              | published                                               | **missed**                                                                         |
| Two updates between polls                         | both, by design (not tested separately)                 | only the last one                                                                  |
| Delete                                            | published as a `null` value                             | **missed**                                                                         |
| Row with `_sync_at` null                          | published, by design (not tested separately)            | **missed**                                                                         |
| Row inserted with an older `_sync_at`             | published, by design (not tested separately)            | **missed**                                                                         |
| Column added to the table                         | ignored unless it's in the contract                     | table mode publishes it; a query with fixed columns ignores it                     |
| Contract enforced (`auto.register.schemas=false`) | yes, columns read from the contract                     | yes, but the query must list the same columns by hand                              |
| Message key                                       | primary key                                             | none, unless set with transforms (`ValueToKey`, `ExtractField`)                    |
| Load on Postgres                                  | one replication slot per connector, WAL kept until read | no slot; one query per table per poll                                              |

For `countries` and `quotes` we use Debezium: both have array columns, and deletes should reach consumers.

## 6. Consumer: `python:3.12-slim`

Our own Python consumer, in `services/consumer/`. One container runs every contract in `config/consumer/`, with one worker (thread) per contract. A new table is a new contract, not a new container.

| Contract               | Topic                                              | MySQL table               |
| ---------------------- | -------------------------------------------------- | ------------------------- |
| `mysql/test/countries` | `local_postgres_avro.public.countries` (Avro)      | `test.countries_consumer` |
| `mysql/test/quotes`    | `local_postgres_protobuf.public.quotes` (Protobuf) | `test.quotes_consumer`    |

- **When to use the consumer:**
  1. the destination needs **exact types** (`json`, `datetime`, a proper text key), created from a contract
  2. the data needs **transformations or rules** that connector settings can't express
  3. a bad message or a changed table must **stop the sync visibly**
- **When not to:** for a plain copy, a Kafka Connect sink is less work. It brings restarts, scaling and retries that we would have to own here. For loads every few minutes or slower, a scheduled Airflow run fits better.

What each worker does:

1. Collects a batch and decodes it. The schema comes from Schema Registry, so a new Avro or Protobuf topic needs no code (Protobuf contracts can import only `google.type.Date` and `google.protobuf.Timestamp`).
2. Keeps the latest message per key.
3. Converts each value to the type in the consumer contract. A value that doesn't fit is an error, never cut or guessed.
4. Upserts the rows and deletes the deleted keys, in one MySQL transaction.
5. Saves its position in Kafka, only after MySQL commits. After a crash the last batch is read again, and the upserts make that harmless.

### Consumer contracts

`config/consumer/<system>/<database>/<table>.yml` lists the topic and its format, the destination table, its key, and the columns with their MySQL types. Publishing contracts stay in `schemas/`.

- **To add a table:** the topic must already be published (see [Schema contracts](#schema-contracts)). Add the contract, then `docker restart kafka-consumer`. The restart pauses every table for a few seconds.
- **How often it writes:** when `batch_size` messages are waiting, or `batch_wait_seconds` after the first one, whichever comes first. The consumer is always listening; it has no schedule.
- **Each contract has its own `group_id` and table.** Two contracts that share either one are not started.
- **The table is created from the contract.** On an existing table, new nullable columns are added; any other difference stops that table's sync and changes nothing.
- **Filling a new column for existing rows:** give the contract a new `group_id`. It then reads the whole topic again, which is compacted and so still holds every current row.
- **Text keys compare exactly** (`utf8mb4_0900_bin`). MySQL's default ignores case, so the keys `abc` and `ABC` would overwrite each other.
- **`datetime` columns hold UTC**, because MySQL's `datetime` has no time zone.
- **After changing a contract:** `docker restart kafka-consumer`. After changing the code: `make kafka-dev-up-build`.

### When a table stops

A message that can't be read, a value that doesn't fit, or a field removed from the published contract stops **that table only**. The others go on.

- **The container turns `unhealthy`** while any table is stopped, or its contract couldn't start. If every table has stopped, the container exits.
- **Which one and why:** `docker exec kafka-consumer cat /tmp/failed`, or `docker logs kafka-consumer`. A message problem names the topic, partition and offset.
- **Nothing is skipped.** After a fix and a restart, it starts again at the same message.
- **If MySQL is unreachable** it retries first (`write_attempts`), then the table stops. It doesn't start again by itself.
- **After a hard kill** it waits up to 45 s before reading, until Kafka gives up on the old process. A normal stop has no such wait.

Not there yet: a dead-letter topic, alerting on `unhealthy`, and prod (there is no MySQL login for prod).

# Which tool when

| Job                                                       | Tool                                                                      |
| --------------------------------------------------------- | ------------------------------------------------------------------------- |
| Publish a database table's changes to Kafka               | **Debezium**                                                              |
| Copy a topic into a database or warehouse as it is        | **Kafka Connect**, with a dead-letter topic                               |
| Exact types, or rules and transformations on each message | **Our consumer**                                                          |
| Load data every few minutes or slower, or from an API     | **Airflow** ([its docs](../../../workflows/airflow/docs/architecture.md)) |
| Joins and aggregations                                    | SQL in the warehouse, after loading                                       |

**Kafka Connect is the default for sinks.** Use our consumer when there is a reason you can name, because we own its bugs. Debezium vs the JDBC source is covered [above](#debezium-vs-jdbc-source-what-we-tested).

## Kafka Connect vs our consumer: what we tested

On 2026-12-31, from the same topics into MySQL, on a separate test stack. Kafka Connect was the JDBC sink 10.7.6.

| What happened                                               | Kafka Connect                                                         | Our consumer                                  |
| ----------------------------------------------------------- | --------------------------------------------------------------------- | --------------------------------------------- |
| Corrupt message                                             | stops by default; with a dead-letter topic, sets it aside and goes on | stops that table                              |
| Value too long for its column                               | the same, after about 30 s of retries                                 | stops that table                              |
| Field added to the published contract                       | ignored                                                               | ignored                                       |
| Field removed from the published contract                   | **old value kept on existing rows, `NULL` on new ones, no error**     | stops that table                              |
| Whole number changed to a decimal                           | **100.7 saved as 101, no error**                                      | stops that table                              |
| Number changed to text (Schema Registry refuses it; forced) | stops, after the retries                                              | stops that table                              |
| MySQL down for longer than the retries                      | the task stops, no messages lost                                      | the table stops (not tested past the retries) |
| Starting again after a stop                                 | restart the task by hand                                              | restart the container by hand                 |
| Shows that something stopped                                | only in the *task* state; the connector still says `RUNNING`          | container turns `unhealthy`                   |

- **Kafka Connect is good at running a pipeline and doesn't notice that the data's meaning changed.** Our consumer is the opposite.
- **Schema Registry doesn't close that gap.** It accepted both changes in bold: it checks that messages can still be read, not that the destination stays right. `make kafka-schemas-apply` now refuses such changes (see [Changing a published contract](#changing-a-published-contract)).
- **Neither alerts by itself.**

### Speed

One million small rows (3 columns), everything on one laptop. Compare the rows with each other; the absolute numbers won't carry over.

| Setup                                                 | Rows per second |
| ----------------------------------------------------- | --------------- |
| 1 partition, Connect, defaults                        | 3,200           |
| 1 partition, Connect, `rewriteBatchedStatements=true` | 14,200          |
| 1 partition, Connect, that and batches of 3,000       | 27,000          |
| 1 partition, our consumer, batches of 500             | 9,600           |
| 1 partition, our consumer, batches of 3,000           | 17,600          |
| 4 partitions, Connect, 4 tasks, batches of 3,000      | 38,900          |
| 4 partitions, our consumer, 2 containers              | 25,100          |
| 4 partitions, our consumer, 4 containers              | 33,200          |

- **For a MySQL sink, always put `rewriteBatchedStatements=true` in `connection.url`.** Without it the driver sends rows one at a time.
- **Partitions limit how far a sink scales:** each one feeds a single worker in a group. Our topics have one, which is plenty for a few hundred rows.
- **Memory:** Kafka Connect used 1-1.7 GB, our consumer about 95 MB per container.

# Setup

## Dev & Prod

|                               | dev                   | prod                                                                                 |
| ----------------------------- | --------------------- | ------------------------------------------------------------------------------------ |
| Restart                       | `no`                  | `always` (kafka-ui: off)                                                             |
| kafka-ui                      | on                    | disabled (`profiles: ["tools"]`)                                                     |
| Advertised host               | `localhost`           | `KAFKA_ADVERTISED_HOST` (required)                                                   |
| Published ports               | all                   | broker on every interface; Schema Registry, Connect and kafka-ui on `127.0.0.1` only |
| Postgres login for connectors | `LOCAL_POSTGRES_DB_*` | `PG_SOURCE_*` (required)                                                             |
| Topic auto-creation           | on                    | off - create topics explicitly                                                       |
| Retention                     | broker default        | `KAFKA_LOG_RETENTION_HOURS` (default 168h)                                           |
| Limits / log rotation         | -                     | CPU/memory limits, 100 MB x 10 logs                                                  |

### Where settings go

| Where                                        | What goes there                                                                                                         |
| -------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `config/kafka/kafka.env`                     | Fixed settings shared by dev and prod (listeners, replication factors, ...)                                             |
| `docker-compose-kafka.base.yml`              | Services as every environment runs them, broker identity. Not run on its own                                            |
| `docker-compose-kafka.dev.yml` / `.prod.yml` | Extend base; advertised address, published ports, Postgres login, restart, limits. `environment:` overrides `kafka.env` |
| `services/<service>/Dockerfile`              | Image version, and things that must be added to the image (jars, certificates) - needs `make kafka-dev-up-build`        |

### Commands

```sh
make kafka-dev-up        # broker, registry, Connect clusters, UI
make kafka-dev-topics    # list topics
make kafka-dev-logs
make kafka-help          # every target
```

Start Postgres first if you use either Connect cluster (the root compose declares that dependency; standalone, start it yourself). Open TODOs for this stack (K10 ClickHouse sink instead of BigQuery) are tracked in the repo's [`docs/architecture.md`](../../../docs/architecture.md).

# Resources & Further Reading

- [Confluent Platform release notes](https://docs.confluent.io/platform/current/release-notes/index.html) and [version compatibility](https://docs.confluent.io/platform/current/installation/versions-interoperability.html)
- [Apache Kafka 4.4 upgrade notes](https://kafka.apache.org/44/getting-started/upgrade/)
- [Kafka listeners explained](https://rmoff.net/2018/08/02/kafka-listeners-explained/)
- [Debezium releases](https://debezium.io/releases/)
- [kafbat kafka-ui releases](https://github.com/kafbat/kafka-ui/releases)
- [last9.io - A Guide to Fixing Kafka Consumer Lag [Without Jargon]](https://last9.io/blog/fixing-kafka-consumer-lag/?via=dailydev)
- [Medium - Change Data Capture Tools](https://blog.devgenius.io/change-data-capture-tools-c0e4ee4434ac)
- [softwaremill.com - Apache Kafka 4.0.0 Released: KRaft, Queues, Better Rebalance Performance](https://softwaremill.com/apache-kafka-4-0-0-released-kraft-queues-better-rebalance-performance/)
- [Medium - How to Build a Real-World Data Pipeline Using RabbitMQ, NiFi, Prometheus & Grafana](https://itnext.io/how-to-build-a-real-world-data-pipeline-using-rabbitmq-nifi-prometheus-grafana-c4b0c9842f35)
- [Medium - Why We Replaced Kafka with gRPC for Service Communication](https://medium.com/@himanshusingour7/why-we-replaced-kafka-with-grpc-for-service-communication-1c946db514d4)
