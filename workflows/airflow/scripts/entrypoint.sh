#!/bin/bash
set -euo pipefail

# Metadata DB connection comes from AIRFLOW__DATABASE__SQL_ALCHEMY_CONN (set per
# environment in docker-compose-airflow.*.yml) - never echo it or the Fernet key.
echo "Metadata DB: ${AIRFLOW_DB_HOST}:${AIRFLOW_DB_PORT}/${AIRFLOW_DB_NAME}, schema ${AIRFLOW_DB_SCHEMA} (ENVIRONMENT=${ENVIRONMENT:-unset})"

# Only one service initializes the metadata DB (AIRFLOW_INIT_DB=true, the scheduler);
# the others wait for it - running init.sh in parallel races on CREATE DATABASE / migrations.
if [[ "${AIRFLOW_INIT_DB:-false}" == "true" ]]; then
  /opt/airflow/scripts/init.sh
else
  echo "Waiting for the metadata DB to be initialized and migrated..."
  airflow db check-migrations --migration-wait-timeout 600
fi

# Print startup information
echo "Starting Airflow ${1:-} service..."

# Execute the command passed to the entrypoint
exec airflow "$@"