# Changelog

## [1.3.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Added

- **Warehouse dashboard for the company's ClickHouse Cloud,** in its own folder: usage, failures, heaviest queries, tables that stopped changing, and storage. It needs `SC_CH_HOST`, `SC_CH_PORT`, `SC_CH_USER` and `SC_CH_PASSWORD` in the env file.
- **The data source is read-only:** ClickHouse refuses every change sent through it, whatever the login may do.
- **`make grafana-check-warehouse`** also checks the warehouse queries. `make grafana-check` skips them, because they wake the warehouse.

## Changed

- **The Grafana image includes the ClickHouse plugin** (4.26.0), so run `make grafana-dev-up-build` once.
- **Dashboards are in one folder per Grafana folder:** `config/grafana/dashboards/data-ops/` and `clickhouse-cloud/`.

## [1.2.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Added

- **Alert rules for a service that is down and a consumer that has fallen behind,** in `config/grafana/provisioning/alerting/rules.yml`. They show in Grafana and on the Overview dashboard; nothing is sent yet.
- **`make grafana-check` checks the alert rules** load and can be evaluated.
- **`grafana-init-db`** runs before Grafana in dev and prod (`scripts/init_db.sh`). It takes the database and schema names from the compose file and creates what is missing.
- **`GF_SECURITY_SECRET_KEY`, required in the env file.** It encrypts the passwords Grafana stores, which used a publicly known default until now.

- **Machine and container metrics,** measured by Alloy: disk, memory, CPU, restarts, health and out-of-memory kills. New Machine dashboard, and four tiles on Overview.
- **Alert rules for a disk with less than 5% free and a container that keeps restarting.**

## Changed

- **Alloy can read every file on the machine** (read-only), to measure the disks. It already had full control of Docker.
- **Grafana's own data is in Postgres** (schema `grafana` in `local_postgres`) instead of SQLite. Nothing was copied: the old file only held the admin user. It uses the existing Postgres login; prod also needs `GRAFANA_RDS_DB_NAME`.

## [1.1.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Added

- **Container logs in Loki,** collected by Grafana Alloy (`alloy`, 1.23.0) from every container on the machine. Alloy mounts the Docker socket, which gives it full control of Docker.
- **Logs dashboard:** search by container and text, log lines by level, and which containers log the most errors.

## Changed

- **Loki accepts up to 32 MB of logs per second** instead of 4, so Alloy can catch up on every container at once.
- **`make grafana-check` handles dashboards with filters,** and panels where no result is a normal answer.

## [1.0.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

A fresh setup, laid out like the Kafka stack. Nothing was carried over from the old one: it had no dashboards.

## Added

- **Monitoring of Postgres, MySQL and Kafka,** each through its own exporter: `postgres-exporter`, `mysql-exporter`, `kafka-exporter`.
- **Four dashboards** in `config/grafana/dashboards/`: Overview (the home page), Postgres, MySQL and Kafka.
- **`make grafana-check`** (`scripts/check_stack.py`): checks the scrape targets, Loki, and that every dashboard query returns data.

## Changed

- **Grafana 12.0.2 -> 13.0, Loki 2.9.14 -> 3.6.24.** Prometheus (3.17.0) and the exporters are pinned instead of `latest`.
- **Every service is built from `services/<service>/Dockerfile`,** with this folder as the build context.
- **All configuration is under `config/`,** including the Prometheus and Loki files that were in `monitoring-and-observability/` (removed). The stack no longer depends on files outside its folder.
- **`docker-compose-grafana.dev.yml` and `docker-compose-grafana.prod.yml` each extend the base file** and are used on their own. The root `docker-compose.yml` extends dev.
- **`postgres-db-exporter` is renamed `postgres-exporter`,** also in the root `make` targets.
- **Metrics are scraped every 15 seconds** instead of once an hour.
- **New volumes:** `grafana-data`, `prometheus-data` and `loki-data` replace `grafana-vol`, `prometheus-vol` and `loki-vol`.
- **Prod publishes only Grafana to other machines.** Prometheus and Loki are on `127.0.0.1`; the exporters aren't published.

## Removed

- **The Infinity and ClickHouse plugins.** No data source used them.
- **The empty ClickHouse, GitHub, Jira and Postgres data source files.**
