# TuyOS: common tasks. In a clone the layout is backend/ and frontend/.
# Override when needed, e.g.:  make test lint verify BACKEND=be FRONTEND=fe PY=/path/to/python
BACKEND  ?= backend
FRONTEND ?= frontend
PY       ?= python
NPM_CI   ?= 1
BASE     ?= /tmp/base
SHOT_PY  ?= python3

# A relative interpreter path (e.g. .venv/bin/python) must survive `cd $(BACKEND)`.
PYX := $(if $(findstring /,$(PY)),$(abspath $(PY)),$(PY))

COMPOSE := docker compose -f docker-compose.yml -f docker-compose.demo.yml

.PHONY: demo demo-down test lint build openapi codemap verify check-comments screenshots ci

demo: ## Start the demo (Docker). Refuses to overwrite an existing .env.
	@if [ -e .env ]; then \
	  echo "Ya existe .env: 'make demo' no lo pisa. Usa un clon aparte; ver README §4."; exit 1; \
	fi
	cp .env.demo.example .env
	$(COMPOSE) up -d --build

demo-down: ## Stop the demo containers.
	$(COMPOSE) down

test: ## Backend tests.
	cd $(BACKEND) && $(PYX) -m pytest -q

lint: ## Backend lint.
	cd $(BACKEND) && $(PYX) -m ruff check app tests

build: ## Frontend production build (NPM_CI=0 skips npm ci).
	cd $(FRONTEND) && { [ "$(NPM_CI)" = "0" ] || npm ci; } && npx ng build

openapi: ## Regenerate docs/openapi.json from the app.
	cd $(BACKEND) && $(PYX) ../scripts/export_openapi.py > ../docs/openapi.json.tmp && mv ../docs/openapi.json.tmp ../docs/openapi.json

codemap: ## Regenerate the generated part of docs/CODEMAP.md.
	$(PYX) scripts/gen_codemap.py --write

verify: ## Check that docs only claim what the repo proves (metrics, paths, tests).
	BACKEND=$(BACKEND) FRONTEND=$(FRONTEND) PY=$(PYX) bash scripts/verify_claims.sh
	$(PYX) scripts/gen_codemap.py --check

check-comments: ## Check that changes against BASE are comment-only.
	$(PYX) scripts/check_comment_only.py --base $(BASE) --backend $(BACKEND) --frontend $(FRONTEND)

screenshots: ## Regenerate docs/assets from a running demo (BASE_URL, default http://localhost:8081).
	$(SHOT_PY) scripts/screenshots.py

ci: test lint build verify ## What CI runs.
