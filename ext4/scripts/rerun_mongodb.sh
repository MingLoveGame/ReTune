#!/bin/bash
set -euo pipefail

echo "=================================="
echo "Rerunning MongoDB baseline-vs-best"
echo "Background mode (nohup)"
echo "=================================="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
CONFIG_PATH="${CONFIG_PATH:-configs/ext4_search_space.json}"
TUNE_DIR="${TUNE_DIR:-tuner/cem/info/mongodb_offline}"
WORKLOAD_PATH="${WORKLOAD_PATH:-workloads/mongodb/update_stress.json}"
DROP_CACHES="${DROP_CACHES:-1}"
POST_RESET="${POST_RESET:-1}"
SAVE_DIR="${SAVE_DIR:-outputs/rerun_mongodb}"
LOG_FILE="${LOG_FILE:-outputs/rerun_mongodb/run.log}"
PID_FILE="${PID_FILE:-outputs/rerun_mongodb/run.pid}"

if [ "${EUID}" -ne 0 ]; then
  echo "[ERROR] Run this script with sudo; evaluate executes mkfs and mount"
  echo "Example: sudo bash scripts/rerun_mongodb.sh"
  exit 1
fi

cd "$PROJECT_DIR"
mkdir -p "$SAVE_DIR"
mkdir -p "$(dirname "$LOG_FILE")"
mkdir -p "$(dirname "$PID_FILE")"

if [ -f "$PID_FILE" ]; then
  OLD_PID="$(cat "$PID_FILE" || true)"
  if [ -n "${OLD_PID}" ] && kill -0 "$OLD_PID" >/dev/null 2>&1; then
    echo "[WARN] Existing task is already running, PID: $OLD_PID"
    echo "To restart, kill $OLD_PID"
    exit 1
  fi
fi

CMD=("$PYTHON_BIN" -u -m benchmarks.rerun_mongodb
  --config "$CONFIG_PATH"
  --tune-dir "$TUNE_DIR"
  --workload "$WORKLOAD_PATH")

if [ "$DROP_CACHES" = "1" ]; then
  CMD+=(--drop-caches)
fi
if [ "$POST_RESET" = "1" ]; then
  CMD+=(--post-reset)
fi

echo "Starting MongoDB rerun in background..."
echo "Command: ${CMD[*]}"
nohup stdbuf -oL "${CMD[@]}" > "$LOG_FILE" 2>&1 &
PID=$!
echo "$PID" > "$PID_FILE"

echo "[OK] MongoDB rerun started, PID: $PID"
echo "Log: tail -f $LOG_FILE"
echo "Stop: kill $PID"
