PY ?= .venv/bin/python

.PHONY: check lint ratchet test validate

check: lint ratchet test validate

lint:
	$(PY) -m ruff check .

ratchet:
	$(PY) scripts/agent_ratchet.py

test:
	$(PY) -m pytest -q

validate:
	$(PY) classify_pr.py --validate
