SHELL := /bin/bash
.DEFAULT_GOAL := up

# Docker may need sudo on the first run. ./run-server passes the right value.
DOCKER ?= docker
WORKSPACE ?= $(HOME)/srv/workspace
# The group that owns the docker socket, so the container may use it.
DOCKER_GID ?= $(shell stat -c %g /var/run/docker.sock 2>/dev/null || getent group docker | cut -d: -f3)

COMPOSE := $(shell if $(DOCKER) compose version >/dev/null 2>&1; then echo '$(DOCKER) compose'; elif command -v docker-compose >/dev/null 2>&1; then echo '$(DOCKER) docker-compose'; else echo MISSING; fi)

.PHONY: up build down restart logs ps shell prepare help

help:
	@echo "make up        build and start the web app"
	@echo "make build     build the image"
	@echo "make down      stop and remove the container"
	@echo "make restart   restart the container"
	@echo "make logs      follow the logs"
	@echo "make ps        show the container status"
	@echo "make shell     open a shell in the container"

up: prepare
	@if [ "$(COMPOSE)" = MISSING ]; then \
		echo "Docker Compose is missing. Run ./run-server to install it." >&2; exit 1; \
	fi
	$(COMPOSE) up -d --build --remove-orphans
	@echo
	@echo "Web app: http://127.0.0.1:8000"

build: prepare
	$(COMPOSE) build

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps

shell:
	$(COMPOSE) exec dashboard bash

# Values that docker compose reads from .env. UID and GID keep file owners right.
# config.yaml must exist before the container starts, or docker makes a folder.
prepare:
	@if [ "$$(id -u)" = 0 ]; then \
		echo "Run make as your own user, not as root. The container needs your UID." >&2; exit 1; \
	fi
	@mkdir -p '$(HOME)/.ssh'
	@printf 'WORKSPACE=%s\nUID=%s\nGID=%s\nDOCKER_GID=%s\nSSH_DIR=%s/.ssh\n' '$(WORKSPACE)' '$(shell id -u)' '$(shell id -g)' '$(DOCKER_GID)' '$(HOME)' > .env.new
	@[ ! -f .env ] || grep -E '^(GITHUB_TOKEN|GITLAB_TOKEN)=' .env >> .env.new || true
	@mv .env.new .env
	@[ -f config.yaml ] || printf '# Drives made on the /create-drive page.\ndrives: []\n' > config.yaml
