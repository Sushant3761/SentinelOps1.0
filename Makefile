PYTHON ?= python
COMPOSE_PROJECT ?= sentinelops1
COMPOSE_FILE ?= sentinelops/docker-compose.yml
ALEMBIC_INI ?= sentinelops/alembic.ini

.PHONY: help install compile migrate-heads migrate test up down api dispatcher worker

help:
	@echo "SentinelOps targets:"
	@echo "  install        Install pinned dev dependencies and editable package"
	@echo "  compile        Byte-compile sentinelops/"
	@echo "  migrate-heads  Show Alembic migration head(s)"
	@echo "  migrate        Run Alembic upgrade head (requires SENTINELOPS_DB_*)"
	@echo "  test           Run pytest on sentinelops/tests"
	@echo "  up             Start isolated local PostgreSQL container"
	@echo "  down           Stop local PostgreSQL container (preserves volume)"
	@echo "  api            Run FastAPI ingestion & read API"
	@echo "  dispatcher     Run outbox dispatcher CLI"
	@echo "  worker         Run event worker"

install:
	$(PYTHON) -m pip install -r sentinelops/requirements-dev.txt
	$(PYTHON) -m pip install --no-deps -e .

compile:
	$(PYTHON) -m compileall -q sentinelops

migrate-heads:
	$(PYTHON) -m alembic -c $(ALEMBIC_INI) heads

migrate:
	$(PYTHON) -m alembic -c $(ALEMBIC_INI) upgrade head

test:
	$(PYTHON) -m pytest sentinelops/tests

up:
	docker compose -p $(COMPOSE_PROJECT) -f $(COMPOSE_FILE) up -d

down:
	docker compose -p $(COMPOSE_PROJECT) -f $(COMPOSE_FILE) down

api:
	$(PYTHON) -m uvicorn sentinelops.main:app --reload

dispatcher:
	$(PYTHON) -m sentinelops.queue.dispatcher_cli

worker:
	$(PYTHON) -m sentinelops.worker
