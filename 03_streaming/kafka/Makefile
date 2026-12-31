# 03_streaming/kafka/Makefile
# Kafka commands (the root Makefile delegates kafka-* targets here, e.g. make kafka-dev-up)

# Docker Compose files - dev.yml and prod.yml each extend docker-compose-kafka.base.yml,
# so each is used on its own (base alone isn't runnable)
COMPOSE_DEV := -f docker-compose-kafka.dev.yml
COMPOSE_PROD := -f docker-compose-kafka.prod.yml

# Docker Compose command with root .env file
# Use relative path to avoid Windows path issues
# -p data-ops: same project as the root docker-compose.yml, so these targets manage the
# containers the rest of the stack already uses (no "container name already in use")
DOCKER_COMPOSE := docker-compose -p data-ops --env-file ../../.env --env-file ../../ports.env

# Host port registry (single source of truth) - make reads it for the URLs below
include ../../ports.env

URL := localhost:$(KAFKA_HOST_PORT) (UI: http://localhost:$(KAFKA_UI_HOST_PORT))

.PHONY: help dev-up-build dev-up dev-stop dev-down dev-logs dev-restart \
        prod-up prod-down prod-logs build dev-topics schemas-apply connectors-apply

# Default target
help:
	@echo "Kafka Commands:"
	@echo ""
	@echo "Development:"
	@echo "  make dev-up-build   - Build/pull and start"
	@echo "  make dev-up         - Start"
	@echo "  make dev-stop       - Stop"
	@echo "  make dev-down       - Stop and remove containers"
	@echo "  make dev-logs       - Follow logs"
	@echo "  make dev-restart    - Recreate containers"
	@echo ""
	@echo "Production:"
	@echo "  make prod-up        - Start production"
	@echo "  make prod-down      - Stop production"
	@echo "  make prod-logs      - Follow production logs"
	@echo ""
	@echo "Other:"
	@echo "  make build          - Rebuild images (no cache)"
	@echo "  make dev-topics     - List topics"
	@echo "  make schemas-apply [SYSTEM=postgres|...] [DATABASE=...] [ALLOW=field,...] [DRY_RUN=1]"
	@echo "                      - Register the contracts in schemas/ in Schema Registry (before connectors-apply)"
	@echo "                        Refuses to remove or retype a field a sink uses; ALLOW accepts it"
	@echo "  make connectors-apply [CLUSTER=kafka-connect|debezium] [DIRECTION=source|sink|cdc]"
	@echo "                        [SYSTEM=postgres|...] [DATABASE=...] [FORMAT=json|avro|protobuf] [DRY_RUN=1]"
	@echo "                      - Create/update connectors from config/{kafka-connect,debezium}/<direction>/<system>/<database>/"

# ──────────────────────────────────────────────────────────────
# Development
# ──────────────────────────────────────────────────────────────
dev-up-build:
	@echo "Building and starting Kafka (dev)..."
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) up -d --build
	@echo "✓ Kafka: $(URL)"

dev-up:
	@echo "Starting Kafka (dev)..."
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) up -d
	@echo "✓ Kafka: $(URL)"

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
	@echo "Starting production Kafka..."
	@$(DOCKER_COMPOSE) $(COMPOSE_PROD) up -d --build
	@echo "✓ Kafka started"

prod-down:
	@$(DOCKER_COMPOSE) $(COMPOSE_PROD) down

prod-logs:
	@$(DOCKER_COMPOSE) $(COMPOSE_PROD) logs -f

# ──────────────────────────────────────────────────────────────
# Images
# ──────────────────────────────────────────────────────────────
build:
	@echo "Rebuilding Kafka images..."
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) build --no-cache
	@echo "✓ Build complete"

# ──────────────────────────────────────────────────────────────
# Extras
# ──────────────────────────────────────────────────────────────
dev-topics:
	@$(DOCKER_COMPOSE) $(COMPOSE_DEV) exec kafka kafka-topics --bootstrap-server kafka:29092 --list

# Register schemas/<system>/<database>/<schema>/<table>/<format>/ contracts. Connectors with
# auto.register.schemas=false only publish what is registered here, so run this first.
schemas-apply:
	@uv run --no-project --with pyyaml==6.0.5 python scripts/register_schemas.py \
		--registry http://localhost:$(KAFKA_SCHEMA_REGISTRY_HOST_PORT) \
		$(if $(SYSTEM),--system $(SYSTEM)) $(if $(DATABASE),--database $(DATABASE)) $(if $(ALLOW),--allow $(ALLOW)) $(if $(DRY_RUN),--dry-run)

# PUT each config/{kafka-connect,debezium}/<direction>/<system>/<database>/<table>-<format>.json
# to its Connect cluster (creates or updates - safe to re-run).
# Filters: CLUSTER, DIRECTION, SYSTEM, DATABASE, FORMAT; DRY_RUN=1 only validates.
connectors-apply:
	@uv run --no-project --with confluent-kafka==2.16.2 python scripts/apply_connectors.py \
		--bootstrap localhost:$(KAFKA_HOST_PORT) \
		--cluster kafka-connect=http://localhost:$(KAFKA_CONNECT_HOST_PORT) \
		--cluster debezium=http://localhost:$(DEBEZIUM_CONNECT_HOST_PORT) \
		$(if $(CLUSTER),--only $(CLUSTER)) $(if $(DIRECTION),--direction $(DIRECTION)) \
		$(if $(SYSTEM),--system $(SYSTEM)) $(if $(DATABASE),--database $(DATABASE)) \
		$(if $(FORMAT),--format $(FORMAT)) $(if $(DRY_RUN),--dry-run)
