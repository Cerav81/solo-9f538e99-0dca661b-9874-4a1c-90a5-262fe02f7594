#!/usr/bin/env bash
# Start the FastAPI service locally (used for verification outside Docker).
# For the supported path use: docker compose up --build
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# User-local Icarus/Yosys toolchain installed during development (if present).
if [ -d "$HOME/toolchain/env/bin" ]; then
  export PATH="$HOME/toolchain/env/bin:$PATH"
fi
export IVERILOG_BIN="${IVERILOG_BIN:-$(command -v iverilog || true)}"
export VVP_BIN="${VVP_BIN:-$(command -v vvp || true)}"

PYTHON_BIN="${PYTHON:-python3}"
PORT="${PORT:-8000}"
echo "Using python: $PYTHON_BIN"
echo "Using iverilog: ${IVERILOG_BIN:-NOT FOUND}"
exec "$PYTHON_BIN" -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --app-dir "$ROOT"
