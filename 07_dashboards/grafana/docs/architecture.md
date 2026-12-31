# Grafana - Architecture

Monitoring stack: exporters read Postgres, MySQL and Kafka, Prometheus stores their metrics, and Grafana shows them. Alloy collects the logs of every container into Loki.

- [Services](#services)
- [Dashboards](#dashboards)
- [Configuration](#configuration)
- [Logs](#logs)
- [Monitoring another service](#monitoring-another-service)
- [Exporter logins](#exporter-logins)
- [Dev & Prod](#dev--prod)
- [Open items](#open-items)

# Services

| Service             | Base image                                      | Role                                      | In-network address              |
| ------------------- | ----------------------------------------------- | ----------------------------------------- | ------------------------------- |
| `grafana`           | `grafana/grafana:13.0`                          | Dashboards                                | `http://grafana:3000`           |
| `prometheus`        | `prom/prometheus:v3.17.0`                       | Scrapes and stores metrics, kept 15 days  | `http://prometheus:9090`        |
| `loki`              | `grafana/loki:3.6.24`                           | Stores logs, kept 7 days                  | `http://loki:3100`              |
| `alloy`             | `grafana/alloy:v1.23.0`                         | Sends every container's logs to Loki      | `http://alloy:12345`            |
| `postgres-exporter` | `prometheuscommunity/postgres-exporter:v0.21.1` | Postgres metrics                          | `http://postgres-exporter:9187` |
| `mysql-exporter`    | `prom/mysqld-exporter:v0.21.0`                  | MySQL metrics                             | `http://mysql-exporter:9104`    |
| `kafka-exporter`    | `danielqsj/kafka-exporter:v1.12.0`              | Topics, offsets and consumer lag          | `http://kafka-exporter:9308`    |

Each is built from `services/<service>/Dockerfile`. Host ports come from the root [`ports.env`](../../../ports.env).

```mermaid
flowchart LR
    PG[(postgres)] --> PE[postgres-exporter]
    MY[(mysql)] --> ME[mysql-exporter]
    KA[(kafka)] --> KE[kafka-exporter]
    PE & ME & KE -- scraped every 15s --> PR[(prometheus)]
    PR --> G[grafana]
    DK[Docker: all containers] -- logs --> AL[alloy] --> LO[(loki)] --> G
```

An exporter is a small translator: Prometheus can only read metrics over HTTP, so the exporter logs in to the service, reads its statistics and serves them at `/metrics`.

# Dashboards

In the **Data Ops** folder. Overview is Grafana's home page.

| Dashboard | Answers                                                                                             |
| --------- | --------------------------------------------------------------------------------------------------- |
| Overview  | Is each service up? Is anything filling up or falling behind?                                       |
| Postgres  | Connections, transactions, long transactions, database sizes, and the WAL each Debezium slot holds  |
| MySQL     | Connections, queries, slow queries, InnoDB memory, database and table sizes                         |
| Kafka     | Messages per topic, lag and members per consumer group, dead-letter messages                        |
| Logs      | What is each container writing, and which ones log errors? Filter by container and text             |

Three panels to know:

- **WAL held by slots** (Postgres): while a Debezium connector is stopped, Postgres keeps all the write-ahead log it hasn't read, until the disk is full.
- **Consumer lag** (Kafka): a line that keeps rising is a consumer that is stuck or too slow.
- **Kafka status** counts partitions that answer. It doesn't use `kafka_brokers`, which kept its last value when we stopped a test broker.

# Configuration

| Path                             | What                                    | After a change                    |
| -------------------------------- | --------------------------------------- | --------------------------------- |
| `config/grafana/dashboards/`     | One JSON file per dashboard             | Nothing: re-read every 30 seconds |
| `config/grafana/provisioning/`   | Data sources, and where dashboards are  | `docker restart grafana`          |
| `config/prometheus/prometheus.yml` | What to scrape, how often             | `docker restart prometheus`       |
| `config/loki/loki.yml`           | Log storage and retention               | `docker restart loki`             |
| `config/alloy/config.alloy`      | Which logs to collect, and their labels | `docker restart alloy`            |
| Compose files                    | Exporter flags, logins, Grafana settings | `make grafana-dev-up`            |
| `services/`                      | Image versions                          | `make grafana-dev-up-build`       |

**Editing a dashboard:** the files are the source, so Grafana doesn't save changes to these dashboards. Change it in the UI, export its JSON, save that over the file, then run `make grafana-check`.

**`make grafana-check`** asks for every dashboard query through Grafana and fails on one that returns nothing. Run it a minute or more after starting, and after upgrading an exporter: new versions sometimes rename metrics.

# Logs

Alloy finds containers through the Docker socket and reads their output. A new container is picked up within about 10 seconds; there is nothing to configure per container.

- **Search** in the Logs dashboard, or in Explore with the Loki data source: `{container="kafka-connect"} |= "error"`.
- **Labels:** `container`, `project` (Compose project) and `stream` (stdout / stderr). Loki adds `detected_level`, which it works out from the text; a line without a recognisable level, such as a stack trace line, has `unknown`.
- **The Docker socket gives Alloy full control of Docker** on the machine. Mounting it read-only doesn't change that. Don't expose Alloy, and don't add configuration to it that you haven't read.
- **Logs can hold secrets,** and Loki has no login: anything on `data-ops-network` can read them, and in dev anyone who can reach its published port.
- **Kept 7 days.** The first start reads each container's whole log, minus lines older than that, and takes about a minute to catch up.
- **Collected once:** `alloy-data` remembers the position in each log, so a restart neither repeats nor skips lines.
- **Alloy's own page** (`ALLOY_HOST_PORT`, this machine only) shows each step of the pipeline and whether it is healthy.

# Monitoring another service

1. Add `services/<name>-exporter/Dockerfile` with a pinned image.
2. Add the service to the base file, and its login and port to dev and prod. The port goes in `ports.env`. Add it to the root `docker-compose.yml` too.
3. Add a job in `config/prometheus/prometheus.yml`.
4. Add a dashboard in `config/grafana/dashboards/`, and a status tile on Overview.

# Exporter logins

Dev uses the existing `.env` logins (`LOCAL_POSTGRES_DB_*`, `LOCAL_MYSQL_DB_*`). They can do more than read statistics, so use dedicated ones in prod:

```sql
-- Postgres
CREATE USER monitoring WITH PASSWORD '...';
GRANT pg_monitor TO monitoring;

-- MySQL
CREATE USER 'monitoring'@'%' IDENTIFIED BY '...' WITH MAX_USER_CONNECTIONS 3;
GRANT PROCESS, REPLICATION CLIENT, SELECT ON *.* TO 'monitoring'@'%';
```

MySQL only reports table sizes for databases the login can see.

# Dev & Prod

|                          | Dev                                       | Prod                                         |
| ------------------------ | ----------------------------------------- | -------------------------------------------- |
| Postgres / MySQL watched | the local containers                      | `RDS_*` / `MYSQL_EXPORTER_*`                 |
| Kafka watched            | `kafka:29092`                             | `kafka:29092`                                |
| Published ports          | all (Alloy on `127.0.0.1`)                | Grafana; Prometheus and Loki on `127.0.0.1`  |
| Restart                  | no (`kafka-exporter`: until Kafka is up)  | always, with resource limits and log limits  |

Data is in the volumes `grafana-data` (users, settings), `prometheus-data`, `loki-data` and `alloy-data`. The admin password in `.env` only applies when `grafana-data` is first created.

# Open items

- **G1** Join multi-line messages (Java and Python stack traces) into one log entry. Each line is its own entry now.
- **G2** No alerts. Candidates: a service down, WAL held by a slot, consumer lag that keeps rising, a new dead-letter message.
- **G3** Slowest queries in Postgres: run `CREATE EXTENSION pg_stat_statements` in the `postgres` database (the library is already loaded), then add `--collector.stat_statements` to `postgres-exporter`.
- **G4** Kafka broker internals (memory, request times) and the state of each connector need a JMX exporter in the Kafka and Connect images.
- **G5** Optional: move Grafana's own database from SQLite (`grafana-data`) to Postgres.
