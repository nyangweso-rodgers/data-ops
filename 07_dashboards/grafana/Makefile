# 07_dashboards/grafana/Makefile
# Grafana stack commands (the root Makefile delegates its grafana-* targets here)
# Stack = grafana (+ grafana-init-db, which runs first and exits), prometheus, loki, alloy, postgres-exporter, mysql-exporter, kafka-exporter

# Docker Compose files - dev.yml and prod.yml each extend docker-compose-grafana.base.yml,
# so each is used on its own (base alone isn't runnable)
COMPOSE_DEV := -f docker-compose-grafana.dev.yml
COMPOSE_PROD := -f docker-compose-grafana.prod.yml

# Docker Compose command with root .env file
# Use relative path to avoid Windows path issues
# -p data-ops: same project as the root docker-compose.yml, so these targets manage the
# containers the rest of the stack already uses (no "container name already in use")
DOCKER_COMPOSE := docker-compose -p data-ops --env-file ../../.env --env-file ../../ports.env

# Host port registry (single source of truth) - make reads it for the URLs below
include ../../ports.env

GRAFANA_URL := http://localhost:$(GRAFANA_HOST_PORT)

.PHONY: help dev-up-build dev-up dev-stop dev-down dev-logs dev-restart \
        prod-up prod-down prod-logs build check check-warehouse

# Default target
help:
	@echo "Grafana Stack Commands:"
	@echo ""
	@echo "Development:"
	@echo "  make dev-up-build   - Build and start the stack"
	@echo "  make dev-up         - Start the stack"
	@echo "  make dev-stop       - Stop the stack"
	@echo "  make dev-down       - Stop and remove the stack"
	@echo "  make dev-logs       - Follow stack logs"
	@echo "  make dev-restart    - Recreate the stack"
	@echo ""
	@echo "Production:"
	@echo "  make prod-up        - Build and start the production stack"
	@echo "  make prod-down      - Stop the production stack"
	@echo "  make prod-logs      - Follow production logs"
	@echo ""
	@echo "Other:"
	@echo "  make build          - Rebuild the images (no cache)"
	@echo "  make check          - Check targets, data sources and every dashboard query"
	@echo "  make check-warehouse - The same, plus the ClickHouse Cloud dashboards (wakes the warehouse)"

# ──────────────────────────────────────────────────────────────
# Development
# ──────────────────────────────────────────────────────────────
dev-up-build:
	@echo "Building and starting Grafana stack (dev)..."
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) up -d --build
	@echo "✓ Grafana: $(GRAFANA_URL)"

dev-up:
	@echo "Starting Grafana stack (dev)..."
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) up -d
	@echo "✓ Grafana: $(GRAFANA_URL)"

dev-stop:
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) stop

dev-down:
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) down

dev-logs:
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) logs -f

dev-restart: dev-down dev-up

# ──────────────────────────────────────────────────────────────
# Production
# ──────────────────────────────────────────────────────────────
prod-up:
	@echo "Starting production Grafana stack..."
	@$(DOCKER_COMPOSE) $(COMPOSE_PROD) up -d --build
	@echo "✓ Grafana stack started"

prod-down:
	@$(DOCKER_COMPOSE) $(COMPOSE_PROD) down

prod-logs:
	@$(DOCKER_COMPOSE) $(COMPOSE_PROD) logs -f

# ──────────────────────────────────────────────────────────────
# Build
# ──────────────────────────────────────────────────────────────
build:
	@echo "Rebuilding Grafana stack images..."
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) build --no-cache
	@echo "✓ Build complete"

# ──────────────────────────────────────────────────────────────
# Extras
# ──────────────────────────────────────────────────────────────
# Read-only. Run it a minute or more after dev-up: rates need a few scrapes.
check:
	@uv run --no-project python scripts/check_stack.py \
		--grafana $(GRAFANA_URL) \
		--prometheus http://localhost:$(PROMETHEUS_HOST_PORT) \
		--loki http://localhost:$(LOKI_HOST_PORT) \
		--env-file ../../.env $(CHECK_ARGS)

check-warehouse:
	@$(MAKE) --no-print-directory check CHECK_ARGS=--warehouse
