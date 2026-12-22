#!/bin/sh
# Prepares a checkout for working on Hutch: a virtual environment in .venv with every part and the test
# tools, then `hutch setup`, which offers Chrome if there is none. To use Hutch, run install.sh instead.
set -eu
cd "$(dirname "$0")"

if command -v uv >/dev/null 2>&1; then
    [ -d .venv ] || uv venv --quiet .venv
    uv pip install --quiet --python .venv/bin/python -e ".[all,dev]"
elif command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    [ -d .venv ] || python3 -m venv .venv
    .venv/bin/python -m pip install --quiet -e ".[all,dev]"
else
    echo "setup.sh: needs uv, or Python 3.10 or newer" >&2
    exit 1
fi

.venv/bin/hutch setup
echo "Run the tests with .venv/bin/python -m pytest -q"
