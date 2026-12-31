# 03_streaming/kafka/services/kafka/Dockerfile
# Kafka broker image. Use it for things that must be added to the image (e.g. a JMX
# exporter jar); broker settings belong in config/kafka/kafka.env, where a change needs no rebuild.
# Keep the version on the same Confluent Platform release as Schema Registry and
# Kafka Connect in services/ (8.4.1 = Kafka 4.4).
FROM confluentinc/cp-kafka:8.4.1
