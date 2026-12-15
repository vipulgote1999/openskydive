PYTHON ?= python3

.PHONY: test demo install clean benchmark

test:
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) -m openskydive --demo

benchmark:
	$(PYTHON) scripts/benchmark.py

install:
	$(PYTHON) -m pip install -e .

clean:
	rm -rf build dist *.egg-info openskydive/__pycache__ tests/__pycache__
