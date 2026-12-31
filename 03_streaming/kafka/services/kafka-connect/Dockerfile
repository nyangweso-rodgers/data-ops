# 03_streaming/kafka/services/kafka-connect/Dockerfile
# Confluent Kafka Connect + the connector plugins this repo uses.
# Keep the base and converter versions on the same Confluent Platform release as the
# broker and Schema Registry (confluentinc/cp-*:8.4.1 = Kafka 4.4) to avoid client /
# converter mismatches. Kafka 3.5+ is also what provides EnvVarConfigProvider (${env:...}).
FROM confluentinc/cp-kafka-connect:8.4.1

ENV CONNECT_PLUGIN_PATH="/usr/share/java,/usr/share/confluent-hub-components"

############## Converters (Schema Registry formats) ##############
RUN confluent-hub install --no-prompt confluentinc/kafka-connect-avro-converter:8.4.1
RUN confluent-hub install --no-prompt confluentinc/kafka-connect-protobuf-converter:8.4.1

############## JDBC source / sink ##############
RUN confluent-hub install --no-prompt confluentinc/kafka-connect-jdbc:10.7.6

############## BigQuery sink (to be replaced by a ClickHouse sink - see K10) ##############
RUN confluent-hub install --no-prompt wepay/kafka-connect-bigquery:2.5.6

############## MySQL driver for the JDBC connector (it ships Postgres, SQL Server, Oracle and SQLite) ##############
ADD --chown=appuser:appuser --chmod=644 https://repo1.maven.org/maven2/com/mysql/mysql-connector-j/9.1.0/mysql-connector-j-9.1.0.jar \
    /usr/share/confluent-hub-components/confluentinc-kafka-connect-jdbc/lib/mysql-connector-j-9.1.0.jar

############## Not installed (uncomment to try) ##############
#RUN confluent-hub install --no-prompt neo4j/kafka-connect-neo4j:2.0.2
#RUN confluent-hub install --no-prompt mongodb/kafka-connect-mongodb:1.13.0
