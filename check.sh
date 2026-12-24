#!/bin/sh
# Everything CI runs, in one go. PY picks the interpreter.
set -e
PY="${PY:-python}"
"$PY" -m ruff format -q --check .
"$PY" -m ruff check -q .
"$PY" -m mypy | tail -1
PYTHONPATH=src "$PY" -m eval.report --check
PYTHONPATH=src "$PY" -m pytest "$@"
