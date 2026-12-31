# Changelog

## [2.2.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Added

- **`make kafka-schemas-apply` refuses to remove or retype a published field that one of our sinks or consumers uses,** and names the files that use it. `ALLOW=<field>` accepts a change once its destination is ready.
- **Every sink gets its own dead-letter topic,** `dlq.<connector name>`, from `config/kafka-connect/sink-defaults.json`. A sink's own file can override it.

## Changed

- **Dead-letter topics keep messages for 30 days** instead of 7 (`config/kafka/dead-letter-topics.json`). `make kafka-connectors-apply` creates the topic, or corrects an existing one.

## [2.1.0] - 2026-12-31

**Contributors:** Rodgers Nyangweso

## Added

- **Dead-letter topic for the MySQL sink** (`dlq.mysql-test-countries-sink-avro`): a message it can't use is set aside with its error, and the sink carries on instead of stopping.
- **"Which tool when" in `docs/architecture.md`:** Debezium, Kafka Connect, our consumer and Airflow, with the test results behind it.

## Changed

- **The MySQL sink writes rows in groups** (`rewriteBatchedStatements=true`): about 4 times faster in our test.

## [2.0.0] - 2026-12-28

**Contributors:** Rodgers Nyangweso

## Changed

- **Confluent Platform 7.6.1 -> 8.4.1 (Kafka 3.6 -> 4.4):** broker, Schema Registry, Kafka Connect and the Avro/Protobuf converters. Also Debezium 3.6.3 -> 3.7.1 and kafka-ui 1.5.1. The 8.x images have no `curl` or `nc`, so their healthchecks use Confluent's `ub` tool.
- **`docker-compose-kafka.dev.yml` and `docker-compose-kafka.prod.yml` each extend the base file** and are used on their own (`-f docker-compose-kafka.dev.yml`). The base holds only what every environment shares and isn't run by itself. The root `docker-compose.yml` extends dev.
- **Fixed broker settings are in `config/kafka/kafka.env`.** Topic auto-creation is set per environment: on in dev, off in prod.
- **Every service is built from `services/<service>/Dockerfile`,** with this folder as the build context. The broker, Schema Registry and kafka-ui add nothing to their base images yet. Image versions are set there, so run `make kafka-dev-up-build` after changing one.
- **Debezium is built from `services/debezium/Dockerfile`**, which adds Confluent's Avro and Protobuf converters (8.4.1, the Schema Registry release) to `quay.io/debezium/connect:3.7.1.Final`.
- **The Connect services are renamed:** `cp-kafka-connect` is now `kafka-connect` and `debezium-connect` is now `debezium` (service, container, image, hostname and `CLUSTER=`), so in-network URLs are `http://kafka-connect:8083` and `http://debezium:8083`. Their internal topics and group ids keep the old names, because they hold the connectors' state.
- **All configuration is under `config/`.** Connector configs moved from `connectors/<cluster>/configs/` to `config/kafka-connect/` and `config/debezium/`; `connectors/` is gone (image builds are in `services/`). Connector names and `make kafka-connectors-apply` options are unchanged.
- **Prod publishes only the broker port to other machines.** Schema Registry, both Connect REST APIs and kafka-ui are on `127.0.0.1`; the in-network listener (29092) isn't published.
- **The connectors' Postgres login is required.** Dev uses `LOCAL_POSTGRES_DB_USER` / `LOCAL_POSTGRES_DB_PASSWORD`, prod `PG_SOURCE_USER` / `PG_SOURCE_PASSWORD`; compose refuses to start without them.
- **Removed settings that did nothing:** the `CONFLUENT_*` metrics variables, `KAFKA_JMX_HOSTNAME` and Debezium's `PLUGIN_PATH`, plus the commented-out ksqlDB services and old alternatives.

- **Schema contracts in `schemas/`,** registered with `make kafka-schemas-apply`. A contract lists the columns to publish: other columns in the table are ignored, and a contract column that disappears or changes type stops the connector.
- **First contract-based CDC:** `local_postgres.public.countries` (Avro) and `local_postgres.public.quotes` (Protobuf), each with a Debezium connector.

- **`kafka-consumer`, our own Python consumer** (`services/consumer/`): one container that keeps a MySQL table in sync with a topic for each contract in `config/consumer/`. `countries` (Avro) and `quotes` (Protobuf) go to `test.countries_consumer` and `test.quotes_consumer`. Dev only.
- **Removed `clients/`,** the old Java, Node.js and Python experiments. They are in git history.

## Fixed

- **The Debezium Avro connector works** (`customers-avro.json`, K9). The image didn't ship the converter it uses.
- **Connect no longer starts with a blank Postgres login.** It read `LOCAL_USERS_PG_DB_*`, which `.env` doesn't define.
- **Startup order.** `kafka-connect` waits for a healthy broker and Schema Registry, and kafka-ui for a healthy broker. `kafka-connect` has a healthcheck.

## Notes

- **Upgrading existing data:** copy the `kafka-data` volume first, then run `make kafka-schemas-apply` before the Connect services start. The 8.4.1 Protobuf converter no longer writes `[deprecated = false]` on optional fields, so a Protobuf contract written for 7.6.1 stops its connector until it is updated.
- **The cluster's metadata version stays at 3.6** after the image upgrade. Raising it (`kafka-features upgrade`) is a separate step that limits going back.
- **Before the next prod deploy,** set `PG_SOURCE_USER` and `PG_SOURCE_PASSWORD` in the env file. Anything on another machine that calls Schema Registry or Connect directly needs an SSH tunnel.
- **The broker port still has no TLS or login.** Restrict it at the firewall.
- **Topics and offsets are kept:** the `kafka-data` volume and cluster ID are unchanged.
