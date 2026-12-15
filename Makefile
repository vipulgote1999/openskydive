PYTHON ?= python3

.PHONY: test demo install clean

test:
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) -m openskydive --demo

install:
	$(PYTHON) -m pip install -e .

clean:
	rm -rf build dist *.egg-info openskydive/__pycache__ tests/__pycache__
