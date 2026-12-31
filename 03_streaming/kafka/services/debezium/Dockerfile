# 03_streaming/kafka/services/debezium/Dockerfile
# Debezium Connect + Confluent's Avro and Protobuf converters, which the Debezium image
# doesn't ship. JSON needs nothing extra.
# Keep the converters (and the image they are installed with) on the same Confluent Platform
# release as Schema Registry (8.4.1).
FROM confluentinc/cp-kafka-connect:8.4.1 AS converters
USER root
RUN mkdir /converters && \
    confluent-hub install --no-prompt --component-dir /converters --worker-configs /dev/null confluentinc/kafka-connect-avro-converter:8.4.1 && \
    confluent-hub install --no-prompt --component-dir /converters --worker-configs /dev/null confluentinc/kafka-connect-protobuf-converter:8.4.1

# Debezium publishes on quay.io (Docker Hub stopped at 3.0.0, Oct 2024).
# Releases: https://debezium.io/releases/
FROM quay.io/debezium/connect:3.7.1.Final
# Converters get their own plugin folder, listed second: with ENABLE_DEBEZIUM_SCRIPTING the
# image links its scripting jar into every plugin of the first one, and the converters fail to
# load it (errors at startup).
COPY --from=converters --chown=kafka:kafka /converters/ /kafka/converters/
ENV CONNECT_PLUGIN_PATH=/kafka/connect,/kafka/converters
