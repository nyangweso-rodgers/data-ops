-- Destination table of countries-avro.json. Create it before applying the connector
-- (auto.create is off): its columns are the connector's fields.whitelist.
CREATE TABLE countries (
  uuid        VARCHAR(36)  NOT NULL PRIMARY KEY,
  common_name VARCHAR(255) NOT NULL,
  population  BIGINT       NULL
);
