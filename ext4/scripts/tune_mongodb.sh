#!/bin/bash
set -euo pipefail

echo "=================================="
echo "Starting MongoDB tuning (CEM + pymongo workload)"
echo "Background mode (nohup)"
echo "=================================="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

PURPOSE="${PURPOSE:-IOPS}"
POP_SIZE="${POP_SIZE:-6}"
STEP_SIZE="${STEP_SIZE:-8}"
CONFIG_PATH="${CONFIG_PATH:-configs/ext4_search_space.json}"
WORKLOAD_PATH="${WORKLOAD_PATH:-workloads/mongodb/update_stress.json}"
DROP_CACHES="${DROP_CACHES:-1}"
SAVE_DIR="${SAVE_DIR:-tuner/cem/info/mongodb_offline}"
LOG_FILE="${LOG_FILE:-tuner/cem/info/mongodb_offline/run.log}"
PID_FILE="${PID_FILE:-tuner/cem/info/mongodb_offline/run.pid}"

if [ "${EUID}" -ne 0 ]; then
  echo "[ERROR] Run this script with sudo; evaluate executes mkfs and mount"
  echo "Example: sudo bash scripts/tune_mongodb.sh"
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

echo "Checking Python environment..."
"$PYTHON_BIN" --version

echo "Checking required Python packages..."
"$PYTHON_BIN" -c "import numpy; import matplotlib; import pymongo" || {
  echo "[ERROR] Missing required packages; installing..."
  "$PYTHON_BIN" -m pip install numpy matplotlib pymongo
}
echo "[OK] numpy/matplotlib/pymongo ready"

echo "Checking system commands..."
if [ -n "${MONGOD_BIN:-}" ]; then
  test -x "${MONGOD_BIN}" || { echo "[ERROR] MONGOD_BIN not executable: ${MONGOD_BIN}"; exit 1; }
  echo "[OK] Using MONGOD_BIN=${MONGOD_BIN}"
else
  command -v mongod >/dev/null 2>&1 || { echo "[ERROR] mongod not installed and not set MONGOD_BIN"; exit 1; }
fi

CMD=("$PYTHON_BIN" -u -m tuner.cem.run
  --env mongodb
  --purpose "$PURPOSE"
  --pop-size "$POP_SIZE"
  --step-size "$STEP_SIZE"
  --config "$CONFIG_PATH"
  --workload "$WORKLOAD_PATH"
  --save-dir "$SAVE_DIR")

if [ "$DROP_CACHES" = "1" ]; then
  CMD+=(--drop-caches)
fi

echo "Starting MongoDB tuning in background..."
echo "PROJECT_DIR: $PROJECT_DIR"
echo "PURPOSE: $PURPOSE"
echo "POP_SIZE: $POP_SIZE"
echo "STEP_SIZE: $STEP_SIZE"
echo "CONFIG_PATH: $CONFIG_PATH"
echo "WORKLOAD_PATH: $WORKLOAD_PATH"
echo "DROP_CACHES: $DROP_CACHES"
echo "SAVE_DIR: $SAVE_DIR"
echo "LOG_FILE: $LOG_FILE"
echo "Command: ${CMD[*]}"

nohup stdbuf -oL "${CMD[@]}" > "$LOG_FILE" 2>&1 &
TUNE_PID=$!
echo "$TUNE_PID" > "$PID_FILE"

echo "[OK] MongoDB Tuning started, PID: $TUNE_PID"
echo "Log: tail -f $LOG_FILE"
echo "Stop: kill $TUNE_PID"
