"""Rerun MySQL sysbench with baseline ext4 parameters and the best tuned action."""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from common.logging_utils import configure_logging, get_logger
from controllers.mysql_controller import MySQLController

ROOT_DIR = Path(__file__).resolve().parents[1]
LOGGER = get_logger(__name__)


DEFAULT_CONFIG = ROOT_DIR / "configs/ext4_search_space.json"
DEFAULT_TUNE_DIR = ROOT_DIR / "tuner" / "cem" / "info" / "mysql_offline"
DEFAULT_WORKLOAD = ROOT_DIR / "workloads" / "mysql" / "sysbench_stress.json"
OUT_ROOT = ROOT_DIR / "outputs"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rerun MySQL sysbench once for baseline and once for best tuned action"
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to ext4 config json")
    parser.add_argument("--tune-dir", default=str(DEFAULT_TUNE_DIR), help="Path to tuning output dir")
    parser.add_argument("--workload", default=str(DEFAULT_WORKLOAD), help="Path to MySQL workload json")
    parser.add_argument("--drop-caches", action="store_true", help="Drop caches after prepare before sysbench run")
    parser.add_argument("--post-reset", action="store_true", help="Reset environment after every run")
    return parser.parse_args()


def load_best_action_from_reward(reward_path: Path) -> tuple[dict[str, Any], float, int]:
    text = reward_path.read_text(encoding="utf-8")
    pattern = re.compile(
        r"Step:\s*(\d+)\s+Action:\s*(\{.*?\})\s+reward:\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
        re.S,
    )
    best_action: dict[str, Any] | None = None
    best_reward: float | None = None
    best_step: int | None = None

    for m in pattern.finditer(text):
        step = int(m.group(1))
        action = ast.literal_eval(m.group(2))
        reward = float(m.group(3))
        if best_reward is None or reward > best_reward:
            best_reward = reward
            best_action = action
            best_step = step

    if best_action is None or best_reward is None or best_step is None:
        raise ValueError(f"Failed to parse best action from reward.txt: {reward_path}")
    return best_action, best_reward, best_step


def _find_float(pattern: str, text: str, default: float = 0.0) -> float:
    m = re.search(pattern, text, re.M)
    return float(m.group(1)) if m else default


def _find_int(pattern: str, text: str, default: int = 0) -> int:
    m = re.search(pattern, text, re.M)
    return int(m.group(1)) if m else default


def parse_sysbench_rich(output: str) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "transactions_total": _find_int(r"transactions:\s+(\d+)\s+\(\d+\.\d+ per sec\.\)", output),
        "transactions_per_sec": _find_float(r"transactions:\s+\d+\s+\((\d+\.\d+) per sec\.\)", output),
        "queries_total": _find_int(r"queries:\s+(\d+)\s+\(\d+\.\d+ per sec\.\)", output),
        "queries_per_sec": _find_float(r"queries:\s+\d+\s+\((\d+\.\d+) per sec\.\)", output),
        "ignored_errors_total": _find_int(r"ignored errors:\s+(\d+)\s+\(\d+\.\d+ per sec\.\)", output),
        "ignored_errors_per_sec": _find_float(r"ignored errors:\s+\d+\s+\((\d+\.\d+) per sec\.\)", output),
        "reconnects_total": _find_int(r"reconnects:\s+(\d+)\s+\(\d+\.\d+ per sec\.\)", output),
        "reconnects_per_sec": _find_float(r"reconnects:\s+\d+\s+\((\d+\.\d+) per sec\.\)", output),
        "total_time_s": _find_float(r"total time:\s+(\d+\.\d+)s", output),
        "total_events": _find_int(r"total number of events:\s+(\d+)", output),
        "lat_min_ms": _find_float(r"min:\s+(\d+\.\d+)", output),
        "lat_avg_ms": _find_float(r"avg:\s+(\d+\.\d+)", output),
        "lat_max_ms": _find_float(r"max:\s+(\d+\.\d+)", output),
        "lat_p95_ms": _find_float(r"95th percentile:\s+(\d+\.\d+)", output),
        "lat_sum_ms": _find_float(r"sum:\s+(\d+\.\d+)", output),
        "fairness_events_avg": _find_float(r"events \(avg/stddev\):\s+(\d+\.\d+)/\d+\.\d+", output),
        "fairness_events_stddev": _find_float(r"events \(avg/stddev\):\s+\d+\.\d+/(\d+\.\d+)", output),
        "fairness_exec_avg_s": _find_float(r"execution time \(avg/stddev\):\s+(\d+\.\d+)/\d+\.\d+", output),
        "fairness_exec_stddev_s": _find_float(r"execution time \(avg/stddev\):\s+\d+\.\d+/(\d+\.\d+)", output),
        "sql_reads_total": _find_int(r"read:\s+(\d+)", output),
        "sql_writes_total": _find_int(r"write:\s+(\d+)", output),
        "sql_other_total": _find_int(r"other:\s+(\d+)", output),
        "sql_total_total": _find_int(r"total:\s+(\d+)", output),
    }
    metrics["tps"] = metrics["transactions_per_sec"]
    metrics["qps"] = metrics["queries_per_sec"]
    return metrics


def print_metrics(label: str, metrics: dict[str, Any], wall_time_s: float) -> None:
    LOGGER.info(f"[{label}]")
    LOGGER.info(
        f"  TPS={metrics['tps']:.2f}, QPS={metrics['qps']:.2f}, "
        f"TIME(total/wall)={metrics['total_time_s']:.2f}/{wall_time_s:.1f}s"
    )
    LOGGER.info(
        f"  TX(total)={metrics['transactions_total']}, Q(total)={metrics['queries_total']}, "
        f"Events={metrics['total_events']}"
    )
    LOGGER.info(
        f"  SQL(read/write/other/total)="
        f"{metrics['sql_reads_total']}/{metrics['sql_writes_total']}/"
        f"{metrics['sql_other_total']}/{metrics['sql_total_total']}"
    )
    LOGGER.info(
        f"  LAT(min/avg/p95/max/sum)="
        f"{metrics['lat_min_ms']:.2f}/{metrics['lat_avg_ms']:.2f}/"
        f"{metrics['lat_p95_ms']:.2f}/{metrics['lat_max_ms']:.2f}/"
        f"{metrics['lat_sum_ms']:.2f} ms"
    )
    LOGGER.info(
        f"  ERR(ignored/reconnects)="
        f"{metrics['ignored_errors_total']}/{metrics['reconnects_total']} "
        f"(per_sec={metrics['ignored_errors_per_sec']:.2f}/{metrics['reconnects_per_sec']:.2f})"
    )
    LOGGER.info(
        f"  FAIR(events avg/std)={metrics['fairness_events_avg']:.2f}/{metrics['fairness_events_stddev']:.2f}, "
        f"exec avg/std={metrics['fairness_exec_avg_s']:.2f}/{metrics['fairness_exec_stddev_s']:.2f}s"
    )


def run_one(
    label: str,
    config_path: Path,
    workload_path: Path,
    tuned_params: dict[str, Any] | None,
    drop_caches: bool,
    post_reset: bool,
    out_dir: Path,
) -> dict[str, Any]:
    ctrl = MySQLController(str(config_path), str(workload_path))
    ctrl.enable_runtime_continuous_candidates()
    ctrl.force_default_params()
    if tuned_params:
        ctrl.apply_params(tuned_params)

    config_snapshot = ctrl.get_current_config()
    LOGGER.info(f"\n[Run] case={label}")
    LOGGER.info(f"[Run] ext4 config snapshot: {json.dumps(config_snapshot, ensure_ascii=False)}")

    t0 = time.time()
    LOGGER.info("[MySQLController] Starting evaluation...")
    ctrl._apply_env_reset()
    LOGGER.info("[MySQLController] Preparing sysbench data...")
    ctrl._sysbench_prepare()
    if drop_caches:
        LOGGER.info("[MySQLController] Dropping system caches...")
        ctrl._drop_caches()
    LOGGER.info("[MySQLController] Running sysbench...")
    raw = ctrl._sysbench_run()
    wall_time_s = round(time.time() - t0, 1)

    metrics = parse_sysbench_rich(raw)
    metrics["wall_time_s"] = wall_time_s
    metrics["config"] = {
        "ext4": config_snapshot,
        "workload": dict(ctrl._workload),
    }

    raw_path = out_dir / f"{label}_sysbench_raw.txt"
    raw_path.write_text(raw, encoding="utf-8")
    print_metrics(label, metrics, wall_time_s)
    LOGGER.info(f"[{label}] raw sysbench output => {raw_path}")

    if post_reset:
        LOGGER.info(f"[Run] case={label} post-reset")
        ctrl.reset_environment()

    return metrics


def main() -> None:
    configure_logging()
    args = parse_args()
    if os.geteuid() != 0:
        LOGGER.error("Run this script as root; it executes mkfs, mount, and systemctl commands.")
        sys.exit(1)

    config_path = Path(args.config).resolve()
    tune_dir = Path(args.tune_dir).resolve()
    workload_path = Path(args.workload).resolve()
    reward_path = tune_dir / "reward.txt"
    if not reward_path.exists():
        raise FileNotFoundError(f"reward.txt not found: {reward_path}")

    best_action, best_reward, best_step = load_best_action_from_reward(reward_path)

    out_dir = OUT_ROOT / f"rerun_mysql_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir.mkdir(parents=True, exist_ok=True)

    LOGGER.info(f"[INFO] config: {config_path}")
    LOGGER.info(f"[INFO] tune_dir: {tune_dir}")
    LOGGER.info(f"[INFO] reward_txt: {reward_path}")
    LOGGER.info(f"[INFO] workload: {workload_path}")
    LOGGER.info(f"[INFO] drop_caches: {args.drop_caches}")
    LOGGER.info(f"[INFO] post_reset: {args.post_reset}")
    LOGGER.info(f"[INFO] best_step: {best_step}")
    LOGGER.info(f"[INFO] best_reward: {best_reward:.6f}")
    LOGGER.info("[INFO] best_action:")
    LOGGER.info(json.dumps(best_action, ensure_ascii=False, indent=2))

    baseline_metrics = run_one(
        label="baseline",
        config_path=config_path,
        workload_path=workload_path,
        tuned_params=None,
        drop_caches=args.drop_caches,
        post_reset=args.post_reset,
        out_dir=out_dir,
    )
    tuned_metrics = run_one(
        label="tuned",
        config_path=config_path,
        workload_path=workload_path,
        tuned_params=best_action,
        drop_caches=args.drop_caches,
        post_reset=args.post_reset,
        out_dir=out_dir,
    )

    summary = {
        "config_path": str(config_path),
        "tune_dir": str(tune_dir),
        "reward_txt": str(reward_path),
        "workload_path": str(workload_path),
        "drop_caches": bool(args.drop_caches),
        "post_reset": bool(args.post_reset),
        "best_step": best_step,
        "best_reward": best_reward,
        "best_action": best_action,
        "baseline": baseline_metrics,
        "tuned": tuned_metrics,
    }
    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    LOGGER.info(f"[INFO] summary saved: {summary_path}")


if __name__ == "__main__":
    main()
