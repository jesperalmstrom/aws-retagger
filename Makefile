.PHONY: venv install format lint run clean help

# Default target
help:
	@echo "Available targets:"
	@echo "  venv     - Create virtual environment and upgrade pip"
	@echo "  install  - Install runtime and dev dependencies"
	@echo "  format   - Format code with Black and Ruff"
	@echo "  lint     - Check code with Ruff and Black"
	@echo "  run      - Run retagger with ARGS (e.g., make run ARGS='-ok K -ov V -nk K2 -nv V2 -d')"
	@echo "  clean    - Remove virtual environment and build artifacts"

venv:
	python -m venv .venv
	.venv/bin/pip install --upgrade pip

install: venv
	.venv/bin/pip install -r requirements.txt
	.venv/bin/pip install black ruff
	.venv/bin/pip install -e .

format:
	.venv/bin/black src/
	.venv/bin/ruff --fix src/

lint:
	.venv/bin/ruff src/
	.venv/bin/black --check src/

run:
	.venv/bin/python -m retagger $(ARGS)

clean:
	rm -rf .venv/
	rm -rf build/
	rm -rf dist/
	rm -rf src/*.egg-info/
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
