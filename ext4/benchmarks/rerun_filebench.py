"""Rerun Filebench with baseline ext4 parameters and the best tuned action."""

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
from controllers.filebench_controller import FilebenchController

ROOT_DIR = Path(__file__).resolve().parents[1]
LOGGER = get_logger(__name__)


DEFAULT_CONFIG = ROOT_DIR / "configs/ext4_search_space.json"
DEFAULT_TUNE_DIR = ROOT_DIR / "tuner" / "cem" / "info" / "filebench_offline"
DEFAULT_WORKLOAD = ROOT_DIR / "workloads" / "filebench" / "oltp_stress.json"
OUT_ROOT = ROOT_DIR / "outputs"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rerun Filebench once for baseline and once for best tuned action"
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to ext4 config json")
    parser.add_argument("--tune-dir", default=str(DEFAULT_TUNE_DIR), help="Path to tuning output dir")
    parser.add_argument("--workload", default=str(DEFAULT_WORKLOAD), help="Path to Filebench workload json")
    parser.add_argument("--drop-caches", action="store_true", help="Drop caches before filebench run")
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


def _to_bw_mb_s(value: float, unit: str) -> float:
    unit = unit.lower()
    if unit.startswith("kb"):
        return value / 1024.0
    if unit.startswith("gb"):
        return value * 1024.0
    return value


def _to_lat_ms(value: float, unit: str) -> float:
    unit = unit.lower()
    if unit == "us":
        return value / 1000.0
    if unit == "ns":
        return value / 1_000_000.0
    if unit == "s":
        return value * 1000.0
    return value


def parse_filebench_rich(output: str) -> dict[str, Any]:
    summaries = re.findall(
        r"(?:(\d+\.\d+):\s+)?IO Summary:\s+(\d+)\s+ops\s+([0-9.]+)\s+ops/s"
        r"(?:\s+([0-9.]+)/([0-9.]+)\s+rd/wr)?\s+([0-9.]+)\s*([kmg]?b/s)\s+([0-9.]+)\s*([mun]?s|ms|s)/op",
        output,
        flags=re.IGNORECASE,
    )
    if not summaries:
        raise ValueError("Failed to parse IO Summary from filebench output")

    elapsed_s_s, ops_s, ops_per_sec_s, read_ops_s, write_ops_s, bw_value_s, bw_unit, lat_value_s, lat_unit = summaries[-1]

    ops_total = float(ops_s)
    ops_per_sec = float(ops_per_sec_s)
    read_ops_per_sec = float(read_ops_s) if read_ops_s else 0.0
    write_ops_per_sec = float(write_ops_s) if write_ops_s else 0.0
    bw_value = float(bw_value_s)
    lat_value = float(lat_value_s)

    metrics: dict[str, Any] = {
        "io_summary_count": len(summaries),
        "filebench_elapsed_s": float(elapsed_s_s) if elapsed_s_s else 0.0,
        "ops_total": ops_total,
        "ops_per_sec": ops_per_sec,
        "read_ops_per_sec": read_ops_per_sec,
        "write_ops_per_sec": write_ops_per_sec,
        "bw_raw_value": bw_value,
        "bw_raw_unit": bw_unit.lower(),
        "bw_mb_s": _to_bw_mb_s(bw_value, bw_unit),
        "lat_raw_value": lat_value,
        "lat_raw_unit": lat_unit.lower(),
        "lat_ms": _to_lat_ms(lat_value, lat_unit),
        "io_summary_lines": [
            {
                "elapsed_s": float(s[0]) if s[0] else 0.0,
                "ops_total": float(s[1]),
                "ops_per_sec": float(s[2]),
                "read_ops_per_sec": float(s[3]) if s[3] else 0.0,
                "write_ops_per_sec": float(s[4]) if s[4] else 0.0,
                "bw_value": float(s[5]),
                "bw_unit": s[6].lower(),
                "lat_value": float(s[7]),
                "lat_unit": s[8].lower(),
            }
            for s in summaries
        ],
    }
    return metrics


def print_metrics(label: str, metrics: dict[str, Any], wall_time_s: float) -> None:
    LOGGER.info(f"[{label}]")
    LOGGER.info(
        f"  OPS(total/per_sec)={metrics['ops_total']:.0f}/{metrics['ops_per_sec']:.2f}, "
        f"TIME(filebench/wall)={metrics['filebench_elapsed_s']:.2f}/{wall_time_s:.1f}s"
    )
    LOGGER.info(
        f"  RD/WR ops_per_sec={metrics['read_ops_per_sec']:.2f}/{metrics['write_ops_per_sec']:.2f}"
    )
    LOGGER.info(
        f"  BW(raw/mb_s)={metrics['bw_raw_value']:.2f}{metrics['bw_raw_unit']} / "
        f"{metrics['bw_mb_s']:.2f} MB/s"
    )
    LOGGER.info(
        f"  LAT(raw/ms)={metrics['lat_raw_value']:.4f}{metrics['lat_raw_unit']}/op / "
        f"{metrics['lat_ms']:.4f} ms/op"
    )
    LOGGER.info(f"  IO Summary lines={metrics['io_summary_count']}")


def run_one(
    label: str,
    config_path: Path,
    workload_path: Path,
    tuned_params: dict[str, Any] | None,
    drop_caches: bool,
    post_reset: bool,
    out_dir: Path,
) -> dict[str, Any]:
    ctrl = FilebenchController(str(config_path), str(workload_path))
    ctrl.enable_runtime_continuous_candidates()
    ctrl.force_default_params()
    if tuned_params:
        ctrl.apply_params(tuned_params)

    config_snapshot = ctrl.get_current_config()
    workload_snapshot = dict(ctrl._workload)

    LOGGER.info(f"\n[Run] case={label}")
    LOGGER.info(f"[Run] ext4 config snapshot: {json.dumps(config_snapshot, ensure_ascii=False)}")
    LOGGER.info(f"[Run] workload snapshot: {json.dumps(workload_snapshot, ensure_ascii=False)}")

    rendered_script = ctrl._render_workload_script()
    script_path = out_dir / f"{label}_filebench_script.f"
    script_path.write_text(rendered_script, encoding="utf-8")

    t0 = time.time()
    LOGGER.info("[FilebenchController] Starting evaluation...")
    ctrl._apply_env_reset()
    if drop_caches:
        LOGGER.info("[FilebenchController] Dropping system caches...")
        ctrl._drop_caches()
    LOGGER.info("[FilebenchController] Running filebench...")
    raw = ctrl._filebench_run()
    wall_time_s = round(time.time() - t0, 1)

    metrics = parse_filebench_rich(raw)
    metrics["wall_time_s"] = wall_time_s
    metrics["config"] = {
        "ext4": config_snapshot,
        "workload": workload_snapshot,
    }

    raw_path = out_dir / f"{label}_filebench_raw.txt"
    raw_path.write_text(raw, encoding="utf-8")
    print_metrics(label, metrics, wall_time_s)
    LOGGER.info(f"[{label}] raw filebench output => {raw_path}")
    LOGGER.info(f"[{label}] rendered workload script => {script_path}")

    if post_reset:
        LOGGER.info(f"[Run] case={label} post-reset")
        ctrl.reset_environment()

    return metrics


def pct(new: float, old: float) -> float:
    if old == 0:
        return 0.0
    return (new - old) / old * 100.0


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

    out_dir = OUT_ROOT / f"rerun_filebench_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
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
        f"[delta] OPS/s {pct(tuned_metrics['ops_per_sec'], baseline_metrics['ops_per_sec']):+.2f}% | "
        f"BW {pct(tuned_metrics['bw_mb_s'], baseline_metrics['bw_mb_s']):+.2f}% | "
        f"LAT {pct(tuned_metrics['lat_ms'], baseline_metrics['lat_ms']):+.2f}%"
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
