#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$ROOT_DIR/.venv/bin/python"

BRAIN_HOST="${BRAIN_HOST:-127.0.0.1}"
BRAIN_PORT="${BRAIN_PORT:-8000}"
RELAY_HOST="${RELAY_HOST:-127.0.0.1}"
RELAY_PORT="${RELAY_PORT:-9001}"
RELAY_ID="${RELAY_ID:-relay-a}"
PRIVATE_ID="${PRIVATE_ID:-private-b}"
RELAY_URL="${RELAY_URL:-http://${RELAY_HOST}:${RELAY_PORT}}"

PIDS=()

if [[ ! -x "$PYTHON" ]]; then
  echo "Missing $PYTHON. Run: uv sync" >&2
  exit 1
fi

cleanup() {
  local status=$?
  trap - INT TERM HUP EXIT

  if ((${#PIDS[@]} > 0)); then
    echo
    echo "Stopping development services..."
    for pid in "${PIDS[@]}"; do
      if kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
      fi
    done
    for pid in "${PIDS[@]}"; do
      wait "$pid" 2>/dev/null || true
    done
  fi

  exit "$status"
}

start_service() {
  local name="$1"
  shift
  echo "Starting $name..."
  "$@" &
  local pid=$!
  PIDS+=("$pid")
  echo "$name pid: $pid"
}

trap cleanup INT TERM HUP EXIT

cd "$ROOT_DIR"

start_service "node-relay" \
  "$PYTHON" "$ROOT_DIR/run_node.py" \
  --host "$RELAY_HOST" \
  --port "$RELAY_PORT"

start_service "node-private" \
  "$PYTHON" "$ROOT_DIR/run_node.py" \
  --private \
  --id "$PRIVATE_ID" \
  --relay "$RELAY_URL"

start_service "brain" \
  "$PYTHON" "$ROOT_DIR/run_brain.py" \
  --entry "$RELAY_URL" \
  --host "$BRAIN_HOST" \
  --port "$BRAIN_PORT"

echo
echo "Development services are running."
echo "Brain UI:  http://${BRAIN_HOST}:${BRAIN_PORT}"
echo "Relay API: ${RELAY_URL}/node/peers"
echo "Press Ctrl+C to stop all services."

while true; do
  for pid in "${PIDS[@]}"; do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo
      echo "A development service exited. Stopping the remaining services..."
      exit 1
    fi
  done
  sleep 1
done
