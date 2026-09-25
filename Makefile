.DEFAULT_GOAL := help
COMPOSE := docker compose

help: ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

up: ## Build and start the full stack (http://localhost:8080)
	@test -f .env || cp .env.example .env
	$(COMPOSE) up -d --build

down: ## Stop the stack
	$(COMPOSE) down

logs: ## Follow logs of all services
	$(COMPOSE) logs -f --tail=100

migrate: ## Apply database migrations
	$(COMPOSE) run --rm migrate

test: ## Run backend and frontend tests
	cd backend && uv run pytest
	npm test

lint: ## Lint Python, JS and CSS
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy app
	npm run lint

fmt: ## Auto-format all code
	cd backend && uv run ruff format . && uv run ruff check --fix .
	npm run format

shell-db: ## Open psql inside the db container
	$(COMPOSE) exec db psql -U $${POSTGRES_USER:-gold} -d $${POSTGRES_DB:-gold}

.PHONY: help up down logs migrate test lint fmt shell-db
