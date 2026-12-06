#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm ci --ignore-scripts
npm ci --prefix personal/omp-sdk --ignore-scripts
echo 'Setup complete. Start the website with ./run.sh.'
