# 07_dashboards/grafana/services/kafka-exporter/Dockerfile
# Kafka metrics for Prometheus: topics, offsets, consumer lag. Nothing added yet.
# It reads them as a Kafka client; broker internals (heap, request times) need a JMX exporter.
# Releases: https://github.com/danielqsj/kafka_exporter/releases
FROM danielqsj/kafka-exporter:v1.12.0
