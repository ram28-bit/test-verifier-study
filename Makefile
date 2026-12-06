# Convenience targets. All commands work without installing the package
# because PYTHONPATH points at src/.
PY ?= python3
CFG ?= configs/verifier_experiment_config.yaml
RUN_ID ?= run_001
export PYTHONPATH := src

.PHONY: help install test doctor baseline inject evaluate analyze optimize mini clean

help:
	@echo "make install    - pip install -e .[dev]"
	@echo "make test       - run the unit test-suite"
	@echo "make doctor     - report which external tools are available"
	@echo "make baseline   - build corpus + filter to test-passing translations"
	@echo "make inject     - generate the labelled fault corpus"
	@echo "make evaluate   - run every mutant through the verification ladder (RUN_ID=$(RUN_ID))"
	@echo "make analyze    - produce Tables 1-3 and figures"
	@echo "make optimize   - synthesize artifacts/ladder_policy.json"
	@echo "make mini       - run the whole pipeline on the bundled example (needs cargo)"

install:
	$(PY) -m pip install -e ".[dev]"

test:
	$(PY) -m unittest discover -s tests -t . -v

doctor:
	$(PY) -m actor_harness.cli --config $(CFG) doctor

baseline:
	$(PY) -m actor_harness.cli --config $(CFG) baseline

inject:
	$(PY) -m actor_harness.cli --config $(CFG) inject

evaluate:
	$(PY) -m actor_harness.cli --config $(CFG) evaluate --run-id $(RUN_ID)

analyze:
	$(PY) -m actor_harness.cli --config $(CFG) analyze --run-id $(RUN_ID)

optimize:
	$(PY) -m actor_harness.cli --config $(CFG) optimize --run-id $(RUN_ID)

MINI = $(PY) -m actor_harness.cli --config configs/mini_bench_config.yaml
mini:
	$(MINI) doctor || true
	$(MINI) baseline
	$(MINI) inject
	$(MINI) evaluate --run-id mini
	$(MINI) analyze --run-id mini
	$(MINI) optimize --run-id mini

clean:
	rm -rf build cache .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
