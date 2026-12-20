#!/usr/bin/env bash
# Chạy VideoSave: ./run.sh [port]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
PORT="${1:-8000}"
export PORT
exec "${PYTHON:-python3}" app.py
