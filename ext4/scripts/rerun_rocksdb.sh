#!/bin/bash
set -euo pipefail

echo "=================================="
echo "Starting RocksDB baseline-vs-best rerun"
echo "Background mode (nohup + stdbuf)"
echo "=================================="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

CONFIG_PATH="${CONFIG_PATH:-configs/ext4_search_space.json}"
TUNE_DIR="${TUNE_DIR:-tuner/cem/info/rocksdb_offline}"
WORKLOAD_PATH="${WORKLOAD_PATH:-workloads/rocksdb/db_bench_stress.json}"
DROP_CACHES="${DROP_CACHES:-1}"
POST_RESET="${POST_RESET:-1}"

SAVE_DIR="${SAVE_DIR:-outputs/rerun_rocksdb}"
LOG_FILE="${LOG_FILE:-$SAVE_DIR/run.log}"
PID_FILE="${PID_FILE:-$SAVE_DIR/run.pid}"

if [ "${EUID}" -ne 0 ]; then
  echo "[ERROR] Run this script with sudo; it executes mkfs and mount"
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

echo "Checking system commands..."
if [ -n "${ROCKSDB_BENCH_BIN:-}" ]; then
  test -x "${ROCKSDB_BENCH_BIN}" || { echo "[ERROR] ROCKSDB_BENCH_BIN not executable: ${ROCKSDB_BENCH_BIN}"; exit 1; }
  echo "[OK] Using ROCKSDB_BENCH_BIN=${ROCKSDB_BENCH_BIN}"
else
  command -v db_bench >/dev/null 2>&1 || { echo "[ERROR] db_bench not installed and not set ROCKSDB_BENCH_BIN"; exit 1; }
fi

CMD=(
  "$PYTHON_BIN" -u -m benchmarks.rerun_rocksdb
  --config "$CONFIG_PATH"
  --tune-dir "$TUNE_DIR"
  --workload "$WORKLOAD_PATH"
)

if [ "$DROP_CACHES" = "1" ]; then
  CMD+=(--drop-caches)
fi

if [ "$POST_RESET" = "1" ]; then
  CMD+=(--post-reset)
fi

echo "Starting RocksDB baseline/tuned rerun in background..."
echo "PROJECT_DIR: $PROJECT_DIR"
echo "CONFIG_PATH: $CONFIG_PATH"
echo "TUNE_DIR: $TUNE_DIR"
echo "WORKLOAD_PATH: $WORKLOAD_PATH"
echo "DROP_CACHES: $DROP_CACHES"
echo "POST_RESET: $POST_RESET"
echo "LOG_FILE: $LOG_FILE"
echo "Command: ${CMD[*]}"

nohup stdbuf -oL "${CMD[@]}" > "$LOG_FILE" 2>&1 &
RUN_PID=$!
echo "$RUN_PID" > "$PID_FILE"

echo "[OK] rerun started, PID: $RUN_PID"
echo "Log: tail -f $LOG_FILE"
echo "Stop: kill $RUN_PID"
