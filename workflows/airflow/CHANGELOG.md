# Changelog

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
