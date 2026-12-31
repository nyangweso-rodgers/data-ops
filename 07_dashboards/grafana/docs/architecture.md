# Grafana - Architecture

Monitoring stack: exporters read Postgres, MySQL and Kafka, Prometheus stores their metrics, and Grafana shows them. Alloy collects the logs of every container into Loki, and measures the machine and its containers.

- [Services](#services)
- [Dashboards](#dashboards)
- [Configuration](#configuration)
- [Logs](#logs)
- [Machine and containers](#machine-and-containers)
- [Warehouse](#warehouse)
- [Alerts](#alerts)
- [Monitoring another service](#monitoring-another-service)
- [Grafana's own data](#grafanas-own-data)
- [Exporter logins](#exporter-logins)
- [Dev & Prod](#dev--prod)
- [Open items](#open-items)

# Services

| Service             | Base image                                      | Role                                     | In-network address              |
| ------------------- | ----------------------------------------------- | ---------------------------------------- | ------------------------------- |
| `grafana-init-db`   | `postgres:14.18`                                | Creates Grafana's database and schema, then exits | -                               |
| `grafana`           | `grafana/grafana:13.0`                          | Dashboards                               | `http://grafana:3000`           |
| `prometheus`        | `prom/prometheus:v3.17.0`                       | Scrapes and stores metrics, kept 15 days | `http://prometheus:9090`        |
| `loki`              | `grafana/loki:3.6.24`                           | Stores logs, kept 7 days                 | `http://loki:3100`              |
| `alloy`             | `grafana/alloy:v1.23.0`                         | Sends every container's logs to Loki, measures the machine and containers | `http://alloy:12345`            |
| `postgres-exporter` | `prometheuscommunity/postgres-exporter:v0.21.1` | Postgres metrics                         | `http://postgres-exporter:9187` |
| `mysql-exporter`    | `prom/mysqld-exporter:v0.21.0`                  | MySQL metrics                            | `http://mysql-exporter:9104`    |
| `kafka-exporter`    | `danielqsj/kafka-exporter:v1.12.0`              | Topics, offsets and consumer lag         | `http://kafka-exporter:9308`    |

Each is built from `services/<service>/Dockerfile`. Host ports come from the root [`ports.env`](../../../ports.env).

```mermaid
flowchart LR
    PG[(postgres)] --> PE[postgres-exporter]
    MY[(mysql)] --> ME[mysql-exporter]
    KA[(kafka)] --> KE[kafka-exporter]
    PE & ME & KE -- scraped every 15s --> PR[(prometheus)]
    PR --> G[grafana]
    DK[Docker: all containers] -- logs --> AL[alloy] --> LO[(loki)] --> G
    DK & MA[The machine] -- usage --> AL -- scraped every 15s --> PR
```

An exporter is a small translator: Prometheus can only read metrics over HTTP, so the exporter logs in to the service, reads its statistics and serves them at `/metrics`.

# Dashboards

In the **Data Ops** folder. Overview is Grafana's home page. The company's warehouse has its own folder, **ClickHouse Cloud** (see [Warehouse](#warehouse)).

| Dashboard | Answers                                                                                            |
| --------- | -------------------------------------------------------------------------------------------------- |
| Overview  | Is each service up? Is anything filling up or falling behind?                                      |
| Postgres  | Connections, transactions, long transactions, database sizes, and the WAL each Debezium slot holds |
| MySQL     | Connections, queries, slow queries, InnoDB memory, database and table sizes                        |
| Kafka     | Messages per topic, lag and members per consumer group, dead-letter messages                       |
| Machine   | Is a disk filling up? Which container uses the memory or CPU, restarts or is unhealthy?             |
| Logs      | What is each container writing, and which ones log errors? Filter by container and text            |

Three panels to know:

- **WAL held by slots** (Postgres): while a Debezium connector is stopped, Postgres keeps all the write-ahead log it hasn't read, until the disk is full.
- **Consumer lag** (Kafka): a line that keeps rising is a consumer that is stuck or too slow.
- **Kafka status** counts partitions that answer. It doesn't use `kafka_brokers`, which kept its last value when we stopped a test broker.

# Configuration

| Path                               | What                                     | After a change                    |
| ---------------------------------- | ---------------------------------------- | --------------------------------- |
| `config/grafana/dashboards/`       | One JSON file per dashboard, one folder per Grafana folder | Nothing: re-read every 30 seconds |
| `config/grafana/provisioning/`     | Data sources, alert rules, dashboard path | `docker restart grafana`          |
| `config/prometheus/prometheus.yml` | What to scrape, how often                | `docker restart prometheus`       |
| `config/loki/loki.yml`             | Log storage and retention                | `docker restart loki`             |
| `config/alloy/config.alloy`        | Logs to collect, machine and container metrics | `docker restart alloy`            |
| Compose files                      | Exporter flags, logins, Grafana settings | `make grafana-dev-up`             |
| `services/`                        | Image versions                           | `make grafana-dev-up-build`       |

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

# Machine and containers

Alloy has the usual collectors for this built in (node_exporter for the machine, cAdvisor for containers), so there is no extra container. Prometheus reads them from Alloy as the jobs `alloy-machine` and `alloy-containers`.

- **On Docker Desktop, "the machine" is its Linux VM:** memory and CPU are the VM's, not Windows'. Disks are the exception: `/mnt/host/c` is the real Windows `C:` drive, and the one to watch. `/var/lib` is Docker's own disk; its size (about 1 TB) is a maximum, and it grows on `C:`.
- **A restart** is a container starting again, after a crash or by hand. Recreating one (`up` after a change) doesn't count. One that restarts faster than every 15 seconds is counted too low.
- **Out-of-memory kills are counted for the machine only.** cAdvisor's counter per container stayed at 0 when we caused some.
- **Unhealthy** also includes a container whose healthcheck hasn't passed yet. One without a healthcheck (`loki`, `kafka-ui`) is never unhealthy.
- **Only running containers are listed.** One that stopped just disappears.
- **Alloy can read every file on the machine** (`/` is mounted read-only, to measure the disks), on top of its control of Docker.
- **On a Linux server,** restart Alloy after mounting a new disk; it doesn't see it until then.

# Warehouse

The **Warehouse** dashboard, in the ClickHouse Cloud folder, shows how the company's ClickHouse Cloud is used: who queries it, what fails, the heaviest queries, which tables stopped changing, and what takes up space. It reads ClickHouse's own `system` tables, never business rows.

**It can't change anything.** The data source sends `readonly = 1` with every query. ClickHouse then refuses inserts, updates, deletes, `CREATE`, `ALTER`, `DROP` and `TRUNCATE`, and refuses to switch the setting off, even for an admin login. We tried each of them through Grafana on a throwaway server; without the setting, the same statements did change it. Two rules:

- **Never remove `readonly` from `datasources.yml`,** and don't add a second ClickHouse data source without it.
- **`KILL QUERY` is the exception:** someone who can write their own queries in Grafana could stop a running query, if the login is allowed to.

A login that can only read is the better lock, because it doesn't depend on Grafana. For a ClickHouse admin to create:

```sql
CREATE USER grafana_monitoring IDENTIFIED BY '...' SETTINGS readonly = 1;
GRANT SELECT ON system.* TO grafana_monitoring;
GRANT REMOTE ON *.* TO grafana_monitoring; -- clusterAllReplicas()
```

Not tried yet. ClickHouse only lists tables a login has rights on, so it may also need `GRANT SHOW TABLES ON *.*` for the sizes, and Grafana's own `readonly` setting may have to go when the user already has it.

**It costs money when open.** The warehouse sleeps when nobody uses it, and a query wakes it. So:

- The dashboard loads once, when opened, and doesn't refresh by itself.
- There are no alert rules on it: a check every minute would keep the warehouse awake.
- `make grafana-check` skips it; `make grafana-check-warehouse` includes it.
- A query stops after 60 seconds or 50 GB read. Opening the dashboard reads about 0.5 GB.

**Reading it:**

- **ClickHouse Cloud's own queries are left out** (users ending in `-internal`).
- **"Last change" isn't always "last load":** ClickHouse's own clean-up of a table counts too, so the data can be older than shown.
- **Names and emails of colleagues are shown.** Query text isn't, because it can hold customer details.

# Alerts

Rules are in `config/grafana/provisioning/alerting/rules.yml`, checked every minute. The Overview dashboard lists the ones that are firing or about to.

| Rule         | Fires when                                                                                                         | After      |
| ------------ | ------------------------------------------------------------------------------------------------------------------ | ---------- |
| Service down | Postgres, MySQL or Kafka doesn't answer its exporter, or Prometheus can't reach Grafana, Loki, Alloy or itself     | 2 minutes  |
| Consumer lag | A consumer group has unread messages in a topic and never caught up in that time: it is stopped, stuck or too slow | 10 minutes |
| Disk almost full | A disk has less than 5% free                                                                               | 5 minutes  |
| Container keeps restarting | 3 or more restarts in 15 minutes. Clears within 15 minutes of the last ones                                                                 | at once    |

- **Nothing is sent yet** (G2): alerts only show in Grafana.
- **Consumer lag has no message limit to tune,** which suits topics that are quiet most of the time. A topic with a constant flow always has a few unread messages: give the rule a limit (`gt`, `params`) when you have one.
- **Not covered: Postgres or Grafana being down.** Grafana keeps its own data in the same Postgres, so without it Grafana can't open a dashboard or check a rule (see [Grafana's own data](#grafanas-own-data)).

# Monitoring another service

1. Add `services/<name>-exporter/Dockerfile` with a pinned image.
2. Add the service to the base file, and its login and port to dev and prod. The port goes in `ports.env`. Add it to the root `docker-compose.yml` too.
3. Add a job in `config/prometheus/prometheus.yml`.
4. Add a dashboard in `config/grafana/dashboards/`, and a status tile on Overview.
5. Add it to the Service down rule in `config/grafana/provisioning/alerting/rules.yml`.

# Grafana's own data

Users, dashboards, alert state and settings are in Postgres: schema `grafana` of the `local_postgres` database. Metrics and logs are not; they stay in Prometheus and Loki.

- **Settings:** one block per environment, `x-grafana-dev-db` and `x-grafana-prod-db` in the compose files, with every name spelled out: host, port, database, schema, login. The base file turns them into Grafana's database address, the same way for both.
- **Two logins, two purposes:** `GRAFANA_DB_USER` is how Grafana connects to Postgres (`LOCAL_POSTGRES_DB_*` in dev, `RDS_*` in prod). `GF_SECURITY_ADMIN_USER` is how you sign in to the Grafana page.
- **Set up by `grafana-init-db`,** which runs before Grafana on every start and exits. It creates the database if it is missing, then the schema if it is missing. To use another server, database or schema, change the block.
- **How its tables end up in the schema:** the address ends in `search_path=<schema>`, as in Airflow.
- **The password must be URL-safe,** because it is part of that address: letters, digits and `-._~`.
- **No other schema in the same database may have a table named `migration_log`.** Grafana looks for it by name only, takes it for its own, and doesn't start (`relation "migration_log" does not exist`). Other shared names (`user`, `team`, `session`) are fine.
- **Grafana needs Postgres.** If Postgres stops, Grafana stays up but can't show dashboards or check alerts, so it can't report that Postgres is down. Prometheus keeps collecting meanwhile.
- **Debezium doesn't publish these tables:** its publications list `countries` and `quotes` only.

## Secret key

`GF_SECURITY_SECRET_KEY` encrypts the passwords Grafana stores in its tables, such as a data source login or a Slack webhook. Without it, Grafana uses a default that is published in its source code. The base file gives the same value to both of Grafana's settings for it (`[security]` and `[secrets_manager.encryption.secret_key.v1]`).

- **Make one per environment:** `openssl rand -hex 32`.
- **Keep a copy with your other secrets.** A backup of Grafana's tables can't be fully restored without it.
- **Don't change it once passwords are stored.** Grafana reports no error: in our test it sent a garbled password instead. If you must change it, enter every stored password again afterwards.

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

|                          | Dev                                      | Prod                                        |
| ------------------------ | ---------------------------------------- | ------------------------------------------- |
| Postgres / MySQL watched | the local containers                     | `RDS_*` / `MYSQL_EXPORTER_*`                |
| Kafka watched            | `kafka:29092`                            | `kafka:29092`                               |
| Published ports          | all (Alloy on `127.0.0.1`)               | Grafana; Prometheus and Loki on `127.0.0.1` |
| Restart                  | no (`kafka-exporter`: until Kafka is up) | always, with resource limits and log limits |

Data is in the volumes `grafana-data` (search index), `prometheus-data`, `loki-data` and `alloy-data`. The admin password in `.env` only applies when Grafana's tables are first created.

# Open items

- **G1** Join multi-line messages (Java and Python stack traces) into one log entry. Each line is its own entry now.
- **G2** Send alerts somewhere (Slack, email). More candidates for rules: WAL held by a slot, a new dead-letter message.
- **G3** Slowest queries in Postgres: run `CREATE EXTENSION pg_stat_statements` in the `postgres` database (the library is already loaded), then add `--collector.stat_statements` to `postgres-exporter`.
- **G4** Kafka broker internals (memory, request times) and the state of each connector need a JMX exporter in the Kafka and Connect images.
- **G5** Get told when Postgres is down: a check outside Grafana (Prometheus with Alertmanager), or a separate small Postgres for Grafana.

# Resources and Further Reading

1. [The Ultimate Guide: Set Up Centralized Log Management with Grafana Loki](https://www.skedler.com/blog/the-ultimate-guide-set-up-centralized-log-management-with-grafana-loki/)
2. [Top 10 Grafana Dashboards for Kubernetes Monitoring with Prometheus (2025) + Reporting Tips](https://www.skedler.com/blog/10-must-have-grafana-dashboards-kubernetes-prometheus/)
