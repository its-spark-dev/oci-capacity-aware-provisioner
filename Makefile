.DEFAULT_GOAL := help
SHELL := /bin/bash

VENV ?= .venv
BIN  := $(VENV)/bin
PIP  := $(BIN)/python -m pip
CLI  := $(BIN)/oci-capacity-provisioner

# Find an interpreter new enough to build the venv. `python3` is checked last
# because on macOS it is frequently the system 3.9, which cannot run this
# project. Override with `make PYTHON=/path/to/python3.12 install`.
PYTHON ?= $(shell \
	for candidate in python3.13 python3.12 python3; do \
		if command -v $$candidate >/dev/null 2>&1 && \
		   $$candidate -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then \
			command -v $$candidate; exit 0; \
		fi; \
	done; \
	echo NOT_FOUND)

.PHONY: help
help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

.PHONY: check-python
check-python:
	@if [ "$(PYTHON)" = "NOT_FOUND" ]; then \
		echo "No Python 3.12+ interpreter found on PATH."; \
		echo "Install one (e.g. 'brew install python@3.12' or 'uv python install 3.12'),"; \
		echo "or point make at it:  make PYTHON=/path/to/python3.12 install"; \
		exit 1; \
	fi

$(BIN)/python: | check-python
	$(PYTHON) -m venv $(VENV)

.PHONY: install
install: $(BIN)/python ## Create the virtualenv and install the package with dev extras
	@# A venv created by uv has no pip; bootstrap one so this works either way.
	@$(BIN)/python -m pip --version >/dev/null 2>&1 || $(BIN)/python -m ensurepip --upgrade
	$(PIP) install --quiet --upgrade pip
	$(PIP) install -e '.[dev]'

.PHONY: format
format: ## Format the code
	$(BIN)/ruff format .
	$(BIN)/ruff check --fix .

.PHONY: lint
lint: ## Check formatting and lint rules
	$(BIN)/ruff format --check .
	$(BIN)/ruff check .

.PHONY: typecheck
typecheck: ## Run mypy in strict mode
	$(BIN)/mypy

.PHONY: test
test: ## Run the unit tests with coverage
	$(BIN)/python -m pytest tests/unit --cov --cov-report=term-missing

.PHONY: e2e
e2e: install ## Run the simulated end-to-end suite against the installed CLI
	PATH="$(CURDIR)/$(BIN):$$PATH" $(BIN)/python -m pytest tests/e2e -m e2e -v

.PHONY: integration
integration: ## Run READ-ONLY tests against a real tenancy (needs OCI_CAPACITY_RUN_INTEGRATION=1)
	OCI_CAPACITY_RUN_INTEGRATION=1 $(BIN)/python -m pytest tests/integration -m integration -v

.PHONY: build
build: ## Build the wheel and sdist
	rm -rf dist
	$(BIN)/python -m build
	$(BIN)/python -m twine check dist/*

.PHONY: check
check: lint typecheck test e2e build ## Everything CI runs
	@echo "All checks passed."

.PHONY: demo
demo: ## Run the simulated demo (no OCI credentials, no network)
	./scripts/demo.sh

.PHONY: verify-install
verify-install: build ## Install the built wheel into a throwaway venv and smoke-test it
	rm -rf .verify-venv
	$(PYTHON) -m venv .verify-venv
	.verify-venv/bin/python -m pip install --quiet --upgrade pip
	.verify-venv/bin/python -m pip install --quiet dist/*.whl
	.verify-venv/bin/oci-capacity-provisioner version
	.verify-venv/bin/oci-capacity-provisioner --help > /dev/null
	@echo "Wheel installs and runs cleanly."
	rm -rf .verify-venv

.PHONY: scan
scan: ## Scan the working tree for credentials and stray identifiers
	python3 scripts/secret_scan.py

.PHONY: clean
clean: ## Remove build artefacts and caches
	rm -rf dist build .verify-venv .pytest_cache .mypy_cache .ruff_cache htmlcov
	rm -f .coverage coverage.xml
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type d -name '*.egg-info' -prune -exec rm -rf {} +
