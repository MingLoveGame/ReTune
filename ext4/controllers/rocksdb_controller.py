"""
rocksdb_controller.py
=====================
Ext4 + RocksDB(db_bench) experiment controller.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from common.logging_utils import get_logger
from controllers.env_config import (
    DEVICE as _DEVICE,
    DIRTY_BACKGROUND_RATIO_PATH as _DIRTY_BACKGROUND_RATIO_PATH,
    DIRTY_EXPIRE_CENTISECS_PATH as _DIRTY_EXPIRE_CENTISECS_PATH,
    DIRTY_RATIO_PATH as _DIRTY_RATIO_PATH,
    DIRTY_WRITEBACK_CENTISECS_PATH as _DIRTY_WRITEBACK_CENTISECS_PATH,
    DROP_CACHES_PATH as _DROP_CACHES_PATH,
    MOUNT_POINT as _MOUNT_POINT,
    READAHEAD_PATH as _READAHEAD_PATH,
    ROCKSDB_WORKDIR as _ROCKSDB_WORKDIR,
    SCHEDULER_PATH as _SCHEDULER_PATH,
    VFS_CACHE_PRESSURE_PATH as _VFS_CACHE_PRESSURE_PATH,
    expand_workload,
    validate_host_config,
)

LOGGER = get_logger(__name__)

_CONTINUOUS_INT_RANGES: dict[str, tuple[int, int, int]] = {
    "commit_interval": (1, 120, 1),
    "readahead": (64, 4096, 64),
    "dirty_background_ratio": (1, 40, 1),
    "dirty_ratio": (20, 90, 1),
    "dirty_writeback_centisecs": (100, 2000, 100),
    "dirty_expire_centisecs": (500, 10000, 500),
    "vfs_cache_pressure": (50, 300, 10),
}

_RUNTIME_INT_KEYS = {
    "readahead",
    "dirty_background_ratio",
    "dirty_ratio",
    "dirty_writeback_centisecs",
    "dirty_expire_centisecs",
    "vfs_cache_pressure",
}

_DEFAULT_WORKLOAD: dict[str, Any] = {
    "db_bench_bin": "",
    "db_dir": _ROCKSDB_WORKDIR,
    "prepare_benchmarks": "fillrandom",
    "run_benchmarks": "readrandomwriterandom",
    "num": 2_000_000,
    "threads": 16,
    "duration": 60,
    "key_size": 16,
    "value_size": 1024,
    "cache_size": 4 * 1024 * 1024 * 1024,
    "block_size": 4096,
    "write_buffer_size": 134_217_728,
    "max_background_jobs": 8,
    "compression_type": "none",
    "statistics": 1,
    "histogram": 1,
    "sync": 0,
    "disable_wal": 0,
    "use_direct_reads": 0,
    "use_direct_io_for_flush_and_compaction": 0,
}


class RocksDBController:
    def __init__(self, config_path: str = "configs/ext4_search_space.json", workload_path: str | None = None):
        self._config_path = Path(config_path)
        self._params: dict[str, dict[str, Any]] = {}
        self._workload: dict[str, Any] = {}
        self._validate_constants()
        self._load_config()
        self._load_workload(workload_path)
        self._db_bench_bin = self._resolve_db_bench()
        LOGGER.info(f"[RocksDBController] db_bench binary: {self._db_bench_bin}")

    def set_param(self, key: str, value: Any) -> None:
        if key not in self._params:
            raise KeyError(f"Unknown parameter: '{key}'. Available parameters: {list(self._params)}")

        value = self._normalize_param_value(key, value)
        p = self._params[key]
        candidates = p.get("candidates", [])
        if candidates and value not in candidates and key not in _CONTINUOUS_INT_RANGES:
            raise ValueError(f"Parameter '{key}' value {value!r} is not in candidates {candidates}")

        if key == "inode_size":
            bs = self._params.get("block_size", {}).get("current", 4096)
            if isinstance(value, int) and value >= bs:
                raise ValueError(f"Inode Size ({value}) cannot be greater than or equal to Block Size ({bs})")
        if key == "block_size":
            isize = self._params.get("inode_size", {}).get("current", 256)
            if isinstance(isize, int) and isize >= value:
                raise ValueError(
                    f"Current Inode Size ({isize}) exceeds the new Block Size ({value}), adjust Inode Size first"
                )

        if key == "dirty_background_ratio":
            dirty_ratio = self._params.get("dirty_ratio", {}).get("current", 20)
            if isinstance(value, int) and value >= dirty_ratio:
                raise ValueError(f"Dirty Background Ratio ({value}) must be less than Dirty Ratio ({dirty_ratio})")
        if key == "dirty_ratio":
            dirty_bg = self._params.get("dirty_background_ratio", {}).get("current", 10)
            if isinstance(dirty_bg, int) and dirty_bg >= value:
                raise ValueError(
                    f"Dirty Background Ratio ({dirty_bg}) must be less than Dirty Ratio ({value}), "
                    "adjust Dirty Background Ratio first"
                )

        p["current"] = value

    def apply_params(self, overrides: dict[str, Any]) -> None:
        pending = dict(overrides)
        last_errors: dict[str, str] = {}
        for _ in range(len(pending) + 2):
            if not pending:
                return
            progressed = False
            for key in list(pending.keys()):
                try:
                    self.set_param(key, pending[key])
                    pending.pop(key)
                    progressed = True
                except (KeyError, ValueError) as e:
                    last_errors[key] = str(e)
            if not progressed:
                break
        if pending:
            detail = "; ".join(f"{k}: {last_errors.get(k, 'unknown error')}" for k in pending)
            raise ValueError(f"Failed to apply parameters: {detail}")

    def force_default_params(self) -> None:
        self._reset_params()

    def enable_runtime_continuous_candidates(self) -> None:
        self._expand_runtime_candidates()

    def get_current_config(self) -> dict[str, Any]:
        return {name: p["current"] for name, p in self._params.items()}

    def show_config(self, show_workload: bool = False) -> None:
        LOGGER.info(f"\n{'='*58}")
        LOGGER.info(f"  RocksDBController current configuration  ({self._config_path})")
        LOGGER.info(f"{'='*58}")
        for key, p in self._params.items():
            current = p.get("current")
            default = p.get("default")
            phase = p.get("phase", "")
            name = p.get("name", key)
            candidates = p.get("candidates", [])
            changed = "  <- changed" if current != default else ""
            LOGGER.info(f"\n  [{phase}] {name} ({key})")
            LOGGER.info(f"    current    : {current}{changed}")
            LOGGER.info(f"    default    : {default}")
            LOGGER.info(f"    candidates : {candidates}")
        if show_workload:
            LOGGER.info(f"\n{'='*58}")
            LOGGER.info("  RocksDB Workload parameters")
            LOGGER.info(f"{'='*58}")
            for k, v in self._workload.items():
                LOGGER.info(f"  {k:30s}: {v}")
        LOGGER.info(f"\n{'='*58}\n")

    def reset_environment(self) -> None:
        LOGGER.info("[RocksDBController] Resetting parameters to defaults...")
        self._reset_params()
        LOGGER.info("[RocksDBController] Reinitializing environment...")
        self._apply_env_reset()
        LOGGER.info("[RocksDBController] Environment reset complete")

    def evaluate(self, drop_caches: bool = False) -> dict[str, Any]:
        config = self.get_current_config()
        t0 = time.time()

        LOGGER.info("[RocksDBController] Starting evaluation...")
        self._apply_env_reset()

        LOGGER.info("[RocksDBController] Preparing RocksDB data...")
        self._db_bench_prepare()

        if drop_caches:
            LOGGER.info("[RocksDBController] Dropping system caches...")
            self._drop_caches()

        LOGGER.info("[RocksDBController] Running RocksDB db_bench...")
        raw = self._db_bench_run()

        wall_time = time.time() - t0
        metrics = self._parse_db_bench(raw)
        metrics["wall_time_s"] = round(wall_time, 1)
        metrics["score"] = self._score(metrics)
        metrics["config"] = {
            "ext4": config,
            "workload": dict(self._workload),
        }
        LOGGER.info(
            f"[RocksDBController] Evaluation complete in {metrics['wall_time_s']:.1f} seconds, "
            f"OPS={metrics['ops_per_sec']:.1f}, score={metrics['score']:.1f}"
        )
        return metrics

    def _apply_env_reset(self) -> None:
        LOGGER.info("[RocksDBController] [1/10] Stopping MySQL to release the mount point...")
        self._stop_mysql()

        LOGGER.info("[RocksDBController] [2/10] Unmounting partition...")
        self._umount()

        LOGGER.info("[RocksDBController] [3/10] Formatting partition (mkfs.ext4)...")
        self._mkfs()

        LOGGER.info("[RocksDBController] [4/10] Mounting partition...")
        self._mount()

        LOGGER.info("[RocksDBController] [5/10] Setting I/O scheduler...")
        self._set_scheduler()

        LOGGER.info("[RocksDBController] [6/10] Setting readahead...")
        self._set_readahead()

        LOGGER.info("[RocksDBController] [7/10] Setting dirty ratios...")
        self._set_dirty_ratio()

        LOGGER.info("[RocksDBController] [8/10] Setting dirty writeback/expire...")
        self._set_dirty_writeback_expire()

        LOGGER.info("[RocksDBController] [9/10] Setting VFS cache pressure...")
        self._set_vfs_cache_pressure()

        LOGGER.info("[RocksDBController] [10/10] Preparing RocksDB workdir...")
        self._prepare_workdir()

    def _load_config(self) -> None:
        with self._config_path.open(encoding="utf-8") as f:
            data = json.load(f)
        for p in data["parameters"]:
            self._params[p["key"]] = dict(p)
        self._expand_runtime_candidates()
        self._read_system_state()

    def _load_workload(self, workload_path: str | None) -> None:
        wl = dict(_DEFAULT_WORKLOAD)
        if workload_path is not None:
            p = Path(workload_path)
            if p.exists():
                with p.open(encoding="utf-8") as f:
                    data = json.load(f)
                overrides = expand_workload(data.get("workload", {}))
                unknown = set(overrides) - set(_DEFAULT_WORKLOAD)
                if unknown:
                    LOGGER.warning("[RocksDBController] Ignoring unknown workload fields: %s", unknown)
                wl.update({k: v for k, v in overrides.items() if k in _DEFAULT_WORKLOAD})
                LOGGER.info(f"[RocksDBController] Loaded workload: {p}")
            else:
                LOGGER.warning("[RocksDBController] Workload file not found: %s; using defaults", p)
        else:
            LOGGER.info("[RocksDBController] No workload file specified; using defaults")

        self._workload = wl
        LOGGER.info("[RocksDBController] workload parameters:")
        for k, v in self._workload.items():
            LOGGER.info(f"[RocksDBController]   {k}: {v}")

    def _normalize_param_value(self, key: str, value: Any) -> Any:
        if key in _RUNTIME_INT_KEYS:
            if isinstance(value, bool):
                raise ValueError(f"Parameter '{key}' does not accept bool: {value!r}")
            if isinstance(value, float):
                if not value.is_integer():
                    raise ValueError(f"Parameter '{key}' requires an integer, got float: {value!r}")
                value = int(value)
            if not isinstance(value, int):
                raise ValueError(f"Parameter '{key}' requires an integer, got type: {type(value).__name__}")
            return value
        if key not in _CONTINUOUS_INT_RANGES:
            return value
        if isinstance(value, bool):
            raise ValueError(f"Parameter '{key}' does not accept bool: {value!r}")
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError(f"Parameter '{key}' requires an integer, got float: {value!r}")
            value = int(value)
        if not isinstance(value, int):
            raise ValueError(f"Parameter '{key}' requires an integer, got type: {type(value).__name__}")
        min_v, max_v, _step = _CONTINUOUS_INT_RANGES[key]
        if value < min_v or value > max_v:
            raise ValueError(f"Parameter '{key}' value {value!r} out of allowed range [{min_v}, {max_v}]")
        return value

    def _expand_runtime_candidates(self) -> None:
        for key, (min_v, max_v, step) in _CONTINUOUS_INT_RANGES.items():
            if key in self._params:
                self._params[key]["candidates"] = list(range(min_v, max_v + 1, step))

    def _read_system_state(self) -> None:
        try:
            raw = Path(_SCHEDULER_PATH).read_text()
            m = re.search(r"\[([^\]]+)\]", raw)
            if m and "io_scheduler" in self._params:
                self._params["io_scheduler"]["current"] = m.group(1)
        except OSError:
            pass

        result = subprocess.run(
            f"findmnt -n -o OPTIONS {_MOUNT_POINT}",
            shell=True,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            opts = result.stdout.strip()
            m = re.search(r"data=(\w+)", opts)
            if m and "journal_option" in self._params:
                self._params["journal_option"]["current"] = f"data={m.group(1)}"
            m = re.search(r"commit=(\d+)", opts)
            if m and "commit_interval" in self._params:
                self._params["commit_interval"]["current"] = int(m.group(1))
            if "atime_option" in self._params:
                if re.search(r"(^|,)noatime(,|$)", opts):
                    self._params["atime_option"]["current"] = "noatime"
                elif re.search(r"(^|,)strictatime(,|$)", opts):
                    self._params["atime_option"]["current"] = "strictatime"
                else:
                    self._params["atime_option"]["current"] = "relatime"
            if "barrier" in self._params:
                if re.search(r"(^|,)nobarrier(,|$)|(^|,)barrier=0(,|$)", opts):
                    self._params["barrier"]["current"] = "barrier=0"
                else:
                    self._params["barrier"]["current"] = "barrier=1"

        result = subprocess.run(
            f"sudo dumpe2fs -h {_DEVICE}",
            shell=True,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            out = result.stdout
            m = re.search(r"Block size:\s+(\d+)", out)
            if m and "block_size" in self._params:
                self._params["block_size"]["current"] = int(m.group(1))
            m = re.search(r"Inode size:\s+(\d+)", out)
            if m and "inode_size" in self._params:
                self._params["inode_size"]["current"] = int(m.group(1))
            m = re.search(r"Flex block group size:\s+(\d+)", out)
            if m and "flex_block_group" in self._params:
                self._params["flex_block_group"]["current"] = int(m.group(1))

        try:
            value = Path(_READAHEAD_PATH).read_text().strip()
            if "readahead" in self._params:
                self._params["readahead"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_BACKGROUND_RATIO_PATH).read_text().strip()
            if "dirty_background_ratio" in self._params:
                self._params["dirty_background_ratio"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_RATIO_PATH).read_text().strip()
            if "dirty_ratio" in self._params:
                self._params["dirty_ratio"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_WRITEBACK_CENTISECS_PATH).read_text().strip()
            if "dirty_writeback_centisecs" in self._params:
                self._params["dirty_writeback_centisecs"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_EXPIRE_CENTISECS_PATH).read_text().strip()
            if "dirty_expire_centisecs" in self._params:
                self._params["dirty_expire_centisecs"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_VFS_CACHE_PRESSURE_PATH).read_text().strip()
            if "vfs_cache_pressure" in self._params:
                self._params["vfs_cache_pressure"]["current"] = int(value)
        except OSError:
            pass

    def _run(self, cmd: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            cmd,
            shell=True,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode,
                cmd,
                output=result.stdout,
                stderr=result.stderr,
            )
        return result

    def _stop_mysql(self) -> None:
        self._run("sudo systemctl stop mysql", check=False)

    def _umount(self) -> None:
        r = self._run(f"mountpoint -q {_MOUNT_POINT}", check=False)
        if r.returncode == 0:
            self._run(f"sudo umount {_MOUNT_POINT}")

    def _mkfs(self) -> None:
        block_size = self._get_current("block_size") or 4096
        inode_size = self._get_current("inode_size") or 256
        cmd = f"sudo mkfs.ext4 -F -b {block_size} -I {inode_size}"
        flex_bg = self._get_current("flex_block_group")
        if flex_bg is not None:
            cmd += f" -G {int(flex_bg)}"
        cmd += f" {_DEVICE}"
        self._run(cmd)

    def _mount(self) -> None:
        opts = self._build_mount_options()
        self._run(f"sudo mount -o {opts} {_DEVICE} {_MOUNT_POINT}")

    def _build_mount_options(self) -> str:
        parts: list[str] = []
        atime_opt = self._get_current("atime_option")
        if atime_opt:
            parts.append(str(atime_opt))
        else:
            parts.append("noatime")
        if journal := self._get_current("journal_option"):
            parts.append(journal)
        if barrier := self._get_current("barrier"):
            parts.append(str(barrier))
        if (commit := self._get_current("commit_interval")) is not None:
            parts.append(f"commit={commit}")
        return ",".join(parts)

    def _set_scheduler(self) -> None:
        if scheduler := self._get_current("io_scheduler"):
            self._run(f"echo {scheduler} | sudo tee {_SCHEDULER_PATH}")

    def _set_readahead(self) -> None:
        if readahead := self._get_current("readahead"):
            self._run(f"echo {readahead} | sudo tee {_READAHEAD_PATH}")

    def _set_dirty_ratio(self) -> None:
        dirty_bg = self._get_current("dirty_background_ratio")
        dirty_ratio = self._get_current("dirty_ratio")
        if dirty_bg is not None and dirty_ratio is not None and dirty_bg >= dirty_ratio:
            raise ValueError(f"Dirty Background Ratio ({dirty_bg}) must be less than Dirty Ratio ({dirty_ratio})")
        if dirty_bg is not None:
            self._run(f"echo {dirty_bg} | sudo tee {_DIRTY_BACKGROUND_RATIO_PATH}")
        if dirty_ratio is not None:
            self._run(f"echo {dirty_ratio} | sudo tee {_DIRTY_RATIO_PATH}")

    def _set_dirty_writeback_expire(self) -> None:
        writeback = self._get_current("dirty_writeback_centisecs")
        expire = self._get_current("dirty_expire_centisecs")
        if writeback is not None:
            self._run(f"echo {int(writeback)} | sudo tee {_DIRTY_WRITEBACK_CENTISECS_PATH}")
        if expire is not None:
            self._run(f"echo {int(expire)} | sudo tee {_DIRTY_EXPIRE_CENTISECS_PATH}")

    def _set_vfs_cache_pressure(self) -> None:
        val = self._get_current("vfs_cache_pressure")
        if val is not None:
            self._run(f"echo {int(val)} | sudo tee {_VFS_CACHE_PRESSURE_PATH}")

    def _prepare_workdir(self) -> None:
        self._run(f"sudo rm -rf {_ROCKSDB_WORKDIR}")
        self._run(f"sudo install -d -m 755 {_ROCKSDB_WORKDIR}")

    def _drop_caches(self) -> None:
        self._run("sync")
        self._run(f"echo 3 | sudo tee {_DROP_CACHES_PATH}")

    def _resolve_db_bench(self) -> str:
        from_workload = str(self._workload.get("db_bench_bin", "")).strip()
        if from_workload:
            path = Path(from_workload).expanduser()
            if path.exists():
                return str(path.resolve())
            raise RuntimeError(f"db_bench path does not exist: {path}")

        from_env = os.environ.get("ROCKSDB_BENCH_BIN", "").strip()
        if from_env:
            path = Path(from_env).expanduser()
            if path.exists():
                return str(path.resolve())
            raise RuntimeError(f"ROCKSDB_BENCH_BIN does not exist: {path}")

        which_bin = shutil.which("db_bench")
        if which_bin:
            return str(Path(which_bin).resolve())
        raise RuntimeError("db_bench not found; set PATH or ROCKSDB_BENCH_BIN")

    def _build_db_bench_common_args(self) -> list[str]:
        wl = self._workload
        args = [
            shlex.quote(self._db_bench_bin),
            f"--db={shlex.quote(str(wl['db_dir']))}",
            f"--num={int(wl['num'])}",
            f"--threads={int(wl['threads'])}",
            f"--key_size={int(wl['key_size'])}",
            f"--value_size={int(wl['value_size'])}",
            f"--compression_type={shlex.quote(str(wl['compression_type']))}",
            f"--cache_size={int(wl['cache_size'])}",
            f"--block_size={int(wl['block_size'])}",
            f"--write_buffer_size={int(wl['write_buffer_size'])}",
            f"--max_background_jobs={int(wl['max_background_jobs'])}",
            f"--statistics={int(wl['statistics'])}",
            f"--histogram={int(wl['histogram'])}",
            f"--sync={int(wl['sync'])}",
            f"--disable_wal={int(wl['disable_wal'])}",
            f"--use_direct_reads={int(wl['use_direct_reads'])}",
            f"--use_direct_io_for_flush_and_compaction={int(wl['use_direct_io_for_flush_and_compaction'])}",
        ]
        return args

    def _db_bench_prepare(self) -> None:
        wl = self._workload
        args = self._build_db_bench_common_args()
        args.append(f"--benchmarks={shlex.quote(str(wl['prepare_benchmarks']))}")
        cmd = " ".join(args)
        self._run(cmd)

    def _db_bench_run(self) -> str:
        wl = self._workload
        args = self._build_db_bench_common_args()
        args.append(f"--benchmarks={shlex.quote(str(wl['run_benchmarks']))}")
        args.append(f"--duration={int(wl['duration'])}")
        cmd = " ".join(args)
        return self._run(cmd).stdout

    def _parse_db_bench(self, output: str) -> dict[str, float]:
        def _bw_to_mb_s(bw_s: str | None, bw_unit: str | None) -> float:
            if not bw_s or not bw_unit:
                return 0.0
            bw_val = float(bw_s)
            unit = bw_unit.strip().lower()
            if unit in {"b/s", "b/sec"}:
                return bw_val / (1024.0 * 1024.0)
            if unit in {"kb/s", "kb/sec"}:
                return bw_val / 1024.0
            if unit in {"gb/s", "gb/sec"}:
                return bw_val * 1024.0
            if unit in {"tb/s", "tb/sec"}:
                return bw_val * 1024.0 * 1024.0
            return bw_val

        def _extract_bw_mb_s(text: str) -> float:
            patterns = [
                r"([0-9.]+)\s*(TB/s|GB/s|MB/s|KB/s|B/s)\b",
                r"([0-9.]+)\s*(TB/sec|GB/sec|MB/sec|KB/sec|B/sec)\b",
            ]
            for pattern in patterns:
                matches = re.findall(pattern, text, flags=re.IGNORECASE)
                if matches:
                    bw_s, bw_unit = matches[-1]
                    return _bw_to_mb_s(bw_s, bw_unit)
            return 0.0

        lines = re.findall(
            r"^\s*([A-Za-z0-9_,\-]+)\s*:\s*([0-9.]+)\s+micros/op\s+([0-9.]+)\s+ops/sec(?:.*?([0-9.]+)\s*(TB/s|GB/s|MB/s|KB/s|B/s|TB/sec|GB/sec|MB/sec|KB/sec|B/sec))?",
            output,
            flags=re.IGNORECASE | re.MULTILINE,
        )

        if lines:
            benchmark_name, lat_us_s, ops_s, bw_s, bw_unit = lines[-1]
            lat_us = float(lat_us_s)
            ops_per_sec = float(ops_s)
            bw_mb_s = _bw_to_mb_s(bw_s, bw_unit)
            if bw_mb_s <= 0.0:
                benchmark_line = ""
                for line in output.splitlines():
                    if re.match(
                        rf"^\s*{re.escape(str(benchmark_name))}\s*:",
                        line,
                        flags=re.IGNORECASE,
                    ):
                        benchmark_line = line
                if benchmark_line:
                    bw_mb_s = _extract_bw_mb_s(benchmark_line)
        else:
            benchmark_name = str(self._workload.get("run_benchmarks", "unknown"))
            m_ops = re.search(r"([0-9.]+)\s+ops/sec", output, flags=re.IGNORECASE)
            if not m_ops:
                raise ValueError("Failed to parse ops/sec from db_bench output")
            ops_per_sec = float(m_ops.group(1))
            m_lat = re.search(r"([0-9.]+)\s+micros/op", output, flags=re.IGNORECASE)
            lat_us = float(m_lat.group(1)) if m_lat else 0.0
            bw_mb_s = _extract_bw_mb_s(output)

        count = 0.0
        avg = 0.0
        stddev = 0.0
        m_stats = re.search(
            r"Count:\s*([0-9.]+)\s+Average:\s*([0-9.]+)\s+StdDev:\s*([0-9.]+)",
            output,
            flags=re.IGNORECASE,
        )
        if m_stats:
            count = float(m_stats.group(1))
            avg = float(m_stats.group(2))
            stddev = float(m_stats.group(3))

        percentile_us: dict[str, float] = {}
        for key, value in re.findall(r"\b(P\d+(?:\.\d+)?)\b:\s*([0-9.]+)", output, flags=re.IGNORECASE):
            percentile_us[key.upper()] = float(value)

        def _percentile_ms(pname: str) -> float:
            key = pname.upper()
            if key in percentile_us:
                return percentile_us[key] / 1000.0
            m = re.search(rf"\b{re.escape(key)}\b[^0-9]*([0-9.]+)", output, flags=re.IGNORECASE)
            if not m:
                return 0.0
            return float(m.group(1)) / 1000.0

        found = 0.0
        total = 0.0
        found_ratio = 0.0
        m_found = re.search(r"\(\s*([0-9.]+)\s+of\s+([0-9.]+)\s+found\s*\)", output, flags=re.IGNORECASE)
        if m_found:
            found = float(m_found.group(1))
            total = float(m_found.group(2))
            if total > 0:
                found_ratio = found / total

        return {
            "benchmark": str(benchmark_name),
            "ops_per_sec": float(ops_per_sec),
            "ops_total_count": float(count),
            "bw_mb_s": float(bw_mb_s),
            "bw_raw_value": float(bw_mb_s),
            "bw_raw_unit": "MB/s",
            "lat_us": float(lat_us),
            "lat_ms": float(lat_us) / 1000.0,
            "lat_avg_us": float(avg),
            "lat_stddev_us": float(stddev),
            "lat_p50_ms": _percentile_ms("P50"),
            "lat_p75_ms": _percentile_ms("P75"),
            "lat_p90_ms": _percentile_ms("P90"),
            "lat_p95_ms": _percentile_ms("P95"),
            "lat_p99_ms": _percentile_ms("P99"),
            "lat_p99_9_ms": _percentile_ms("P99.9"),
            "lat_p99_99_ms": _percentile_ms("P99.99"),
            "found_count": float(found),
            "found_total": float(total),
            "found_ratio": float(found_ratio),
        }

    def _score(self, metrics: dict[str, Any]) -> float:
        return round(float(metrics["ops_per_sec"]), 4)

    def _validate_constants(self) -> None:
        validate_host_config("RocksDBController")

    def _reset_params(self) -> None:
        for p in self._params.values():
            p["current"] = p["default"]

    def _get_current(self, name: str) -> Any:
        return self._params.get(name, {}).get("current")
