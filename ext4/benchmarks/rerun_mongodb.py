"""Rerun MongoDB with baseline ext4 parameters and the best tuned action."""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from common.logging_utils import configure_logging, get_logger
from controllers.mongodb_controller import MongoDBController

ROOT_DIR = Path(__file__).resolve().parents[1]
LOGGER = get_logger(__name__)


DEFAULT_CONFIG = ROOT_DIR / "configs/ext4_search_space.json"
DEFAULT_TUNE_DIR = ROOT_DIR / "tuner" / "cem" / "info" / "mongodb_offline"
DEFAULT_WORKLOAD = ROOT_DIR / "workloads" / "mongodb" / "update_stress.json"
OUT_ROOT = ROOT_DIR / "outputs"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rerun MongoDB once for baseline and once for best tuned action"
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to ext4 config json")
    parser.add_argument("--tune-dir", default=str(DEFAULT_TUNE_DIR), help="Path to tuning output dir")
    parser.add_argument("--workload", default=str(DEFAULT_WORKLOAD), help="Path to MongoDB workload json")
    parser.add_argument("--drop-caches", action="store_true", help="Drop caches before benchmark run")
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


def pct(new: float, old: float) -> float:
    if old == 0:
        return 0.0
    return (new - old) / old * 100.0


def print_metrics(label: str, metrics: dict[str, Any], wall_time_s: float) -> None:
    LOGGER.info(f"[{label}] benchmark={metrics['benchmark']}")
    LOGGER.info(
        f"[{label}] OPS/s={metrics['ops_per_sec']:.2f}, "
        f"TX/s={metrics['tx_per_sec']:.2f}, "
        f"OPS/TX={metrics.get('ops_per_tx', 0.0):.2f}, "
        f"BW={metrics['bw_mb_s']:.2f} MB/s, TIME={wall_time_s:.1f}s"
    )
    LOGGER.info(
        f"[{label}] OPS(count)={metrics['total_ops']}, "
        f"TX(count)={metrics['total_tx']}, "
        f"payload={metrics.get('payload_bytes', 0)}B, "
        f"driver_wall={metrics.get('driver_wall_time_s', 0.0):.3f}s, "
        f"lat_samples={metrics.get('latency_samples_count', 0)}"
    )
    LOGGER.info(
        f"[{label}] LAT(ms avg/stddev)="
        f"{metrics.get('lat_avg_ms', metrics.get('lat_ms', 0.0)):.4f}/"
        f"{metrics.get('lat_stddev_ms', 0.0):.4f}"
    )
    LOGGER.info(
        f"[{label}] LAT(ms min/p50/p75/p90/p95/p99/p99.9/p99.99/max)="
        f"{metrics.get('lat_min_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p50_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p75_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p90_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p95_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p99_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p99_9_ms', 0.0):.4f}/"
        f"{metrics.get('lat_p99_99_ms', 0.0):.4f}/"
        f"{metrics.get('lat_max_ms', 0.0):.4f}"
    )
    LOGGER.info(
        f"[{label}] server updated/opcounters/log_bytes/cache_bytes/connections="
        f"{metrics.get('server_metrics_document_updated', 0.0):.0f}/"
        f"{metrics.get('server_opcounters_update', 0.0):.0f}/"
        f"{metrics.get('server_wt_log_bytes_written', 0.0):.0f}/"
        f"{metrics.get('server_wt_cache_bytes', 0.0):.0f}/"
        f"{metrics.get('server_connections_current', 0.0):.0f}"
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
    ctrl = MongoDBController(str(config_path), str(workload_path))
    ctrl.enable_runtime_continuous_candidates()
    ctrl.force_default_params()
    if tuned_params:
        ctrl.apply_params(tuned_params)

    config_snapshot = ctrl.get_current_config()
    LOGGER.info(f"\n[Run] case={label}")
    LOGGER.info(f"[Run] ext4 config snapshot: {json.dumps(config_snapshot, ensure_ascii=False)}")

    metrics = ctrl.evaluate(drop_caches=drop_caches)
    metrics["config"] = {
        "ext4": config_snapshot,
        "workload": dict(ctrl._workload),
    }
    print_metrics(label, metrics, metrics["wall_time_s"])

    raw_path = out_dir / f"{label}_summary.json"
    raw_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    LOGGER.info(f"[{label}] metrics summary => {raw_path}")

    if post_reset:
        LOGGER.info(f"[Run] case={label} post-reset")
        ctrl.reset_environment()

    ctrl.shutdown()
    return metrics


def main() -> None:
    configure_logging()
    args = parse_args()
    if os.geteuid() != 0:
        LOGGER.error("Run this script as root; it executes mkfs and mount commands.")
        sys.exit(1)

    config_path = Path(args.config).resolve()
    tune_dir = Path(args.tune_dir).resolve()
    workload_path = Path(args.workload).resolve()
    reward_path = tune_dir / "reward.txt"
    if not reward_path.exists():
        raise FileNotFoundError(f"reward.txt not found: {reward_path}")

    best_action, best_reward, best_step = load_best_action_from_reward(reward_path)

    out_dir = OUT_ROOT / f"rerun_mongodb_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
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

    LOGGER.info("\n" + "#" * 88)
    LOGGER.info("Summary")
    LOGGER.info("#" * 88)
    print_metrics("baseline", baseline_metrics, baseline_metrics["wall_time_s"])
    print_metrics("tuned", tuned_metrics, tuned_metrics["wall_time_s"])
    LOGGER.info(
        f"[delta] OPS {pct(tuned_metrics['ops_per_sec'], baseline_metrics['ops_per_sec']):+.2f}% | "
        f"TX/s {pct(tuned_metrics['tx_per_sec'], baseline_metrics['tx_per_sec']):+.2f}% | "
        f"BW {pct(tuned_metrics['bw_mb_s'], baseline_metrics['bw_mb_s']):+.2f}% | "
        f"LAT(avg) {pct(tuned_metrics['lat_ms'], baseline_metrics['lat_ms']):+.2f}%"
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
