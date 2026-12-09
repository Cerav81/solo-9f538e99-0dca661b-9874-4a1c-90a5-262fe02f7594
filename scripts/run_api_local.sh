#!/usr/bin/env bash
# Start the FastAPI service locally (used for verification outside Docker).
# For the supported path use: docker compose up --build
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# User-local Icarus/Yosys/Python toolchain installed during development (if
# present). The Docker image uses the system packages instead.
for d in "$HOME/tools/eda/bin" "$HOME/toolchain/env/bin"; do
  if [ -d "$d" ]; then
    export PATH="$d:$PATH"
  fi
done
export IVERILOG_BIN="${IVERILOG_BIN:-$(command -v iverilog || true)}"
export VVP_BIN="${VVP_BIN:-$(command -v vvp || true)}"

PYTHON_BIN="${PYTHON:-python3}"
# If the default interpreter lacks the service deps but a user-local env has
# them (e.g. the conda EDA env), prefer that interpreter.
if ! "$PYTHON_BIN" -c "import fastapi, pydantic" >/dev/null 2>&1; then
  if [ -x "$HOME/tools/eda/bin/python" ] && \
     "$HOME/tools/eda/bin/python" -c "import fastapi, pydantic" >/dev/null 2>&1; then
    PYTHON_BIN="$HOME/tools/eda/bin/python"
  fi
fi

PORT="${PORT:-8000}"
echo "Using python: $PYTHON_BIN"
echo "Using iverilog: ${IVERILOG_BIN:-NOT FOUND}"
exec "$PYTHON_BIN" -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --app-dir "$ROOT"
