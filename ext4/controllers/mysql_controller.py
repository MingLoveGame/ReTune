"""Controller for ext4 + MySQL sysbench experiments."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from common.logging_utils import configure_logging, get_logger
from controllers.env_config import (
    DEVICE as _DEVICE,
    DIRTY_BACKGROUND_RATIO_PATH as _DIRTY_BACKGROUND_RATIO_PATH,
    DIRTY_EXPIRE_CENTISECS_PATH as _DIRTY_EXPIRE_CENTISECS_PATH,
    DIRTY_RATIO_PATH as _DIRTY_RATIO_PATH,
    DIRTY_WRITEBACK_CENTISECS_PATH as _DIRTY_WRITEBACK_CENTISECS_PATH,
    DROP_CACHES_PATH as _DROP_CACHES_PATH,
    MOUNT_POINT as _MOUNT_POINT,
    MYSQL_BUFFER_POOL_INSTANCES as _MYSQL_BUFFER_POOL_INSTANCES,
    MYSQL_BUFFER_POOL_SIZE as _MYSQL_BUFFER_POOL_SIZE,
    MYSQL_DATADIR as _MYSQL_DATADIR,
    MYSQL_DB as _MYSQL_DB,
    MYSQL_LOG_BUFFER_SIZE as _MYSQL_LOG_BUFFER_SIZE,
    MYSQL_MEMORY_MAX as _MYSQL_MEMORY_MAX,
    MYSQL_SERVICE as _MYSQL_SERVICE,
    MYSQL_SOCK as _MYSQL_SOCK,
    MYSQL_SYSTEMD_DROPIN as _MYSQL_SYSTEMD_DROPIN,
    MYSQL_SYSTEMD_DROPIN_DIR as _MYSQL_SYSTEMD_DROPIN_DIR,
    MYSQL_TUNE_CNF as _MYSQL_TUNE_CNF,
    MYSQL_USER as _MYSQL_USER,
    READAHEAD_PATH as _READAHEAD_PATH,
    SCHEDULER_PATH as _SCHEDULER_PATH,
    VFS_CACHE_PRESSURE_PATH as _VFS_CACHE_PRESSURE_PATH,
    expand_workload,
    validate_host_config,
)

LOGGER = get_logger(__name__)

# Default sysbench workload values.
_SYSBENCH_THREADS = 16
_SYSBENCH_TIME = 60
_SYSBENCH_TABLES = 10
_SYSBENCH_TABLE_SIZE = 100_000


# Default workload used when no JSON workload is provided.
_DEFAULT_WORKLOAD: dict[str, Any] = {
    "threads": _SYSBENCH_THREADS,
    "time": _SYSBENCH_TIME,
    "tables": _SYSBENCH_TABLES,
    "table_size": _SYSBENCH_TABLE_SIZE,
    "rand_type": "uniform",
    "db_ps_mode": "disable",
    "point_selects": 10,
    "simple_ranges": 1,
    "sum_ranges": 1,
    "order_ranges": 1,
    "distinct_ranges": 1,
    "index_updates": 1,
    "non_index_updates": 1,
    "delete_inserts": 1,
    "skip_trx": "off",
}

# Runtime-only ranges for parameters that support continuous integer values.
_CONTINUOUS_INT_RANGES: dict[str, tuple[int, int, int]] = {
    "commit_interval": (1, 120, 1),
    "readahead": (64, 4096, 64),
    "dirty_background_ratio": (1, 40, 1),
    "dirty_ratio": (20, 90, 1),
    "dirty_writeback_centisecs": (100, 2000, 100),
    "dirty_expire_centisecs": (500, 10000, 500),
    "vfs_cache_pressure": (50, 300, 10),
}


class MySQLController:
    """Apply ext4 parameters, rebuild the MySQL test environment, and run sysbench."""

    def __init__(self, config_path: str = "configs/ext4_search_space.json", workload_path: str | None = None):
        self._config_path = Path(config_path)
        self._params: dict[str, dict] = {}
        self._workload: dict[str, Any] = {}
        self._validate_constants()
        self._load_config()
        self._load_workload(workload_path)

    # Public API.

    def set_param(self, key: str, value: Any) -> None:
        """Set one in-memory parameter value without applying it to the host."""
        if key not in self._params:
            raise KeyError(f"Unknown parameter: '{key}'. Available parameters: {list(self._params)}")

        value = self._normalize_param_value(key, value)
        p = self._params[key]
        candidates = p.get("candidates", [])
        if candidates and value not in candidates and key not in _CONTINUOUS_INT_RANGES:
            raise ValueError(
                f"Parameter '{key}' value {value!r} is not in candidates {candidates}"
            )

        # Inode size must remain smaller than block size.
        if key == "inode_size":
            bs = self._params.get("block_size", {}).get("current", 4096)
            if isinstance(value, int) and value >= bs:
                raise ValueError(f"Inode Size ({value}) cannot be greater than or equal to Block Size ({bs})")
        if key == "block_size":
            isize = self._params.get("inode_size", {}).get("current", 256)
            if isinstance(isize, int) and isize >= value:
                raise ValueError(
                    f"Current Inode Size ({isize}) exceeds the new Block Size ({value}), "
                    "adjust Inode Size first"
                )

        # dirty_background_ratio must remain smaller than dirty_ratio.
        if key == "dirty_background_ratio":
            dirty_ratio = self._params.get("dirty_ratio", {}).get("current", 20)
            if isinstance(value, int) and value >= dirty_ratio:
                raise ValueError(
                    f"Dirty Background Ratio ({value}) must be less than Dirty Ratio ({dirty_ratio})"
                )
        if key == "dirty_ratio":
            dirty_bg = self._params.get("dirty_background_ratio", {}).get("current", 10)
            if isinstance(dirty_bg, int) and dirty_bg >= value:
                raise ValueError(
                    f"Dirty Background Ratio ({dirty_bg}) must be less than Dirty Ratio ({value}), "
                    "adjust Dirty Background Ratio first"
                )

        p["current"] = value

    def apply_params(self, overrides: dict[str, Any]) -> None:
        """Apply multiple in-memory parameters, retrying around ordering constraints."""
        pending = dict(overrides)
        last_errors: dict[str, str] = {}

        for _ in range(len(pending) + 2):
            if not pending:
                return

            progressed = False
            for key in list(pending.keys()):
                value = pending[key]
                try:
                    self.set_param(key, value)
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
        """Reset all in-memory parameters to their defaults."""
        self._reset_params()

    def enable_runtime_continuous_candidates(self) -> None:
        """Expand runtime candidates for continuous integer parameters."""
        self._expand_runtime_candidates()

    def get_current_config(self) -> dict[str, Any]:
        """Return a read-only snapshot of parameter names to current values."""
        return {name: p["current"] for name, p in self._params.items()}

    def show_config(self, show_workload: bool = False) -> None:
        """Log the current ext4 configuration and optionally the workload."""
        LOGGER.info(f"\n{'='*58}")
        LOGGER.info(f"  MySQLController current configuration  ({self._config_path})")
        LOGGER.info(f"{'='*58}")
        for key, p in self._params.items():
            current = p.get("current")
            default = p.get("default")
            phase = p.get("phase", "")
            name = p.get("name", key)
            candidates = p.get("candidates", [])
            changed = "  [changed]" if current != default else ""
            LOGGER.info(f"\n  [{phase}] {name} ({key})")
            LOGGER.info(f"    current    : {current}{changed}")
            LOGGER.info(f"    default    : {default}")
            LOGGER.info(f"    candidates : {candidates}")

        if show_workload:
            LOGGER.info(f"\n{'='*58}")
            LOGGER.info(f"  Workload parameters")
            LOGGER.info(f"{'='*58}")
            for k, v in self._workload.items():
                default = _DEFAULT_WORKLOAD.get(k)
                changed = "  [changed]" if v != default else ""
                LOGGER.info(f"  {k:30s}: {v}{changed}")
            LOGGER.info(f"\n{'='*58}\n")
        else:
            LOGGER.info(f"\n{'='*58}\n")

    def reset_environment(self) -> None:
        """Reset parameters to defaults and rebuild the MySQL test environment."""
        LOGGER.info("[MySQLController] Resetting parameters to defaults...")
        self._reset_params()

        LOGGER.info("[MySQLController] Reinitializing environment...")
        self._apply_env_reset()

        LOGGER.info("[MySQLController] Environment reset complete")

    def evaluate(self, drop_caches: bool = False) -> dict[str, Any]:
        """Rebuild the environment, run sysbench, and return parsed metrics."""
        config = self.get_current_config()
        t0 = time.time()

        LOGGER.info("[MySQLController] Starting evaluation...")
        self._apply_env_reset()

        LOGGER.info("[MySQLController] Preparing sysbench data...")
        self._sysbench_prepare()

        if drop_caches:
            LOGGER.info("[MySQLController] Dropping system caches...")
            self._drop_caches()

        LOGGER.info("[MySQLController] Running sysbench...")
        raw = self._sysbench_run()

        wall_time = time.time() - t0
        metrics = self._parse_sysbench(raw)
        metrics["wall_time_s"] = round(wall_time, 1)
        metrics["score"] = self._score(metrics)
        metrics["config"] = {
            "ext4": config,
            "workload": dict(self._workload),
        }

        LOGGER.info(
            f"[MySQLController] Evaluation complete in {metrics['wall_time_s']:.1f} seconds, "
            f"TPS={metrics['tps']:.1f}, score={metrics['score']:.1f}"
        )
        return metrics

    # Environment reset.

    def _apply_env_reset(self) -> None:
        """Rebuild storage and MySQL state so each evaluation starts cleanly."""
        LOGGER.info("[MySQLController] [1/13] Stopping MySQL...")
        self._stop_mysql()

        LOGGER.info("[MySQLController] [2/13] Unmounting partition...")
        self._umount()

        LOGGER.info("[MySQLController] [3/13] Formatting partition (mkfs.ext4)...")
        self._mkfs()

        LOGGER.info("[MySQLController] [4/13] Mounting partition...")
        self._mount()

        LOGGER.info("[MySQLController] [5/13] Setting I/O scheduler...")
        self._set_scheduler()

        LOGGER.info("[MySQLController] [6/13] Setting readahead...")
        self._set_readahead()

        LOGGER.info("[MySQLController] [7/13] Setting dirty ratios...")
        self._set_dirty_ratio()

        LOGGER.info("[MySQLController] [8/13] Setting dirty writeback/expire...")
        self._set_dirty_writeback_expire()

        LOGGER.info("[MySQLController] [9/13] Setting VFS cache pressure...")
        self._set_vfs_cache_pressure()

        LOGGER.info("[MySQLController] [10/13] Initializing MySQL data directory...")
        self._init_mysql_datadir()

        LOGGER.info("[MySQLController] [11/13] Setting MySQL memory limit...")
        self._configure_mysql_memory()

        LOGGER.info("[MySQLController] [12/13] Starting MySQL...")
        self._start_mysql()

        LOGGER.info("[MySQLController] [13/13] Creating test database...")
        self._create_db()

    # Configuration loading and host state discovery.

    def _load_config(self) -> None:
        with open(self._config_path, encoding="utf-8") as f:
            data = json.load(f)
        for p in data["parameters"]:
            self._params[p["key"]] = dict(p)
        self._expand_runtime_candidates()
        self._read_system_state()

    def _normalize_param_value(self, key: str, value: Any) -> Any:
        """Normalize parameter values for runtime continuous integer knobs."""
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
            raise ValueError(
                f"Parameter '{key}' value {value!r} out of allowed range [{min_v}, {max_v}]"
            )
        return value

    def _expand_runtime_candidates(self) -> None:
        for key, (min_v, max_v, step) in _CONTINUOUS_INT_RANGES.items():
            if key in self._params:
                self._params[key]["candidates"] = list(range(min_v, max_v + 1, step))

    def _load_workload(self, workload_path: str | None) -> None:
        """Load workload parameters from JSON and fill missing fields with defaults."""
        wl = dict(_DEFAULT_WORKLOAD)

        if workload_path is not None:
            p = Path(workload_path)
            if p.exists():
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                overrides = expand_workload(data.get("workload", {}))
                unknown = set(overrides) - set(_DEFAULT_WORKLOAD)
                if unknown:
                    LOGGER.warning("[MySQLController] Ignoring unknown workload fields: %s", unknown)
                wl.update({k: v for k, v in overrides.items() if k in _DEFAULT_WORKLOAD})
                LOGGER.info(f"[MySQLController] Loaded workload: {p}")
            else:
                LOGGER.warning("[MySQLController] Workload file not found: %s; using defaults", p)
        else:
            LOGGER.info("[MySQLController] No workload file specified; using defaults")

        self._workload = wl
        LOGGER.info("[MySQLController] workload parameters:")
        for k, v in self._workload.items():
            LOGGER.info(f"[MySQLController]   {k}: {v}")

    def _read_system_state(self) -> None:
        """Read current host settings into the in-memory parameter state."""
        # I/O Scheduler
        try:
            raw = Path(_SCHEDULER_PATH).read_text()
            m = re.search(r'\[([^\]]+)\]', raw)
            if m and "io_scheduler" in self._params:
                self._params["io_scheduler"]["current"] = m.group(1)
        except OSError:
            pass

        # Mount-time parameters from findmnt.
        result = subprocess.run(
            f"findmnt -n -o OPTIONS {_MOUNT_POINT}",
            shell=True, capture_output=True, text=True
        )
        if result.returncode == 0:
            opts = result.stdout.strip()

            m = re.search(r'data=(\w+)', opts)
            if m and "journal_option" in self._params:
                self._params["journal_option"]["current"] = f"data={m.group(1)}"

            m = re.search(r'commit=(\d+)', opts)
            if m and "commit_interval" in self._params:
                self._params["commit_interval"]["current"] = int(m.group(1))

            if "atime_option" in self._params:
                if re.search(r'(^|,)noatime(,|$)', opts):
                    self._params["atime_option"]["current"] = "noatime"
                elif re.search(r'(^|,)strictatime(,|$)', opts):
                    self._params["atime_option"]["current"] = "strictatime"
                else:
                    self._params["atime_option"]["current"] = "relatime"

            if "barrier" in self._params:
                if re.search(r'(^|,)nobarrier(,|$)|(^|,)barrier=0(,|$)', opts):
                    self._params["barrier"]["current"] = "barrier=0"
                else:
                    self._params["barrier"]["current"] = "barrier=1"

        # Format-time parameters from dumpe2fs.
        result = subprocess.run(
            f"sudo dumpe2fs -h {_DEVICE}",
            shell=True, capture_output=True, text=True
        )
        if result.returncode == 0:
            out = result.stdout
            m = re.search(r'Block size:\s+(\d+)', out)
            if m and "block_size" in self._params:
                self._params["block_size"]["current"] = int(m.group(1))
            m = re.search(r'Inode size:\s+(\d+)', out)
            if m and "inode_size" in self._params:
                self._params["inode_size"]["current"] = int(m.group(1))
            m = re.search(r'Flex block group size:\s+(\d+)', out)
            if m and "flex_block_group" in self._params:
                self._params["flex_block_group"]["current"] = int(m.group(1))

        # Runtime parameter: readahead.
        try:
            value = Path(_READAHEAD_PATH).read_text().strip()
            if "readahead" in self._params:
                self._params["readahead"]["current"] = int(value)
        except OSError:
            pass

        # Runtime parameter: dirty_background_ratio.
        try:
            value = Path(_DIRTY_BACKGROUND_RATIO_PATH).read_text().strip()
            if "dirty_background_ratio" in self._params:
                self._params["dirty_background_ratio"]["current"] = int(value)
        except OSError:
            pass

        # Runtime parameter: dirty_ratio.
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

    # System operations.

    def _run(self, cmd: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            cmd, shell=True, check=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode, cmd,
                output=result.stdout,
                stderr=result.stderr
            )
        return result

    def _stop_mysql(self) -> None:
        self._run("sudo systemctl stop mysql", check=False)

    def _start_mysql(self) -> None:
        self._run("sudo systemctl start mysql")
        for _ in range(20):
            r = self._run(
                f"mysql -u{_MYSQL_USER} --socket={_MYSQL_SOCK} -e 'SELECT 1' 2>/dev/null",
                check=False
            )
            if r.returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError("MySQL startup timed out; socket was not ready within 20 seconds")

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
        parts = []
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

        if dirty_bg is not None and dirty_ratio is not None:
            if dirty_bg >= dirty_ratio:
                raise ValueError(
                    f"Dirty Background Ratio ({dirty_bg}) must be less than Dirty Ratio ({dirty_ratio})"
                )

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

    def _init_mysql_datadir(self) -> None:
        datadir = _MYSQL_DATADIR
        self._run(f"sudo rm -rf {datadir}")
        self._run(f"sudo chown mysql:mysql {_MOUNT_POINT}")
        self._run(f"sudo chmod 755 {_MOUNT_POINT}")
        self._run(f"sudo -u mysql mysqld --initialize-insecure --datadir={datadir}")
        self._run(f"sudo install -d -o mysql -g mysql -m 755 /var/run/mysqld")

    def _create_db(self) -> None:
        self._run(
            f'mysql -u{_MYSQL_USER} --socket={_MYSQL_SOCK} '
            f'-e "CREATE DATABASE IF NOT EXISTS {_MYSQL_DB};"'
        )

    def _configure_mysql_memory(self) -> None:
        tune_cnf = Path(_MYSQL_TUNE_CNF)
        tune_cnf.parent.mkdir(parents=True, exist_ok=True)
        tune_cnf.write_text(
            "\n".join(
                [
                    "[mysqld]",
                    "innodb_dedicated_server=OFF",
                    f"innodb_buffer_pool_size={_MYSQL_BUFFER_POOL_SIZE}",
                    f"innodb_buffer_pool_instances={_MYSQL_BUFFER_POOL_INSTANCES}",
                    f"innodb_log_buffer_size={_MYSQL_LOG_BUFFER_SIZE}",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        dropin_dir = Path(_MYSQL_SYSTEMD_DROPIN_DIR)
        dropin_dir.mkdir(parents=True, exist_ok=True)
        Path(_MYSQL_SYSTEMD_DROPIN).write_text(
            "\n".join(
                [
                    "[Service]",
                    f"MemoryMax={_MYSQL_MEMORY_MAX}",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        self._run("sudo systemctl daemon-reload")
        LOGGER.info(
            "[MySQLController] MySQL memory limit configured: "
            f"MemoryMax={_MYSQL_MEMORY_MAX}, "
            f"innodb_buffer_pool_size={_MYSQL_BUFFER_POOL_SIZE}"
        )

    def _build_sysbench_common_args(self) -> str:
        """Build sysbench arguments shared by prepare and run."""
        wl = self._workload
        return (
            f"sysbench oltp_read_write "
            f"--mysql-user={_MYSQL_USER} "
            f"--mysql-db={_MYSQL_DB} "
            f"--mysql-socket={_MYSQL_SOCK} "
            f"--tables={wl['tables']} "
            f"--table-size={wl['table_size']} "
            f"--db-ps-mode={wl['db_ps_mode']} "
        )

    def _sysbench_prepare(self) -> None:
        self._run(self._build_sysbench_common_args() + "prepare")

    def _drop_caches(self) -> None:
        self._run("sync")
        self._run(f"echo 3 | sudo tee {_DROP_CACHES_PATH}")

    def _sysbench_run(self) -> str:
        wl = self._workload
        cmd = (
            self._build_sysbench_common_args()
            + f"--threads={wl['threads']} "
            + f"--time={wl['time']} "
            + f"--rand-type={wl['rand_type']} "
            + f"--point-selects={wl['point_selects']} "
            + f"--simple-ranges={wl['simple_ranges']} "
            + f"--sum-ranges={wl['sum_ranges']} "
            + f"--order-ranges={wl['order_ranges']} "
            + f"--distinct-ranges={wl['distinct_ranges']} "
            + f"--index-updates={wl['index_updates']} "
            + f"--non-index-updates={wl['non_index_updates']} "
            + f"--delete-inserts={wl['delete_inserts']} "
            + f"--skip-trx={wl['skip_trx']} "
            + "run"
        )
        return self._run(cmd).stdout

    # Sysbench output parsing.

    def _parse_sysbench(self, output: str) -> dict[str, float]:
        def _find(pattern: str, default: float = 0.0) -> float:
            m = re.search(pattern, output)
            return float(m.group(1)) if m else default

        return {
            "tps": _find(r"transactions:\s+\d+\s+\((\d+\.\d+) per sec\.\)"),
            "qps": _find(r"queries:\s+\d+\s+\((\d+\.\d+) per sec\.\)"),
            "lat_avg_ms": _find(r"avg:\s+(\d+\.\d+)"),
            "lat_p95_ms": _find(r"95th percentile:\s+(\d+\.\d+)"),
            "lat_max_ms": _find(r"max:\s+(\d+\.\d+)"),
            "ignored_errors": _find(r"ignored errors:\s+(\d+)"),
        }

    # Scoring.

    def _score(self, metrics: dict) -> float:
        """Score equals TPS minus a penalty for ignored errors."""
        return round(metrics["tps"] - 2 * metrics["ignored_errors"], 4)

    # Safety checks.

    def _validate_constants(self) -> None:
        """Validate host paths before destructive storage operations."""
        validate_host_config("MySQLController")

    # Utility methods.

    def _reset_params(self) -> None:
        """Reset all parameter current values to their defaults."""
        for p in self._params.values():
            p["current"] = p["default"]

    def _get_current(self, name: str) -> Any:
        return self._params.get(name, {}).get("current")

    def __repr__(self) -> str:
        lines = [f"MySQLController(config={self._config_path})"]
        for k, v in self.get_current_config().items():
            lines.append(f"  {k}: {v}")
        return "\n".join(lines)


if __name__ == "__main__":
    import sys

    configure_logging()
    config_path = sys.argv[1] if len(sys.argv) > 1 else "configs/ext4_search_space.json"
    workload_path = sys.argv[2] if len(sys.argv) > 2 else None

    try:
        controller = MySQLController(config_path, workload_path)
        controller.reset_environment()
        controller.show_config()

    except Exception as e:
        LOGGER.error("Controller run failed: %s", e)
        import traceback
        traceback.print_exc()
        sys.exit(1)
