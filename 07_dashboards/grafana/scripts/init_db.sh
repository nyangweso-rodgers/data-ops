#!/bin/bash
# 07_dashboards/grafana/scripts/init_db.sh
# Prepares Postgres for Grafana's own data. Run by the grafana-init-db service before Grafana starts.
# Creates the database GRAFANA_DB_NAME if it is missing, then the schema GRAFANA_DB_SCHEMA in it if
# that is missing. Grafana creates its tables itself.
set -euo pipefail

# Set per environment in docker-compose-grafana.*.yml - all required
: "${GRAFANA_DB_NAME:?not set}" "${GRAFANA_DB_SCHEMA:?not set}"
export PGHOST="${GRAFANA_DB_HOST:?not set}"
export PGPORT="${GRAFANA_DB_PORT:?not set}"
export PGUSER="${GRAFANA_DB_USER:?not set}"
export PGPASSWORD="${GRAFANA_DB_PASSWORD:?not set}"
export PGSSLMODE="${GRAFANA_DB_SSLMODE:?not set}"

retries=30
until error=$(psql -X -d postgres -c '\q' 2>&1); do
  retries=$((retries - 1))
  if [ "$retries" -eq 0 ]; then
    echo "Error: can't connect to $PGHOST:$PGPORT as $PGUSER: $error"
    exit 1
  fi
  echo "Waiting for Postgres at $PGHOST:$PGPORT..."
  sleep 2
done

# :'name' is a quoted value; \gexec runs the statement the SELECT returns, if any
psql -X -q -v ON_ERROR_STOP=1 -v name="$GRAFANA_DB_NAME" -d postgres <<'SQL'
SELECT format('CREATE DATABASE %I', :'name') WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'name')\gexec
SQL
echo "Database $GRAFANA_DB_NAME is ready."

psql -X -q -v ON_ERROR_STOP=1 -v name="$GRAFANA_DB_SCHEMA" -d "$GRAFANA_DB_NAME" <<'SQL'
SELECT format('CREATE SCHEMA %I', :'name') WHERE NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = :'name')\gexec
SQL
echo "Schema $GRAFANA_DB_NAME.$GRAFANA_DB_SCHEMA is ready."
